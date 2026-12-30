#!/usr/bin/env python3
"""v0.11 data repair: two mislogs found in the Nov 16 - Dec 30 usage review.

1. "Front dumbbell raise" sets (Nov 22) were matched to "Dumbbell Lateral Raise", and
   the user's attempt to correct them failed. Move them to "Dumbbell Front Raise".
2. "Assist dip 10@100 less weight is heavier" (Dec 29) was read as an edit and never
   saved. Re-create that one set from the message log, at the time it was sent.

Dry run by default; pass --apply to write. Idempotent. No schema changes.
Back up `exercises` and `workout_sets` first (see deploy/README.md).
"""

import asyncio
import sys

from sqlalchemy import text

from nunzio.database.connection import db_manager
from nunzio.exercise_names import guess_muscle_group

RAW, WRONG, RIGHT = "Front Dumbbell Raise", "Dumbbell Lateral Raise", "Dumbbell Front Raise"
DIP_MESSAGE = "Assist dip 10@100 less weight is heavier"


async def _exercise_id(conn, name: str) -> int | None:
    r = await conn.execute(text("SELECT id FROM exercises WHERE name = :n"), {"n": name})
    return r.scalar()


async def migrate(apply: bool) -> None:
    print(f"v0.11 data repair ({'APPLY' if apply else 'dry run'})")
    await db_manager.initialize()
    try:
        async with db_manager._engine.begin() as conn:
            wrong_id = await _exercise_id(conn, WRONG)
            where = "exercise_id = :e AND raw_exercise_name = :raw"
            params = {"e": wrong_id, "raw": RAW}
            n = (await conn.execute(
                text(f"SELECT COUNT(*) FROM workout_sets WHERE {where}"), params
            )).scalar()
            if n:
                print(f"move: {n} '{RAW}' sets from '{WRONG}' to '{RIGHT}'")
                if apply:
                    right_id = await _exercise_id(conn, RIGHT)
                    if right_id is None:
                        await conn.execute(
                            text("INSERT INTO exercises (name, muscle_group, created_at) "
                                 "VALUES (:n, :g, NOW())"),
                            {"n": RIGHT, "g": guess_muscle_group("front raise")},
                        )
                        right_id = await _exercise_id(conn, RIGHT)
                    await conn.execute(
                        text(f"UPDATE workout_sets SET exercise_id = :new WHERE {where}"),
                        {**params, "new": right_id},
                    )

            dip_id = await _exercise_id(conn, "Assisted Dip")
            row = (await conn.execute(
                text("SELECT user_id, created_at FROM message_log "
                     "WHERE raw_message = :m AND classified_intent = 'edit_set' "
                     "ORDER BY id LIMIT 1"),
                {"m": DIP_MESSAGE},
            )).first()
            if row and dip_id:
                user_id, sent_at = row
                exists = (await conn.execute(
                    text("SELECT COUNT(*) FROM workout_sets WHERE user_id = :u "
                         "AND exercise_id = :e AND set_date = :d"),
                    {"u": user_id, "e": dip_id, "d": sent_at},
                )).scalar()
                if not exists:
                    print(f"restore: Assisted Dip 10x100 lbs at {sent_at}")
                    if apply:
                        batch = (await conn.execute(
                            text("SELECT MAX(batch_id) + 1 FROM workout_sets WHERE user_id = :u"),
                            {"u": user_id},
                        )).scalar()
                        await conn.execute(
                            text("INSERT INTO workout_sets (user_id, batch_id, set_date, "
                                 "exercise_id, set_number, reps, weight, weight_unit, "
                                 "raw_exercise_name, notes, created_at) VALUES "
                                 "(:u, :b, :d, :e, 1, 10, 100, 'lbs', 'Assist dip', "
                                 "'less weight is heavier', :d)"),
                            {"u": user_id, "b": batch, "d": sent_at, "e": dip_id},
                        )
        print("done." if apply else "dry run only — re-run with --apply to write.")
    finally:
        await db_manager.close()


if __name__ == "__main__":
    asyncio.run(migrate(apply="--apply" in sys.argv))
