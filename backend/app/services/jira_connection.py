"""Send defects to the Jira Cloud site of the person who connected it.

The address is limited to Jira Cloud. Otherwise a saved address could make this
server send requests, with a token, to any host inside its own network.
"""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.database.models.execution import Defect
from app.database.models.integration import IntegrationConnection
from app.services.autopilot_input_store import _fernet

_TIMEOUT = httpx.Timeout(20, connect=10)
_PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]{1,19}")
_JIRA_PRIORITY = {"blocker": "Highest", "critical": "High", "major": "Medium", "minor": "Low", "trivial": "Lowest"}


class JiraError(RuntimeError):
    """A plain message for the person who uses the connection."""


def jira_site(address: str) -> str:
    """Return the root of a Jira Cloud site, or explain what is wrong with the address."""
    value = address.strip()
    parsed = urlparse(value if "://" in value else f"https://{value}")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not re.fullmatch(r"[a-z0-9-]+\.atlassian\.net", host) or parsed.username or parsed.port:
        raise JiraError("Enter the address of your Jira Cloud site, such as https://your-company.atlassian.net.")
    return f"https://{host}"


def jira_project_key(value: str) -> str:
    key = value.strip().upper()
    if not _PROJECT_KEY.fullmatch(key):
        raise JiraError("Enter the key of the Jira project, such as QA. It is the part before the number in QA-123.")
    return key


@dataclass
class JiraAccount:
    site: str
    email: str
    token: str
    project_key: str

    def client(self) -> httpx.AsyncClient:
        credentials = base64.b64encode(f"{self.email}:{self.token}".encode()).decode()
        return httpx.AsyncClient(
            base_url=self.site, timeout=_TIMEOUT, follow_redirects=False,
            headers={"Authorization": f"Basic {credentials}", "Accept": "application/json"},
        )


def encrypt_token(settings: Settings, token: str) -> str:
    return _fernet(settings).encrypt(token.encode("utf-8")).decode("ascii")


async def jira_connection(db: AsyncSession, owner_id: Any) -> Optional[IntegrationConnection]:
    return await db.scalar(
        select(IntegrationConnection)
        .where(IntegrationConnection.owner_id == owner_id, IntegrationConnection.provider == "jira")
        .order_by(IntegrationConnection.encrypted_secret.is_(None), IntegrationConnection.created_at)
        .limit(1)
    )


