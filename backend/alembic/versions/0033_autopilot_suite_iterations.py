"""Retain Autopilot suite results and evidence across reruns."""

import sqlalchemy as sa
from alembic import op


revision = "0033_autopilot_suite_iterations"
down_revision = "0032_autopilot_suite_run"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "autopilot_suite_iterations",
        sa.Column("run_id", sa.String(length=36), primary_key=True),
        sa.Column("job_id", sa.String(length=36), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["autopilot_jobs.job_id"], ondelete="CASCADE"),
    )
    op.create_index(
        "ix_autopilot_suite_iterations_job_started", "autopilot_suite_iterations", ["job_id", "started_at"],
    )
    # Earlier reports retained a single suite snapshot. Preserve that result
    # and its repository asset references as the legacy history entry.
    op.execute("""
        INSERT INTO autopilot_suite_iterations (run_id, job_id, started_at, status, summary, result)
        SELECT CAST(id AS varchar(36)),
               job_id,
               updated_at,
               'completed',
               CAST(CAST(suite_execution AS jsonb) - 'tests' - 'target_url' - 'continuation_token' AS json),
               suite_execution
        FROM autopilot_jobs
        WHERE jsonb_typeof(CAST(suite_execution AS jsonb)) = 'object'
          AND suite_execution ->> 'provider' IS NOT NULL
    """)


def downgrade() -> None:
    op.drop_index("ix_autopilot_suite_iterations_job_started", table_name="autopilot_suite_iterations")
    op.drop_table("autopilot_suite_iterations")
