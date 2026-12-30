# Nunzio - Local Workout Assistant

## What This Is

A workout tracker with two interfaces — CLI and Telegram bot — that uses a local LLM for natural language understanding and MySQL for persistence. You say what you did in plain English, the LLM extracts structured data, and it gets saved to the database. Ask for coaching and it gives specific prescriptions based on your actual history.

## Current State

Working end-to-end via both CLI and Telegram bot. The pipeline is: user input → LLM intent classification (with exercise/muscle group extraction) → routing to log_workout, view_stats, coaching, delete_workout, or repeat_last → DB persistence or LLM coaching response.

What works:
- Natural language workout logging via Instructor structured extraction (JSON mode)
- Cardio logging with duration_minutes and distance (not just sets/reps/weight)
- Exercise catalog seeded in DB (29 exercises across 8 muscle groups) with per-exercise coaching guidance
- Training principles table (9 principles: progression, deload, rep ranges, volume, etc.)
- Context-aware coaching: LLM gets the user's actual history, exercise guidance, and training principles injected into the prompt — gives specific prescriptions (sets/reps/weight) not generic advice
- Per-user data isolation: `user_id` (BigInteger) on `WorkoutSet`, all queries filtered. Telegram passes real user ID, CLI uses `user_id=0`
- Flat data model: no session table, sets have `user_id`, `batch_id`, `set_date` directly. `batch_id` groups sets from a single log message.
- Timezone-aware dates: `set_date` stored in America/New_York via `zoneinfo`
- Date specification: "yesterday", "on Monday", "Feb 15" etc. resolved by LLM to concrete dates. Today's date injected into extraction prompt. Response header shows date when not today.
- Stats view with sub-types: overview (last 3 days), PRs (heaviest per exercise), exercise history, weekly volume trends, consistency (streak, frequency, avg gap)
- Log response personality: heuristic one-liner after logging (new PR, first time, back after gap, weight increase, pain warning). Pure code, no LLM call.
- Proper logging: `logging.getLogger(__name__)` across all modules. CLI and bot configure via `config.logging.level`.
- Intent classification extracts mentioned exercises and muscle groups in the same LLM call
- Telegram bot via long-polling (no port forwarding needed), with optional user ID restriction
- `nunzio` (CLI) and `nunzio-bot` (Telegram) entry points via pyproject.toml
- Containerfile for Podman deployment (runs the bot by default)
- Delete/undo workouts: "undo", "delete last", "delete #42" — routed via `delete_workout` intent
- Edit individual sets: "change reps to 12", "fix weight to 185", "edit last set" — routed via `edit_set` intent (LLM extracts which set + what to change)
- Body weight tracking: "weighed 191.4 lb" — routed via `log_weight` intent, persisted in `body_weight` table, weigh-in trends shown on log
- Repeat last workout: "again", "repeat last" — clones most recent batch via `repeat_last` intent. Inline override syntax (regex-parsed, no LLM call): "again 10x55" / "again 12@30" / "Another, 10x50 kg" override reps and weight; "again 2x12@55", "2 more sets @20 lb", "one more set" log N sets of the most recent set (not a clone of the whole batch); "twice"/"x2" repeats the whole batch
- Resident-model reuse: when llama-swap has a model from the JSON-mode allowlist (`qwen3.5-27b`, `qwen3-coder-30b`, `gemma-4-27b`) already loaded, Nunzio uses it to skip swap latency. Other resident models force a swap back to the configured default. Override is shown in the response footer and logged at INFO on transitions.
- Scored exercise matching (`exercise_names.py`): Jaccard over normalized tokens (plurals, hyphens, synonyms like pec/pectoral→chest, flyes→fly folded). An equipment/angle mismatch (dumbbell/barbell/machine/cable/band/incline/decline…) halves the score, so "dumbbell bench press" ≠ "Bench Press". Exact match → use it, score ≥ 0.5 → use it (show mapping), score < 0.5 → create ad-hoc exercise with the user's exact name and a muscle group from `guess_muscle_group()` (keyword rules; was always "general"). History/edit lookups use the same 0.5 bar, preferring exercises the user has logged. Different machines for the same movement (Life Fitness vs. cable pulldown) are deliberately kept as separate exercises — their loads aren't comparable; they share a muscle group for volume
- Raw exercise name preserved: `workout_sets.raw_exercise_name` stores what the user actually said. Response shows mapping when names differ (e.g. `Dumbbell Flyes (from "dumbbell fly")`)
- Set-level notes pass through from LLM extraction to DB
- Notes extraction: LLM prompt extracts subjective observations and equipment modifiers into `notes` field, keeping exercise names clean
- Sensible defaults: missing reps default to 10 for strength sets (shown as "assumed" in response)
- Coaching context includes set notes (pain, effort, equipment) in history lines
- Message logging: every message logged to `message_log` table with intent, confidence, and response summary (v0.8: `extracted_data` now stores the classified intent JSON)

