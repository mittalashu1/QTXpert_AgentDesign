"""Give the runs copied into the run history the time they started."""
import json
from datetime import datetime

import sqlalchemy as sa
from alembic import op


revision = "0039_first_run_start_times"
down_revision = "0038_laptops_serve_all_projects"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Revision 0033 copied one result per analysis and dated it by the last
    # change to that analysis, so these runs were listed in the wrong order.
    # Only the copied runs have the ID of their analysis.
    bind = op.get_bind()
    copied = bind.execute(sa.text("""
        SELECT run.run_id, CAST(run.summary AS text) AS summary
        FROM autopilot_suite_iterations AS run
        JOIN autopilot_jobs AS job ON CAST(job.id AS varchar(36)) = run.run_id
    """)).all()
    for run_id, summary in copied:
        try:
            started_at = datetime.fromisoformat(json.loads(summary)["started_at"].replace("Z", "+00:00"))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        bind.execute(
            sa.text("UPDATE autopilot_suite_iterations SET started_at = :started_at WHERE run_id = :run_id"),
            {"started_at": started_at, "run_id": run_id},
        )


def downgrade() -> None:
    """The earlier dates were not start times, so there is nothing to restore."""
