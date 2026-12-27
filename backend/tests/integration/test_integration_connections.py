"""Integration connections against the real database column types."""
from datetime import datetime

from app.database.models.user import UserRole
from tests.integration.test_access_control import people  # noqa: F401


async def test_validating_a_connection_records_when_it_was_checked(client, people):  # noqa: F811
    _, headers = await people(UserRole.ADMIN)
    created = await client.post(
        "/api/v1/settings/integrations", headers=headers, json={"provider": "jira", "name": "Jira"},
    )
    assert created.status_code == 201, created.text

    checked = await client.post(f"/api/v1/settings/integrations/{created.json()['id']}/test", headers=headers)
    assert checked.status_code == 200, checked.text

    [connection] = (await client.get("/api/v1/settings/integrations", headers=headers)).json()
    assert datetime.fromisoformat(connection["last_tested_at"]).tzinfo is not None
