"""Keep the encrypted token of a connection, so that defects can be sent to Jira."""
import sqlalchemy as sa
from alembic import op


revision = "0041_jira_connection_token"
down_revision = "0040_test_set_versions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("integration_connections", sa.Column("encrypted_secret", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("integration_connections", "encrypted_secret")
