"""Persist Autopilot run setup drafts and discovery activity."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0035_autopilot_setup_progress"
down_revision = "0034_autopilot_stop_requested"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("autopilot_jobs", sa.Column("activity_detail", sa.JSON(), nullable=True))
    op.create_table(
        "autopilot_setup_drafts",
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("target_key", sa.String(64), nullable=False),
        sa.Column("setup", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("project_id", "target_key"),
    )


def downgrade() -> None:
    op.drop_table("autopilot_setup_drafts")
    op.drop_column("autopilot_jobs", "activity_detail")
