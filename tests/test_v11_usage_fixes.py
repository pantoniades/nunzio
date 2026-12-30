"""Fixes from the Nov 16 - Dec 30 usage review. Pure tests first, then end-to-end."""

import logging
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from telegram.error import NetworkError

from nunzio import bot as bot_module
from nunzio.bot import NunzioBot
from nunzio.core import MessageHandler
from nunzio.exercise_names import guess_muscle_group, score_match
from nunzio.stats import best_set, fresh_pr

TODAY = date(2026, 12, 30)
USER = 60011
_ids = iter(range(1, 10_000))


def _set(name, weight, *, days_ago=0, unit="lbs", ex_id=1, reps=10, batch=1, raw=None):
    day = datetime(2026, 12, 30, 12) - timedelta(days=days_ago)
    return SimpleNamespace(
        id=next(_ids), exercise_id=ex_id, exercise=SimpleNamespace(name=name),
        weight=weight, weight_unit=unit, reps=reps, set_date=day, batch_id=batch,
        raw_exercise_name=raw or name, duration_minutes=None, notes=None,
    )


# --- matching ---

def test_different_movements_do_not_match():
    assert score_match("front dumbbell raise", "Dumbbell Lateral Raise") < 0.5
    assert score_match("dumbbell shoulder press", "Dumbbell Bench Press") < 0.5
    assert score_match("assist dip", "Assisted Dip") == 1.0
    assert guess_muscle_group("Front Dumbbell Raise") == "shoulders"


# --- set logs mistaken for edits ---

@pytest.mark.parametrize("message", [
    "Assist dip 10@100 less weight is heavier", "low row 2x12@55", "Bench press 10x45 easy",
])
def test_set_log_is_recognized(message):
    assert MessageHandler._is_set_log(message)


@pytest.mark.parametrize("message", [
    "change bench press to 10x45", "last set 12x50", "low row should be 10@70",
    "make it 10x55", "#42 set 3 to 200", "bench press 5lb more", "that was 10x45",
    "low row 10@60 not 10@70",
    "bench press 10x55 too heavy?", "next up squats 3x10", "can I do bench 10x65",
])
def test_corrections_stay_edits(message):
    assert not MessageHandler._is_set_log(message)


# --- records ---

def test_first_day_of_an_exercise_is_not_a_pr():
    sets = [_set("Dual Pulley Fly", 15, days_ago=1), _set("Dual Pulley Fly", 25, days_ago=1)]
    assert fresh_pr(sets, TODAY) is None


def test_tie_is_not_a_fresh_pr_but_a_heavier_set_is():
    old = _set("Low Row", 60, days_ago=30)
    assert fresh_pr([old, _set("Low Row", 60, days_ago=1)], TODAY) is None
    new = _set("Low Row", 70, days_ago=1)
    assert fresh_pr([old, new], TODAY) is new


def test_records_reconcile_units():
    kg = _set("Face Pull", 20, unit="kg", days_ago=90)
    assert best_set([kg, _set("Face Pull", 35)], "Face Pull") is kg


def test_assisted_record_is_the_lightest_assistance():
    old, new = _set("Assisted Dip", 100, days_ago=30), _set("Assisted Dip", 90)
    assert best_set([old, new], "Assisted Dip") is new
    assert fresh_pr([old, _set("Assisted Dip", 110)], TODAY) is None


@pytest.mark.parametrize("weight,expected", [
    (90.0, "New PR on Assisted Dip!"), (110.0, None),
])
def test_assisted_log_comment(weight, expected):
    logged = [{"exercise_id": 1, "name": "Assisted Dip", "weight": weight, "reps": 10,
               "unit": "lbs", "notes": None, "is_cardio": False}]
    now = datetime(2026, 12, 30, 12)
    history = [_set("Assisted Dip", 100, days_ago=1)]
    assert MessageHandler._generate_log_comment(logged, history, now) == expected


# --- LLM remarks must stick to the facts ---