### v0.11 additions (from the Nov 16 – Dec 30 usage review)
- **Nudges come sooner**: the "well past the user's norm" bar is capped at 3 days (`_MAX_NUDGE_THRESHOLD_DAYS`), so the first nudge lands by day 4 — a month off had inflated the average gap and held it to day 13. Backoff is now 2, 2, 3, 4, 5, 7, 7, 10, then every 14 days (was 2/2/4/7/14/30); still no cap
- **Real PRs only**: `stats.load_key()` compares loads across units and inverts assisted exercises (less assistance = harder). Check-ins skip an exercise's first day and ties. Log comments compare against all history, and `_comment_is_grounded()` drops an LLM remark that claims an undetected PR or contains a number not in its input
- `_is_set_log()`: "Assist dip 10@100 less weight is heavier" was routed to `edit_set` and lost; exercise + numbers with no correction/question word is now a log whatever the classifier says (`edit_set` or `coaching`)
- "Again 8@35" (reps given) logs one set; "again @55" (weight only) still repeats the whole batch
- Renames ("those are all front raise, not lateral") look at the latest workout day first (`_pick_rename_sets()`) — one had edited an April workout. Edit replies show the date
- Matching: names that each have a distinguishing word the other lacks are different movements ("front dumbbell raise" ≠ "Dumbbell Lateral Raise"); `assist`→`assisted`
- Coaching lists new options when asked "what are some X exercises"; muscle-group history is one line per exercise per day with every set; repeated Telegram network errors log at most every 15 minutes
- `scripts/migrate_v11.py` (dry run by default, `--apply`; idempotent): moves the Nov 22 front raises, restores the lost Dec 29 assisted dip set. Applied to the live DB 2026-12-30 (backup in `backups/`)

### v0.10 additions
- **Unit preference** (`user_settings.weight_unit`, `set_units` intent): "use pounds", "metric please", "give recommendations in lb, not kg". Default is metric (`DEFAULT_UNIT = "kg"` in `models.py`) for anyone who hasn't chosen; the real Telegram user is set to `lbs`. A weight logged without a unit takes the preference — decided in code (`_states_unit()`), not by the extractor; a stated unit always wins. Stats omit the unit only when it's the preferred one, weekly volume is converted into it (it used to sum kg and lbs raw), and coaching gets a `PREFERRED UNIT` line and converts history logged in the other unit
- **Nudge pause** (`user_settings.nudges_paused_until`, `pause_nudges` intent): "injured till Tuesday", "pause nudges for a week", "stop reminding me" (no date = until "resume nudges"). The date is inclusive; PR and streak messages are not held
- **Nudge backoff**: the gap before the next nudge grows with how many went unanswered since the last workout (`_NUDGE_BACKOFF_DAYS`; steps retuned in v0.11). There is deliberately **no cap**: the user asked that nudges thin out, never stop, so they continue even past the old 90-day cutoff
- Repeat: a unitless override ("again @40") keeps the repeated set's unit instead of assuming lbs; one that is more than 3× off the last set ("again @4" after 30) is refused with a prompt to add the unit; "again twice" is one batch with set numbers running on (was two batches, both "set 1")
- Logging "skull crushers" finds the user's one logged "Dumbbell Skull Crusher" (`same_but_for_equipment()`), after exact and scored matching fail; deleting a workout also deletes an ad-hoc exercise it leaves with no sets (`delete_if_orphan`)
- `scripts/migrate_v10.py` (dry run by default, `--apply`; idempotent): adds the two `user_settings` columns, moves the Nov 14 scapular-pushup and Oct 13 hammer-curl sets to the right exercises, merges Pushup→Push-up, Lateral Raise(s), Skull Crushers→Dumbbell Skull Crusher, deletes orphaned ad-hoc exercises. Applied to the live DB 2026-11-16 (backup in `backups/`)

