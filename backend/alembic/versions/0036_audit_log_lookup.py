"""Index the audit log for sign-in checks and for reading recent entries."""

from alembic import op


revision = "0036_audit_log_lookup"
down_revision = "0035_autopilot_setup_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_audit_logs_resource_created", "audit_logs", ["resource_type", "resource_id", "created_at"])
    op.create_index("ix_audit_logs_created", "audit_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_audit_logs_created", table_name="audit_logs")
    op.drop_index("ix_audit_logs_resource_created", table_name="audit_logs")
