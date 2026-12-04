"""Persist the active Autopilot suite run and its progress."""

from alembic import op
import sqlalchemy as sa


revision = "0032_autopilot_suite_run"
down_revision = "0031_authored_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("autopilot_jobs", sa.Column("suite_run", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("autopilot_jobs", "suite_run")
