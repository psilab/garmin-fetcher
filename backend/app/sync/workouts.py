"""Garmin activity -> Workout row (+ WorkoutExercise rows) and idempotent sync.

Personal API source: the paged activity list, ``client.activities(start, end)``.
It is the same activitylist-service payload the old SSO client returned,
so the field names did not change (see ``tests/fixtures/sample_activity.json``).

Two additions on top of the activity summary:
- ``training_load``: Garmin's per-activity ``activityTrainingLoad``. Our acute
  load metric is computed from it (``app/sync/longevity.py``), because the
  Personal API exposes no training-status endpoint.
- strength detail: ``summarizedExerciseSets`` (one entry per exercise: sets,
  reps, max weight, volume) is stored in ``workout_exercises``. The rows are
  replaced on every upsert, so an exercise edited later in Garmin Connect
  replaces the stale one.

Edits made after the fact are caught by the scheduler re-syncing a trailing
window (``EDIT_WINDOW_DAYS``) every run. The list payload carries no
last-modified field.
"""

import json
import time
from datetime import date, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.models import Workout, WorkoutExercise

# Garmin's activity list returns startTimeLocal like "2026-07-04 12:09:00".
_START_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# How far back each scheduled run re-pulls activities, to pick up edits the
# user makes to recent workouts over the following days and weeks.
EDIT_WINDOW_DAYS = 30


def _num(v, cast):
    if v is None:
        return None
    try:
        return cast(v)
    except (TypeError, ValueError):
        return None


def map_activity_to_row(raw: dict) -> dict:
    """Map a raw Garmin activity dict onto a ``Workout`` row dict.

    Optional fields degrade to ``None`` (T-02-01). ``activityId`` and
    ``startTimeLocal`` are required: if either is missing or unparseable this
    raises ``ValueError``, so the caller skips that one activity.
    ``raw`` always keeps the full payload (DATA-07).
    """
    activity_id = raw.get("activityId")
    if activity_id is None:
        raise ValueError("activity is missing required 'activityId'")

    start_time_raw = raw.get("startTimeLocal")
    if not start_time_raw:
        raise ValueError("activity is missing required 'startTimeLocal'")
    start_time = datetime.strptime(start_time_raw, _START_TIME_FORMAT)

    return {
        "activity_id": int(activity_id),
        "activity_type": (raw.get("activityType") or {}).get("typeKey") or "unknown",
        "start_time": start_time,
        "distance_m": raw.get("distance"),
        "duration_s": raw.get("duration"),
        "average_hr": _num(raw.get("averageHR"), int),
        "calories": _num(raw.get("calories"), int),
        "training_load": _num(raw.get("activityTrainingLoad"), float),
        "raw": json.dumps(raw, sort_keys=True),
    }


def map_exercise_sets(raw: dict) -> list[dict]:
    """Map ``summarizedExerciseSets`` onto ``WorkoutExercise`` row dicts.

    Weights and volume come in grams, as everywhere else in Garmin's payloads,
    and duration in milliseconds. Entries without a category are skipped.
    """
    activity_id = int(raw["activityId"])
    rows = []
    for position, ex in enumerate(raw.get("summarizedExerciseSets") or []):
        if not isinstance(ex, dict) or not ex.get("category"):
            continue
        duration_ms = _num(ex.get("duration"), float)
        rows.append(
            {
                "activity_id": activity_id,
                "position": position,
                "category": ex["category"],
                "sub_category": ex.get("subCategory"),
                "sets": _num(ex.get("sets"), int),
                "reps": _num(ex.get("reps"), int),
                "max_weight_g": _num(ex.get("maxWeight"), float),
                "volume_g": _num(ex.get("volume"), float),
                "duration_s": duration_ms / 1000 if duration_ms is not None else None,
            }
        )
    return rows


def store_activity(session, raw: dict) -> None:
    """Upsert one activity and replace its exercise rows."""
    row = map_activity_to_row(raw)
    exercises = map_exercise_sets(raw)

    stmt = sqlite_insert(Workout).values(**row)
    stmt = stmt.on_conflict_do_update(
        index_elements=["activity_id"],
        set_={k: v for k, v in row.items() if k != "activity_id"},
    )
    session.execute(stmt)
    session.execute(delete(WorkoutExercise).where(WorkoutExercise.activity_id == row["activity_id"]))
    if exercises:
        session.execute(sqlite_insert(WorkoutExercise), exercises)


def sync_workouts_window(session, client, start: str, end: str, throttle: float = 0.2) -> int:
    """Fetch every activity in ``[start, end]`` and upsert it.

    A malformed activity is skipped and logged and never aborts the run
    (T-02-01). Idempotent: re-running updates changed fields in place.
    """
    activities = client.activities(start, end)
    time.sleep(throttle)

    count = 0
    skipped = 0
    for raw in activities:
        try:
            store_activity(session, raw)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            skipped += 1
            aid = raw.get("activityId") if isinstance(raw, dict) else None
            print(f"[sync:workouts] skipped unmappable activity {aid!r}: {exc}")
            continue
        count += 1

    session.commit()
    if skipped:
        print(f"[sync:workouts] {count} upserted, {skipped} skipped")
    return count


def backfill_workouts(session, client, start: str = "2000-01-01", end: str | None = None) -> int:
    """Full-history backfill: every activity from ``start`` to today."""
    return sync_workouts_window(session, client, start, end or date.today().isoformat())


def workouts_window(session, today: date | None = None) -> tuple[date | None, date]:
    """The scheduler's window for workouts: ``(None, today)`` on an empty table,
    which means run a backfill. Otherwise it reaches back at least
    ``EDIT_WINDOW_DAYS`` (to catch edits) and to the newest synced workout,
    if that is older (catch-up after downtime)."""
    today = today or date.today()
    last = session.execute(select(func.max(Workout.start_time))).scalar_one_or_none()
    if last is None:
        return None, today
    return min(last.date(), today - timedelta(days=EDIT_WINDOW_DAYS)), today
