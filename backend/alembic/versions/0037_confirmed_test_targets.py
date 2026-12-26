"""Record the apps and websites that their owner confirmed as test systems."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0037_confirmed_test_targets"
down_revision = "0036_audit_log_lookup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "confirmed_test_targets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("target_key", sa.String(300), nullable=False),
        sa.Column(
            "confirmed_by_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("project_id", "target_key", name="uq_confirmed_test_targets_project_target"),
    )


def downgrade() -> None:
    op.drop_table("confirmed_test_targets")