### v0.9.1 additions (from the Oct 11 – Nov 16 usage + journal review)
- Matching: "push-up" / "push up" / "pushups" (and pull/chin/sit/step-up) fold to one token, `scap`→`scapular` — "scapular pushups" had lost to "Pushup" because the catalog's "Scapular Push-Up" tokenized differently. A query that adds qualifiers to a short (≤2-token) name is also penalized ("dumbbell hammer curl" ≠ "Dumbbell Curl"); abbreviations ("bench" → "Bench Press") still match
- `edit_set` can rename a mis-logged exercise: "these are scapular pushups, not regular ones" (`EditSetData.new_exercise_name`); edit responses now say what changed instead of a bare "updated"
- Exercise history groups by day (one line per gym visit, not per log message) and shows set notes
- "Back at it after N days" fires once per comeback (days since the user's last log of anything), not once per exercise in the session
- A bare set with the word "reps" and a trailing note ("2x12 reps heavy blue band") goes to the last exercise
- A number-free plan ("I'm going to do triceps press now") is routed to coaching instead of being logged as 10 assumed reps (`_is_plan_not_log`)
- Ops: `pool_pre_ping` + `pool_recycle` (idle MySQL connections were dying: "Lost connection to MySQL server"); SQL echo is its own `DATABASE__ECHO` flag instead of riding on `DEBUG` (the live `.env` has `DEBUG=true`, which wrote ~5k SQL lines/day to the journal); PTB error handler logs transient `NetworkError`s as one WARNING line
- Apache-2.0 licensed (`LICENSE`)

### v0.9 additions
- Coaching gets a YOUR EXERCISES block (every exercise from the last 90 days with its last session's sets); the prompt prescribes only from that roster, stays at or below the last working weight after a gap, and never emits textbook loads or `[placeholder]` weights
- Relative edits: "5lb more", "2 fewer reps", "add 5" are parsed in code (`_parse_relative_edit`) and applied as deltas — the extractor reads them as absolute values
- A bare set ("12@55", "10x45 lb", "2x12@55, easy") is logged as the last exercise: `_is_bare_set()` prefixes the last exercise name in code *before* classification (the LLM had routed a bare "10x45" to coaching); the log path also falls back to the last exercise if extraction returns no name
- `scripts/migrate_v09.py` (dry run by default, `--apply` to write; idempotent): merged duplicate exercises, split mis-merged sets by raw name, backfilled muscle groups. Applied to the live DB 2026-10-11 (backup in `backups/`, gitignored)

### v0.8 additions
- Default model switched to `gemma-4-27b` (was `qwen3.5-27b`); `edit_set` extraction routed through Instructor `Mode.TOOLS` because gemma returns all-null on the all-optional `EditSetData` schema under JSON mode
- Reps/weight inversion guard: unitless "8x30" that the extractor flips to 30 reps @ 8 lb is corrected back to 8 reps @ 30 lb (with a "say 'edit' if I flipped it" note); a new `NxM` rule in the extraction prompt prevents most flips upstream
- Body-weight plausibility guard: an implausible reading (e.g. "20 lb") is rejected with guidance instead of silently stored; weigh-in delta reconciles kg↔lb units before subtracting
- Hybrid log comments: notable logs get an LLM-written, numbers-grounded one-liner (heuristic fallback)
- Coaching overhaul: true all-time PRs (not window-local), no more truncation of fetched volume/history, a LAGGING MUSCLE GROUPS block when no exercise is named, and a short RECENT CONVERSATION memory block
- Proactive check-ins via PTB JobQueue (`checkin.py`): PR congrats / streak milestones / inactivity nudges with a focus suggestion, deduped in `proactive_log`; inactivity nudges start at 3+ days and never fire more often than every other day
- UX: bare "edit" echoes the target set; "more" paginates the stats overview; category queries ("what aerobic have I done") summarize a muscle group

## Architecture

**Two interfaces, shared core** — `core.MessageHandler` owns all message processing logic. The CLI (`cli.py`) and Telegram bot (`bot.py`) are thin wrappers. The handler takes a `verbose` flag: CLI gets session IDs and debug detail, the bot gets cleaner output.

**Intent routing** — 11 intents: `log_workout`, `log_weight`, `set_timezone`, `set_units`, `pause_nudges`, `view_stats`, `list_workouts`, `edit_set`, `delete_workout`, `repeat_last`, and `coaching` (catch-all). `view_stats` sub-routes by `stats_type` field on `UserIntent`: overview (default), prs, exercise_history, volume, consistency, weight, last_session.

**Coaching pipeline** — `build_coaching_context()` in `llm/context.py` assembles:
1. Training principles by priority (plus cardio principles if relevant)
2. CONSISTENCY and weekly VOLUME by muscle group
3. YOUR EXERCISES — every exercise from the last 90 days with its last session's sets (`summarize_roster()`, v0.9)
4. LAGGING MUSCLE GROUPS (only when no exercise is named) and RECENT CONVERSATION
5. Matched exercises: guidance text, recent history grouped by batch_id, all-time PR
6. BODY WEIGHT readings and trend

This context block is injected into the user message alongside a coaching system prompt. The LLM generates free-text advice (NOT Instructor — raw completions). The system prompt restricts prescriptions to the YOUR EXERCISES roster (unless the user asks for something new), uses the last working sets in the same unit, never goes above the last working weight after a gap of a week or more, and bans textbook loads and `[placeholder]` weights. Before v0.9 it prescribed squat 135 / bench 95 to a user whose bench was 55.

**Instructor mode** — Uses `instructor.Mode.JSON` (not TOOLS) because some models generate multiple tool calls which Instructor can't handle. **Exception:** `edit_set` extraction uses `Mode.TOOLS` — the all-optional `EditSetData` schema causes `gemma-4-27b` to return an all-null object under JSON mode, but it extracts correctly under TOOLS (and so does qwen). The client holds two instructor clients (`_instructor_client` JSON, `_instructor_tools_client` TOOLS).

**Proactive check-ins** — `checkin.py` runs as an in-process PTB JobQueue job (hourly, wired in `bot.py` `_post_init`). For each recipient whose local time is `CHECKIN_HOUR`, `compute_checkin()` picks the top-priority trigger (fresh PR > streak milestone > inactivity nudge with a suggested lagging-group focus) and sends one message via `bot.send_message`, deduped through the `proactive_log` table. Nudges need 3+ idle days and at least 2 days since the last nudge (`_MIN_DAYS_BETWEEN_NUDGES`) — the user asked for never more than every other day after getting 15 daily nudges in a row. From there they back off by the number sent since the last workout (`nudge_interval_days()`: 2, 2, 3, 4, 5, 7, 7, 10, 14 days) but never stop, and none fire through `user_settings.nudges_paused_until`. Recipients come from `TELEGRAM__ALLOWED_USER_IDS` (or all logged users if unrestricted, never `user_id=0`). Requires the `python-telegram-bot[job-queue]` extra.

**Log comments (hybrid)** — After a log, `_generate_log_comment()` heuristic decides if anything's notable (PR/first-time/gap/weight-up/pain). If so, it's upgraded to an LLM-written, numbers-grounded one-liner via `LLMClient.generate_log_comment()`; on any failure it falls back to the heuristic string. **Tone guardrail (v0.8.1):** the comment/coaching prompts are supportive, not harsh — a load below the last session is treated as a warm-up / back-off / easing-in, never a "step down" or "setback" to scold, and increases are offered, not demanded. `_log_comment_summary()` emits an explicit `NOTE:` line whenever the just-logged top weight is below the last session so the model doesn't misread a warm-up as a regression.

## Infrastructure

- **LLM**: OpenAI-compatible API (currently llama-swap on `odysseus:11500`), default model `gemma-4-27b` (configurable via .env; `qwen3.5-27b` and `qwen3-coder-30b` also in the resident-reuse allowlist)
- **DB**: MySQL on `odysseus:3306`, database `nunzio_workouts`
- **Structured extraction**: Instructor library (JSON mode) wrapping OpenAI client for Pydantic model output
- **Container**: Podman via multi-stage Containerfile (built with `uv`, not pip), runs `nunzio-bot` by default. Config via `--env-file`.
- **Deployment**: runs full-time on odysseus as a rootless Podman Quadlet systemd service (`nunzio.service`), monitored by `~/admin/health-check.sh`. Two clones: `~/Projects/nunzio` (dev) and `~/Deploy/nunzio` (build/run, holds the live `.env`). Redeploy + host-specific gotchas (uv, `--format docker`, migrations) documented in [`deploy/README.md`](deploy/README.md).

## Schema (flat model since v0.5)

- `workout_sets` table: `user_id` BIGINT, `batch_id` INT, `set_date` DATETIME (NYC tz), `exercise_id` FK, `set_number`, `reps` (nullable), `weight` FLOAT, `weight_unit`, `duration_minutes`, `distance`, `raw_exercise_name`, `notes`, `created_at`
- `exercises` table: `name`, `muscle_group`, `description`, `guidance`, `created_at`
- `training_principles` table: `category`, `title`, `content`, `priority`
- `message_log` table: `user_id`, `raw_message`, `classified_intent`, `confidence`, `extracted_data` (now populated with the classified `UserIntent` JSON), `response_summary`, `created_at`
- `user_settings` table (v0.7; columns added v0.10 by `scripts/migrate_v10.py`): `user_id`, `timezone`, `weight_unit` (NULL = default kg), `nudges_paused_until` (DATE, inclusive; NULL = not paused)
- `proactive_log` table (v0.8): `user_id`, `kind` (pr/streak/nudge), `ref_key`, `sent_at` — dedup for proactive check-ins. Created by `scripts/migrate_v08.py` (idempotent, non-destructive)
- **Dropped**: `workout_sessions` table (v0.5 — flattened into workout_sets)
- v0.5 migration: `scripts/migrate_v05.py` (backfills user_id/set_date/batch_id from sessions, drops session_id + workout_sessions)

## Development Discipline

- **Commit straight to `master` and push** — single developer, no feature branches or PRs. Deploy steps (build in `~/Deploy/nunzio`, then the user restarts `nunzio.service`) are in `deploy/README.md`.

- **Run tests before considering any change done.** `pytest tests/` is the bar for "finished."
- **Write at least a smoke test when adding a new feature** — don't move on without one. The coaching context pipeline shipped with zero tests and the intent rename silently broke existing ones. That's what happens when tests aren't part of the workflow.
- Current tests hit real LLM and MySQL. Mocking is on the TODO but isn't an excuse to skip running what exists.

## What's Next

- ~~**Sensible defaults for missing reps.**~~ **Done (v0.4).** Missing reps default
  to 10 for strength sets; "(assumed)" shown in response. Cardio sets with
  `duration_minutes` are skipped. Follow-up prompting deferred (needs conversation state).
- ~~**Edit individual sets.**~~ **Done.** `edit_set` intent routes "change reps to 12",
  "fix weight to 185", "edit last set", "#42 set 3 to 200 lbs" through Instructor
  extraction (`EditSetData` schema) to a repository update.
- ~~**Per-user timezone preferences.**~~ **Done (v0.7).** `user_settings` table
  (`scripts/migrate_v07.py`) with a `timezone` column; a `set_timezone` intent resolves
  the IANA name via the LLM and persists it (`core._handle_set_timezone`). No longer
  hardcoded to America/New_York (that's just the default).
- ~~**Specify Dates.**~~ **Done (v0.6).** Today's date injected into extraction prompt;
  LLM resolves relative dates ("yesterday", "on Monday", "Feb 15") to concrete
  `YYYY-MM-DD` via `WorkoutData.date` field. `core.py` uses extracted date when present,
  falls back to `_now_nyc()`. Response header shows the date when it's not today
  (e.g. `Logged workout (#5) for Feb 17:`).
- ~~**LLM serving backend (TBD)**~~ **Done.** Switched from Ollama to llama-swap.
  The LLM client uses `openai.AsyncOpenAI` pointed at any OpenAI-compatible `/v1`
  endpoint — switching backends (vLLM, llama.cpp server, Ollama, etc.) just means
  changing `LLM__BASE_URL` and `LLM__MODEL` in `.env`.
- **Web search for recommendations**: Let Nunzio search the web to give better, more
  contextual workout suggestions instead of just listing exercises from the DB.
- ~~**Personality on log responses.**~~ **Done (v0.5; upgraded v0.8).** Heuristic
  one-liners (new PR, first time, back after gap, weight increase, pain warning), now
  hybrid: when the heuristic fires, an LLM writes a numbers-grounded one-liner via
  `LLMClient.generate_log_comment()`, falling back to the heuristic on any failure.
  Future: tone configuration (encouraging/blunt/sarcastic).
- ~~**Proactive check-ins.**~~ **Done (v0.8).** `checkin.py` runs as an in-process PTB
  JobQueue job (hourly). Per user, in their local timezone, it picks the top-priority
  trigger — fresh PR > streak milestone > inactivity nudge (with a lagging-group focus
  suggestion) — and sends one Telegram message, deduped via the `proactive_log` table.
  Future: richer tone/personality, volume-trend congratulations, per-user check-in hour.
- ~~**Extract equipment/variant modifiers into set notes.**~~ **Done (v0.4).** Extraction
  prompt now tells the LLM to put subjective observations (pain, effort, mood) and
  equipment modifiers (band color, grip width, tempo) into `notes`, keeping exercise
  names clean. Notes also surface in coaching context history lines.
- **Workout notes.** Set-level notes now pass through from extraction to DB and appear
  in coaching context. Session-level notes from freeform text (e.g. "shoulder hurt")
  aren't extracted separately — the raw message is stored as session notes, which is
  a rough approximation.
- ~~**Body weight tracking.**~~ **Done.** `log_weight` intent + `body_weight` table
  (`user_id`, `weight`, `unit`, `recorded_at`, `notes`). Weigh-in delta vs. previous
  reading is shown on log ("↓ 2.3 lbs from last weigh-in on Mar 21"). View via
  `view_stats` with `stats_type="weight"`.
- ~~**Per-user settings — weight_unit.**~~ **Done (v0.10).** `user_settings.weight_unit`
  plus a `set_units` intent; default metric, per-user override. Sets keep the unit they
  were logged in (`workout_sets.weight_unit`) — nothing is converted in storage. PR
  detection reconciles units since v0.11.
- ~~**Bare "Edit" with no target.**~~ **Partially done (v0.8).** A bare "edit" now
  defaults to the most recent set and echoes it ("Editing Lat Pulldown 10×40 in #135 —
  what should I change?") instead of dead-ending. Supplying the value in a follow-up
  still needs conversation state (not yet built).
- ~~Richer stats (PRs, volume trends, per-exercise history)~~ **Done (v0.5).** `view_stats`
  sub-routes by `stats_type`. PRs, exercise history, weekly volume by muscle group,
  consistency metrics (streak, avg gap, 30/90-day counts).
- ~~**Telegram error handler.**~~ **Done (v0.9.1).** `NunzioBot._on_error` logs transient
  `NetworkError`s at WARNING without a traceback; anything else keeps its traceback.
- ~~**Pause / back off nudges.**~~ **Done (v0.10).** `pause_nudges` intent + backoff
  (see v0.10 additions). No cap on unanswered nudges, by request.
- ~~**Exercise data cleanup.**~~ **Done (v0.10, `scripts/migrate_v10.py`).** Left alone
  on purpose: "Lateral Raise" vs "Dumbbell Lateral Raise" (probably the same movement,
  but only the user knows).
- **Review real usage regularly.** `message_log` for the real Telegram user (all other
  user_ids are test fixtures) is the best source of next fixes — v0.9 came entirely
  from reviewing Jul–Oct usage.
- Conversation context / multi-turn workout logging
- Proper test coverage with mocked LLM/DB (current tests hit real services)
- **Record the model per message.** Add a `model` column to `message_log` (migration
  script) holding the model that actually answered — the configured default or the
  resident override. Today it's only knowable from the journal's transition-only
  `Active model:` / `Using resident model` lines.
