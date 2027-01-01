"""Jira gets one issue for each defect, and its token goes nowhere else."""
import base64
import json

import httpx
import pytest
from sqlalchemy import select

from app.database.models.execution import ExecutionResult, ResultStatus
from app.database.models.integration import IntegrationConnection
from app.database.models.user import User, UserRole
from app.services import jira_connection as jira

FORM = {"site": "shop.atlassian.net", "email": "lead@example.com", "api_token": "jira-token-1", "project_key": "qa"}


class Jira:
    def __init__(self):
        self.requests, self.issues, self.refused, self.may_create, self.lost_answer = [], [], False, True, False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if self.refused:
            return httpx.Response(401, json={})
        if path.endswith("/project/QA"):
            return httpx.Response(200, json={"key": "QA", "name": "Shop quality"})
        if "/project/" in path:
            return httpx.Response(404, json={"errorMessages": ["No project"]})
        if path.endswith("/mypermissions"):
            return httpx.Response(200, json={"permissions": {"CREATE_ISSUES": {"havePermission": self.may_create}}})
        if path.endswith("/issuetypes"):
            return httpx.Response(200, json={"issueTypes": [
                {"id": "1", "name": "Task"}, {"id": "2", "name": "Sub-bug", "subtask": True}, {"id": "3", "name": "Bug"},
            ]})
        if path.endswith("/search/jql"):
            label = request.url.params["jql"].split('labels = "')[1].rstrip('"')
            found = [issue for issue in self.issues if label in issue["labels"]]
            return httpx.Response(200, json={"issues": [{"key": "QA-7"}] if found else []})
        if path.endswith("/issue"):
            fields = json.loads(request.content)["fields"]
            if "priority" in fields:
                return httpx.Response(400, json={"errors": {"priority": "Field 'priority' cannot be set."}})
            self.issues.append(fields)
            if self.lost_answer:
                raise httpx.ReadTimeout("lost")
            return httpx.Response(201, json={"key": "QA-7"})
        return httpx.Response(200, json={"accountId": "a"})


@pytest.fixture
def site(monkeypatch):
    fake, real = Jira(), httpx.AsyncClient
    monkeypatch.setattr(jira.httpx, "AsyncClient", lambda **options: real(transport=httpx.MockTransport(fake), **options))
    return fake


@pytest.fixture
async def lead(world):
    async with world.sessions() as db:
        (await db.get(User, world.user.id)).role = UserRole.QA_LEAD
        await db.commit()
    return world


async def _defect(world) -> str:
    run_id, _ = await world.add_run()
    async with world.sessions() as db:
        row = (await db.scalars(select(ExecutionResult).where(ExecutionResult.execution_run_id == run_id))).first()
        row.status, result = ResultStatus.FAILED, row.id
        await db.commit()
    answer = await world.client.post(f"/api/v1/execution-results/{result}/defects", json={
        "title": "Basket is empty", "description": "Add a book.\n\nThe basket stays empty.", "severity": "critical",
    })
    assert answer.status_code == 201, answer.text
    return answer.json()["id"]


async def test_a_defect_becomes_one_jira_issue(lead, site):
    saved = await lead.client.put("/api/v1/settings/jira", json=FORM)
    assert saved.status_code == 200, saved.text
    assert saved.json() | {"checked_at": None} == {
        "connected": True, "saved": True, "site": "https://shop.atlassian.net", "email": "lead@example.com",
        "project_key": "QA", "project_name": "Shop quality", "problem": None, "checked_at": None,
    }
    assert not site.issues, "Checking the connection must create nothing"
    async with lead.sessions() as db:
        connection = await db.scalar(select(IntegrationConnection).where(IntegrationConnection.owner_id == lead.user.id))
        assert "jira-token-1" not in json.dumps([connection.encrypted_secret, connection.metadata_json, connection.secret_ref])

    defect = await _defect(lead)
    first = await lead.client.post(f"/api/v1/defects/{defect}/jira")
    again = await lead.client.post(f"/api/v1/defects/{defect}/jira")

    assert first.status_code == again.status_code == 200, first.text
    assert first.json()["external_issue_url"] == "https://shop.atlassian.net/browse/QA-7"
    assert again.json()["external_issue_key"] == "QA-7"
    assert len(site.issues) == 1
    issue = site.issues[0]
    assert issue["project"] == {"key": "QA"} and issue["issuetype"] == {"id": "3"} and issue["summary"] == "Basket is empty"
    assert {request.url.host for request in site.requests} == {"shop.atlassian.net"}
    assert site.requests[0].headers["Authorization"] == "Basic " + base64.b64encode(b"lead@example.com:jira-token-1").decode()


async def test_a_lost_answer_does_not_make_a_second_issue(lead, site):
    await lead.client.put("/api/v1/settings/jira", json=FORM)
    defect = await _defect(lead)
    site.lost_answer = True
    lost = await lead.client.post(f"/api/v1/defects/{defect}/jira")
    site.lost_answer = False
    retried = await lead.client.post(f"/api/v1/defects/{defect}/jira")

    assert lost.status_code == 409 and "did not answer in time" in lost.json()["detail"]
    assert retried.json()["external_issue_key"] == "QA-7" and len(site.issues) == 1


@pytest.mark.parametrize("address", [
    "http://shop.atlassian.net", "https://169.254.169.254", "https://shop.atlassian.net.evil.test",
    "https://user@shop.atlassian.net", "https://shop.atlassian.net:8443", "localhost",
])
async def test_the_token_goes_only_to_jira_cloud(lead, site, address):
    answer = await lead.client.put("/api/v1/settings/jira", json={**FORM, "site": address})
    assert answer.status_code == 422 and not site.requests


async def test_a_saved_token_is_not_used_for_another_site(lead, site):
    await lead.client.put("/api/v1/settings/jira", json=FORM)
    count = len(site.requests)
    other = await lead.client.put("/api/v1/settings/jira", json={**FORM, "site": "other.atlassian.net", "api_token": ""})
    assert other.status_code == 422 and len(site.requests) == count
    same = await lead.client.put("/api/v1/settings/jira", json={**FORM, "project_key": "NOPE", "api_token": ""})
    assert same.json()["problem"] == "This Jira account cannot see the project NOPE. Check its key."


async def test_problems_are_explained(lead, site):
    site.refused = True
    refused = (await lead.client.put("/api/v1/settings/jira", json=FORM)).json()
    assert not refused["connected"] and refused["saved"] and "did not accept the email and API token" in refused["problem"]
    site.refused, site.may_create = False, False
    assert "may not create issues" in (await lead.client.post("/api/v1/settings/jira/test")).json()["problem"]

    assert (await lead.client.delete("/api/v1/settings/jira")).status_code == 204
    assert (await lead.client.get("/api/v1/settings/jira")).json()["saved"] is False
    defect = await _defect(lead)
    unsent = await lead.client.post(f"/api/v1/defects/{defect}/jira")
    assert unsent.status_code == 409 and "Jira is not connected" in unsent.json()["detail"]


async def test_only_a_lead_or_an_administrator_connects_jira(world, site):
    assert (await world.client.put("/api/v1/settings/jira", json=FORM)).status_code == 403
    assert not site.requests
