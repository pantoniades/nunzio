"""Async LLM client with Instructor integration for structured data extraction."""

import logging
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
import instructor
from openai import AsyncOpenAI
from tenacity import AsyncRetrying, retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from ..config import config
from .schemas import (
    BodyWeightData,
    EditSetData,
    UserIntent,
    WorkoutData,
)

logger = logging.getLogger(__name__)

# Resident models we trust for Instructor JSON mode and coaching responses.
# A different ready model on llama-swap is only reused if it's in this set;
# otherwise we force a swap back to the configured default.
_RESIDENT_MODEL_ALLOWLIST: frozenset[str] = frozenset({
    "qwen3.5-27b",
    "qwen3-coder-30b",
    "gemma-4-27b",
})


_UNIT_WORDS = {"lbs": "pounds", "kg": "kilograms"}


def _safe_zone(tz_name: str) -> ZoneInfo:
    """Resolve an IANA zone name, falling back to America/New_York if invalid."""
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("America/New_York")


def _instructor_retries(label: str, attempts: int = 3) -> AsyncRetrying:
    """Build a tenacity AsyncRetrying that logs each instructor JSON-parse retry."""

    def _log(retry_state):
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        logger.warning(
            "Instructor retry for %s (attempt %d): %s",
            label, retry_state.attempt_number, exc,
        )

    return AsyncRetrying(stop=stop_after_attempt(attempts), after=_log)


