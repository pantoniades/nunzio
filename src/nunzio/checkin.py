"""Proactive check-ins: Nunzio reaches out unprompted via Telegram.

Runs as an in-process job scheduled by the bot's PTB JobQueue (see bot.py). Once
per hour it picks the users whose local time is around the morning check-in hour,
computes the single highest-priority trigger for each (a fresh PR, a streak
milestone, or an inactivity nudge with a suggested focus), and sends one message —
deduped through the `proactive_log` table so the same event is never sent twice.
Nudges back off the longer they go unanswered (every other day at first, thinning to
every two weeks) and are held entirely while the user has paused them.

The trigger computation (`compute_checkin`) is pure of I/O beyond the DB session and
takes `today` explicitly, so it can be unit-tested without patching the clock.
"""

import logging
from datetime import date as date_type, datetime, time

from .database.connection import db_manager
from .database.models import now_in_tz
from .database.repository import (
    proactive_log_repo,
    user_settings_repo,
    workout_set_repo,
)
from .llm.context import MAIN_GROUPS
from .exercise_names import is_assisted
from .stats import compute_consistency, fresh_pr

logger = logging.getLogger(__name__)

# Local hour (24h) at which a user's daily check-in may fire. The job runs hourly
# and only acts for users whose local time is currently this hour.
CHECKIN_HOUR = 9

# Streak lengths worth celebrating (avoids congratulating every single day).
_STREAK_MILESTONES = {3, 5, 7, 10, 14, 21, 30, 50, 100}

# Only nudge once the gap is both meaningfully long and well past the user's norm.
_MIN_NUDGE_DAYS = 3
_NUDGE_GAP_FACTOR = 1.5
# ...but a user's norm can't raise the bar past this (first nudge on day 4): a month off sick drags the average
# gap up, and after Nov 29 it held the first nudge back to day 13.
_MAX_NUDGE_THRESHOLD_DAYS = 3
# Never nudge more often than every other day, however long the gap runs.
_MIN_DAYS_BETWEEN_NUDGES = 2
# Backoff: minimum days before the next nudge, indexed by how many nudges have gone
# unanswered (sent since the last workout). Nudges never stop — they thin out to
# every two weeks. Nov 2026: seven every-other-day nudges landed on an injured user;
# Dec 2026: 2/4/7/14/30 was too quiet, so the steps are gentler now.
_NUDGE_BACKOFF_DAYS = (2, 2, 3, 4, 5, 7, 7, 10, 14)
# How far back to look for a last workout once the 90-day window is empty.
_LAST_WORKOUT_LOOKBACK_DAYS = 3650


def nudge_interval_days(unanswered: int) -> int:
    """Days that must pass after the previous nudge, given how many went unanswered."""
    idx = min(max(unanswered, 0), len(_NUDGE_BACKOFF_DAYS) - 1)
    return max(_NUDGE_BACKOFF_DAYS[idx], _MIN_DAYS_BETWEEN_NUDGES)


def _as_date(value) -> date_type:
    return value.date() if isinstance(value, datetime) else value


async def _suggest_focus(session, user_id: int) -> str | None:
    """Name the resistance group most in need of work (untrained, else lowest volume)."""
    # Unit only has to be consistent: the groups are ranked against each other.
    rows = await workout_set_repo.get_weekly_volume(session, user_id, weeks=4)
    vol: dict[str, float] = {}
    for _yw, mg, v in rows:
        vol[mg] = vol.get(mg, 0.0) + (v or 0.0)
    for g in MAIN_GROUPS:  # an entirely untrained main group wins
        if g not in vol:
            return g
    ranked = sorted(
        ((g, v) for g, v in vol.items() if g in MAIN_GROUPS), key=lambda x: x[1]
    )
    return ranked[0][0] if ranked else None


