"""Garmin all-day health -> DailyHealth row mapping and idempotent sync.

Personal API source: ONE flat per-day call, ``daily_summary(cdate)``. It
returns the same keys the old ``get_stats`` bundle did, including SpO2 and
waking respiration, so the separate SpO2/respiration getters are gone.
Both of those Personal API endpoints 404 anyway.

A day without data still answers 200, with every metric null. Such days are
skipped (see ``_has_data``).

Field names are the exact keys in the live payload pinned by
``tests/fixtures/personal_daily_summary.json``.
"""

import json
import time
from datetime import date

from app.models import DailyHealth
from app.sync.common import history_start, _daterange, _upsert

_DEFAULT_THROTTLE = 0.2

_DATA_KEYS = ("totalSteps", "restingHeartRate", "averageStressLevel", "averageSpo2")


def _has_data(summary) -> bool:
    return isinstance(summary, dict) and any(summary.get(k) is not None for k in _DATA_KEYS)


def _int_or_none(v):
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def map_daily_health_to_row(summary: dict, cdate: str) -> dict:
    """Map a per-day ``daily_summary`` payload onto a ``DailyHealth`` row dict.

    ``cdate`` is required (``ValueError`` otherwise), and every other field
    degrades to ``None``. A malformed SpO2 drops only that field, never the
    whole day (WR-02). ``raw`` keeps the full payload (DATA-07).
    """
    if not cdate:
        raise ValueError("daily health row is missing required 'cdate'")
    row_date = date.fromisoformat(cdate)

    summary = summary or {}

    return {
        "date": row_date,
        "total_steps": summary.get("totalSteps"),
        "resting_hr": summary.get("restingHeartRate"),
        "stress_avg": summary.get("averageStressLevel"),
        "spo2_avg": _int_or_none(summary.get("averageSpo2")),
        "respiration_avg": summary.get("avgWakingRespirationValue"),
        "intensity_minutes_moderate": summary.get("moderateIntensityMinutes"),
        "intensity_minutes_vigorous": summary.get("vigorousIntensityMinutes"),
        "raw": json.dumps({"summary": summary}, sort_keys=True),
    }


def _iter_daily_health_days(
    session, client, start: str, end: str, throttle: float = _DEFAULT_THROTTLE
) -> int:
    """Shared per-day loop behind ``backfill_daily_health`` and
    ``sync_daily_health_window``.

    A day that fails is logged and skipped and never aborts the run
    (CR-01). Days without data are skipped silently. Commits every 31 days so
    a long backfill keeps its progress.
    """
    count = 0
    skipped = 0
    for i, d in enumerate(_daterange(date.fromisoformat(start), date.fromisoformat(end)), 1):
        cdate = d.isoformat()
        try:
            summary = client.daily_summary(cdate)
            if not _has_data(summary):
                continue
            row = map_daily_health_to_row(summary, cdate)
        except Exception as exc:  # noqa: BLE001 - untrusted Garmin JSON: isolate the day
            skipped += 1
            print(f"[sync:daily_health] skipped {cdate}: {type(exc).__name__}: {exc}")
            continue
        finally:
            time.sleep(throttle)
            if i % 31 == 0:
                session.commit()

        _upsert(session, DailyHealth, row, key="date")
        count += 1

    session.commit()
    if skipped:
        print(f"[sync:daily_health] window complete: {count} upserted, {skipped} skipped")
    return count


def backfill_daily_health(session, client, start: str | None = None, end: str | None = None) -> int:
    """Full-history backfill from ``start`` (default: ``history_start``) to today."""
    start = start or history_start(session)
    return _iter_daily_health_days(session, client, start, end or date.today().isoformat())


def sync_daily_health_window(session, client, start: str, end: str) -> int:
    """Incremental sync over the scheduler's ``[start, end]`` window."""
    return _iter_daily_health_days(session, client, start, end)