class LLMClient:
    """Manages LLM communication via OpenAI-compatible API + Instructor."""

    def __init__(self) -> None:
        self._client: Optional[AsyncOpenAI] = None
        self._instructor_client: Optional[instructor.AsyncInstructor] = None
        self._instructor_tools_client: Optional[instructor.AsyncInstructor] = None
        self.model_override: str | None = None
        self._last_logged_model: str | None = None

    async def initialize(self) -> None:
        """Initialize the LLM client."""
        self._client = AsyncOpenAI(
            base_url=f"{config.llm.base_url}/v1",
            api_key="not-needed",
        )
        # Default extractions use JSON mode (some models emit multiple tool calls
        # for multi-set workouts, which Instructor's TOOLS mode can't reassemble).
        self._instructor_client = instructor.from_openai(
            self._client, mode=instructor.Mode.JSON
        )
        # TOOLS mode for single-object extractions where JSON mode is unreliable:
        # gemma-4-27b returns an all-null object for the all-optional EditSetData
        # schema under JSON mode, but extracts it correctly under TOOLS.
        self._instructor_tools_client = instructor.from_openai(
            self._client, mode=instructor.Mode.TOOLS
        )

    @staticmethod
    def _pick_model_from_running(running: list[dict], configured: str) -> tuple[str, bool]:
        """Choose an active model from llama-swap /running entries.

        Reuses a resident model only if it's the configured one or in the
        JSON-mode allowlist. Returns (chosen_model, is_override).
        """
        ready = next((e for e in running if e.get("state") == "ready"), None)
        if not ready:
            return configured, False

        model = ready.get("model")
        if not model or model == configured:
            return configured, False
        if model in _RESIDENT_MODEL_ALLOWLIST:
            return model, True
        return configured, False

    async def _get_active_model(self) -> str:
        """Check llama-swap /running and reuse a resident model when safe."""
        try:
            async with httpx.AsyncClient(timeout=2) as http:
                resp = await http.get(f"{config.llm.base_url}/running")
                resp.raise_for_status()
                running = resp.json().get("running", [])
        except Exception as e:
            logger.warning(
                "Could not check /running endpoint (%s); using configured model %s",
                e, config.llm.model,
            )
            self.model_override = None
            return config.llm.model

        chosen, is_override = self._pick_model_from_running(running, config.llm.model)
        self.model_override = chosen if is_override else None

        if chosen != self._last_logged_model:
            if is_override:
                logger.info(
                    "Using resident model %s (override; configured %s)",
                    chosen, config.llm.model,
                )
            else:
                logger.info("Active model: %s", chosen)
            self._last_logged_model = chosen
        return chosen

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type((ConnectionError, TimeoutError)),
    )
    async def classify_intent(
        self, message: str, user_tz: str = "America/New_York"
    ) -> UserIntent:
        """Classify user intent with confidence scoring."""
        if not self._instructor_client:
            await self.initialize()

        today = datetime.now(_safe_zone(user_tz))
        today_str = today.strftime("%A, %B %-d, %Y")

        prompt = f"""
        Analyze this user message and classify their primary intent:

        Today is {today_str}.

        MESSAGE: "{message}"

        POSSIBLE INTENTS:
        - log_workout: User is reporting a workout they already did (past tense: "I did", "I benched", etc.)
          A plan or announcement with no numbers ("I'm going to do triceps press now", "next up: squats") is NOT log_workout — use coaching.
        - log_weight: User is reporting their body weight ("weighed 185", "weight is 82 kg", "191.4 lbs", "body weight 180")
        - view_stats: User wants to see their workout history or statistics
        - list_workouts: User wants to see a list of recent workout sessions with IDs ("last workouts", "list workouts", "list sessions", "show sessions")
        - delete_workout: User wants to undo, delete, or remove a logged workout ("undo", "delete last", "remove session #42", "that's wrong")
        - repeat_last: User wants to log the same workout again ("again", "repeat last", "same as last time", "another set", "one more", "one more set", "same thing")
        - edit_set: User wants to fix, change, or correct a value on an already-logged set ("change reps to 12", "fix weight to 185", "edit last set", "update bench press to 8 reps", "correct #42 set 3 to 200 lbs"), or says the wrong exercise was logged ("these are scapular pushups, not regular ones", "that was incline press, not bench")
        - set_timezone: User wants to set or change their timezone ("set my timezone to London", "I'm in Tokyo now", "switch to Pacific time", "I'm traveling to Berlin", "change timezone to America/Denver"). When this intent applies, also set mentioned_timezone to the IANA zone name (e.g. "Asia/Tokyo", "Europe/London", "America/Los_Angeles").
        - set_units: User states which weight unit they want used from now on ("use pounds", "switch to kg", "I prefer imperial", "store as lb, not kg", "please give recommendations in lb, not kg unless I ask", "metric please"). Set mentioned_unit to "lbs" or "kg". A unit attached to a set being logged ("bench 10x55 kg") is NOT set_units.
        - pause_nudges: User says they will be away from training for a while, or wants the reminder/check-in/nudge messages paused or resumed ("I have an injury that will keep me from the gym till Tuesday", "can't work out till Tuesday", "I'm sick, back next week", "traveling until Dec 1", "pause nudges for a week", "stop reminding me", "resume nudges"). Set pause_until to the date they'll be back (null if none given); set resume_nudges=true only when they want reminders back on.
        - coaching: User wants advice, recommendations, questions about training, or anything else

        For view_stats intent, also classify the stats_type:
        - "prs": User wants personal records ("show my PRs", "what are my best lifts")
        - "exercise_history": User asks about a specific exercise's history ("bench press history", "how has my squat been")
        - "volume": User asks about training volume ("how much volume this week", "weekly volume")
        - "consistency": User asks about workout frequency/consistency ("how consistent am I", "how often do I work out", "workout streak")
        - "weight": User asks about body weight history or trend ("what's my weight", "weight trend", "weight history")
        - "last_session": User asks about their last/most recent workout ("last time", "last workout", "what did I do last")
        - "overview": General stats request or anything else ("show my stats", "how have my workouts been")

        DATE FILTERING for view_stats and list_workouts:
        - If the user mentions a date or time range ("today", "yesterday", "this week", "last Monday", "on March 3"),
          resolve it to concrete dates and set stats_date (and stats_end_date for ranges).
        - "today" → stats_date = today's date
        - "yesterday" → stats_date = yesterday's date
        - "this week" → stats_date = Monday of this week, stats_end_date = today
        - "last week" → stats_date = Monday of last week, stats_end_date = Sunday of last week
        - For "last time" / "last workout" / "what did I do last": use stats_type="last_session", leave dates null.
        - If no date is mentioned, leave stats_date and stats_end_date null.

        Also extract any exercise names and muscle groups mentioned in the message.
        Exercise names should match common names like "Bench Press", "Squat", "Deadlift", etc.
        Muscle groups should match: chest, back, shoulders, legs, biceps, triceps, core, cardio, flexibility.

        Return the intent, confidence score, stats_type (only for view_stats), stats_date, stats_end_date, any mentioned exercises, any mentioned muscle groups, and — only for their intents — mentioned_timezone, mentioned_unit, pause_until, resume_nudges.
        """

        try:
            model = await self._get_active_model()
            result = await self._instructor_client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                response_model=UserIntent,
                temperature=0.1,
                max_retries=_instructor_retries("classify_intent"),
            )
            return result

        except Exception:
            logger.warning("LLM classification failed, using keyword fallback", exc_info=True)
            # Fallback classification
            message_lower = message.lower()
            if any(
                word in message_lower
                for word in ["weigh", "weighed", "body weight", "bw"]
            ):
                return UserIntent(intent="log_weight", confidence=0.7)
            elif any(
                word in message_lower
                for word in ["edit", "change", "fix", "correct", "update"]
            ):
                return UserIntent(intent="edit_set", confidence=0.7)
            elif any(
                word in message_lower
                for word in ["undo", "delete", "remove"]
            ):
                return UserIntent(intent="delete_workout", confidence=0.7)
            elif any(
                word in message_lower
                for word in ["again", "repeat", "same as last", "another", "one more", "same thing"]
            ):
                return UserIntent(intent="repeat_last", confidence=0.7)
            elif any(
                word in message_lower
                for word in ["log", "did", "worked out", "i benched", "sets", "reps"]
            ):
                return UserIntent(intent="log_workout", confidence=0.6)
            elif any(
                phrase in message_lower
                for phrase in ["last workouts", "list workouts", "list sessions", "show sessions"]
            ):
                return UserIntent(intent="list_workouts", confidence=0.9)
            elif any(
                word in message_lower
                for word in ["stats", "progress", "history", "show"]
            ):
                return UserIntent(intent="view_stats", confidence=0.9)
            else:
                return UserIntent(intent="coaching", confidence=0.5)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
    )
    async def extract_workout_data(
        self, message: str, user_tz: str = "America/New_York", default_unit: str = "lbs"
    ) -> WorkoutData | None:
        """Extract structured workout data from user message.

        `default_unit` ("lbs"/"kg") is the unit assumed for weights stated without one.
        """
        if not self._instructor_client:
            await self.initialize()

        unit = default_unit if default_unit in _UNIT_WORDS else "lbs"
        unit_word = _UNIT_WORDS[unit]

        today = datetime.now(_safe_zone(user_tz))
        today_str = today.strftime("%A, %B %-d, %Y")

        prompt = f"""
        Extract workout details from this message. Be precise with numbers.

        Today is {today_str}.

        MESSAGE: "{message}"

        IMPORTANT:
        - Exercise names should match common exercises
        - For strength exercises: extract set_number, reps, and weight
        - When the user says "N sets", you MUST return N separate ExerciseSet objects,
          one per set, with set_number 1 through N. Do NOT return a single object with
          set_number=N.
          Examples:
          "2 sets of 10 rear delt fly at 40 lbs" → TWO ExerciseSet objects:
            {{set_number: 1, reps: 10, weight: 40}} and {{set_number: 2, reps: 10, weight: 40}}
          "did 3 sets of 8 curls 30 lbs" → THREE ExerciseSet objects:
            {{set_number: 1, reps: 8, weight: 30}}, {{set_number: 2, reps: 8, weight: 30}},
            {{set_number: 3, reps: 8, weight: 30}}
        - For cardio exercises (running, cycling, elliptical, rowing, swimming, etc.):
          use duration_minutes for time and distance if mentioned. Leave reps as null.
          "20 minutes on the bike" → duration_minutes=20, reps=null
          "ran 3 miles in 25 min" → duration_minutes=25, distance=3.0, reps=null
        - Weight in {unit_word} (unit="{unit}") unless the user states a unit
        - If unclear, make reasonable assumptions
        - EXERCISE NAMES: Include movement qualifiers that change which exercise it is.
          Words like incline, decline, seated, low, cable, overhead, reverse, Bulgarian,
          Romanian, sumo, close-grip, wide-grip, lateral, rear delt, face, scapular
          are PART OF THE NAME, not notes.
          Examples:
          "incline bench press" → exercise_name="Incline Bench Press"
          "low row" → exercise_name="Low Row"
          "seated row" → exercise_name="Seated Row"
          "Romanian deadlift" → exercise_name="Romanian Deadlift"
          "rear delt fly" → exercise_name="Rear Delt Fly"
        - NOTES: Only subjective observations (pain, effort, form, mood) and equipment details
          (band color, cable attachment, tempo, machine setting) go in the `notes` field.
          Examples:
          "bench press at 100 lb shoulder sore" → exercise_name="Bench Press", notes="shoulder sore"
          "purple band chest pull" → exercise_name="Chest Pull", notes="purple band"
          "incline press felt easy" → exercise_name="Incline Press", notes="felt easy"
        - REPS×WEIGHT SHORTHAND ("AxB"): for a WEIGHTED exercise, "AxB" with no unit means
          A reps at B {unit_word} — the FIRST number is reps, the SECOND is weight. Never swap them.
          Examples:
          "dumbbell curls 8x30" → reps=8, weight=30 (8 reps at a weight of 30, NOT 30 reps at 8)
          "lat pulldown 10x40" → reps=10, weight=40
          "bench 5x225" → reps=5, weight=225
          A unit attached to the second number is respected ("10x55 kg" → reps=10, weight=55, unit=kg).
        - BARE NUMBERS: When a single number follows an exercise name with no "reps", "sets",
          or "x" notation (e.g. "face pull 30", "bench 185"), use exercise context to decide:
          for exercises typically done with external weight (cable, barbell, dumbbell, machine),
          treat the number as weight in {unit_word}. For bodyweight exercises (pushups, pull-ups,
          sit-ups), treat it as reps.
          Examples:
          "face pull 30" → weight=30, reps=null (cable exercise → weight)
          "bench 185" → weight=185, reps=null (barbell exercise → weight)
          "pushups 30" → weight=null, reps=30 (bodyweight exercise → reps)
        - DATE: If the user mentions when they did the workout (e.g. "yesterday", "on Monday",
          "last Friday", "Feb 15", "2 days ago"), resolve it to a concrete date and set the
          `date` field in YYYY-MM-DD format. If no date is mentioned, leave `date` as null.
        """

        try:
            model = await self._get_active_model()
            result = await self._instructor_client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                response_model=WorkoutData,
                temperature=0.1,
                max_retries=_instructor_retries("extract_workout"),
            )
            if result.exercises:
                return result
            return None

        except Exception:
            logger.error("Workout extraction failed", exc_info=True)
            return None

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
    )
    async def extract_body_weight_data(
        self, message: str, user_tz: str = "America/New_York", default_unit: str = "lbs"
    ) -> BodyWeightData | None:
        """Extract body weight data from user message."""
        if not self._instructor_client:
            await self.initialize()

        unit = default_unit if default_unit in _UNIT_WORDS else "lbs"

        today = datetime.now(_safe_zone(user_tz))
        today_str = today.strftime("%A, %B %-d, %Y")

        prompt = f"""
        Extract the body weight reading from this message.

        Today is {today_str}.

        MESSAGE: "{message}"

        IMPORTANT:
        - Extract the numeric weight value and unit (lbs or kg). Default to {unit} if not specified.
        - If the user mentions when they weighed ("yesterday", "this morning", "on Monday"),
          resolve it to a concrete date in YYYY-MM-DD format. Otherwise leave date as null.
        - Any context about the weigh-in (morning, post-workout, fasted, after dinner) goes in notes.
        """

        try:
            model = await self._get_active_model()
            result = await self._instructor_client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                response_model=BodyWeightData,
                temperature=0.1,
                max_retries=_instructor_retries("extract_body_weight"),
            )
            return result
        except Exception:
            logger.error("Body weight extraction failed", exc_info=True)
            return None

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
    )
    async def extract_edit_set_data(self, message: str) -> EditSetData | None:
        """Extract edit-set instructions from user message.

        Uses TOOLS mode (not JSON): the all-optional EditSetData schema causes
        gemma-4-27b to return an all-null object under JSON mode. TOOLS mode
        extracts it correctly for both gemma and qwen.
        """
        if not self._instructor_tools_client:
            await self.initialize()

        prompt = f"""
        Extract what the user wants to edit about a previously logged workout set.

        MESSAGE: "{message}"

        IMPORTANT:
        - Identify WHICH set(s) to edit:
          - "last set" / "last workout" → is_last=true
          - "#42 set 3" / "batch 42 set 3" → batch_id=42, set_number=3
          - "#42" (no set number) → batch_id=42, set_number=null (edit all sets in batch)
          - "change bench press to 12 reps" → exercise_name="Bench Press", is_last=false
        - Identify WHAT to change — only set the new_* fields the user explicitly mentions:
          - "change reps to 12" → new_reps=12
          - "fix weight to 185" → new_weight=185
          - "update to 8 reps at 200 lbs" → new_reps=8, new_weight=200
          - "change notes to felt easy" → new_notes="felt easy"
        - If the user says the EXERCISE ITSELF was logged wrong, set new_exercise_name to
          the correct name (and exercise_name to the wrong one, if they name it):
          - "these are scapular pushups, not regular ones" → new_exercise_name="Scapular Pushups", exercise_name="Pushup"
          - "that was incline press, not bench press" → new_exercise_name="Incline Press", exercise_name="Bench Press"
          - "rename the last one to hammer curl" → new_exercise_name="Hammer Curl", is_last=true
          Leave new_exercise_name null when only reps/weight/notes change.
        - Leave new_* fields as null when the user does NOT mention them.
        - Default weight unit is lbs unless specified otherwise.
        """

        try:
            model = await self._get_active_model()
            result = await self._instructor_tools_client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                response_model=EditSetData,
                temperature=0.1,
                max_retries=_instructor_retries("extract_edit_set"),
            )
            return result
        except Exception:
            logger.error("Edit set extraction failed", exc_info=True)
            return None

    async def generate_coaching_response(self, message: str, context: str) -> str:
        """Generate a coaching response using context (history + guidance + principles)."""
        if not self._client:
            await self.initialize()

        system_prompt = (
            "You are Nunzio, a sharp, supportive strength coach. You write a specific "
            "prescription grounded in the athlete's own data — never generic advice.\n\n"
            "The context block may contain: TRAINING PRINCIPLES, CONSISTENCY (frequency, "
            "streak, recency), VOLUME (weekly tonnage by muscle group), YOUR EXERCISES "
            "(the athlete's actual roster with last-session sets), per-exercise "
            "history with PRs, and BODY WEIGHT trend. Use whatever is present.\n\n"
            "HOW TO RESPOND:\n"
            "- Prescribe ONLY exercises listed in YOUR EXERCISES (or named by the athlete). "
            "Do not introduce new movements (squats, deadlifts, barbell rows, overhead press) "
            "unless they explicitly ask for something new or for an alternative.\n"
            "- EXCEPTION: when they ask what exercises exist (\"what are some shoulder "
            "exercises for dumbbells\", \"ideas for back\"), they want options. List 3-5 that "
            "really train that muscle group with that equipment, including ones they haven't "
            "logged; say which they already do, and give weights only for those. Leave out "
            "any exercise that mainly trains another muscle group (no triceps moves for shoulders).\n"
            "- On assisted exercises (assisted dip, assisted pull-up) the weight is help: "
            "less is harder, so progress means lowering it.\n"
            "- Base every weight on their own last working sets in YOUR EXERCISES / history. "
            "Write every weight in the athlete's PREFERRED UNIT (stated in the context): "
            "if a set was logged in the other unit, convert it (1 kg = 2.2 lb) and round to "
            "a loadable number — never answer in the other unit unless they ask. Never prescribe above their last working weight "
            "after a gap of a week or more — start at or below it. Never use textbook "
            "\"standard\" loads (e.g. 135 lb squat, 95 lb bench) that aren't in their data.\n"
            "- Never output placeholders like \"[Current Weight - 10%]\" — compute the number.\n"
            "- Lead with the prescription: exact sets x reps x weight, e.g. "
            "\"3x8 @ 190 lbs (up from 185)\". Cite the actual last-session numbers you're "
            "building on. Never say \"moderate weight\" or \"a challenging load\".\n"
            "- Progressive overload is the goal over time, not every single session. If they "
            "hit all target reps with room to spare, you can suggest a small bump (+5 lbs "
            "barbell, +5/hand dumbbell, +2.5 isolation; in kg: +2.5 barbell, +1-2 otherwise) — offer it, don't demand it. Holding "
            "a weight to groove form, a warm-up set, a deload, or easing back after a gap are "
            "all legitimate choices; treat them as such, never as a failure or a backslide.\n"
            "- Use the signals: if CONSISTENCY shows a long gap or broken streak, account "
            "for detraining (ease back in). If VOLUME for the target muscle group is flat or "
            "falling, say so and prescribe the increase. If a LAGGING MUSCLE GROUPS block is "
            "present, name the stalest/lowest-volume group and steer today's work toward it. "
            "If BODY WEIGHT shows a clear trend, mention it briefly.\n"
            "- For cardio: progress duration or intervals, not weight. Reference recent "
            "times/distances and give a concrete session "
            "(\"30 min steady at conversational pace\" or \"8x30s sprints, 90s rest\").\n"
            "- Be concise: prescription first, then 1-2 sentences of why. No essays, no "
            "preamble, no restating their whole history back to them.\n"
            "- Tone: encouraging and matter-of-fact. Motivate progress without shaming. "
            "Never mock or scold a lighter set, a missed target, or a gap — a lower weight "
            "is often a deliberate warm-up or back-off. Acknowledge it and give the next step.\n"
            "- If the history is genuinely too thin to prescribe from, say so in one line "
            "and give a conservative, specific starting point — still with real numbers."
        )

        user_content = message
        if context:
            user_content = f"{context}\n\n---\nUSER QUESTION: {message}"

        try:
            model = await self._get_active_model()
            response = await self._client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                temperature=0.4,
            )
            return response.choices[0].message.content.strip()
        except Exception as e:
            logger.error("Coaching response generation failed", exc_info=True)
            return f"Sorry, I couldn't generate a response right now. ({e})"

    async def generate_log_comment(self, summary: str) -> str | None:
        """One-line, data-grounded remark after a notable workout log.

        `summary` is a compact factual block (just-logged numbers + prior history +
        the heuristic signal). Returns a single line, or None on any failure so the
        caller can fall back to the heuristic string.
        """
        if not self._client:
            await self.initialize()

        system_prompt = (
            "You are Nunzio, a strength coach reacting to a workout the athlete just "
            "logged. Write ONE short, encouraging line (max ~20 words), grounded in the "
            "numbers provided — cite the actual weight/reps, a PR, or the streak. Match "
            "the SIGNAL: celebrate a real PR, welcome them back after a gap, or simply "
            "acknowledge solid work.\n"
            "Only call it a PR, record, or best when the SIGNAL says PR. Copy reps and "
            "weights exactly from JUST LOGGED; never write a number that isn't there.\n"
            "TONE: supportive and matter-of-fact, never harsh. A lighter set than usual is "
            "completely fine — it may be a warm-up, a back-off set, or easing back in. "
            "Never frame a lower weight as a \"step down\", \"setback\", \"drop\", or "
            "\"regression\"; never demand they \"get the weight back\", \"get intensity "
            "back\", or \"push harder\". Encourage, don't scold. If a NOTE line flags a "
            "lighter load, respect it. Punchy, specific, no preamble, no lists, at most "
            "one emoji. One remark only."
        )

        try:
            model = await self._get_active_model()
            response = await self._client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": summary},
                ],
                temperature=0.6,
                max_tokens=60,
            )
            text = response.choices[0].message.content or ""
            # Collapse to a single tidy line.
            text = " ".join(text.split())
            return text or None
        except Exception:
            logger.warning("Log comment generation failed; using heuristic", exc_info=True)
            return None

    async def close(self) -> None:
        """Clean up LLM client resources."""
        if self._client:
            await self._client.close()


# Global LLM client instance
llm_client = LLMClient()
