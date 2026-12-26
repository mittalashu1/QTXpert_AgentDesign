"""Sign-in throttling, the view-only role and the audit trail, against a real database."""
import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api import middleware
from app.auth.jwt import create_token
from app.auth.security import hash_password
from app.config import get_settings
from app.database.models.config_and_audit import AuditLog
from app.database.models.user import User, UserRole
from tests.integration.conftest import DATABASE_URL

PASSWORD = "Fixture-Password-1"
WRITE_ENTRY = middleware.AuditTrailMiddleware._write


@pytest.fixture
async def people(world, monkeypatch):
    sessions = async_sessionmaker(create_async_engine(DATABASE_URL, poolclass=NullPool), expire_on_commit=False)
    monkeypatch.setattr(middleware, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(middleware.AuditTrailMiddleware, "_write", staticmethod(WRITE_ENTRY))

    async def add(role):
        async with sessions() as db:
            user = User(
                email=f"{uuid4()}@example.com", full_name="Person", role=role, hashed_password=hash_password(PASSWORD),
            )
            db.add(user)
            await db.commit()
        return user, {"Authorization": f"Bearer {create_token(get_settings(), str(user.id), 'access', 0)}"}

    add.sessions = sessions
    return add


async def test_repeated_wrong_passwords_pause_the_account_and_are_recorded(client, people):
    user, _ = await people(UserRole.QA_ENGINEER)
    admin, admin_headers = await people(UserRole.ADMIN)

    async def sign_in(email, password):
        return await client.post("/api/v1/auth/login", json={"email": email, "password": password})

    # A correct password in between starts the count again.
    for _ in range(4):
        assert (await sign_in(user.email, "wrong-password")).status_code == 401
    assert (await sign_in(user.email, PASSWORD)).status_code == 200
    for _ in range(5):
        assert (await sign_in(user.email, "wrong-password")).status_code == 401
    paused = await sign_in(user.email, PASSWORD)
    assert paused.status_code == 429 and paused.headers["Retry-After"] == "900"
    # Other people are not affected, and an unknown account answers the same way.
    assert (await sign_in(admin.email, PASSWORD)).status_code == 200
    unknown = f"{uuid4()}@example.com"
    assert [(await sign_in(unknown, "wrong-password")).status_code for _ in range(6)] == [401] * 5 + [429]

    log = await client.get("/api/v1/auth/audit-log", params={"user_id": str(user.id)}, headers=admin_headers)
    assert [entry["action"] for entry in log.json()].count("login_failed") == 9
    assert user.email not in log.text and "wrong-password" not in log.text
    assert (await client.get("/api/v1/auth/audit-log")).status_code == 403


async def test_viewer_reads_but_changes_nothing(client, people):
    viewer, headers = await people(UserRole.VIEWER)

    assert (await client.get("/api/v1/projects", headers=headers)).status_code == 200
    refused = await client.post("/api/v1/projects", headers=headers, json={"name": "Not allowed"})
    assert refused.status_code == 403 and "view results" in refused.json()["detail"]
    assert (await client.put("/api/v1/auth/me/password", headers=headers, json={
        "current_password": PASSWORD, "new_password": "Fixture-Password-2",
    })).status_code == 204


async def test_changes_are_recorded_without_their_contents(client, people):
    user, headers = await people(UserRole.ADMIN)

    created = await client.post("/api/v1/projects", headers=headers, json={"name": "Private name"})
    renamed = await client.patch(f"/api/v1/projects/{created.json()['id']}", headers=headers, json={"name": "Other"})
    assert (created.status_code, renamed.status_code) == (201, 200)
    assert (await client.get("/api/v1/projects", headers=headers)).status_code == 200
    assert (await client.patch(f"/api/v1/projects/{uuid4()}", headers=headers, json={"name": "None"})).status_code == 404

    entries = []
    for _ in range(50):
        async with people.sessions() as db:
            entries = (await db.execute(
                select(AuditLog).where(AuditLog.user_id == user.id).order_by(AuditLog.created_at)
            )).scalars().all()
        if len(entries) == 2:
            break
        await asyncio.sleep(0.05)
    assert [entry.action for entry in entries] == ["create_project", "update_project"]
    assert entries[1].resource_id == created.json()["id"]
    assert "Private name" not in str([entry.detail for entry in entries])
