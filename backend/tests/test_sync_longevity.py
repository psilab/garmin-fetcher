"""Longevity sync: VO2max + fitness age from the Personal API, acute load
computed from the local workouts table."""

from datetime import date, datetime

from sqlalchemy import select

from app.models import LongevityMarker, Workout
from app.sync import longevity as lon_mod
from app.sync.longevity import (
    ACUTE_WINDOW_DAYS,
    FITNESS_AGE_DAYS,
    acute_load_series,
    backfill_longevity,
    map_longevity_to_row,
    sync_longevity_window,
)
from tests.conftest import load_fixture


class FakeClient:
    def __init__(self, max_metrics=(), fitness_age=None, fail_fitness_days=()):
        self.max_metrics = list(max_metrics)
        self.age = fitness_age
        self.fail_fitness_days = set(fail_fitness_days)
        self.max_calls = []
        self.fitness_calls = []

    def max_metrics_range(self, start, end):
        self.max_calls.append((start, end))
        return [m for m in self.max_metrics if start <= m["generic"]["calendarDate"] <= end]

    def fitness_age(self, cdate):
        self.fitness_calls.append(cdate)
        if cdate in self.fail_fitness_days:
            raise RuntimeError("HTTP 500")
        return self.age


def _workout(session, aid, when, load):
    session.add(Workout(activity_id=aid, activity_type="running", start_time=when, training_load=load, raw="{}"))
    session.commit()


def _vo2(cdate, value=43.0):
    return {"generic": {"calendarDate": cdate, "vo2MaxValue": value, "vo2MaxPreciseValue": value + 0.1}}


def test_acute_load_is_the_trailing_7_day_sum(db_session):
    _workout(db_session, 1, datetime(2026, 12, 1, 7), 100.0)
    _workout(db_session, 2, datetime(2026, 12, 1, 18), 20.0)
    _workout(db_session, 3, datetime(2026, 12, 5, 7), 50.0)
    _workout(db_session, 4, datetime(2026, 12, 6, 7), None)  # no load reported

    series = acute_load_series(db_session, date(2026, 11, 25), date(2026, 12, 9))

    assert date(2026, 11, 30) not in series  # before the first workout: no row of zeros
    assert series[date(2026, 12, 1)] == 120.0
    assert series[date(2026, 12, 5)] == 170.0
    assert series[date(2026, 12, 7)] == 170.0  # Dec 1 still inside the 7-day span
    assert series[date(2026, 12, 8)] == 50.0  # Dec 1 dropped out
    assert ACUTE_WINDOW_DAYS == 7


def test_acute_load_is_empty_without_workouts(db_session):
    assert acute_load_series(db_session, date(2026, 12, 1), date(2026, 12, 7)) == {}


def test_map_longevity_to_row_maps_live_payloads():
    vo2 = load_fixture("personal_max_metrics_range")[0]
    age = load_fixture("personal_fitness_age")

    row = map_longevity_to_row(vo2["generic"]["calendarDate"], vo2, age, 321.0, fitness_age_fetched=True)

    assert row["vo2max"] == vo2["generic"]["vo2MaxValue"]
    assert row["fitness_age"] == round(age["fitnessAge"])
    assert row["training_load"] == 321.0


def test_map_longevity_to_row_leaves_fitness_age_alone_when_not_fetched():
    row = map_longevity_to_row("2026-12-01", _vo2("2026-12-01"), None, None)

    assert "fitness_age" not in row


def test_map_longevity_to_row_degrades_malformed_values():
    bad = {"generic": {"calendarDate": "2026-12-01", "vo2MaxValue": "n/a"}}

    row = map_longevity_to_row("2026-12-01", bad, {"fitnessAge": "?"}, "x", fitness_age_fetched=True)

    assert row["vo2max"] is None and row["fitness_age"] is None and row["training_load"] is None


def test_sync_writes_vo2max_fitness_age_and_acute_load(db_session, monkeypatch):
    monkeypatch.setattr(lon_mod.time, "sleep", lambda s: None)
    _workout(db_session, 1, datetime(2026, 12, 10, 7), 80.0)
    client = FakeClient([_vo2("2026-12-12", 44.0)], fitness_age={"fitnessAge": 41.6})

    count = sync_longevity_window(db_session, client, "2026-12-01", "2026-12-20")

    rows = {r.date: r for r in db_session.execute(select(LongevityMarker)).scalars()}
    assert count == len(rows) == 11  # Dec 10 (first workout) .. Dec 20
    assert rows[date(2026, 12, 12)].vo2max == 44.0
    assert rows[date(2026, 12, 16)].training_load == 80.0
    assert rows[date(2026, 12, 17)].training_load == 0.0
    assert rows[date(2026, 12, 20)].fitness_age == 42
    assert client.fitness_calls == [f"2026-12-{d}" for d in range(21 - FITNESS_AGE_DAYS, 21)]


def test_fitness_age_failure_on_one_day_keeps_the_rest(db_session, monkeypatch):
    monkeypatch.setattr(lon_mod.time, "sleep", lambda s: None)
    _workout(db_session, 1, datetime(2026, 12, 1, 7), 10.0)
    client = FakeClient(fitness_age={"fitnessAge": 40.0}, fail_fitness_days={"2026-12-19"})

    sync_longevity_window(db_session, client, "2026-12-15", "2026-12-20")

    assert db_session.get(LongevityMarker, date(2026, 12, 19)).fitness_age is None
    assert db_session.get(LongevityMarker, date(2026, 12, 20)).fitness_age == 40


def test_backfill_requests_vo2max_a_year_at_a_time_and_keeps_old_fitness_age(db_session, monkeypatch):
    monkeypatch.setattr(lon_mod.time, "sleep", lambda s: None)
    db_session.add(LongevityMarker(date=date(2025, 3, 1), fitness_age=44, training_load=999.0, raw="{}"))
    db_session.commit()
    _workout(db_session, 1, datetime(2025, 3, 1, 7), 70.0)
    client = FakeClient()

    backfill_longevity(db_session, client, start="2025-01-01", end="2026-06-30")

    assert client.max_calls == [("2025-01-01", "2025-12-31"), ("2026-01-01", "2026-06-30")]
    db_session.expire_all()
    old = db_session.get(LongevityMarker, date(2025, 3, 1))
    assert old.fitness_age == 44  # outside the fitness-age fetch range: untouched
    assert old.training_load == 70.0  # Garmin's old acute value replaced by ours
