"""Sleep sync: Personal API range payloads -> Sleep rows."""

import json
from datetime import date

from sqlalchemy import select

from app.models import Sleep
from app.sync import sleep as sleep_mod
from app.sync.sleep import backfill_sleep, map_sleep_to_row, sync_sleep_window
from tests.conftest import load_fixture


class FakeClient:
    """Serves the three range calls from per-day dicts and records each call."""

    def __init__(self, nights=None, hrv=None, body_battery=None, fail_ranges=()):
        self.nights = nights or {}
        self.hrv = hrv or {}
        self.bb = body_battery or {}
        self.fail_ranges = set(fail_ranges)
        self.calls = []

    def _pick(self, store, start, end):
        return [v for k, v in sorted(store.items()) if start <= k <= end]

    def sleep_range(self, start, end):
        self.calls.append(("sleep", start, end))
        if (start, end) in self.fail_ranges:
            raise RuntimeError("boom")
        return self._pick(self.nights, start, end)

    def hrv_range(self, start, end):
        self.calls.append(("hrv", start, end))
        return self._pick(self.hrv, start, end)

    def body_battery_range(self, start, end):
        self.calls.append(("bb", start, end))
        return self._pick(self.bb, start, end)


def _night(cdate, score=80, deep=4000.0):
    return {
        "calendarDate": cdate,
        "sleepTimeSeconds": 27000,
        "deepSleepSeconds": deep,
        "lightSleepSeconds": 15000.0,
        "remSleepSeconds": 6000.0,
        "awakeSleepSeconds": 600.0,
        "sleepScores": {"overall": {"value": score}},
    }


def _live_client():
    nights = {n["calendarDate"]: n for n in load_fixture("personal_sleep_range")}
    hrv = {h["calendarDate"]: h for h in load_fixture("personal_hrv_range")}
    bb = {b["date"]: b for b in load_fixture("personal_body_battery_range")}
    return FakeClient(nights, hrv, bb)


def test_map_sleep_to_row_maps_live_payloads():
    night = load_fixture("personal_sleep_range")[-1]
    cdate = night["calendarDate"]
    hrv = next(h for h in load_fixture("personal_hrv_range") if h["calendarDate"] == cdate)
    bb = next(b for b in load_fixture("personal_body_battery_range") if b["date"] == cdate)
    levels = [r[1] for r in bb["bodyBatteryValuesArray"] if r[1] is not None]

    row = map_sleep_to_row(night, cdate, hrv, bb)

    assert row["date"] == date.fromisoformat(cdate)
    assert row["sleep_score"] == night["sleepScores"]["overall"]["value"]
    assert row["deep_s"] == night["deepSleepSeconds"]
    assert row["rem_s"] == night["remSleepSeconds"]
    assert row["hrv_avg"] == hrv["lastNightAvg"]
    assert (row["body_battery_high"], row["body_battery_low"]) == (max(levels), min(levels))
    assert json.loads(row["raw"])["sleep"] == night
    # Not exposed by the Personal API: absent, so an upsert never clears them.
    assert "training_readiness" not in row and "training_status" not in row


def test_map_sleep_to_row_tolerates_missing_hrv_and_body_battery():
    row = map_sleep_to_row(_night("2026-12-01"), "2026-12-01")

    assert row["hrv_avg"] is None
    assert "body_battery_high" not in row and "body_battery_low" not in row


def test_backfill_sleep_inserts_live_nights(db_session, monkeypatch):
    monkeypatch.setattr(sleep_mod.time, "sleep", lambda s: None)

    count = backfill_sleep(db_session, _live_client(), start="2026-12-16", end="2026-12-18")

    assert count == 3
    rows = db_session.execute(select(Sleep).order_by(Sleep.date)).scalars().all()
    assert [r.date.isoformat() for r in rows] == ["2026-12-16", "2026-12-17", "2026-12-18"]
    assert all(r.sleep_score is not None and r.hrv_avg is not None for r in rows)


def test_window_is_requested_in_31_day_chunks(db_session, monkeypatch):
    monkeypatch.setattr(sleep_mod.time, "sleep", lambda s: None)
    client = FakeClient()

    sync_sleep_window(db_session, client, "2026-01-01", "2026-03-01")

    sleep_calls = [(s, e) for kind, s, e in client.calls if kind == "sleep"]
    assert sleep_calls == [("2026-01-01", "2026-01-31"), ("2026-02-01", "2026-03-01")]