SUMMARY = "JUST LOGGED:\n- Incline Bench Press: 1 set(s), top 10x55 lbs\nSIGNAL: x"


@pytest.mark.parametrize("comment,signal,ok", [
    ("Big jump, 55 lbs for 5 reps!", "Moving up in weight on Incline.", False),
    ("55 lbs for 10 reps is a new PR!", "Moving up in weight on Incline.", False),
    ("That's a new personal best!", "Moving up in weight on Incline.", False),
    ("55 lbs for 10 reps is a new PR!", "New PR on Incline!", True),
    ("Solid 10 reps at 55 lbs.", "Moving up in weight on Incline.", True),
])
def test_comment_grounding(comment, signal, ok):
    assert MessageHandler._comment_is_grounded(comment, SUMMARY, signal) is ok


# --- renames aim at what was just logged ---

def test_rename_picks_todays_mismatched_sets_not_old_history():
    april = _set("Lateral Raise", 15, days_ago=211, ex_id=10, batch=123)
    today = [
        _set("Dumbbell Lateral Raise", 12, ex_id=88, batch=b, raw="Front Dumbbell Raise")
        for b in (299, 300, 301)
    ]
    picked = MessageHandler._pick_rename_sets(
        [april, *today], "Lateral Raise", "Front Raise", "Those are all front raise, not lateral"
    )
    assert picked == today


def test_rename_without_all_takes_only_the_newest_batch():
    a = _set("Pushup", None, batch=1, raw="pushups")
    b = _set("Pushup", None, batch=2, raw="pushups")
    picked = MessageHandler._pick_rename_sets(
        [a, b], "Pushup", "Scapular Pushups", "these are scapular pushups, not regular"
    )
    assert picked == [b]


def test_rename_of_something_not_done_that_day_falls_through():
    s = _set("Low Row", 55)
    assert MessageHandler._pick_rename_sets([s], "Bench Press", "Incline Press", "x") == []


# --- network error log ---

async def test_repeated_network_errors_are_collapsed(caplog, monkeypatch):
    monkeypatch.setattr(bot_module, "_network_errors", {})
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(bot_module.time, "monotonic", lambda: clock.now)
    ctx = SimpleNamespace(error=NetworkError("dns down"))
    with caplog.at_level(logging.WARNING, logger="nunzio.bot"):
        for _ in range(5):
            await NunzioBot._on_error(None, ctx)
        assert len(caplog.records) == 1
        clock.now += 901
        await NunzioBot._on_error(None, ctx)
    assert len(caplog.records) == 2
    assert "4 more" in caplog.records[1].getMessage()


# --- end to end (real LLM + DB) ---

@pytest.fixture
async def handler():
    h = MessageHandler(verbose=True)
    await h.initialize()
    yield h
    await h.close()


async def test_assisted_dip_message_is_logged(handler):
    response = await handler.process("Assist dip 10@100 less weight is heavier", user_id=USER)
    try:
        assert "Logged" in response and "Assisted Dip" in response
        assert "10 reps @ 100" in response
    finally:
        await handler.process("undo", user_id=USER)


async def test_again_with_reps_is_one_set_but_weight_only_repeats_all(handler):
    logged = 0
    try:
        for message, sets in (("low row 2x12@55", 2), ("again @60", 2), ("again 8@65", 1)):
            response = await handler.process(message, user_id=USER)
            logged += 1
            assert response.count(" reps @ ") == sets, response
    finally:
        for _ in range(logged):
            await handler.process("undo", user_id=USER)


async def test_front_raise_logged_and_history_groups_by_day(handler):
    logged = 0
    try:
        for message in ("Front dumbbell raise 10@12", "again 12@16"):
            response = await handler.process(message, user_id=USER)
            logged += 1
            assert "Lateral" not in response
        history = await handler.process("shoulders history", user_id=USER)
        assert "10x12" in history and "12x16" in history
        assert history.count("Raise") == 1  # one line for the day
    finally:
        for _ in range(logged):
            await handler.process("undo", user_id=USER)
