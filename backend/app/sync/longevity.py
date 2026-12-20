"""Longevity markers -> LongevityMarker rows (VO2max, fitness age, training load).

Sources:
- ``vo2max``: Personal API ``max_metrics_range``. It is sparse, with entries only
  on days the watch recalculated VO2max. One call per year of span.
- ``fitness_age``: Personal API ``fitness_age(cdate)``, one call per day. It
  is only fetched for the most recent ``FITNESS_AGE_DAYS`` of a window, since
  the value drifts slowly and a multi-year per-day backfill is not worth
  thousands of calls. Older days keep whatever is already stored.
- ``training_load``: OUR acute load, the sum of ``workouts.training_load``
  (Garmin's per-activity ``activityTrainingLoad``) over the trailing
  ``ACUTE_WINDOW_DAYS`` days, including the day itself. The Personal API
  has no training-status endpoint, and Garmin does not publish its own
  acute-load formula. A plain 7-day sum is transparent and on the same scale.
  It is computed from the local workouts table, so the workouts domain must
  sync first (``sync/scheduler.py`` orders it so).
"""

import json
import time
from datetime import date, timedelta

from sqlalchemy import func, select

from app.garmin import chunked
from app.models import LongevityMarker, Workout
from app.sync.common import _daterange, _upsert

ACUTE_WINDOW_DAYS = 7
FITNESS_AGE_DAYS = 7
_DEFAULT_THROTTLE = 0.2


def _num_or_none(v, cast):
    """Degrade a malformed value to None instead of storing something that
    crashes get_trend's float array at read time (WR-01)."""
    if v is None:
        return None
    try:
        return cast(v)
    except (TypeError, ValueError):
        return None


def acute_load_series(session, start: date, end: date) -> dict[date, float]:
    """``{day: 7-day training-load sum}`` for every day in ``[start, end]`` on or
    after the first recorded workout. Days before the first workout get no
    entry, so no row of zeros is written for a period with no data."""
    first = session.execute(select(func.min(Workout.start_time))).scalar_one_or_none()
    if first is None:
        return {}
    start = max(start, first.date())
    if start > end:
        return {}

    since = start - timedelta(days=ACUTE_WINDOW_DAYS - 1)
    day_col = func.date(Workout.start_time)
    daily = {
        date.fromisoformat(d): (load or 0.0)
        for d, load in session.execute(
            select(day_col, func.sum(Workout.training_load))
            .where(day_col >= since.isoformat(), day_col <= end.isoformat())
            .group_by(day_col)
        )
    }
    return {
        d: float(sum(daily.get(d - timedelta(days=k), 0.0) for k in range(ACUTE_WINDOW_DAYS)))
        for d in _daterange(start, end)
    }


def map_longevity_to_row(
    cdate: str,
    max_metrics: dict | None = None,
    fitness_age: dict | None = None,
    training_load: float | None = None,
    fitness_age_fetched: bool = False,
) -> dict:
    """Build a ``LongevityMarker`` row dict for one day.

    ``max_metrics`` is the day's ``max_metrics_range`` entry (or None).
    ``fitness_age`` is the ``fitness_age`` payload. Its column is only included
    when ``fitness_age_fetched``, so a day outside the fetch range keeps its
    stored value. ``cdate`` is required (``ValueError`` otherwise), and
    malformed values degrade to None (WR-02).
    """
    if not cdate:
        raise ValueError("longevity row is missing required 'cdate'")
    generic = (max_metrics or {}).get("generic") or {}

    row = {
        "date": date.fromisoformat(cdate),
        "vo2max": _num_or_none(generic.get("vo2MaxValue"), float),
        "training_load": _num_or_none(training_load, float),
        "raw": json.dumps({"max_metrics": max_metrics, "fitness_age": fitness_age}, sort_keys=True),
    }
    if fitness_age_fetched:
        age = _num_or_none((fitness_age or {}).get("fitnessAge"), float)
        row["fitness_age"] = round(age) if age is not None else None
    return row


def _iter_longevity(session, client, start: str, end: str, throttle: float = _DEFAULT_THROTTLE) -> int:
    start_d, end_d = date.fromisoformat(start), date.fromisoformat(end)

    vo2 = {}
    for chunk_start, chunk_end in chunked(start_d, end_d, days=365):
        for entry in client.max_metrics_range(chunk_start.isoformat(), chunk_end.isoformat()):
            cdate = ((entry or {}).get("generic") or {}).get("calendarDate")
            if cdate:
                vo2[cdate] = entry
        time.sleep(throttle)

    ages = {}
    fitness_start = max(start_d, end_d - timedelta(days=FITNESS_AGE_DAYS - 1))
    for d in _daterange(fitness_start, end_d):
        try:
            ages[d.isoformat()] = client.fitness_age(d.isoformat())
        except Exception as exc:  # noqa: BLE001 - one bad day must not drop the rest
            print(f"[sync:longevity] fitness age {d}: {type(exc).__name__}: {exc}")
        finally:
            time.sleep(throttle)

    loads = acute_load_series(session, start_d, end_d)

    count = 0
    for d in _daterange(start_d, end_d):
        cdate = d.isoformat()
        row = map_longevity_to_row(
            cdate,
            max_metrics=vo2.get(cdate),
            fitness_age=ages.get(cdate),
            training_load=loads.get(d),
            fitness_age_fetched=cdate in ages,
        )
        if row["vo2max"] is None and row["training_load"] is None and row.get("fitness_age") is None:
            continue
        _upsert(session, LongevityMarker, row, key="date")
        count += 1

    session.commit()
    return count


def backfill_longevity(session, client, start: str = "2015-01-01", end: str | None = None) -> int:
    """Full-history backfill: VO2max for the whole span, fitness age for the
    last ``FITNESS_AGE_DAYS`` days, and acute load recomputed for every day."""
    return _iter_longevity(session, client, start, end or date.today().isoformat())


def sync_longevity_window(session, client, start: str, end: str) -> int:
    """Incremental sync over the scheduler's ``[start, end]`` window."""
    return _iter_longevity(session, client, start, end)