def test_nights_without_sleep_are_skipped(db_session, monkeypatch):
    monkeypatch.setattr(sleep_mod.time, "sleep", lambda s: None)
    empty = {"calendarDate": "2026-12-02", "sleepTimeSeconds": None}
    client = FakeClient({"2026-12-01": _night("2026-12-01"), "2026-12-02": empty})

    assert sync_sleep_window(db_session, client, "2026-12-01", "2026-12-02") == 1


def test_a_failing_chunk_does_not_abort_the_others(db_session, monkeypatch):
    monkeypatch.setattr(sleep_mod.time, "sleep", lambda s: None)
    client = FakeClient(
        {"2026-01-05": _night("2026-01-05"), "2026-02-05": _night("2026-02-05")},
        fail_ranges={("2026-01-01", "2026-01-31")},
    )

    count = sync_sleep_window(db_session, client, "2026-01-01", "2026-02-28")

    assert count == 1
    assert db_session.get(Sleep, date(2026, 2, 5)) is not None


def test_a_malformed_night_does_not_lose_the_others(db_session, monkeypatch):
    monkeypatch.setattr(sleep_mod.time, "sleep", lambda s: None)
    bad = {"calendarDate": "2026-12-02", "sleepTimeSeconds": 1, "sleepScores": "not a dict"}
    client = FakeClient({"2026-12-01": _night("2026-12-01"), "2026-12-02": bad, "2026-12-03": _night("2026-12-03")})

    assert sync_sleep_window(db_session, client, "2026-12-01", "2026-12-03") == 2


def test_resync_updates_in_place_and_keeps_historical_readiness(db_session, monkeypatch):
    """Readiness/status came from the old SSO sync; re-syncing that night
    through the Personal API must update the sleep fields and keep them."""
    monkeypatch.setattr(sleep_mod.time, "sleep", lambda s: None)
    db_session.add(Sleep(date=date(2026, 7, 1), sleep_score=50, training_readiness=72,
                         training_status="PRODUCTIVE_1", raw="{}"))
    db_session.commit()

    sync_sleep_window(db_session, FakeClient({"2026-07-01": _night("2026-07-01", score=88)}), "2026-07-01", "2026-07-01")

    db_session.expire_all()
    row = db_session.get(Sleep, date(2026, 7, 1))
    assert row.sleep_score == 88
    assert (row.training_readiness, row.training_status) == (72, "PRODUCTIVE_1")


def _null_array_day(cdate):
    """What the API returns for older days: the array is there, the levels are null."""
    return {
        "date": cdate,
        "bodyBatteryValueDescriptorDTOList": [
            {"bodyBatteryValueDescriptorIndex": 0, "bodyBatteryValueDescriptorKey": "timestamp"},
            {"bodyBatteryValueDescriptorIndex": 1, "bodyBatteryValueDescriptorKey": "bodyBatteryLevel"},
        ],
        "bodyBatteryValuesArray": [[1, None], [2, None]],
    }


def test_body_battery_falls_back_to_the_stored_daily_summary(db_session, monkeypatch):
    from app.models import DailyHealth

    monkeypatch.setattr(sleep_mod.time, "sleep", lambda s: None)
    db_session.add(DailyHealth(date=date(2026, 7, 1), raw=json.dumps(
        {"summary": {"bodyBatteryHighestValue": 91, "bodyBatteryLowestValue": 12}})))
    db_session.commit()
    client = FakeClient({"2026-07-01": _night("2026-07-01")}, body_battery={"2026-07-01": _null_array_day("2026-07-01")})

    sync_sleep_window(db_session, client, "2026-07-01", "2026-07-01")

    row = db_session.get(Sleep, date(2026, 7, 1))
    assert (row.body_battery_high, row.body_battery_low) == (91, 12)


def test_resync_without_body_battery_keeps_the_stored_values(db_session, monkeypatch):
    monkeypatch.setattr(sleep_mod.time, "sleep", lambda s: None)
    db_session.add(Sleep(date=date(2026, 3, 1), body_battery_high=80, body_battery_low=20, raw="{}"))
    db_session.commit()
    client = FakeClient({"2026-03-01": _night("2026-03-01")}, body_battery={"2026-03-01": _null_array_day("2026-03-01")})

    sync_sleep_window(db_session, client, "2026-03-01", "2026-03-01")

    db_session.expire_all()
    row = db_session.get(Sleep, date(2026, 3, 1))
    assert (row.body_battery_high, row.body_battery_low) == (80, 20)
