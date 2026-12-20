"""Garmin weigh-ins -> BodyComposition row mapping and idempotent sync.

EVENT-grained (not per-day): rows exist only where weigh-ins exist. Uses the
Personal API RANGE call ``weight_range(start, end)``, which returns a whole span
in ONE call (it accepted 366 days live).

Natural key: the Personal API drops the old ``samplePk``, so each event is
keyed on its measurement time ``date`` (epoch milliseconds). The old SSO
payloads carried the same field, and migration 0006 re-keyed the rows already
stored. See ``tests/fixtures/personal_weight_range.json``.
"""

import json
import time
from datetime import date

from app.garmin import chunked
from app.models import BodyComposition
from app.sync.common import _upsert

_DEFAULT_THROTTLE = 0.2


def map_body_comp_to_row(entry: dict) -> dict:
    """Map a single weigh-in event (one item from ``allWeightMetrics``) onto
    a ``BodyComposition`` row dict.

    ``date`` (the measurement time in epoch ms -> the ``measured_at_ms`` PK) and
    ``calendarDate`` (-> the non-PK ``date`` column) are the two fields a row
    cannot exist without -- missing/unparseable raises ``ValueError`` so the
    caller can skip *that* weigh-in without aborting the whole sync (mirrors
    ``map_activity_to_row``'s CR-01/CR-02 lesson). ``weight``/``bodyFat``
    degrade to ``None`` when absent (T-02-1x). ``raw`` is always preserved as
    ``json.dumps(entry, sort_keys=True)`` (DATA-07/D-06).
    """
    measured_at_ms = entry.get("date")
    if measured_at_ms is None:
        raise ValueError("weigh-in entry is missing required 'date' (epoch ms)")

    calendar_date = entry.get("calendarDate")
    if not calendar_date:
        raise ValueError("weigh-in entry is missing required 'calendarDate'")
    # date.fromisoformat raises ValueError on a malformed value -- surfaced
    # to the caller, who skips this one entry.
    row_date = date.fromisoformat(calendar_date)

    weight = entry.get("weight")
    body_fat = entry.get("bodyFat")

    return {
        "measured_at_ms": int(measured_at_ms),
        "date": row_date,
        "weight_g": float(weight) if weight is not None else None,
        "body_fat_pct": float(body_fat) if body_fat is not None else None,
        "raw": json.dumps(entry, sort_keys=True),
    }


def _iter_weigh_in_entries(payload: dict):
    """Flatten a ``weight_range`` payload's ``dailyWeightSummaries`` ->
    ``allWeightMetrics`` structure into individual weigh-in event dicts.

    Missing/empty keys degrade to zero entries (D-04 -- weigh-ins are sparse,
    a span with none is not an error) rather than raising.
    """
    payload = payload or {}
    for day in payload.get("dailyWeightSummaries") or []:
        yield from (day.get("allWeightMetrics") or [])


def sync_body_composition_window(
    session, client, start: str, end: str, throttle: float = _DEFAULT_THROTTLE
) -> int:
    """Sync a ``[start, end]`` window with one ``weight_range`` call per year of span.

    Per-entry isolation: one malformed weigh-in is skipped and logged, never
    aborting the whole run (CR-01/CR-02 lesson). A span with zero weigh-ins
    produces zero rows without raising (D-04). Re-syncing a window with a
    corrected weigh-in updates the existing event row in place (self-heal --
    upsert is keyed on ``measured_at_ms``, never the calendar ``date``).
    """
    entries = []
    for chunk_start, chunk_end in chunked(date.fromisoformat(start), date.fromisoformat(end), days=365):
        try:
            entries.extend(_iter_weigh_in_entries(client.weight_range(chunk_start.isoformat(), chunk_end.isoformat())))
        finally:
            time.sleep(throttle)

    count = 0
    skipped = 0
    for entry in entries:
        try:
            row = map_body_comp_to_row(entry)
        except Exception as exc:  # untrusted Garmin JSON: isolate the entry, never abort the run (CR-01)
            # Broad on purpose (mirrors sleep/daily_health): a non-dict entry
            # raises AttributeError on ``entry.get``, which a narrow
            # (KeyError, ValueError, TypeError) tuple would let escape and
            # abort the whole run. KeyboardInterrupt/SystemExit are
            # BaseException, so they still propagate.
            skipped += 1
            ts = entry.get("date") if isinstance(entry, dict) else None
            print(f"[sync:body_composition] skipped weigh-in {ts!r}: {type(exc).__name__}: {exc}")
            continue
        _upsert(session, BodyComposition, row, key="measured_at_ms")
        count += 1

    session.commit()
    if skipped:
        print(
            f"[sync:body_composition] window complete: {count} upserted, {skipped} skipped"
        )
    return count


def backfill_body_composition(
    session, client, start: str = "2015-01-01", end: str | None = None
) -> int:
    """Full-history backfill: one range call spanning ``start``..today
    (or ``end``), upserting every weigh-in event found."""
    return sync_body_composition_window(
        session, client, start, end or date.today().isoformat()
    )
