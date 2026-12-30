"""Core message processing — shared by CLI and Telegram bot."""

import logging
import re
from collections import OrderedDict
from datetime import date as date_type, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import config
from .database.connection import db_manager
from .database.models import DEFAULT_UNIT, now_in_tz
from .database.repository import (
    body_weight_repo,
    exercise_repo,
    message_log_repo,
    user_settings_repo,
    workout_set_repo,
)
from .exercise_names import (
    guess_muscle_group,
    is_assisted,
    normalize_tokens,
    same_but_for_equipment,
    score_match,
)
from .llm.client import LLMClient
from .llm.context import build_coaching_context
from .stats import compute_consistency, convert_weight as _convert_weight, load_key

logger = logging.getLogger(__name__)

# Reps/weight inversion guard: the extractor occasionally flips unitless "AxB"
# shorthand (e.g. "8x30" → reps=30, weight=8). A strength set with this many reps
# and a weight this low is almost certainly backwards.
_SWAP_REPS_MIN = 30
_SWAP_WEIGHT_MAX = 15.0

# Plausible human body-weight ranges per unit — used to reject obvious mislogs
# (e.g. "20 lb" routed to log_weight). Override phrases below bypass the guard.
_PLAUSIBLE_BODY_WEIGHT = {"lbs": (50.0, 700.0), "kg": (25.0, 320.0)}
_BODY_WEIGHT_OVERRIDE = ("body weight", "bodyweight", "i weigh", "my weight")

_UNIT_NAMES = {"lbs": "pounds", "kg": "kilograms"}
# "Stop nudging me" with no date: held until the user says otherwise.
_PAUSE_INDEFINITELY = date_type(2999, 12, 31)
# An unstated-unit "again @4" after a 30 lb set is a typo for 40, not a real set:
# refuse a repeat whose weight is off from the last set by more than this factor.
_REPEAT_WEIGHT_FACTOR = 3.0
_REPEAT_GUARD_MIN_WEIGHT = 10.0

# Map loose category words to the canonical muscle_group values seeded in the DB,
# so "what aerobic have I done" resolves to the cardio group instead of dead-ending.
_GROUP_SYNONYMS = {
    "aerobic": "cardio", "cardio": "cardio", "conditioning": "cardio",
    "chest": "chest", "back": "back",
    "shoulders": "shoulders", "shoulder": "shoulders",
    "biceps": "biceps", "bicep": "biceps", "triceps": "triceps", "tricep": "triceps",
    "legs": "legs", "leg": "legs",
    "core": "core", "abs": "core", "ab": "core",
    "flexibility": "flexibility", "stretching": "flexibility", "mobility": "flexibility",
}


def _is_plausible_body_weight(weight: float, unit: str) -> bool:
    """Whether a value is a believable human body weight for the given unit."""
    lo, hi = _PLAUSIBLE_BODY_WEIGHT.get(unit, (50.0, 700.0))
    return lo <= weight <= hi


