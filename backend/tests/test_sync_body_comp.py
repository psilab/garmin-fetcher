"""Body-composition sync: Personal API ``weight_range`` -> BodyComposition rows,
keyed on the weigh-in's measurement time (the Personal API has no samplePk)."""

import copy
import json
from datetime import date

from sqlalchemy import select

from app.models import BodyComposition
from app.sync.body_composition import (
    backfill_body_composition,
    map_body_comp_to_row,
    sync_body_composition_window,
)
from tests.conftest import load_fixture


class FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def weight_range(self, start, end):
        self.calls.append((start, end))
        return self.payload


def _live_entries():
    return [e for d in load_fixture("personal_weight_range")["dailyWeightSummaries"] for e in d["allWeightMetrics"]]


def test_map_body_comp_to_row_maps_live_entry():
    entry = _live_entries()[0]

    row = map_body_comp_to_row(entry)

    assert row["measured_at_ms"] == entry["date"]
    assert row["date"] == date.fromisoformat(entry["calendarDate"])
    assert row["weight_g"] == entry["weight"]
    assert row["body_fat_pct"] == entry["bodyFat"]
    assert json.loads(row["raw"]) == entry


def test_sync_window_inserts_every_live_weigh_in(db_session):
    payload = load_fixture("personal_weight_range")

    count = sync_body_composition_window(db_session, FakeClient(payload), "2026-06-20", "2026-12-19", throttle=0)

    assert count == len(_live_entries())
    stored = db_session.execute(select(BodyComposition)).scalars().all()
    assert {r.measured_at_ms for r in stored} == {e["date"] for e in _live_entries()}


def test_long_spans_are_requested_one_year_at_a_time(db_session):
    client = FakeClient({})

    backfill_body_composition(db_session, client, start="2024-01-01", end="2026-06-30")

    assert client.calls == [
        ("2024-01-01", "2024-12-30"),
        ("2024-12-31", "2025-12-30"),
        ("2025-12-31", "2026-06-30"),
    ]


def test_corrected_weigh_in_updates_the_same_row(db_session):
    payload = load_fixture("personal_weight_range")
    sync_body_composition_window(db_session, FakeClient(payload), "2026-06-20", "2026-12-19", throttle=0)
    corrected = copy.deepcopy(payload)
    corrected["dailyWeightSummaries"][0]["allWeightMetrics"][0]["weight"] = 70000.0

    sync_body_composition_window(db_session, FakeClient(corrected), "2026-06-20", "2026-12-19", throttle=0)

    first = _live_entries()[0]
    assert db_session.get(BodyComposition, first["date"]).weight_g == 70000.0
    assert len(db_session.execute(select(BodyComposition)).scalars().all()) == len(_live_entries())


def test_span_without_weigh_ins_produces_no_rows(db_session):
    assert sync_body_composition_window(db_session, FakeClient({"dailyWeightSummaries": []}), "2026-01-01", "2026-01-31", throttle=0) == 0
    assert sync_body_composition_window(db_session, FakeClient(None), "2026-01-01", "2026-01-31", throttle=0) == 0


def test_malformed_entries_are_skipped(db_session):
    good = _live_entries()[0]
    payload = {"dailyWeightSummaries": [{"allWeightMetrics": [
        {"calendarDate": "2026-10-06", "weight": 1.0},  # no measurement time
        "not a dict",
        good,
    ]}]}

    assert sync_body_composition_window(db_session, FakeClient(payload), "2026-10-01", "2026-10-31", throttle=0) == 1
