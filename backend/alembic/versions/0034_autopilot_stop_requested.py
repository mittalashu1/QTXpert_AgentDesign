"""Persist stop requests for active Autopilot operations."""

import sqlalchemy as sa
from alembic import op


revision = "0034_autopilot_stop_requested"
down_revision = "0033_autopilot_suite_iterations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "autopilot_jobs",
        sa.Column("stop_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("autopilot_jobs", "stop_requested")
