"""ORM models for the Garmin Fetcher SQLite store."""

from datetime import date as date_, datetime

from sqlalchemy import Date, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class Workout(Base):
    """A single synced Garmin activity.

    Keyed on Garmin's own ``activity_id`` (not an autoincrement surrogate)
    so repeated syncs can upsert idempotently. Typed summary columns are
    kept alongside the full raw JSON payload (DATA-07) so nothing is lost
    even if the typed-column mapping is imperfect or incomplete.
    """

    __tablename__ = "workouts"

    activity_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    activity_type: Mapped[str] = mapped_column(String, nullable=False)
    start_time: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    distance_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    average_hr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    calories: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Garmin's per-activity ``activityTrainingLoad``; source of the computed
    # acute load (``longevity_markers.training_load``).
    training_load: Mapped[float | None] = mapped_column(Float, nullable=True)
    raw: Mapped[str] = mapped_column(Text, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class WorkoutExercise(Base):
    """One exercise of a strength workout, from Garmin's
    ``summarizedExerciseSets``: totals per exercise, not per individual set.

    Replaced wholesale on every upsert of the parent workout
    (``sync/workouts.store_activity``), so edits in Garmin Connect win.
    Weights are in grams, like ``body_composition.weight_g``.
    """

    __tablename__ = "workout_exercises"

    activity_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workouts.activity_id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    category: Mapped[str] = mapped_column(String, nullable=False)
    sub_category: Mapped[str | None] = mapped_column(String, nullable=True)
    sets: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)


class Sleep(Base):
    """A single day's sleep / recovery summary.

    Keyed on the calendar ``date`` so repeated syncs upsert idempotently.
    The full raw JSON payload is kept (DATA-07) so nothing is lost.

    ``training_readiness`` / ``training_status`` come from the old SSO sync
    only: the Personal API does not expose them, so rows synced since then
    leave them NULL (see ``sync/sleep.py``).
    """

    __tablename__ = "sleep"

    date: Mapped[date_] = mapped_column(Date, primary_key=True)
    sleep_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deep_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    light_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    rem_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    awake_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    hrv_avg: Mapped[float | None] = mapped_column(Float, nullable=True)
    body_battery_high: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body_battery_low: Mapped[int | None] = mapped_column(Integer, nullable=True)
    training_readiness: Mapped[int | None] = mapped_column(Integer, nullable=True)
    training_status: Mapped[str | None] = mapped_column(String, nullable=True)
    raw: Mapped[str] = mapped_column(Text, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class DailyHealth(Base):
    """A single day's all-day health summary (Personal API ``daily_summary``).

    Keyed on the calendar ``date``. The full raw JSON payload is kept (DATA-07).
    """

    __tablename__ = "daily_health"

    date: Mapped[date_] = mapped_column(Date, primary_key=True)
    total_steps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resting_hr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stress_avg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    spo2_avg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    respiration_avg: Mapped[float | None] = mapped_column(Float, nullable=True)
    intensity_minutes_moderate: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    intensity_minutes_vigorous: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    raw: Mapped[str] = mapped_column(Text, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class LongevityMarker(Base):
    """A single day's longevity markers (VO2max, fitness age, training load).

    Keyed on the calendar ``date`` so repeated syncs upsert idempotently.
    ``vo2max`` and ``fitness_age`` come from Garmin. ``training_load`` is our
    own acute load: the 7-day sum of ``workouts.training_load``, computed in
    ``app/sync/longevity.py`` (the Personal API has no training-status
    endpoint).
    """

    __tablename__ = "longevity_markers"

    date: Mapped[date_] = mapped_column(Date, primary_key=True)
    vo2max: Mapped[float | None] = mapped_column(Float, nullable=True)
    fitness_age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    training_load: Mapped[float | None] = mapped_column(Float, nullable=True)
    raw: Mapped[str] = mapped_column(Text, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class BodyComposition(Base):
    """A single weigh-in event (body composition).

    Keyed on the measurement time ``measured_at_ms`` (Garmin's ``date`` field,
    epoch milliseconds) so repeated syncs upsert idempotently. The Personal API
    has no ``samplePk``, and migration 0006 re-keyed the older rows. The
    calendar ``date`` is a NON-PK NOT-NULL column used by the catch-up window
    and MCP filters. Full raw JSON payload is kept (DATA-07).
    """

    __tablename__ = "body_composition"

    measured_at_ms: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date_] = mapped_column(Date, nullable=False)
    weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    body_fat_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    raw: Mapped[str] = mapped_column(Text, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class JournalEntry(Base):
    """A free-text subjective journal entry (D-01).

    Unlike every other table in this module, this data originates in-app
    (typed by the user or written by an MCP tool), not from a Garmin sync --
    so there is deliberately NO ``raw`` column and no structured mood/severity
    enum, only a free-text ``body`` plus optional ``tags``.

    ``id`` is the FIRST autoincrement surrogate PK in this codebase (every
    prior table keys on a Garmin natural key or ``date``). It MUST stay a
    single-column ``INTEGER PRIMARY KEY`` -- SQLite's true ``rowid`` alias --
    because the ``journal_fts`` external-content FTS5 table (migration 0004)
    is wired via ``content_rowid='id'`` and depends on ``id`` always equalling
    the underlying SQLite rowid (RESEARCH.md Pitfall 3).

    ``occurred_at`` (start) plus optional ``end_date`` (D-02) let an entry
    represent either a point in time or an open-ended span so the coach can
    correlate it against other domains by date.
    """

    __tablename__ = "journal_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    occurred_at: Mapped[date_] = mapped_column(Date, nullable=False)
    end_date: Mapped[date_ | None] = mapped_column(Date, nullable=True)
    tags: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class Goal(Base):
    """A user-set longevity/fitness goal (COACH-06), managed by the coach.

    Unlike `JournalEntry` (append-only, never mutated after creation), `Goal`
    is mutable structured state -- `update_goal` patches fields on an
    existing row in place. There is no `goals_fts` table, so no FTS5
    rowid-equality constraint applies to `id` the way it does for
    `JournalEntry` (RESEARCH.md Pitfall 3 does not apply here).
    """

    __tablename__ = "goals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    target_metric: Mapped[str | None] = mapped_column(String, nullable=True)
    target_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