class MessageHandler:
    """Routes natural language through LLM extraction to DB persistence."""

    def __init__(self, verbose: bool = True) -> None:
        self._llm = LLMClient()
        self._verbose = verbose
        # Per-user page index for "more" pagination of the stats overview. In-memory
        # only (single-process bot) — reset on restart, which is fine for a UX nicety.
        self._stats_pages: dict[int, int] = {}

    async def initialize(self) -> None:
        await db_manager.initialize()
        await self._llm.initialize()

    async def close(self) -> None:
        await self._llm.close()
        await db_manager.close()

    async def process(self, message: str, user_id: int) -> str:
        """Classify intent, then route to the appropriate handler.

        We classify first and extract lazily inside the routed handler, rather
        than running classification and workout extraction concurrently. This
        means we only pay for the one extraction the routed intent needs,
        instead of firing a workout extraction on every message (including
        stats, coaching, and delete) — wasted load on a single-GPU backend.
        """
        # Resolve the user's timezone once, up front, so date words ("yesterday",
        # "today") in this message resolve in the zone they're currently in.
        async with db_manager.get_session() as session:
            user_tz = await user_settings_repo.get_timezone(session, user_id)
            unit_pref = await user_settings_repo.get_weight_unit(session, user_id)
            # A bare set ("10x45", "12@55 lb, felt heavy") means "same exercise as last
            # time". Name it up front so classification and extraction can't misroute it.
            if self._is_bare_set(message):
                latest = await workout_set_repo.get_latest_batch_for_user(session, user_id)
                if latest:
                    newest = max(latest, key=lambda ws: ws.id)
                    message = f"{newest.exercise.name} {message.strip()}"

        intent = await self._llm.classify_intent(message, user_tz)

        # "I'm going to do triceps press now" announces a set; it isn't one. Logged
        # as-is it became 10 assumed reps @ bodyweight (Nov 14) — coach instead.
        if intent.intent == "log_workout" and self._is_plan_not_log(message):
            intent.intent = "coaching"

        # "Assist dip 10@100 less weight is heavier" was read as an edit (Dec 29; as a
        # coaching question on other tries) and the set was lost. Exercise + numbers
        # with nothing that suggests a correction or a question is a log.
        if intent.intent in ("edit_set", "coaching") and self._is_set_log(message):
            intent.intent = "log_workout"
            intent.confidence = max(intent.confidence, 0.9)

        if intent.intent == "log_workout" and intent.confidence > 0.5:
            # _handle_log_workout extracts the workout data itself (sequentially).
            response = await self._handle_log_workout(
                message, user_id, user_tz, unit_pref=unit_pref
            )
        elif intent.intent == "log_weight":
            response = await self._handle_log_weight(message, user_id, user_tz, unit_pref)
        elif intent.intent == "set_timezone":
            response = await self._handle_set_timezone(intent, user_id)
        elif intent.intent == "set_units":
            response = await self._handle_set_units(intent, message, user_id)
        elif intent.intent == "pause_nudges":
            response = await self._handle_pause_nudges(intent, message, user_id, user_tz)
        elif intent.intent == "view_stats":
            response = await self._handle_view_stats(
                intent, user_id, user_tz, message, unit_pref
            )
        elif intent.intent == "list_workouts":
            response = await self._handle_list_workouts(user_id)
        elif intent.intent == "edit_set":
            response = await self._handle_edit_set(message, user_id)
        elif intent.intent == "delete_workout":
            response = await self._handle_delete_workout(message, user_id)
        elif intent.intent == "repeat_last":
            response = await self._handle_repeat_last(message, user_id, user_tz)
        else:
            response = await self._handle_coaching(
                message, intent, user_id, user_tz, unit_pref
            )

        if self._llm.model_override:
            response += f"\n(using {self._llm.model_override} instead of configured {config.llm.model})"

        # Fire-and-forget message logging — failure must not block the response
        try:
            extracted_data = intent.model_dump_json(exclude_none=True)
        except Exception:
            extracted_data = None
        try:
            async with db_manager.get_session() as session:
                await message_log_repo.create(
                    session,
                    obj_in={
                        "user_id": user_id,
                        "raw_message": message,
                        "classified_intent": intent.intent,
                        "confidence": intent.confidence,
                        "extracted_data": extracted_data,
                        "response_summary": response[:200] if response else None,
                    },
                )
        except Exception:
            logger.warning("Message logging failed", exc_info=True)

        return response

    @staticmethod
    def _states_unit(message: str) -> bool:
        """True when the message names a weight unit ("55 lb", "20kg", "pounds")."""
        return bool(re.search(
            r"(?<![a-z])(lbs?|pounds?|kgs?|kilos?|kilograms?)\b", message, re.IGNORECASE
        ))

    @staticmethod
    def _is_plan_not_log(message: str) -> bool:
        """True for a number-free statement of intent ("I'm going to do X now")."""
        if re.search(r"\d", message):
            return False
        return bool(re.search(
            r"\b(going to|gonna|about to|i'?ll|i will|plan(?:ning)? to|next up|up next"
            r"|want to|wanna|thinking (?:of|about))\b",
            message.replace("\u2019", "'"),
            re.IGNORECASE,
        ))

    @staticmethod
    def _is_set_log(message: str) -> bool:
        """True for "<exercise> 12@55 ..." with nothing in it that suggests a correction,
        a question, or a plan."""
        if re.search(
            r"[#?]|\b(can|could|how|what|why|when|is it|try|next|plan|going|gonna|will"
            r"|want|recommend|suggest|goal|edit|change|fix|correct(?:ion)?|update|rename|should|wrong|not|instead"
            r"|meant|actually|oops|was|were|make|set to|last|previous|that|those|these|it)\b",
            message,
            re.IGNORECASE,
        ):
            return False
        return bool(re.match(
            r"\s*[a-z][a-z' -]*\s(?:\d+\s*x\s*)?\d+\s*[x@]\s*\d", message, re.IGNORECASE
        ))

    @staticmethod
    def _swap_if_inverted(ex_set) -> bool:
        """Fix reps/weight when unitless 'AxB' shorthand was extracted backwards.

        Mutates ex_set in place and returns True if a swap happened. Conservative:
        only strength sets with many reps and an implausibly light weight qualify.
        """
        if ex_set.duration_minutes or ex_set.weight is None or ex_set.reps is None:
            return False
        if ex_set.reps >= _SWAP_REPS_MIN and 0 < ex_set.weight < _SWAP_WEIGHT_MAX:
            ex_set.reps, ex_set.weight = int(ex_set.weight), float(ex_set.reps)
            return True
        return False

    @staticmethod
    def _expand_sets(exercises: list) -> list:
        """Expand a lone set with set_number>1 into N copies.

        Catches the LLM mistake where "2 sets of 10" becomes one ExerciseSet
        with set_number=2 instead of two separate objects.
        """
        from collections import Counter

        # Count how many ExerciseSet objects exist per exercise name
        name_counts = Counter(ex.exercise_name for ex in exercises)

        expanded: list = []
        for ex in exercises:
            if name_counts[ex.exercise_name] == 1 and ex.set_number > 1:
                # Single entry with set_number > 1 → likely "N sets" misread as set #N
                for i in range(1, ex.set_number + 1):
                    copy = ex.model_copy(update={"set_number": i})
                    expanded.append(copy)
            else:
                expanded.append(ex)
        return expanded

    async def _handle_log_workout(
        self,
        message: str,
        user_id: int,
        user_tz: str = "America/New_York",
        *,
        workout_data=None,
        unit_pref: str = DEFAULT_UNIT,
    ) -> str:
        if workout_data is None:
            workout_data = await self._llm.extract_workout_data(
                message, user_tz, unit_pref
            )
        if not workout_data or not workout_data.exercises:
            return "I couldn't extract workout details. Try something like: '3 sets of bench press at 185 lbs, 10 reps'"

        workout_data.exercises = self._expand_sets(workout_data.exercises)

        # No unit in the message means the user's preferred one — decided here, not
        # left to the extractor, whose schema default would otherwise win.
        if not self._states_unit(message):
            for ex_set in workout_data.exercises:
                if ex_set.unit != "bodyweight":
                    ex_set.unit = unit_pref

        # Apply sensible defaults for missing reps (strength only)
        defaulted_reps: set[int] = set()  # indices where we assumed reps
        for i, ex_set in enumerate(workout_data.exercises):
            if ex_set.duration_minutes:
                continue  # cardio — no reps expected
            if not ex_set.reps:
                ex_set.reps = 10
                defaulted_reps.add(i)

        # Guard against reps/weight inversion on unitless "AxB" shorthand. Only touch
        # strength sets whose numbers are clearly backwards (many reps, tiny weight);
        # note it in the response so the user can correct if we guessed wrong.
        swapped = False
        for ex_set in workout_data.exercises:
            if self._swap_if_inverted(ex_set):
                swapped = True

        async with db_manager.get_session() as session:
            # When the user last logged anything — "back after a gap" is about the
            # gym visit, not about each exercise in it.
            previous = await workout_set_repo.get_latest_batch_for_user(session, user_id)
            last_activity = max((ws.set_date for ws in previous), default=None)
            batch_id = await workout_set_repo.get_next_batch_id(session, user_id)
            if workout_data.date:
                now = datetime.combine(workout_data.date, now_in_tz(user_tz).time())
            else:
                now = now_in_tz(user_tz)

            logged: list[str] = []
            logged_set_data: list[dict] = []
            history: list = []
            last_exercise_name: str | None = None
            for set_idx, ex_set in enumerate(workout_data.exercises):
                raw_name = ex_set.exercise_name
                matched_differently = False

                # 0. No exercise named ("12@55") — continue with the last one logged.
                if self._is_unnamed_exercise(raw_name):
                    if last_exercise_name is None:
                        latest = await workout_set_repo.get_latest_batch_for_user(
                            session, user_id
                        )
                        if latest:
                            newest = max(latest, key=lambda ws: ws.id)
                            last_exercise_name = newest.exercise.name
                    if last_exercise_name is None:
                        return (
                            "Which exercise was that? Try e.g. 'low row 12@55'."
                        )
                    raw_name = last_exercise_name

                # 1. Exact name match
                exercise = await exercise_repo.get_by_name(session, raw_name)

                if not exercise:
                    # 2. Scored matching against catalog
                    scored = await exercise_repo.search_scored(session, raw_name)
                    if scored and scored[0][1] >= 0.5:
                        exercise = scored[0][0]
                    else:
                        # 3. The one exercise this user logs that differs only by the
                        # equipment they left out ("skull crushers" for their
                        # "Dumbbell Skull Crusher").
                        logged_ids = await workout_set_repo.get_exercise_ids_for_user(
                            session, user_id
                        )
                        variants = [
                            ex for ex, _score in scored
                            if ex.id in logged_ids
                            and same_but_for_equipment(raw_name, ex.name)
                        ]
                        if len(variants) == 1:
                            exercise = variants[0]
                    if exercise:
                        matched_differently = (exercise.name.lower() != raw_name.lower())
                    else:
                        # 4. Nothing close — create ad-hoc exercise with user's name
                        exercise = await exercise_repo.create(
                            session,
                            obj_in={
                                "name": raw_name,
                                "muscle_group": guess_muscle_group(raw_name),
                            },
                        )

                last_exercise_name = exercise.name
                unit = ex_set.unit if ex_set.unit != "bodyweight" else "lbs"
                await workout_set_repo.create(
                    session,
                    obj_in={
                        "user_id": user_id,
                        "batch_id": batch_id,
                        "set_date": now,
                        "exercise_id": exercise.id,
                        "set_number": ex_set.set_number,
                        "reps": ex_set.reps,
                        "weight": ex_set.weight,
                        "weight_unit": unit,
                        "duration_minutes": ex_set.duration_minutes,
                        "distance": ex_set.distance,
                        "raw_exercise_name": raw_name,
                        "notes": ex_set.notes,
                    },
                )

                # Build display name — show mapping when matched differently
                display_name = exercise.name
                if matched_differently:
                    display_name = f'{exercise.name} (from "{raw_name}")'

                if ex_set.duration_minutes:
                    parts = [f"{ex_set.duration_minutes} min"]
                    if ex_set.distance:
                        parts.append(f"{ex_set.distance} mi")
                    line = f"  {display_name}: {', '.join(parts)}"
                else:
                    weight_str = (
                        f"{ex_set.weight} {ex_set.unit}" if ex_set.weight else "bodyweight"
                    )
                    reps_display = f"{ex_set.reps} reps"
                    if set_idx in defaulted_reps:
                        reps_display += " (assumed)"
                    line = f"  {display_name}: set {ex_set.set_number} - {reps_display} @ {weight_str}"

                if ex_set.notes:
                    line += f" — note: {ex_set.notes}"
                logged.append(line)
                logged_set_data.append({
                    "exercise_id": exercise.id,
                    "name": exercise.name,
                    "set_number": ex_set.set_number,
                    "weight": ex_set.weight,
                    "reps": ex_set.reps,
                    "unit": unit,
                    "duration_minutes": ex_set.duration_minutes,
                    "distance": ex_set.distance,
                    "notes": ex_set.notes,
                    "is_cardio": bool(ex_set.duration_minutes),
                })

            # Query history for personality comment
            exercise_ids = list({d["exercise_id"] for d in logged_set_data})
            history = await workout_set_repo.get_recent_for_exercises(
                session, exercise_ids, user_id, exclude_batch=batch_id,
                limit_per_exercise=1000,  # all of it: PRs are all-time
            )

        # Heuristic decides whether anything noteworthy happened. If so, upgrade to an
        # LLM-written, data-grounded one-liner; fall back to the heuristic on any failure.
        comment = self._generate_log_comment(
            logged_set_data, history, now, last_activity=last_activity
        )
        if comment:
            summary = self._log_comment_summary(logged_set_data, history, comment)
            llm_comment = await self._llm.generate_log_comment(summary)
            if llm_comment and self._comment_is_grounded(llm_comment, summary, comment):
                comment = llm_comment

        if workout_data.date and workout_data.date != now_in_tz(user_tz).date():
            date_label = workout_data.date.strftime("%b %-d")
            header = f"Logged workout (#{batch_id}) for {date_label}:" if self._verbose else f"Logged for {date_label}:"
        else:
            header = f"Logged workout (#{batch_id}):" if self._verbose else "Logged:"
        lines = [header] + logged
        volume_by_unit: dict[str, float] = {}
        for s in workout_data.exercises:
            if s.unit == "bodyweight" or not s.weight:
                continue
            unit = s.unit or "lbs"
            volume_by_unit[unit] = volume_by_unit.get(unit, 0) + s.weight * (s.reps or 0)
        for unit, vol in volume_by_unit.items():
            if vol > 0:
                lines.append(f"  Total volume: {vol:.0f} {unit}")
        if swapped:
            lines.append("(read your “reps×weight” as reps first, weight second — say 'edit' if I flipped it)")
        if comment:
            lines.append(comment)
        return "\n".join(lines)

    @staticmethod
    def _comment_is_grounded(comment: str, summary: str, heuristic: str) -> bool:
        """Reject an LLM remark that claims a PR we didn't detect or invents a number.

        Nov 2026: "a new personal best" for a tied 35 lb face pull, "a new PR" for a
        tied 60 lb row, "55 lbs for 5 reps" for a set of 10.
        """
        claims_pr = re.search(
            r"\bPRs?\b|\brecords?\b|\b(?:personal|new|all-time|lifetime) best\b",
            comment, re.IGNORECASE,
        )
        if claims_pr and not heuristic.startswith("New PR"):
            return False
        number = r"\d+(?:\.\d+)?"
        known = {float(n) for n in re.findall(number, summary)}
        return all(float(n) in known for n in re.findall(number, comment))

    @staticmethod
    def _generate_log_comment(
        logged_sets: list[dict],
        history: list,
        now: datetime,
        *,
        last_activity: datetime | None = None,
    ) -> str | None:
        """Return a one-line heuristic comment based on what was just logged.

        Checks in priority order, returns first match:
        1. New PR (harder than every historical set of that exercise, units
           reconciled; on assisted exercises less weight is harder)
        2. First time logging an exercise
        3. Back after gap (>3 days since the user's last logged set of anything,
           when `last_activity` is given; else since any logged exercise's last set)
        4. Weight increase (current > most recent historical for same exercise)
        5. Pain in notes
        """
        if not logged_sets:
            return None

        # Build per-exercise history lookup
        # hist_by_ex: {exercise_id: [WorkoutSet, ...]} ordered newest first
        hist_by_ex: dict[int, list] = {}
        for ws in history:
            hist_by_ex.setdefault(ws.exercise_id, []).append(ws)

        # Unique exercises from this batch (preserve order)
        seen_ids: set[int] = set()
        exercises: list[dict] = []
        for s in logged_sets:
            if s["exercise_id"] not in seen_ids:
                seen_ids.add(s["exercise_id"])
                exercises.append(s)

        # Check heuristics per exercise, return first match by priority

        # 1. New PR
        for ex in exercises:
            if ex["is_cardio"] or not ex["weight"]:
                continue
            ex_hist = hist_by_ex.get(ex["exercise_id"], [])
            current = max(
                load_key(s["weight"], s.get("unit"), ex["name"]) for s in logged_sets
                if s["exercise_id"] == ex["exercise_id"] and s["weight"]
            )
            historical = [
                load_key(ws.weight, getattr(ws, "weight_unit", None), ex["name"])
                for ws in ex_hist if ws.weight
            ]
            if historical and current > max(historical):
                return f"New PR on {ex['name']}!"

        # 2. First time
        for ex in exercises:
            if ex["exercise_id"] not in hist_by_ex:
                return f"First time logging {ex['name']}."

        # 3. Back after gap (>3 days). With `last_activity` this fires once, on the
        # first log of a comeback — judged per exercise it greeted the user with
        # "good to have you back" on every new exercise of the same session.
        if last_activity is not None:
            gap_days = (now - last_activity).days
            if gap_days > 3:
                return f"Back at it after {gap_days} days."
        else:
            for ex in exercises:
                ex_hist = hist_by_ex.get(ex["exercise_id"], [])
                if ex_hist:
                    most_recent_date = max(ws.set_date for ws in ex_hist)
                    gap_days = (now - most_recent_date).days
                    if gap_days > 3:
                        return f"Back at it after {gap_days} days."

        # 4. Weight increase vs most recent
        for ex in exercises:
            if ex["is_cardio"] or not ex["weight"]:
                continue
            ex_hist = hist_by_ex.get(ex["exercise_id"], [])
            if not ex_hist:
                continue
            # Most recent historical set for this exercise
            most_recent = ex_hist[0]  # already sorted newest first
            if most_recent.weight and (
                load_key(ex["weight"], ex.get("unit"), ex["name"])
                > load_key(
                    most_recent.weight, getattr(most_recent, "weight_unit", None), ex["name"]
                )
            ):
                if is_assisted(ex["name"]):
                    return f"Less assistance on {ex['name']}."
                return f"Moving up in weight on {ex['name']}."

        # 5. Pain in notes
        pain_words = {"pain", "sore", "hurt"}
        for s in logged_sets:
            if s["notes"] and any(w in s["notes"].lower() for w in pain_words):
                return "Take it easy if the pain persists."

        return None

    @staticmethod
    def _log_comment_summary(
        logged_sets: list[dict], history: list, heuristic: str
    ) -> str:
        """Compact, factual context block for the LLM log-comment call.

        Gives the model just-logged numbers, prior history per exercise (last session
        + all-time best), and the heuristic signal — enough to write one grounded line.
        """
        hist_by_ex: dict[int, list] = {}
        for ws in history:
            hist_by_ex.setdefault(ws.exercise_id, []).append(ws)

        # Unique exercises in log order
        seen: set[int] = set()
        order: list[dict] = []
        for s in logged_sets:
            if s["exercise_id"] not in seen:
                seen.add(s["exercise_id"])
                order.append(s)

        lines = ["JUST LOGGED:"]
        for ex in order:
            ex_sets = [s for s in logged_sets if s["exercise_id"] == ex["exercise_id"]]
            if ex["is_cardio"]:
                dur = ex.get("duration_minutes")
                dist = ex.get("distance")
                parts = []
                if dur:
                    parts.append(f"{dur} min")
                if dist:
                    parts.append(f"{dist:g} mi")
                lines.append(f"- {ex['name']}: {', '.join(parts) or 'cardio'}")
            else:
                weights = [s["weight"] for s in ex_sets if s["weight"]]
                hardest = min if is_assisted(ex["name"]) else max
                top = hardest(weights) if weights else None
                top_reps = next(
                    (s["reps"] for s in ex_sets if s["weight"] == top), ex_sets[0]["reps"]
                )
                unit = ex.get("unit", "lbs")
                if top is not None:
                    lines.append(
                        f"- {ex['name']}: {len(ex_sets)} set(s), top {top_reps}x{top:g} {unit}"
                    )
                else:
                    lines.append(f"- {ex['name']}: {len(ex_sets)} set(s), bodyweight")

        prior_lines: list[str] = []
        for ex in order:
            ex_hist = hist_by_ex.get(ex["exercise_id"], [])
            if not ex_hist:
                continue
            last = ex_hist[0]  # newest first
            last_date = last.set_date.strftime("%b %-d")
            best = min(
                (h for h in ex_hist if h.weight is not None),
                key=lambda h: -load_key(h.weight, h.weight_unit, ex["name"]),
                default=None,
            )
            if last.weight is not None:
                last_str = f"{last.reps or 0}x{last.weight:g} {last.weight_unit}"
            elif last.duration_minutes:
                last_str = f"{last.duration_minutes} min"
            else:
                last_str = f"{last.reps or 0} reps"
            best_str = f"; best {best.weight:g} {best.weight_unit}" if best else ""
            prior_lines.append(f"- {ex['name']}: last {last_str} on {last_date}{best_str}")
        if prior_lines:
            lines.append("PRIOR HISTORY:")
            lines.extend(prior_lines)

        # Flag lighter-than-last loads so the coach reads them as a warm-up / back-off /
        # easing-in set, not a regression to scold. A lower number is legitimate.
        lighter: list[str] = []
        for ex in order:
            if ex["is_cardio"]:
                continue
            ex_sets = [s for s in logged_sets if s["exercise_id"] == ex["exercise_id"]]
            weights = [s["weight"] for s in ex_sets if s["weight"]]
            ex_hist = [
                h for h in hist_by_ex.get(ex["exercise_id"], []) if h.weight is not None
            ]
            if not weights or not ex_hist:
                continue
            unit = ex.get("unit")
            now_key = max(load_key(w, unit, ex["name"]) for w in weights)
            if now_key < load_key(ex_hist[0].weight, ex_hist[0].weight_unit, ex["name"]):
                lighter.append(ex["name"])
        if any(is_assisted(ex["name"]) for ex in order):
            lines.append("NOTE: on assisted exercises the weight is help — less is harder.")
        if lighter:
            lines.append(
                "NOTE: lighter than the last session for "
                + ", ".join(lighter)
                + " — treat as a warm-up / back-off / easing in, NOT a regression. "
                "Do not scold or demand more weight."
            )

        lines.append(f"SIGNAL: {heuristic}")
        return "\n".join(lines)

    @staticmethod
    def _parse_workout_id(message: str) -> int | None:
        """Extract a workout ID from a message like 'delete #42' or 'delete 42'."""
        match = re.search(r"#?(\d+)", message)
        if match:
            return int(match.group(1))
        return None

    async def _handle_delete_workout(self, message: str, user_id: int) -> str:
        """Delete a workout — 'undo'/'delete last' or by batch ID."""
        msg_lower = message.lower()
        async with db_manager.get_session() as session:
            # "undo", "delete last", or no specific ID → delete most recent
            if any(word in msg_lower for word in ["undo", "last"]) or not re.search(r"\d+", message):
                latest = await workout_set_repo.get_latest_batch_for_user(session, user_id)
                if not latest:
                    return "Nothing to delete — no workouts found."
                batch_id = latest[0].batch_id
            else:
                batch_id = self._parse_workout_id(message)
                if not batch_id:
                    return "I couldn't figure out which workout to delete. Try 'undo' or 'delete #42'."

            deleted = await workout_set_repo.delete_batch(session, batch_id, user_id)
            if not deleted:
                return f"Workout #{batch_id} not found (or not yours)."

            # A deleted mislog shouldn't leave its made-up exercise in the catalog.
            await session.flush()
            for ex_id in {s.exercise_id for s in deleted}:
                await exercise_repo.delete_if_orphan(session, ex_id)

            # Build confirmation showing what was deleted
            exercises: list[str] = []
            for s in deleted:
                name = s.exercise.name if s.exercise else f"exercise #{s.exercise_id}"
                if name not in exercises:
                    exercises.append(name)
            date_str = deleted[0].set_date.strftime("%b %-d")
            ex_str = ", ".join(exercises) if exercises else "no exercises"
            return f"Deleted workout #{batch_id} ({date_str}): {ex_str} — {len(deleted)} sets removed."

    @staticmethod
    def _describe_edit_target(target_sets: list) -> str:
        """Short description of the set(s) an edit would touch, for echo prompts."""
        first = target_sets[0]
        name = first.exercise.name if first.exercise else f"exercise #{first.exercise_id}"
        if first.duration_minutes:
            detail = f" {first.duration_minutes} min"
        elif first.weight is not None:
            detail = f" {first.reps or 0}×{first.weight:g}"
        elif first.reps is not None:
            detail = f" {first.reps} reps"
        else:
            detail = ""
        n = len(target_sets)
        extra = f" (+{n - 1} more)" if n > 1 else ""
        return f"{name}{detail} in #{first.batch_id}{extra}"

    @staticmethod
    def _pick_rename_sets(
        recent: list, target_name: str | None, rename_to: str, message: str
    ) -> list:
        """Sets from the user's latest workout day that a rename is about, or [].

        "Those are all front raise, not lateral" means what was just logged. Looking up
        "Lateral Raise" across all history edited a workout from April instead (Nov 22).
        """
        if not recent:
            return []
        day = max(recent, key=lambda ws: ws.id).set_date.date()
        new_tokens = normalize_tokens(rename_to)
        sets = [
            ws for ws in recent
            if ws.set_date.date() == day and score_match(rename_to, ws.exercise.name) < 1.0
        ]
        # What the user typed at the time already says the new name: a mis-match of ours.
        mismatched = [
            ws for ws in sets if new_tokens <= normalize_tokens(ws.raw_exercise_name or "")
        ]
        if target_name:
            target_tokens = normalize_tokens(target_name)
            named = [
                ws for ws in sets
                if target_tokens <= normalize_tokens(ws.exercise.name)
                or score_match(target_name, ws.exercise.name) >= 0.5
            ]
        else:
            newest = max((ws for ws in recent), key=lambda ws: ws.id)
            named = [ws for ws in sets if ws.exercise_id == newest.exercise_id]
        if not named:
            return []
        newest = max(named, key=lambda ws: ws.id)
        same = [ws for ws in named if ws.exercise_id == newest.exercise_id]
        chosen = [ws for ws in same if ws in mismatched]
        if not chosen and re.search(r"\b(all|both|every)\b", message, re.IGNORECASE):
            chosen = same
        if not chosen:
            chosen = [ws for ws in same if ws.batch_id == newest.batch_id]
        return sorted(chosen, key=lambda ws: ws.id)

    async def _handle_edit_set(self, message: str, user_id: int) -> str:
        """Edit one or more sets — by batch_id, exercise name, or 'last'."""
        data = await self._llm.extract_edit_set_data(message)
        if not data:
            return "I couldn't understand what to edit. Try: 'change last set to 12 reps' or 'fix #42 weight to 185'."

        # Build update dict from non-None new_* fields
        updates: dict[str, object] = {}
        field_map = {
            "new_reps": "reps",
            "new_weight": "weight",
            "new_weight_unit": "weight_unit",
            "new_duration_minutes": "duration_minutes",
            "new_distance": "distance",
            "new_notes": "notes",
        }
        for src, dst in field_map.items():
            val = getattr(data, src)
            if val is not None:
                updates[dst] = val

        # "these are scapular pushups, not regular ones" — the exercise itself is wrong.
        rename_to = (data.new_exercise_name or "").strip() or None
        target_name = data.exercise_name
        if rename_to and target_name and score_match(target_name, rename_to) == 1.0:
            target_name = None  # the extractor put the corrected name in both slots

        # "5lb more" / "2 fewer reps" are deltas on the existing value. The extractor
        # reads them as absolute ("weight to 5"), so parse them here and override.
        deltas = self._parse_relative_edit(message)
        for field in deltas:
            updates.pop(field, None)

        async with db_manager.get_session() as session:
            # Resolve target sets
            target_sets = []

            if data.batch_id:
                target_sets = await workout_set_repo.get_batch_sets(
                    session, data.batch_id, user_id, set_number=data.set_number
                )
                if not target_sets:
                    return f"Workout #{data.batch_id} not found (or not yours)."

            elif rename_to and (
                picked := self._pick_rename_sets(
                    await workout_set_repo.get_latest_batches(session, user_id, limit=50),
                    target_name, rename_to, message,
                )
            ):
                target_sets = picked

            elif target_name:
                # Resolve exercise name
                exercise = await exercise_repo.get_by_name(session, target_name)
                if not exercise:
                    exercise = await self._match_logged_exercise(
                        session, target_name, user_id
                    )
                if exercise:
                    target_sets = await workout_set_repo.get_latest_sets_for_exercise(
                        session, exercise.id, user_id
                    )
                # A rename falls through to the last batch when the named exercise
                # can't be pinned down; a value edit must not guess.
                if not target_sets and not rename_to:
                    if not exercise:
                        return f"Exercise '{target_name}' not found."
                    return f"No logged sets for {exercise.name}."

            if not target_sets:
                # Default: last batch
                target_sets = await workout_set_repo.get_latest_batch_for_user(session, user_id)
                if not target_sets:
                    return "Nothing to edit — no workouts found."
                if rename_to:
                    # Rename only the exercise logged last, not a whole mixed batch.
                    newest = max(target_sets, key=lambda ws: ws.id)
                    target_sets = [
                        ws for ws in target_sets if ws.exercise_id == newest.exercise_id
                    ]

            new_exercise = None
            if rename_to:
                new_exercise = await exercise_repo.get_by_name(session, rename_to)
                if not new_exercise:
                    scored = await exercise_repo.search_scored(session, rename_to)
                    if scored and scored[0][1] >= 0.5:
                        new_exercise = scored[0][0]
                    else:
                        new_exercise = await exercise_repo.create(
                            session,
                            obj_in={
                                # The extractor often echoes the user's lowercase.
                                "name": rename_to.title() if rename_to.islower() else rename_to,
                                "muscle_group": guess_muscle_group(rename_to),
                            },
                        )
                if all(ws.exercise_id == new_exercise.id for ws in target_sets):
                    new_exercise = None  # already that exercise — nothing to rename

            # No value given (e.g. a bare "edit") — echo the target we'd change and
            # ask for the new value instead of dead-ending.
            if not updates and not deltas and not new_exercise:
                if rename_to:
                    return f"Those sets are already logged as {rename_to}."
                return (
                    f"Editing {self._describe_edit_target(target_sets)} — what should I change? "
                    f"Say e.g. 'reps to 12', 'weight to 185', or 'notes to felt easy'."
                )

            # Capture before state and apply updates
            change_lines: list[str] = []
            for ws in target_sets:
                name = ws.exercise.name if ws.exercise else f"exercise #{ws.exercise_id}"
                befores: list[str] = []
                afters: list[str] = []

                set_updates = dict(updates)
                for field, delta in deltas.items():
                    old_val = getattr(ws, field)
                    if old_val is not None:
                        new_val = old_val + delta
                        set_updates[field] = int(new_val) if field == "reps" else float(new_val)

                for field, new_val in set_updates.items():
                    old_val = getattr(ws, field)
                    if field in ("weight", "reps"):
                        old_display = f"{old_val:g}" if isinstance(old_val, float) else str(old_val) if old_val is not None else "none"
                        new_display = f"{new_val:g}" if isinstance(new_val, float) else str(new_val)
                        befores.append(old_display)
                        afters.append(new_display)
                    setattr(ws, field, new_val)

                changes: list[str] = []
                if new_exercise and ws.exercise_id != new_exercise.id:
                    ws.exercise = new_exercise
                    ws.raw_exercise_name = rename_to
                    changes.append(f"now {new_exercise.name}")

                await session.flush()

                if befores:
                    changes.append(f"{' / '.join(befores)} → {' / '.join(afters)}")
                if "notes" in set_updates:
                    changes.append(f"note: {set_updates['notes']}")
                change_lines.append(
                    f"  {name} set {ws.set_number}: {', '.join(changes) or 'updated'}"
                )

        n = len(target_sets)
        set_word = "set" if n == 1 else "sets"
        where = ", ".join(f"#{b}" for b in sorted({ws.batch_id for ws in target_sets}))
        when = target_sets[0].set_date.strftime("%b %-d")
        header = f"Edited {n} {set_word} in {where} ({when}):"
        return "\n".join([header] + change_lines)

    @staticmethod
    def _is_bare_set(message: str) -> bool:
        """True for a set with no exercise name: "12@55", "10x45 lb", "2x12@55, easy".

        Trailing text needs a separator, or the word "reps" before it plus no hint of
        an exercise in it: "2x12 reps heavy blue band" is bare (Oct 13 — it was logged
        as a made-up "Resistance Band Exercise"), "3x10 reps bench press" is not.
        """
        m = re.fullmatch(
            r"\s*(?:\d+\s*x\s*)?\d+\s*[x@]\s*\d+(?:\.\d+)?\s*(?:lbs?|kg)?\s*"
            r"(?P<reps>reps?\b)?\s*(?P<tail>.*)",
            message,
            re.IGNORECASE | re.DOTALL,
        )
        if not m:
            return False
        tail = m.group("tail").strip()
        if not tail or tail[0] in ",;:-":
            return True
        return bool(m.group("reps")) and guess_muscle_group(tail) == "general"

    @staticmethod
    def _is_unnamed_exercise(name: str | None) -> bool:
        """True when the extractor had no exercise to name (bare "12@55")."""
        n = (name or "").strip().lower()
        return n in {"", "unknown", "unknown exercise", "exercise", "n/a", "none", "unspecified"}

    @staticmethod
    def _parse_relative_edit(message: str) -> dict:
        """Relative changes in an edit message: {"weight": +5.0, "reps": -2}.

        Handles "5lb more", "5 lbs heavier", "add 5", "+5", "minus 10 lb",
        "2 more reps", "2 fewer reps". Absolute edits ("weight to 30") return {}.
        """
        deltas: dict[str, float] = {}
        msg = message.lower()
        num = r"(\d+(?:\.\d+)?)"

        m = re.search(r"\b" + num + r"\s+(more|fewer|less)\s+reps?\b", msg)
        if m:
            sign = 1 if m.group(2) == "more" else -1
            deltas["reps"] = sign * int(float(m.group(1)))
            msg = msg[:m.start()] + msg[m.end():]

        m = re.search(
            r"\b" + num + r"\s*(?:lbs?|kg)?\s*(more|heavier|less|lighter)\b", msg
        )
        if m:
            sign = 1 if m.group(2) in ("more", "heavier") else -1
            deltas["weight"] = sign * float(m.group(1))
        else:
            m = re.search(
                r"(?:\b(add|plus|up|increase(?:\s+by)?|minus|down|subtract|drop|"
                r"decrease(?:\s+by)?)\s+|(?<![\w.])([+-]))\s*" + num
                + r"\s*(?:lbs?|kg)?(?!\s*reps?\b)",
                msg,
            )
            if m:
                word = m.group(1) or ""
                negative = m.group(2) == "-" or word.split()[0:1] in (
                    ["minus"], ["down"], ["subtract"], ["drop"], ["decrease"]
                )
                deltas["weight"] = (-1 if negative else 1) * float(m.group(3))
        return deltas

    @staticmethod
    def _parse_repeat_modifiers(message: str) -> dict:
        """Parse overrides and counts from a repeat message.

        Returns dict with keys: reps, weight, weight_unit, times, sets, note.
        ``weight_unit`` is None unless the message states one.
        ``times`` repeats the whole last batch; ``sets`` (when not None) instead logs
        that many sets of the last exercise ("one more set", "2 more sets", "2x12@55").
        """
        unit_re = r"\s*(lbs?|kg)?\b"
        num_words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}

        def _unit(u: str | None) -> str | None:
            # None = no unit stated: the repeat keeps the unit of the set it copies.
            if not u:
                return None
            return "kg" if u.lower().startswith("k") else "lbs"

        reps = None
        weight = None
        weight_unit = None
        times = 1
        sets = None
        note = message

        # Set counts: "one more set", "2 more sets", "another set"
        sets_match = re.search(
            r"\b(one|two|three|four|five|\d+)\s+more\s+sets?\b|\banother\s+set\b",
            note,
            re.IGNORECASE,
        )
        if sets_match:
            n = (sets_match.group(1) or "1").lower()
            sets = num_words.get(n) or int(n)
            note = note[:sets_match.start()] + note[sets_match.end():]

        # Strip trigger words and filler
        note = re.sub(
            r"\b(same as last time|repeat last|same thing|another|one more|again|repeat)\b",
            "",
            note,
            flags=re.IGNORECASE,
        ).strip(" ,.-;:")
        # A dangling "more" ("twice more") is filler, not a note.
        note = re.sub(r"^more\b|\bmore$", "", note, flags=re.IGNORECASE).strip(" ,.-;:")

        # Sets x reps @ weight: "2x12@55", "3 x 10 @ 20 kg"
        m = re.search(
            r"\b(\d+)\s*x\s*(\d+)\s*@\s*(\d+(?:\.\d+)?)" + unit_re, note, re.IGNORECASE
        )
        if m:
            sets = int(m.group(1))
            reps = int(m.group(2))
            weight = float(m.group(3))
            weight_unit = _unit(m.group(4))
        else:
            # Reps @ weight: "12@30", "10 @ 20 kg"; then reps x weight: "10x55"
            m = re.search(
                r"\b(\d+)\s*[@x]\s*(\d+(?:\.\d+)?)" + unit_re, note, re.IGNORECASE
            )
            if m:
                reps = int(m.group(1))
                weight = float(m.group(2))
                weight_unit = _unit(m.group(3))
        if m:
            note = note[:m.start()] + note[m.end():]
        else:
            # Weight override: "at 35 lb", "for 35 lbs", "@ 40", "35 lb", "35 kg"
            weight_match = re.search(
                r"(?:\bat|\bfor|@)\s*(\d+(?:\.\d+)?)\s*(lbs?|kg)?\b"
                r"|(\d+(?:\.\d+)?)\s*(lbs?|kg)\b",
                note,
                re.IGNORECASE,
            )
            if weight_match:
                w = weight_match.group(1) or weight_match.group(3)
                u = weight_match.group(2) or weight_match.group(4)
                weight = float(w)
                weight_unit = _unit(u)
                note = note[:weight_match.start()] + note[weight_match.end():]
            elif re.fullmatch(r"\d+(?:\.\d+)?", note):
                # Bare number with no unit: "again 54" → 54, in the last set's unit
                weight = float(note)
                note = None

        # Repetition count: "twice", "x2", "2x", "2 times", "3 times"
        times_match = re.search(
            r"\btwice\b|\bx\s*(\d+)\b|(\d+)\s*x\b|(\d+)\s+times?\b",
            note or "",
            re.IGNORECASE,
        )
        if times_match:
            if "twice" in (times_match.group(0) or "").lower():
                times = 2
            else:
                t = times_match.group(1) or times_match.group(2) or times_match.group(3)
                times = int(t)
            note = note[:times_match.start()] + note[times_match.end():]

        note = (note or "").strip(" ,.-;:") or None

        return {
            "reps": reps,
            "weight": weight,
            "weight_unit": weight_unit,
            "times": times,
            "sets": sets,
            "note": note,
        }

    async def _handle_repeat_last(
        self, message: str, user_id: int, user_tz: str = "America/New_York"
    ) -> str:
        """Repeat the user's most recent workout, with optional modifiers."""
        mods = self._parse_repeat_modifiers(message)

        async with db_manager.get_session() as session:
            last_sets = await workout_set_repo.get_latest_batch_for_user(session, user_id)
            if not last_sets:
                return "Nothing to repeat — no previous workouts found."

            old_batch_id = last_sets[0].batch_id
            now = now_in_tz(user_tz)
            sorted_sets = sorted(last_sets, key=lambda s: (s.exercise_id, s.set_number))
            if mods["sets"] is None and mods["reps"] is not None:
                # "Again 8@35" describes one set. After a 2x12 log it used to clone both
                # sets, and the user deleted and re-logged it (Nov 19, Nov 29).
                mods["sets"] = 1
            if mods["sets"]:
                # "one more set" / "2x12@55": N sets of the most recently logged set,
                # not a clone of the whole batch.
                template = max(last_sets, key=lambda s: s.id)
                sorted_sets = [template] * mods["sets"]

            # Typo guard: "again @4" after 30 lbs (Oct 16) was meant as 40. A weight
            # with no unit that is wildly off the set being repeated isn't logged;
            # stating the unit confirms it.
            if mods["weight"] is not None and mods["weight_unit"] is None:
                ref = max(
                    (s for s in sorted_sets if s.weight), key=lambda s: s.weight,
                    default=None,
                )
                if ref and ref.weight >= _REPEAT_GUARD_MIN_WEIGHT:
                    ratio = mods["weight"] / ref.weight
                    if ratio > _REPEAT_WEIGHT_FACTOR or ratio < 1 / _REPEAT_WEIGHT_FACTOR:
                        return (
                            f"{mods['weight']:g} looks off next to your last set at "
                            f"{ref.weight:g} {ref.weight_unit}, so I didn't log it. If "
                            f"that's right, add the unit: "
                            f"'again @{mods['weight']:g} {ref.weight_unit}'."
                        )

            logged: list[str] = []
            # One message, one batch — "again twice" is a single undoable log whose
            # set numbers run on (it used to make two batches, both "set 1").
            new_batch_id = await workout_set_repo.get_next_batch_id(session, user_id)
            next_number: dict[int, int] = {}
            for _rep in range(mods["times"]):
                for set_number, old_set in enumerate(sorted_sets, start=1):
                    if mods["times"] > 1:
                        set_number = next_number.get(old_set.exercise_id, 0) + 1
                        next_number[old_set.exercise_id] = set_number
                    elif not mods["sets"]:
                        set_number = old_set.set_number
                    use_weight = mods["weight"] if mods["weight"] is not None else old_set.weight
                    use_unit = mods["weight_unit"] if mods["weight_unit"] is not None else old_set.weight_unit
                    use_reps = mods["reps"] if mods["reps"] is not None else old_set.reps

                    await workout_set_repo.create(
                        session,
                        obj_in={
                            "user_id": user_id,
                            "batch_id": new_batch_id,
                            "set_date": now,
                            "exercise_id": old_set.exercise_id,
                            "set_number": set_number,
                            "reps": use_reps,
                            "weight": use_weight,
                            "weight_unit": use_unit,
                            "duration_minutes": old_set.duration_minutes,
                            "distance": old_set.distance,
                            "raw_exercise_name": old_set.raw_exercise_name,
                            "notes": mods["note"],
                        },
                    )
                    name = old_set.exercise.name if old_set.exercise else f"exercise #{old_set.exercise_id}"
                    if old_set.duration_minutes:
                        parts = [f"{old_set.duration_minutes} min"]
                        if old_set.distance:
                            parts.append(f"{old_set.distance} mi")
                        line = f"  {name}: {', '.join(parts)}"
                    else:
                        weight_str = f"{use_weight} {use_unit}" if use_weight else "bodyweight"
                        line = f"  {name}: set {set_number} - {use_reps} reps @ {weight_str}"
                    if mods["note"]:
                        line += f" — note: {mods['note']}"
                    logged.append(line)

        header = f"Repeated #{old_batch_id} → #{new_batch_id}:" if self._verbose else "Repeated last workout:"
        if mods["times"] > 1:
            header = f"Repeated #{old_batch_id} x{mods['times']}:" if self._verbose else f"Repeated last workout x{mods['times']}:"
        return "\n".join([header] + logged)

    @staticmethod
    def _fmt_weight(w: float | None, unit: str, pref: str = "lbs") -> str:
        """Format weight: drop .0, omit the unit when it's the user's preferred one."""
        if w is None:
            return "bodyweight"
        w_str = f"{w:g}"
        if unit and unit != pref:
            return f"{w_str} {unit}"
        return w_str

    @staticmethod
    def _is_more_request(message: str) -> bool:
        """True for a bare 'more'/'next'/'older' follow-up (stats pagination)."""
        return bool(
            re.fullmatch(
                r"(more|next|older|show more|more stats|keep going|go on)[.!]*",
                message.strip(),
                re.IGNORECASE,
            )
        )

    async def _handle_view_stats(
        self,
        intent,
        user_id: int,
        user_tz: str = "America/New_York",
        message: str = "",
        unit_pref: str = DEFAULT_UNIT,
    ) -> str:
        stats_type = getattr(intent, "stats_type", None) or "overview"
        # Non-overview views aren't paginated — clear any stale page cursor.
        if stats_type in ("prs", "exercise_history", "volume", "consistency", "weight"):
            self._stats_pages.pop(user_id, None)
        if stats_type == "prs":
            return await self._handle_prs(user_id, unit_pref)
        elif stats_type == "exercise_history":
            return await self._handle_exercise_history(intent, user_id, unit_pref)
        elif stats_type == "volume":
            return await self._handle_volume_trends(user_id, unit_pref)
        elif stats_type == "consistency":
            return await self._handle_consistency(user_id, user_tz)
        elif stats_type == "weight":
            return await self._handle_weight_trend(user_id)
        else:
            page = self._stats_pages.get(user_id, 0) + 1 if self._is_more_request(message) else 0
            return await self._handle_overview(
                user_id, intent, user_tz, page=page, unit_pref=unit_pref
            )

    async def _handle_overview(
        self,
        user_id: int,
        intent=None,
        user_tz: str = "America/New_York",
        *,
        page: int = 0,
        unit_pref: str = DEFAULT_UNIT,
    ) -> str:
        """Stats overview with optional date filtering.

        - last_session: all sets from the most recent workout day before today
        - stats_date set: filter to that date (or date range if stats_end_date set)
        - otherwise: 3 days of workouts per page ('more' pages further back)
        """
        stats_type = getattr(intent, "stats_type", None)
        stats_date = getattr(intent, "stats_date", None)
        stats_end_date = getattr(intent, "stats_end_date", None)
        default_view = not stats_date and stats_type != "last_session"

        async with db_manager.get_session() as session:
            if stats_type == "last_session":
                # Find the most recent workout day before today, return all sets from it
                recent = await workout_set_repo.get_latest_batches(session, user_id, limit=50)
                today = now_in_tz(user_tz).date()
                last_day = None
                for ws in recent:
                    d = ws.set_date.date() if isinstance(ws.set_date, datetime) else ws.set_date
                    if d < today:
                        last_day = d
                        break
                if last_day is None:
                    all_sets = []
                else:
                    start = datetime.combine(last_day, datetime.min.time())
                    end = datetime.combine(last_day + timedelta(days=1), datetime.min.time())
                    all_sets = await workout_set_repo.get_sets_for_date_range(
                        session, user_id, start, end
                    )
            elif stats_date:
                start = datetime.combine(stats_date, datetime.min.time())
                if stats_end_date:
                    end = datetime.combine(stats_end_date + timedelta(days=1), datetime.min.time())
                else:
                    end = datetime.combine(stats_date + timedelta(days=1), datetime.min.time())
                all_sets = await workout_set_repo.get_sets_for_date_range(
                    session, user_id, start, end
                )
            else:
                # Fetch a wider window so 'more' can page further back.
                all_sets = await workout_set_repo.get_latest_batches(session, user_id, limit=90)

            if not all_sets:
                if stats_type == "last_session":
                    return "No previous workouts found."
                if stats_date:
                    label = stats_date.strftime("%b %-d")
                    if stats_end_date:
                        label += f" – {stats_end_date.strftime('%b %-d')}"
                    return f"No workouts found for {label}."
                return "No workouts logged yet. Tell me about a workout to get started!"

            # Group sets by date
            days: OrderedDict[str, list] = OrderedDict()
            for ws in (reversed(all_sets) if default_view else all_sets):
                date_key = ws.set_date.strftime("%a %b %-d")
                days.setdefault(date_key, []).append(ws)

            # Default view: page through day-groups, 3 days at a time, most recent first.
            has_more = False
            if default_view:
                per_page = 3
                newest_first = list(reversed(days.items()))  # most recent day first
                start_i = page * per_page
                page_items = newest_first[start_i:start_i + per_page]
                if not page_items:
                    return "That's as far back as I've got — say 'stats' to start over."
                has_more = len(newest_first) > start_i + per_page
                self._stats_pages[user_id] = page
                # Restore oldest→newest order within the page for display.
                days = OrderedDict(reversed(page_items))

            lines: list[str] = []
            for i, (date_key, day_sets) in enumerate(days.items()):
                if i > 0:
                    lines.append("")
                lines.append(date_key)

                exercises: OrderedDict[int, list] = OrderedDict()
                for s in day_sets:
                    exercises.setdefault(s.exercise_id, []).append(s)

                for ex_id, ex_sets in exercises.items():
                    first = ex_sets[0]
                    name = first.exercise.name if first.exercise else f"exercise #{ex_id}"

                    if first.duration_minutes:
                        parts = [f"{first.duration_minutes} min"]
                        if first.distance:
                            d_str = f"{first.distance:g}"
                            parts.append(f"{d_str} mi")
                        lines.append(f"  {name} \u2014 {', '.join(parts)}")
                        continue

                    all_same = all(
                        s.reps == first.reps and s.weight == first.weight
                        for s in ex_sets
                    )

                    if all_same and first.weight is not None:
                        w_str = self._fmt_weight(first.weight, first.weight_unit, unit_pref)
                        lines.append(f"  {name} \u2014 {len(ex_sets)}x{first.reps} @ {w_str}")
                    elif all_same and first.weight is None:
                        lines.append(f"  {name} \u2014 {len(ex_sets)}x{first.reps}")
                    else:
                        set_strs: list[str] = []
                        for s in ex_sets:
                            r = s.reps or 0
                            if s.weight is not None:
                                w_str = self._fmt_weight(s.weight, s.weight_unit, unit_pref)
                                set_strs.append(f"{r}x{w_str}")
                            else:
                                set_strs.append(f"{r} reps")
                        lines.append(f"  {name} \u2014 {' / '.join(set_strs)}")

            if has_more:
                lines.append("")
                lines.append("(say 'more' for older workouts)")
            return "\n".join(lines)

    async def _handle_prs(self, user_id: int, unit_pref: str = DEFAULT_UNIT) -> str:
        """Show personal records — heaviest weight per exercise."""
        async with db_manager.get_session() as session:
            prs = await workout_set_repo.get_all_prs(session, user_id)

            if not prs:
                return "No personal records yet — log some weighted exercises first!"

            lines: list[str] = ["Personal Records:"]
            for ws in prs:
                name = ws.exercise.name if ws.exercise else f"exercise #{ws.exercise_id}"
                w_str = self._fmt_weight(ws.weight, ws.weight_unit, unit_pref)
                date_str = ws.set_date.strftime("%b %-d")
                reps_str = f" x {ws.reps}" if ws.reps else ""
                lines.append(f"  {name}: {w_str}{reps_str} ({date_str})")

            return "\n".join(lines)

    @staticmethod
    async def _match_logged_exercise(session, name: str, user_id: int):
        """Best scored match (>= 0.5), preferring exercises this user has logged.

        Looking up history or editing only makes sense for something they've done,
        so a weak overlap ("shoulder press" vs "Bench Press") must not win.
        """
        scored = await exercise_repo.search_scored(session, name)
        logged_ids = await workout_set_repo.get_exercise_ids_for_user(session, user_id)
        for ex, score in scored:
            if score < 0.5:
                break
            if ex.id in logged_ids:
                return ex
        return scored[0][0] if scored and scored[0][1] >= 0.5 else None

    async def _handle_exercise_history(
        self, intent, user_id: int, unit_pref: str = DEFAULT_UNIT
    ) -> str:
        """Show history for a specific exercise."""
        async with db_manager.get_session() as session:
            # Resolve exercise from mentioned_exercises
            exercise = None
            for name in getattr(intent, "mentioned_exercises", []):
                exercise = await exercise_repo.get_by_name(session, name)
                if not exercise:
                    exercise = await self._match_logged_exercise(session, name, user_id)
                if exercise:
                    break

            if not exercise:
                # Category fallback: "what aerobic have I done" names a group, not a
                # single exercise — summarize sessions across that muscle group.
                group = self._resolve_muscle_group(intent)
                if group:
                    return await self._handle_category_history(
                        session, group, user_id, unit_pref
                    )
                return "Which exercise? Try 'bench press history' — or a group like 'cardio'."

            sets = await workout_set_repo.get_by_exercise(
                session, exercise.id, user_id, limit=50
            )

            if not sets:
                return f"No history for {exercise.name}."

            # Group by day — a gym visit is one session however many messages it
            # took to log ("Oct 9: 12x40 / 12x40 / 12x55", not three "Oct 9" lines).
            by_day: dict = {}
            for ws in sets:
                by_day.setdefault(ws.set_date.date(), []).append(ws)
            day_keys = sorted(by_day, reverse=True)[:20]

            noun = "session" if len(day_keys) == 1 else "sessions"
            lines: list[str] = [f"{exercise.name} — last {len(day_keys)} {noun}:"]
            for day in day_keys:
                day_sets = sorted(by_day[day], key=lambda ws: ws.id)
                first = day_sets[0]
                date_str = first.set_date.strftime("%b %-d")

                if first.duration_minutes:
                    entries: list[str] = []
                    for ws in day_sets:
                        parts = [f"{ws.duration_minutes} min"]
                        if ws.distance:
                            parts.append(f"{ws.distance:g} mi")
                        entries.append(", ".join(parts))
                    line = f"  {date_str}: {' / '.join(entries)}"
                else:
                    n = len(day_sets)
                    all_same = all(
                        ws.reps == first.reps
                        and ws.weight == first.weight
                        and ws.weight_unit == first.weight_unit
                        for ws in day_sets
                    )
                    if all_same and first.weight is not None:
                        w_str = self._fmt_weight(first.weight, first.weight_unit, unit_pref)
                        line = f"  {date_str}: {n}x{first.reps} @ {w_str}"
                    elif all_same:
                        line = f"  {date_str}: {n}x{first.reps or 0}"
                    else:
                        set_strs: list[str] = []
                        for ws in day_sets:
                            r = ws.reps or 0
                            if ws.weight is not None:
                                w_str = self._fmt_weight(ws.weight, ws.weight_unit, unit_pref)
                                set_strs.append(f"{r}x{w_str}")
                            else:
                                set_strs.append(f"{r} reps")
                        line = f"  {date_str}: {' / '.join(set_strs)}"

                # Notes are why the user asks for history as often as the numbers
                # ("which band was it?") — show each distinct one once.
                notes: list[str] = []
                for ws in day_sets:
                    if ws.notes and ws.notes not in notes:
                        notes.append(ws.notes)
                if notes:
                    line += f" — {'; '.join(notes)}"
                lines.append(line)

            return "\n".join(lines)

    @staticmethod
    def _resolve_muscle_group(intent) -> str | None:
        """Map any mentioned group/exercise word to a canonical muscle_group, or None."""
        candidates = list(getattr(intent, "mentioned_muscle_groups", []))
        for name in getattr(intent, "mentioned_exercises", []):
            candidates.extend(name.split())
        for cand in candidates:
            group = _GROUP_SYNONYMS.get(cand.strip().lower())
            if group:
                return group
        return None

    async def _handle_category_history(
        self, session, group: str, user_id: int, unit_pref: str = DEFAULT_UNIT
    ) -> str:
        """Summarize recent sessions across all exercises in a muscle group."""
        exercises = await exercise_repo.get_by_muscle_group(session, group)
        if not exercises:
            return f"No exercises catalogued for {group}."

        # One line per exercise per day, showing every set — a visit is one session
        # however many messages it took to log.
        all_sets: list = []
        for ex in exercises:
            all_sets.extend(
                await workout_set_repo.get_by_exercise(session, ex.id, user_id, limit=50)
            )
        if not all_sets:
            return f"No {group} sessions logged yet."

        names = {ex.id: ex.name for ex in exercises}
        all_sets.sort(key=lambda s: s.id)
        by_day: dict[tuple, list] = {}
        for s in all_sets:
            by_day.setdefault((s.set_date.date(), s.exercise_id), []).append(s)

        lines: list[str] = [f"{group.capitalize()} — recent sessions:"]
        for (day, ex_id), day_sets in sorted(
            by_day.items(), key=lambda kv: (kv[0][0], kv[1][0].id), reverse=True
        )[:12]:
            details: list[str] = []
            for s in day_sets:
                if s.duration_minutes:
                    detail = f"{s.duration_minutes} min"
                    if s.distance:
                        detail += f", {s.distance:g} mi"
                elif s.weight is not None:
                    detail = f"{s.reps or 0}x{self._fmt_weight(s.weight, s.weight_unit, unit_pref)}"
                else:
                    detail = f"{s.reps or 0} reps"
                details.append(detail)
            lines.append(f"  {day.strftime('%b %-d')} — {names[ex_id]}: {' / '.join(details)}")

        return "\n".join(lines)

    async def _handle_volume_trends(
        self, user_id: int, unit_pref: str = DEFAULT_UNIT
    ) -> str:
        """Show weekly volume by muscle group for the last 8 weeks."""
        async with db_manager.get_session() as session:
            rows = await workout_set_repo.get_weekly_volume(
                session, user_id, weeks=8, unit=unit_pref
            )

            if not rows:
                return "No volume data yet — log some weighted exercises first!"

            # Group by yearweek
            weeks: OrderedDict[int, list] = OrderedDict()
            for yw, mg, vol in rows:
                weeks.setdefault(yw, []).append((mg, vol))

            lines: list[str] = ["Weekly Volume (last 8 weeks):"]
            for yw, groups in weeks.items():
                # Convert YEARWEEK to readable format
                year = yw // 100
                week = yw % 100
                lines.append(f"  Week {week} ({year}):")
                for mg, vol in groups:
                    lines.append(f"    {mg}: {vol:,.0f} {unit_pref}")

            return "\n".join(lines)

    async def _handle_consistency(
        self, user_id: int, user_tz: str = "America/New_York"
    ) -> str:
        """Show workout frequency, streak, and consistency metrics."""
        today = now_in_tz(user_tz).date()
        async with db_manager.get_session() as session:
            dates_90 = await workout_set_repo.get_workout_dates(session, user_id, days=90)
            dates_30 = [d for d in dates_90 if (today - d).days <= 30]

        stats = self._compute_consistency(dates_90, dates_30, today)
        lines: list[str] = ["Consistency:"]
        lines.append(f"  Last 30 days: {stats['count_30d']} workouts")
        lines.append(f"  Last 90 days: {stats['count_90d']} workouts")
        if stats["avg_gap"] is not None:
            lines.append(f"  Avg days between workouts: {stats['avg_gap']:.1f}")
        if stats["streak"] > 0:
            unit = "day" if stats["streak"] == 1 else "days"
            lines.append(f"  Current streak: {stats['streak']} {unit}")
        elif stats["count_90d"] > 0:
            lines.append(f"  Last workout: {stats['days_since_last']} days ago")

        return "\n".join(lines)

    _compute_consistency = staticmethod(compute_consistency)

    async def _handle_list_workouts(self, user_id: int) -> str:
        """Show last 10 workouts with batch IDs for use with delete."""
        async with db_manager.get_session() as session:
            all_sets = await workout_set_repo.get_latest_batches(session, user_id, limit=10)

            if not all_sets:
                return "No workouts logged yet."

            # Group by batch_id (already ordered by batch_id desc)
            batches: OrderedDict[int, list] = OrderedDict()
            for s in all_sets:
                batches.setdefault(s.batch_id, []).append(s)

            lines: list[str] = []
            for batch_id, sets in batches.items():
                date_str = sets[0].set_date.strftime("%b %-d")

                # Collect unique exercise names preserving order
                ex_names: list[str] = []
                for s in sets:
                    name = s.exercise.name if s.exercise else f"exercise #{s.exercise_id}"
                    if name not in ex_names:
                        ex_names.append(name)

                n = len(sets)
                set_word = "set" if n == 1 else "sets"
                ex_str = ", ".join(ex_names) if ex_names else "no exercises"
                lines.append(f"#{batch_id}  {date_str}  {ex_str} ({n} {set_word})")

            return "\n".join(lines)

    async def _handle_log_weight(
        self,
        message: str,
        user_id: int,
        user_tz: str = "America/New_York",
        unit_pref: str = DEFAULT_UNIT,
    ) -> str:
        """Log a body weight reading."""
        data = await self._llm.extract_body_weight_data(message, user_tz, unit_pref)
        if not data:
            return "I couldn't extract a weight reading. Try something like: 'weighed 185 lbs'"
        if not self._states_unit(message):
            data.unit = unit_pref

        # Plausibility guard: reject obvious mislogs (e.g. "20 lb" that was really a set
        # weight) unless the user explicitly framed it as a body weight.
        override = any(p in message.lower() for p in _BODY_WEIGHT_OVERRIDE)
        if not _is_plausible_body_weight(data.weight, data.unit) and not override:
            return (
                f"{data.weight:g} {data.unit} looks off for a body weight, so I didn't save it. "
                f"If you meant a set, name the exercise (e.g. 'curls 10x20'); "
                f"if that really is your body weight, say 'body weight {data.weight:g} {data.unit}'."
            )

        if data.date:
            recorded_at = datetime.combine(data.date, now_in_tz(user_tz).time())
        else:
            recorded_at = now_in_tz(user_tz)

        async with db_manager.get_session() as session:
            previous = await body_weight_repo.get_latest(session, user_id)

            await body_weight_repo.create(
                session,
                obj_in={
                    "user_id": user_id,
                    "weight": data.weight,
                    "unit": data.unit,
                    "notes": data.notes,
                    "recorded_at": recorded_at,
                },
            )

        w_str = f"{data.weight:g} {data.unit}"
        parts = [f"Logged {w_str}."]

        if data.notes:
            parts[0] = f"Logged {w_str} ({data.notes})."

        if data.date and data.date != now_in_tz(user_tz).date():
            date_label = data.date.strftime("%b %-d")
            parts[0] = parts[0].rstrip(".") + f" for {date_label}."

        if previous:
            # Reconcile units before diffing \u2014 a prior kg reading vs a new lbs one
            # would otherwise produce a nonsense delta.
            prev_weight = _convert_weight(previous.weight, previous.unit, data.unit)
            delta = data.weight - prev_weight
            if abs(delta) >= 0.1:
                arrow = "\u2193" if delta < 0 else "\u2191"
                prev_date = previous.recorded_at.strftime("%b %-d")
                parts.append(f"{arrow} {abs(delta):g} {data.unit} from last weigh-in on {prev_date}.")

        return " ".join(parts)

    async def _handle_weight_trend(self, user_id: int) -> str:
        """Show recent body weight readings and trend."""
        async with db_manager.get_session() as session:
            records = await body_weight_repo.get_by_user(session, user_id, limit=10)

        if not records:
            return "No body weight readings yet. Try: 'weighed 185 lbs'"

        lines: list[str] = ["Body Weight:"]
        for r in records:
            date_str = r.recorded_at.strftime("%b %-d")
            line = f"  {date_str}: {r.weight:g} {r.unit}"
            if r.notes:
                line += f" ({r.notes})"
            lines.append(line)

        # Overall delta (oldest to newest in this window)
        if len(records) >= 2:
            newest = records[0]
            oldest = records[-1]
            delta = newest.weight - oldest.weight
            days = (newest.recorded_at - oldest.recorded_at).days
            if days > 0:
                per_week = delta / days * 7
                arrow = "\u2193" if delta < 0 else "\u2191"
                lines.append(f"  {arrow} {abs(delta):g} {newest.unit} over {days} days ({per_week:+.1f}/wk)")

        return "\n".join(lines)

    async def _handle_set_timezone(self, intent, user_id: int) -> str:
        """Set the user's timezone preference from the classified intent."""
        tz_name = getattr(intent, "mentioned_timezone", None)
        if not tz_name:
            return (
                "Which timezone? Tell me a place or zone, e.g. "
                "\"set my timezone to Tokyo\" or \"I'm in London now\"."
            )

        # Validate against the IANA database before storing.
        try:
            tz = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            return (
                f"I don't recognize the timezone \"{tz_name}\". Try a city or an "
                "IANA name like \"Europe/London\" or \"America/Denver\"."
            )

        async with db_manager.get_session() as session:
            await user_settings_repo.set_timezone(session, user_id, tz_name)

        local_now = datetime.now(tz).strftime("%-I:%M %p")
        return f"Timezone set to {tz_name} — it's {local_now} there now."

    async def _handle_set_units(self, intent, message: str, user_id: int) -> str:
        """Save the user's preferred weight unit ("use pounds", "metric please")."""
        unit = getattr(intent, "mentioned_unit", None)
        if unit not in _UNIT_NAMES:
            wants_lbs = bool(re.search(r"\b(lbs?|pounds?|imperial)\b", message, re.I))
            wants_kg = bool(re.search(r"\b(kgs?|kilos?|kilograms?|metric)\b", message, re.I))
            if wants_lbs == wants_kg:
                return "Pounds or kilograms? Say e.g. 'use pounds' or 'use kg'."
            unit = "lbs" if wants_lbs else "kg"

        async with db_manager.get_session() as session:
            await user_settings_repo.set_weight_unit(session, user_id, unit)

        return (
            f"Got it — {_UNIT_NAMES[unit]} from here on. Weights you give without a "
            f"unit are saved in {unit}, and that's what I'll coach in. Sets already "
            f"logged keep the unit they were logged in."
        )

    async def _handle_pause_nudges(
        self, intent, message: str, user_id: int, user_tz: str = "America/New_York"
    ) -> str:
        """Hold (or resume) inactivity nudges — "injured till Tuesday", "resume nudges"."""
        today = now_in_tz(user_tz).date()
        resume = bool(getattr(intent, "resume_nudges", False)) or bool(
            re.search(r"\b(resume|unpause)\b", message, re.IGNORECASE)
        )
        if resume:
            async with db_manager.get_session() as session:
                await user_settings_repo.set_nudges_paused_until(session, user_id, None)
            return "Check-ins are back on. I'll nudge you if you go quiet."

        until = getattr(intent, "pause_until", None)
        if until is not None and until < today:
            until = None  # a date in the past is a misread, not a pause
        async with db_manager.get_session() as session:
            await user_settings_repo.set_nudges_paused_until(
                session, user_id, until or _PAUSE_INDEFINITELY
            )

        if until is None:
            return (
                "Understood — no nudges until you tell me otherwise. Say 'resume "
                "nudges' when you want them back, or just log a workout any time."
            )
        label = until.strftime("%a %b %-d")
        return (
            f"Understood — no nudges through {label}. Take care of yourself; "
            f"say 'resume nudges' if you're back sooner."
        )

    async def _handle_coaching(
        self,
        message: str,
        intent,
        user_id: int,
        user_tz: str = "America/New_York",
        unit_pref: str = DEFAULT_UNIT,
    ) -> str:
        async with db_manager.get_session() as session:
            context = await build_coaching_context(
                session, intent, message, user_id, user_tz, unit_pref
            )
            return await self._llm.generate_coaching_response(message, context)