async def compute_checkin(
    session, user_id: int, today: date_type
) -> tuple[str, str, str] | None:
    """Return (kind, ref_key, message) for the top-priority check-in, or None.

    Priority: a PR logged in the last day > a streak milestone > an inactivity nudge.
    """
    # 1. Fresh PR — congratulate a personal record set on today or yesterday.
    # An exercise's first day doesn't count: there was no record to beat.
    pr = fresh_pr(await workout_set_repo.get_weighted_sets(session, user_id), today)
    if pr:
        name = pr.exercise.name if pr.exercise else "that lift"
        reps = f" x {pr.reps}" if pr.reps else ""
        assist = " of assistance" if is_assisted(name) else ""
        return (
            "pr",
            f"pr:{pr.exercise_id}:{pr.weight:g}",
            f"Caught that PR on {name} — {pr.weight:g} {pr.weight_unit}{assist}{reps}. "
            f"Strong work. 💪",
        )

    # 2 & 3. Consistency-based triggers.
    dates_90 = await workout_set_repo.get_workout_dates(session, user_id, days=90)
    dates_30 = [d for d in dates_90 if (today - d).days <= 30]
    stats = compute_consistency(dates_90, dates_30, today)
    if dates_90:
        last_workout = max(dates_90)
    else:
        # Nothing in 90 days: keep nudging (rarely) off the last workout ever logged.
        older = await workout_set_repo.get_workout_dates(
            session, user_id, days=_LAST_WORKOUT_LOOKBACK_DAYS
        )
        if not older:
            return None
        last_workout = max(older)
        stats["days_since_last"] = (today - last_workout).days

    last_nudge = await proactive_log_repo.last_sent_at(session, user_id, "nudge")
    last_nudge_date = _as_date(last_nudge) if last_nudge else None
    unanswered = await proactive_log_repo.count_since(
        session, user_id, "nudge", datetime.combine(last_workout, time.max)
    )
    paused_until = await user_settings_repo.get_nudges_paused_until(session, user_id)

    # A focus suggestion is only needed for the nudge branch; compute lazily.
    if _nudge_due(stats, today, last_nudge_date, unanswered, paused_until):
        focus = await _suggest_focus(session, user_id)
    else:
        focus = None
    return consistency_trigger(
        stats, today, focus, last_nudge_date,
        unanswered=unanswered, paused_until=paused_until,
    )


def _nudge_due(
    stats: dict,
    today: date_type,
    last_nudge: date_type | None = None,
    unanswered: int = 0,
    paused_until: date_type | None = None,
) -> bool:
    dsl = stats["days_since_last"]
    avg = stats["avg_gap"]
    return (
        stats["streak"] not in _STREAK_MILESTONES
        and dsl is not None
        and dsl >= _MIN_NUDGE_DAYS
        and (avg is None or dsl > min(avg * _NUDGE_GAP_FACTOR, _MAX_NUDGE_THRESHOLD_DAYS))
        # The user said they're out through this date ("injured till Tuesday").
        and (paused_until is None or today > paused_until)
        and (
            last_nudge is None
            or (today - last_nudge).days >= nudge_interval_days(unanswered)
        )
    )


def consistency_trigger(
    stats: dict,
    today: date_type,
    focus_group: str | None,
    last_nudge: date_type | None = None,
    *,
    unanswered: int = 0,
    paused_until: date_type | None = None,
) -> tuple[str, str, str] | None:
    """Pure streak/nudge decision from consistency stats (unit-testable, no I/O)."""
    streak = stats["streak"]
    if streak in _STREAK_MILESTONES:
        return (
            "streak",
            f"streak:{streak}",
            f"{streak}-day streak and counting — you're on a roll. Keep it going.",
        )

    if _nudge_due(stats, today, last_nudge, unanswered, paused_until):
        dsl = stats["days_since_last"]
        focus_line = f" Your {focus_group} could use some attention." if focus_group else ""
        return (
            "nudge",
            f"nudge:{today.isoformat()}",
            f"It's been {dsl} days since your last session.{focus_line} "
            f"What are you up for today?",
        )

    return None


async def run_checkins(bot, user_ids) -> int:
    """Compute and send at most one check-in per user (whose local time is CHECKIN_HOUR).

    `bot` is a telegram.Bot (or PTB context.bot) exposing async send_message.
    Returns the number of messages actually sent.
    """
    sent = 0
    for user_id in user_ids:
        try:
            async with db_manager.get_session() as session:
                tz = await user_settings_repo.get_timezone(session, user_id)
                local_now = now_in_tz(tz)
                if local_now.hour != CHECKIN_HOUR:
                    continue
                result = await compute_checkin(session, user_id, local_now.date())
                if not result:
                    continue
                kind, ref_key, message = result
                if await proactive_log_repo.already_sent(session, user_id, kind, ref_key):
                    continue

            await bot.send_message(chat_id=user_id, text=message)

            async with db_manager.get_session() as session:
                await proactive_log_repo.create(
                    session,
                    obj_in={"user_id": user_id, "kind": kind, "ref_key": ref_key},
                )
            sent += 1
            logger.info("Sent %s check-in to %s", kind, user_id)
        except Exception:
            logger.warning("Check-in for user %s failed", user_id, exc_info=True)
            continue
    return sent
