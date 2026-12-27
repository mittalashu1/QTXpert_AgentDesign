"""Settings that tell the truth, and links that are read or refused."""
from sqlalchemy import select

from app.api.routes import requirements
from app.database.models.requirement import Requirement
from app.database.models.user import UserRole
from app.services.linked_page import LinkedPage, LinkedPageError
from tests.integration.test_access_control import people  # noqa: F401


async def test_the_ai_provider_is_reported_to_managers_only(client, people):  # noqa: F811
    _, lead = await people(UserRole.QA_LEAD)
    active = await client.get("/api/v1/settings/ai-provider", headers=lead)
    assert active.status_code == 200 and active.json()["provider"]

    _, engineer = await people(UserRole.QA_ENGINEER)
    refused = await client.get("/api/v1/settings/ai-provider", headers=engineer)
    assert refused.status_code == 403
    assert refused.json()["detail"] == "Your role cannot do this. It needs administrator or QA lead access."


async def test_an_unknown_time_zone_is_refused(client, people):  # noqa: F811
    _, headers = await people(UserRole.QA_ENGINEER)
    path = "/api/v1/settings/me/integration-preferences"
    assert (await client.put(path, headers=headers, json={"timezone": "Asia/Atlantis"})).status_code == 422
    saved = await client.put(path, headers=headers, json={"timezone": "Asia/Kolkata"})
    assert saved.status_code == 200 and saved.json()["timezone"] == "Asia/Kolkata"


async def test_a_link_is_stored_with_its_text_or_not_at_all(world, monkeypatch):
    async def read(url, kind):
        if "private" in url:
            raise LinkedPageError("This Jira issue asks for a sign-in.")
        return LinkedPage(title="QA-1 Limit", text="Daily limit 5000", url=url)

    monkeypatch.setattr(requirements, "read_linked_page", read)

    async def add(url):
        return await world.client.post("/api/v1/requirements/from-link", json={
            "project_id": str(world.project.id), "kind": "jira", "url": url,
        })

    refused = await add("https://team.example/private")
    assert refused.status_code == 422 and "sign-in" in refused.json()["detail"]
    created = await add("https://team.example/browse/QA-1")
    assert created.status_code == 201 and created.json()["source"] == "jira_live"
    async with world.sessions() as db:
        [stored] = (await db.scalars(select(Requirement).where(Requirement.project_id == world.project.id))).all()
    assert "Daily limit 5000" in stored.raw_content