def account_from(connection: Optional[IntegrationConnection], settings: Settings) -> JiraAccount:
    if connection is None or not connection.encrypted_secret or not connection.enabled:
        raise JiraError("Jira is not connected. Connect it in Settings, Integrations.")
    try:
        token = _fernet(settings).decrypt(connection.encrypted_secret.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        raise JiraError("The saved Jira token can no longer be read. Connect Jira again in Settings, Integrations.") from None
    return JiraAccount(
        site=jira_site(connection.base_url or ""), email=str((connection.metadata_json or {}).get("account_email") or ""),
        token=token, project_key=connection.external_project or "",
    )


async def _call(client: httpx.AsyncClient, method: str, path: str, **options: Any) -> Any:
    try:
        response = await client.request(method, path, **options)
    except httpx.TimeoutException:
        raise JiraError("Jira did not answer in time. Try again in a moment.") from None
    except httpx.HTTPError:
        raise JiraError("QTXpert could not reach your Jira site. Check its address.") from None
    if response.status_code == 401:
        raise JiraError("Jira did not accept the email and API token. Check both, or create a new token.")
    if response.status_code == 429:
        raise JiraError("Jira is limiting requests at the moment. Try again in a minute.")
    if response.status_code >= 400 or response.is_redirect:
        raise JiraError(_refusal(response))
    try:
        return response.json() if response.content else {}
    except ValueError:
        raise JiraError("This address did not answer as a Jira site. Check it.") from None


def _refusal(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    said = [str(item) for item in body.get("errorMessages") or []]
    said += [f"{key}: {value}" for key, value in (body.get("errors") or {}).items()]
    return f"Jira answered: {' '.join(said)[:400]}" if said else f"Jira refused the request (HTTP {response.status_code})."


async def check_account(account: JiraAccount) -> str:
    """Prove that a defect can be created, without creating one. Returns the name of the project."""
    async with account.client() as client:
        await _call(client, "GET", "/rest/api/3/myself")
        try:
            project = await _call(client, "GET", f"/rest/api/3/project/{account.project_key}")
        except JiraError as error:
            if "accept the email" in str(error) or "limiting" in str(error):
                raise
            raise JiraError(f"This Jira account cannot see the project {account.project_key}. Check its key.") from None
        allowed = await _call(client, "GET", "/rest/api/3/mypermissions", params={
            "projectKey": account.project_key, "permissions": "CREATE_ISSUES",
        })
        if not ((allowed.get("permissions") or {}).get("CREATE_ISSUES") or {}).get("havePermission"):
            raise JiraError(f"This Jira account may not create issues in {account.project_key}. Ask your Jira administrator.")
        await _issue_type(client, account.project_key)
    return str(project.get("name") or account.project_key)


async def _issue_type(client: httpx.AsyncClient, project_key: str) -> str:
    """Use Bug where the project has it, then Task, then the first type that stands alone."""
    answer = await _call(client, "GET", f"/rest/api/3/issue/createmeta/{project_key}/issuetypes")
    types = [item for item in answer.get("issueTypes") or answer.get("values") or [] if not item.get("subtask")]
    for name in ("bug", "defect", "task"):
        for item in types:
            if str(item.get("name")).casefold() == name:
                return str(item["id"])
    if not types:
        raise JiraError(f"The Jira project {project_key} has no issue type that QTXpert can use.")
    return str(types[0]["id"])


def _document(text: str) -> dict[str, Any]:
    """Jira takes formatted text, not plain text. Each line becomes a paragraph."""
    return {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": line}]} if line.strip() else {"type": "paragraph", "content": []}
        for line in text.splitlines()[:300]
    ] or [{"type": "paragraph", "content": []}]}


async def create_issue(account: JiraAccount, defect: Defect) -> tuple[str, str]:
    """Create one issue for a defect. Returns its key and its address."""
    label = f"qtxpert-{defect.id.hex[:12]}"
    async with account.client() as client:
        # A lost answer must not lead to a second issue for the same defect.
        found = await _call(client, "GET", "/rest/api/3/search/jql", params={
            "jql": f'project = "{account.project_key}" AND labels = "{label}"', "maxResults": 1, "fields": "key",
        })
        issues = found.get("issues") or []
        if issues:
            key = str(issues[0]["key"])
            return key, f"{account.site}/browse/{key}"
        fields: dict[str, Any] = {
            "project": {"key": account.project_key},
            "issuetype": {"id": await _issue_type(client, account.project_key)},
            "summary": re.sub(r"\s+", " ", defect.title).strip()[:250],
            "description": _document(
                f"{defect.description}\n\nSeverity: {defect.severity}\nLogged in QTXpert as {defect.defect_key}"
            ),
            "labels": ["qtxpert", label],
        }
        priority = _JIRA_PRIORITY.get(defect.severity)
        try:
            created = await _call(client, "POST", "/rest/api/3/issue", json={
                "fields": {**fields, **({"priority": {"name": priority}} if priority else {})},
            })
        except JiraError as error:
            if "priority" not in str(error).casefold():
                raise
            # Many projects hide the priority or use names of their own.
            created = await _call(client, "POST", "/rest/api/3/issue", json={"fields": fields})
    key = str(created.get("key") or "")
    if not key:
        raise JiraError("Jira did not confirm the new issue. Look in Jira before you try again.")
    return key, f"{account.site}/browse/{key}"
