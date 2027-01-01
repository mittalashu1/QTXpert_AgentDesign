"""Keep every version of the cases that Autopilot hands to Test Design."""
import sqlalchemy as sa
from alembic import op


revision = "0040_test_set_versions"
down_revision = "0039_first_run_start_times"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("generation_runs", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("generation_runs", sa.Column("source_signature", sa.String(64), nullable=True))
    op.add_column(
        "generation_runs", sa.Column("is_superseded", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("generation_runs", "is_superseded")
    op.drop_column("generation_runs", "source_signature")
    op.drop_column("generation_runs", "version")
