"""Pure statistics helpers shared by stats handlers and coaching context.

No DB or LLM dependencies — operates on plain date lists so it can be reused
without risking import cycles between core.py and llm/context.py.
"""

from datetime import date as date_type, timedelta

from .exercise_names import is_assisted

_LBS_PER_KG = 2.20462


def convert_weight(value: float, from_unit: str, to_unit: str) -> float:
    """Convert a weight between lbs and kg. Unknown units pass through unchanged."""
    if from_unit == to_unit:
        return value
    if from_unit == "kg" and to_unit == "lbs":
        return value * _LBS_PER_KG
    if from_unit == "lbs" and to_unit == "kg":
        return value / _LBS_PER_KG
    return value


def load_key(weight: float, unit: str | None, exercise_name: str) -> float:
    """Comparable difficulty of a load: pounds, negated when the weight is assistance.

    Bigger is always harder, so 20 kg beats 35 lbs and 90 lbs of help on an assisted
    dip beats 100.
    """
    lbs = round(convert_weight(weight, unit or "lbs", "lbs"), 1)
    return -lbs if is_assisted(exercise_name) else lbs


def best_set(sets: list, exercise_name: str):
    """The hardest weighted set (the earliest one on a tie), or None."""
    weighted = [s for s in sets if s.weight is not None]
    if not weighted:
        return None
    return min(
        weighted,
        key=lambda s: (-load_key(s.weight, s.weight_unit, exercise_name), s.id),
    )


def fresh_pr(sets: list, today: date_type):
    """A record set today or yesterday that beat an earlier day's sets, or None.

    An exercise's first day is a baseline, not a record.
    """
    by_ex: dict[int, list] = {}
    for s in sets:
        if s.weight is not None:
            by_ex.setdefault(s.exercise_id, []).append(s)
    for ex_sets in by_ex.values():
        name = ex_sets[0].exercise.name if ex_sets[0].exercise else ""
        pr = best_set(ex_sets, name)
        day = pr.set_date.date()
        if (today - day).days <= 1 and any(s.set_date.date() < day for s in ex_sets):
            return pr
    return None


def compute_consistency(
    dates_90: list, dates_30: list, today: date_type | None = None
) -> dict:
    """Compute consistency metrics from workout date lists.

    Returns dict with count_30d, count_90d, avg_gap, streak, days_since_last.
    `today` should be the user's local date; falls back to the server-local date.
    """
    if today is None:
        today = date_type.today()
    count_30d = len(dates_30)
    count_90d = len(dates_90)

    avg_gap = None
    if count_90d >= 2:
        sorted_dates = sorted(dates_90)
        gaps = [
            (sorted_dates[i + 1] - sorted_dates[i]).days
            for i in range(len(sorted_dates) - 1)
        ]
        avg_gap = sum(gaps) / len(gaps)

    # Current streak: count consecutive days working backwards from today
    streak = 0
    if dates_90:
        sorted_dates = sorted(dates_90, reverse=True)
        expected = today
        for d in sorted_dates:
            if d == expected:
                streak += 1
                expected = expected - timedelta(days=1)
            elif d < expected:
                break

    days_since_last = (today - max(dates_90)).days if dates_90 else None

    return {
        "count_30d": count_30d,
        "count_90d": count_90d,
        "avg_gap": avg_gap,
        "streak": streak,
        "days_since_last": days_since_last,
    }
