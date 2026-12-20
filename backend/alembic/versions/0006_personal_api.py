"""schema for the Garmin Personal API migration

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-20

What this does to the existing rows:
- ``workouts.training_load``: new column, filled from each stored payload's
  ``activityTrainingLoad``. It is the input of the computed acute load.
- ``workout_exercises``: new table, filled from each stored payload's
  ``summarizedExerciseSets`` (per-exercise strength totals).
- ``body_composition``: re-keyed from ``sample_pk`` (Garmin's ``samplePk``,
  absent from the Personal API) to ``measured_at_ms`` (the weigh-in's
  ``date`` field, epoch ms, present in both the old and the new payloads).
  This way re-synced weigh-ins update the same rows instead of duplicating them.

No network calls (Pitfall 4: ``alembic upgrade head`` runs on every start).
Only stored ``raw`` JSON is read.
"""

import json

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def _num(v, cast):
    if v is None:
        return None
    try:
        return cast(v)
    except (TypeError, ValueError):
        return None


def upgrade() -> None:
    bind = op.get_bind()

    op.add_column("workouts", sa.Column("training_load", sa.Float(), nullable=True))
    op.execute(
        "UPDATE workouts SET training_load = json_extract(raw, '$.activityTrainingLoad') "
        "WHERE json_valid(raw)"
    )

    exercises = op.create_table(
        "workout_exercises",
        sa.Column(
            "activity_id",
            sa.Integer(),
            sa.ForeignKey("workouts.activity_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("sub_category", sa.String(), nullable=True),
        sa.Column("sets", sa.Integer(), nullable=True),
        sa.Column("reps", sa.Integer(), nullable=True),
        sa.Column("max_weight_g", sa.Float(), nullable=True),
        sa.Column("volume_g", sa.Float(), nullable=True),
        sa.Column("duration_s", sa.Float(), nullable=True),
    )
    rows = []
    for activity_id, raw in bind.execute(sa.text("SELECT activity_id, raw FROM workouts")):
        try:
            sets = json.loads(raw).get("summarizedExerciseSets") or []
        except (TypeError, ValueError, AttributeError):
            continue
        for position, ex in enumerate(sets):
            if not isinstance(ex, dict) or not ex.get("category"):
                continue
            duration_ms = _num(ex.get("duration"), float)
            rows.append(
                {
                    "activity_id": activity_id,
                    "position": position,
                    "category": ex["category"],
                    "sub_category": ex.get("subCategory"),
                    "sets": _num(ex.get("sets"), int),
                    "reps": _num(ex.get("reps"), int),
                    "max_weight_g": _num(ex.get("maxWeight"), float),
                    "volume_g": _num(ex.get("volume"), float),
                    "duration_s": duration_ms / 1000 if duration_ms is not None else None,
                }
            )
    if rows:
        op.bulk_insert(exercises, rows)

    with op.batch_alter_table("body_composition") as batch:
        batch.alter_column("sample_pk", new_column_name="measured_at_ms")
    op.execute(
        "UPDATE body_composition SET measured_at_ms = "
        "COALESCE(CAST(json_extract(raw, '$.date') AS INTEGER), measured_at_ms) "
        "WHERE json_valid(raw)"
    )


def downgrade() -> None:
    # The original samplePk values are not restored: the column name comes
    # back but keeps the measurement-time keys.
    with op.batch_alter_table("body_composition") as batch:
        batch.alter_column("measured_at_ms", new_column_name="sample_pk")
    op.drop_table("workout_exercises")
    with op.batch_alter_table("workouts") as batch:
        batch.drop_column("training_load")
