"""Let one connected laptop serve every project its owner has."""
import sqlalchemy as sa
from alembic import op


revision = "0038_laptops_serve_all_projects"
down_revision = "0037_confirmed_test_targets"
branch_labels = None
depends_on = None

FOREIGN_KEY = "local_device_runners_project_id_fkey"


def upgrade() -> None:
    # The project a laptop was first connected from no longer limits it, so
    # deleting that project must not disconnect the laptop either.
    op.alter_column("local_device_runners", "project_id", nullable=True)
    op.drop_constraint(FOREIGN_KEY, "local_device_runners", type_="foreignkey")
    op.create_foreign_key(
        FOREIGN_KEY, "local_device_runners", "projects", ["project_id"], ["id"], ondelete="SET NULL",
    )


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM local_device_runners WHERE project_id IS NULL"))
    op.drop_constraint(FOREIGN_KEY, "local_device_runners", type_="foreignkey")
    op.create_foreign_key(
        FOREIGN_KEY, "local_device_runners", "projects", ["project_id"], ["id"], ondelete="CASCADE",
    )
    op.alter_column("local_device_runners", "project_id", nullable=False)
