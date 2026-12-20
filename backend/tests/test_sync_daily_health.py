"""Daily-health sync: per-day Personal API ``daily_summary`` -> DailyHealth rows."""

import json
from datetime import date

from sqlalchemy import select

from app.models import DailyHealth
from app.sync import daily_health as dh_mod
from app.sync.daily_health import backfill_daily_health, map_daily_health_to_row, sync_daily_health_window
from tests.conftest import load_fixture


class FakeClient:
    """Serves ``daily_summary`` from a per-day dict; unknown days get the
    live "no data" payload (200 with every metric null)."""

    def __init__(self, days):
        self.days = days
        self.calls = []

    def daily_summary(self, cdate):
        self.calls.append(cdate)
        value = self.days.get(cdate, load_fixture("personal_daily_summary_empty"))
        if isinstance(value, Exception):
            raise value
        return value


def _summary(steps=8000, rhr=55, spo2=95.0):
    return {
        "totalSteps": steps,
        "restingHeartRate": rhr,
        "averageStressLevel": 30,
        "averageSpo2": spo2,
        "avgWakingRespirationValue": 14.0,
        "moderateIntensityMinutes": 10,
        "vigorousIntensityMinutes": 5,
    }


def test_map_daily_health_to_row_maps_live_payload():
    live = load_fixture("personal_daily_summary")

    row = map_daily_health_to_row(live, live["calendarDate"])

    assert row["date"] == date.fromisoformat(live["calendarDate"])
    assert row["total_steps"] == live["totalSteps"]
    assert row["resting_hr"] == live["restingHeartRate"]
    assert row["stress_avg"] == live["averageStressLevel"]
    assert row["spo2_avg"] == int(live["averageSpo2"])
    assert row["respiration_avg"] == live["avgWakingRespirationValue"]
    assert row["intensity_minutes_moderate"] == live["moderateIntensityMinutes"]
    assert json.loads(row["raw"]) == {"summary": live}


def test_non_numeric_spo2_degrades_only_that_field():
    row = map_daily_health_to_row(_summary(spo2="n/a"), "2026-12-01")

    assert row["spo2_avg"] is None
    assert row["total_steps"] == 8000 and row["resting_hr"] == 55


def test_backfill_inserts_one_row_per_day_with_one_call_per_day(db_session, monkeypatch):
    monkeypatch.setattr(dh_mod.time, "sleep", lambda s: None)
    client = FakeClient({"2026-12-01": _summary(), "2026-12-02": _summary(steps=9000)})

    count = backfill_daily_health(db_session, client, start="2026-12-01", end="2026-12-02")

    assert count == 2
    assert client.calls == ["2026-12-01", "2026-12-02"]
    rows = db_session.execute(select(DailyHealth).order_by(DailyHealth.date)).scalars().all()
    assert [r.total_steps for r in rows] == [8000, 9000]


def test_days_without_data_are_skipped(db_session, monkeypatch):
    """The API answers 200 with every metric null for a day without data."""
    monkeypatch.setattr(dh_mod.time, "sleep", lambda s: None)
    client = FakeClient({"2026-12-02": _summary()})

    assert sync_daily_health_window(db_session, client, "2026-12-01", "2026-12-03") == 1


def test_a_failing_day_does_not_abort_the_run(db_session, monkeypatch):
    monkeypatch.setattr(dh_mod.time, "sleep", lambda s: None)
    client = FakeClient({
        "2026-12-01": _summary(),
        "2026-12-02": RuntimeError("HTTP 500"),
        "2026-12-03": "not a dict",
        "2026-12-04": _summary(),
    })

    assert sync_daily_health_window(db_session, client, "2026-12-01", "2026-12-04") == 2


def test_resync_updates_in_place(db_session, monkeypatch):
    monkeypatch.setattr(dh_mod.time, "sleep", lambda s: None)
    sync_daily_health_window(db_session, FakeClient({"2026-12-01": _summary(steps=1)}), "2026-12-01", "2026-12-01")

    sync_daily_health_window(db_session, FakeClient({"2026-12-01": _summary(steps=2)}), "2026-12-01", "2026-12-01")

    rows = db_session.execute(select(DailyHealth)).scalars().all()
    assert [r.total_steps for r in rows] == [2]
