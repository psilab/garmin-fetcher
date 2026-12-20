"""Garmin sleep & recovery -> Sleep row mapping and idempotent sync.

Personal API source: three RANGE calls per chunk of up to 31 days
(``sleep_range``, ``hrv_range``, ``body_battery_range``), joined on the
calendar date. The old SSO client needed five calls per day.

Columns no longer filled:
- ``training_readiness`` and ``training_status`` are not exposed by the
  Personal API (both endpoints 404). Rows synced before the migration keep
  their values. New rows leave them NULL. The upsert never touches them,
  so re-syncing an old day does not wipe what is stored.

Field names are the exact keys in the live payloads pinned by
``tests/fixtures/personal_sleep_range.json``, ``personal_hrv_range.json`` and
``personal_body_battery_range.json``.
"""

import json
import time
from datetime import date

from app.garmin import chunked
from sqlalchemy import func, select

from app.models import DailyHealth, Sleep
from app.sync.common import history_start, _upsert

_DEFAULT_THROTTLE = 0.3


def _body_battery_high_low(entry) -> tuple[int | None, int | None]:
    """Derive (high, low) body-battery levels from one day's report.

    ``bodyBatteryValuesArray`` rows are ``[timestamp, level]``, and the column
    order is named by ``bodyBatteryValueDescriptorDTOList``. Defensive: an
    empty or malformed entry degrades to ``(None, None)``.
    """
    if not isinstance(entry, dict):
        return None, None

    values_array = entry.get("bodyBatteryValuesArray") or []
    descriptor = entry.get("bodyBatteryValueDescriptorDTOList") or []

    level_idx = 1
    for d in descriptor:
        if d.get("bodyBatteryValueDescriptorKey") == "bodyBatteryLevel":
            level_idx = d.get("bodyBatteryValueDescriptorIndex", level_idx)
            break

    levels = [
        row[level_idx]
        for row in values_array
        if isinstance(row, list) and len(row) > level_idx and row[level_idx] is not None
    ]
    if not levels:
        return None, None
    return max(levels), min(levels)


def map_sleep_to_row(
    sleep: dict,
    cdate: str,
    hrv: dict | None = None,
    body_battery: dict | None = None,
    day_high_low: tuple | None = None,
) -> dict:
    """Map one night's Personal API payloads onto a ``Sleep`` row dict.

    ``sleep`` is one item of ``sleep_range``, ``hrv`` the matching item of
    ``hrv_range`` and ``body_battery`` the matching day of
    ``body_battery_range``. ``cdate`` is required (``ValueError`` otherwise),
    and every other field degrades to ``None``. ``raw`` keeps all three
    payloads (DATA-07).

    Body battery: the intraday array carries levels only for recent months
    (older days come back as ``[ts, null]`` rows). Then ``day_high_low``, the
    day's high/low from the stored daily summary, is used instead. If neither
    has a value, the two columns are left out of the row, so a re-sync never
    wipes values an earlier sync stored.
    """
    if not cdate:
        raise ValueError("sleep row is missing required 'cdate'")
    row_date = date.fromisoformat(cdate)

    sleep = sleep or {}
    overall = (sleep.get("sleepScores") or {}).get("overall") or {}
    body_battery_high, body_battery_low = _body_battery_high_low(body_battery)
    if body_battery_high is None and day_high_low:
        body_battery_high, body_battery_low = day_high_low

    row = {
        "date": row_date,
        "sleep_score": overall.get("value"),
        "deep_s": sleep.get("deepSleepSeconds"),
        "light_s": sleep.get("lightSleepSeconds"),
        "rem_s": sleep.get("remSleepSeconds"),
        "awake_s": sleep.get("awakeSleepSeconds"),
        "hrv_avg": (hrv or {}).get("lastNightAvg"),
        "raw": json.dumps(
            {"sleep": sleep, "hrv": hrv, "body_battery": body_battery}, sort_keys=True
        ),
    }
    if body_battery_high is not None or body_battery_low is not None:
        row["body_battery_high"] = body_battery_high
        row["body_battery_low"] = body_battery_low
    return row


def _daily_body_battery(session, start: str, end: str) -> dict:
    """``{date: (high, low)}`` from the daily summaries already stored by the
    daily-health sync, which runs before sleep."""
    summary = DailyHealth.raw
    high = func.json_extract(summary, "$.summary.bodyBatteryHighestValue")
    low = func.json_extract(summary, "$.summary.bodyBatteryLowestValue")
    stmt = (
        select(DailyHealth.date, high, low)
        .where(DailyHealth.date >= date.fromisoformat(start), DailyHealth.date <= date.fromisoformat(end))
        .where(func.json_valid(summary))
    )
    return {d.isoformat(): (h, lo) for d, h, lo in session.execute(stmt) if h is not None}


def _by_date(items, key: str) -> dict:
    return {i.get(key): i for i in items or [] if isinstance(i, dict) and i.get(key)}


def _iter_sleep_chunks(session, client, start: str, end: str, throttle: float = _DEFAULT_THROTTLE) -> int:
    """Shared loop behind ``backfill_sleep`` and ``sync_sleep_window``.

    A chunk whose fetch fails is logged and skipped, and so is a night that
    fails to map. Neither aborts the run (CR-01). Nights without sleep data
    are skipped silently. Commits per chunk so a long backfill keeps its
    progress.
    """
    count = 0
    skipped = 0
    for chunk_start, chunk_end in chunked(date.fromisoformat(start), date.fromisoformat(end)):
        s, e = chunk_start.isoformat(), chunk_end.isoformat()
        try:
            nights = client.sleep_range(s, e)
            hrv = _by_date(client.hrv_range(s, e), "calendarDate")
            body_battery = _by_date(client.body_battery_range(s, e), "date")
            day_high_low = _daily_body_battery(session, s, e)
        except Exception as exc:  # noqa: BLE001 - isolate the chunk, never abort the run
            print(f"[sync:sleep] skipped {s}..{e}: {type(exc).__name__}: {exc}")
            skipped += 1
            continue
        finally:
            time.sleep(throttle)

        for night in nights:
            cdate = (night or {}).get("calendarDate")
            if not cdate or night.get("sleepTimeSeconds") is None:
                continue
            try:
                row = map_sleep_to_row(
                    night, cdate, hrv.get(cdate), body_battery.get(cdate), day_high_low.get(cdate)
                )
            except Exception as exc:  # noqa: BLE001 - untrusted Garmin JSON
                skipped += 1
                print(f"[sync:sleep] skipped {cdate}: {type(exc).__name__}: {exc}")
                continue
            _upsert(session, Sleep, row, key="date")
            count += 1
        session.commit()

    if skipped:
        print(f"[sync:sleep] window complete: {count} upserted, {skipped} skipped")
    return count


def backfill_sleep(session, client, start: str | None = None, end: str | None = None) -> int:
    """Full-history backfill from ``start`` (default: ``history_start``) to today."""
    start = start or history_start(session)
    return _iter_sleep_chunks(session, client, start, end or date.today().isoformat())


def sync_sleep_window(session, client, start: str, end: str) -> int:
    """Incremental sync over the scheduler's ``[start, end]`` window."""
    return _iter_sleep_chunks(session, client, start, end)
