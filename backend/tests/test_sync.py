"""Workouts sync: activity mapping, strength exercises, edit window."""

import json
from datetime import date, datetime

from sqlalchemy import select

from app.models import Workout, WorkoutExercise
from app.sync.workouts import (
    EDIT_WINDOW_DAYS,
    backfill_workouts,
    map_activity_to_row,
    map_exercise_sets,
    sync_workouts_window,
    workouts_window,
)
from tests.conftest import load_fixture


class FakeClient:
    """Stand-in for PersonalApiClient.activities -- returns a canned list."""

    def __init__(self, activities):
        self.activities_payload = activities
        self.calls = []

    def activities(self, start, end):
        self.calls.append((start, end))
        return self.activities_payload


def _synthetic_activities():
    return [
        {
            "activityId": 100 + i,
            "activityType": {"typeKey": "running"},
            "startTimeLocal": f"2026-01-0{i + 1} 07:00:00",
            "distance": 5000.0 + i,
            "duration": 1800.0 + i,
            "averageHR": 140,
            "calories": 400,
            "activityTrainingLoad": 50.0 + i,
        }
        for i in range(3)
    ]


def test_map_activity_to_row_maps_known_fields(sample_activity):
    row = map_activity_to_row(sample_activity)

    assert row["activity_id"] == sample_activity["activityId"]
    assert row["activity_type"] == sample_activity["activityType"]["typeKey"]
    assert row["start_time"] == datetime.strptime(sample_activity["startTimeLocal"], "%Y-%m-%d %H:%M:%S")
    assert row["distance_m"] == sample_activity["distance"]
    assert json.loads(row["raw"]) == sample_activity


def test_map_activity_to_row_maps_personal_api_payload():
    strength, walk = load_fixture("personal_activities")

    row = map_activity_to_row(strength)

    assert row["activity_id"] == strength["activityId"]
    assert row["training_load"] == strength["activityTrainingLoad"]
    assert row["average_hr"] == int(strength["averageHR"])
    assert map_activity_to_row(walk)["activity_type"] == walk["activityType"]["typeKey"]


def test_map_activity_to_row_degrades_bad_optional_fields():
    raw = {"activityId": 1, "startTimeLocal": "2026-01-01 07:00:00", "averageHR": "n/a", "activityTrainingLoad": "x"}

    row = map_activity_to_row(raw)

    assert row["average_hr"] is None
    assert row["training_load"] is None
    assert row["activity_type"] == "unknown"


def test_map_exercise_sets_from_live_strength_payload():
    strength, walk = load_fixture("personal_activities")
    expected = [e for e in strength["summarizedExerciseSets"] if e.get("category")]

    rows = map_exercise_sets(strength)

    assert len(rows) == len(expected)
    first, src = rows[0], expected[0]
    assert first["activity_id"] == strength["activityId"]
    assert first["category"] == src["category"]
    assert first["sets"] == src["sets"]
    assert first["reps"] == src["reps"]
    assert first["max_weight_g"] == src["maxWeight"]
    assert first["duration_s"] == src["duration"] / 1000
    assert map_exercise_sets(walk) == []


def test_backfill_workouts_inserts_rows(db_session):
    client = FakeClient(_synthetic_activities())

    count = backfill_workouts(db_session, client)

    assert count == 3
    rows = db_session.execute(select(Workout).order_by(Workout.activity_id)).scalars().all()
    assert [r.activity_id for r in rows] == [100, 101, 102]
    assert rows[0].training_load == 50.0
    assert client.calls[0][0] == "2000-01-01"


def test_sync_is_idempotent_and_updates_in_place(db_session):
    activities = _synthetic_activities()
    sync_workouts_window(db_session, FakeClient(activities), "2026-01-01", "2026-01-31", throttle=0)
    activities[0]["calories"] = 999

    sync_workouts_window(db_session, FakeClient(activities), "2026-01-01", "2026-01-31", throttle=0)

    rows = db_session.execute(select(Workout)).scalars().all()
    assert len(rows) == 3
    assert db_session.get(Workout, 100).calories == 999


def test_edited_exercises_replace_the_stored_ones(db_session):
    strength = load_fixture("personal_activities")[0]
    sync_workouts_window(db_session, FakeClient([strength]), "2026-11-01", "2026-12-31", throttle=0)
    edited = dict(strength, summarizedExerciseSets=[{"category": "BENCH_PRESS", "sets": 5, "reps": 25}])

    sync_workouts_window(db_session, FakeClient([edited]), "2026-11-01", "2026-12-31", throttle=0)

    stored = db_session.execute(select(WorkoutExercise)).scalars().all()
    assert [(e.category, e.sets, e.reps) for e in stored] == [("BENCH_PRESS", 5, 25)]


def test_backfill_skips_unmappable_rows_without_aborting(db_session):
    activities = _synthetic_activities()
    activities.insert(1, {"activityType": {"typeKey": "running"}})  # no activityId
    activities.insert(2, {"activityId": 999, "startTimeLocal": "garbage"})

    count = backfill_workouts(db_session, FakeClient(activities))

    assert count == 3


def test_workouts_window_backfills_empty_table_then_covers_edit_window(db_session):
    today = date(2026, 12, 20)
    assert workouts_window(db_session, today) == (None, today)

    sync_workouts_window(db_session, FakeClient([
        {"activityId": 1, "startTimeLocal": "2026-12-19 07:00:00"}
    ]), "2026-12-01", "2026-12-20", throttle=0)
    start, end = workouts_window(db_session, today)
    assert (today - start).days == EDIT_WINDOW_DAYS
    assert end == today


def test_workouts_window_catches_up_after_long_downtime(db_session):
    sync_workouts_window(db_session, FakeClient([
        {"activityId": 1, "startTimeLocal": "2026-01-05 07:00:00"}
    ]), "2026-01-01", "2026-01-31", throttle=0)

    start, _ = workouts_window(db_session, date(2026, 12, 20))

    assert start == date(2026, 1, 5)
