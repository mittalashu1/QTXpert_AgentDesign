"""One connected laptop serves all projects of its owner, and nobody else's."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.api.routes.local_runners import _digest
from app.auth.jwt import create_token
from app.config import get_settings
from app.database.models.execution import ExecutionRun
from app.database.models.local_runner import LocalDeviceRunner
from app.database.models.project import Project
from app.database.models.uploaded_asset import UploadedAsset
from app.database.models.user import User, UserRole
from app.services import local_autopilot

API = "/api/v1/local-runners"


@pytest.fixture
async def stranger(world):
    """Another user, with the headers of their browser."""
    async with world.sessions() as db:
        user = User(email=f"{uuid4()}@example.com", full_name="Other", role=UserRole.QA_ENGINEER)
        db.add(user)
        await db.commit()
    yield user, {"Authorization": f"Bearer {create_token(get_settings(), str(user.id), 'access', 0)}"}
    async with world.sessions() as db:
        await db.execute(User.__table__.delete().where(User.id == user.id))
        await db.commit()


async def _connect(world, **payload):
    code = (await world.client.post(f"{API}/enrollment", json={})).json()["enrollment_token"]
    answer = await world.client.post(f"{API}/pair", json={"enrollment_token": code, "name": "Laptop", **payload})
    assert answer.status_code == 201, answer.text
    return answer.json()["runner_id"], answer.json()["runner_token"]


async def _listed(world, **options):
    return [item["id"] for item in (await world.client.get(API, **options)).json()]


async def _add_apk(world, project_id, owner_id):
    async with world.sessions() as db:
        asset = UploadedAsset(
            owner_id=owner_id, project_id=project_id, filename="app.apk", extension="apk", status="ready",
            sha256="a" * 64, size_bytes=1, source_module="test", category="application",
        )
        db.add(asset)
        await db.commit()
        return asset


async def test_a_laptop_is_connected_once_without_a_project(world, stranger):
    runner_id, token = await _connect(world)

    laptops = (await world.client.get(API)).json()
    assert [(item["id"], item["status"]) for item in laptops] == [(runner_id, "online")]
    assert await _listed(world, headers=stranger[1]) == []
    refused = await world.client.delete(f"{API}/{runner_id}", headers=stranger[1])
    assert refused.status_code == 404

    runner = {"Authorization": f"Bearer {token}"}
    assert (await world.client.post(f"{API}/{runner_id}/heartbeat", headers=runner)).status_code == 200
    assert (await world.client.delete(f"{API}/{runner_id}")).status_code == 204
    assert (await world.client.post(f"{API}/{runner_id}/heartbeat", headers=runner)).status_code == 401
    assert await _listed(world) == []


async def test_connecting_again_retires_the_pairings_saved_on_that_laptop(world):
    earlier_id, earlier = await world.add_runner()
    kept_id, _ = await world.add_runner()
    token = earlier["Authorization"].removeprefix("Bearer ")

    runner_id, _ = await _connect(world, replaces=[
        {"runner_id": str(earlier_id), "runner_token": token},
        {"runner_id": str(kept_id), "runner_token": "qtxrunner_" + "0" * 64},
    ])

    # A wrong token does not disconnect anything.
    assert set(await _listed(world)) == {runner_id, str(kept_id)}


async def test_only_the_owner_can_rename_a_laptop(world, stranger):
    runner_id, _ = await _connect(world)

    async def rename(name, **options):
        return (await world.client.patch(f"{API}/{runner_id}", json={"name": name}, **options)).status_code

    assert await rename("Theirs", headers=stranger[1]) == 404
    assert await rename("   ") == 422
    assert await rename(" Office laptop ") == 204
    assert [item["name"] for item in (await world.client.get(API)).json()] == ["Office laptop"]


async def test_an_expired_code_is_refused_and_cleared(world):
    code = (await world.client.post(f"{API}/enrollment", json={})).json()
    async with world.sessions() as db:
        (await db.get(LocalDeviceRunner, code["runner_id"])).enrollment_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()
    answer = await world.client.post(f"{API}/pair", json={"enrollment_token": code["enrollment_token"], "name": "Laptop"})
    assert answer.status_code == 401
    await world.client.post(f"{API}/enrollment", json={})
    async with world.sessions() as db:
        assert await db.get(LocalDeviceRunner, code["runner_id"]) is None


async def test_a_pairing_made_for_one_project_takes_work_from_the_others(world, stranger):
    """Laptops paired before this change need no new pairing."""
    async with world.sessions() as db:
        first = Project(name="First", owner_id=world.user.id)
        foreign = Project(name="Foreign", owner_id=stranger[0].id)
        db.add_all([first, foreign])
        await db.flush()
        token = "qtxrunner_" + uuid4().hex * 2
        runner = LocalDeviceRunner(
            owner_id=world.user.id, project_id=first.id, name="Laptop", status="active",
            capabilities={"platforms": ["android"]}, runner_token_hash=_digest(token),
        )
        db.add(runner)
        await db.commit()
    headers = {"Authorization": f"Bearer {token}"}
    run_id, _ = await world.add_paired_run(runner.id, status="queued")

    async def claim_with(project_id, owner_id):
        asset = await _add_apk(world, project_id, owner_id)
        async with world.sessions() as db:
            run = await db.get(ExecutionRun, run_id)
            run.project_id, run.app_asset_id = project_id, asset.id
            await db.commit()
        return await world.client.post(f"{API}/{runner.id}/jobs/claim", headers=headers)

    assert (await claim_with(foreign.id, stranger[0].id)).status_code == 204
    claimed = await claim_with(world.project.id, world.user.id)
    assert claimed.status_code == 200 and claimed.json()["run_id"] == str(run_id)

    # Deleting the project it was paired in does not disconnect the laptop.
    async with world.sessions() as db:
        await db.execute(Project.__table__.delete().where(Project.id == first.id))
        await db.commit()
    assert await _listed(world) == [str(runner.id)]


async def test_autopilot_reserves_the_laptop_for_any_own_project_only(world, stranger, monkeypatch):
    monkeypatch.setattr(local_autopilot, "AsyncSessionLocal", world.sessions)
    monkeypatch.setattr(local_autopilot, "_fernet", lambda settings: None)
    runner_id, token = await _connect(world)
    headers = {"Authorization": f"Bearer {token}"}
    claim = {"worker_id": str(uuid4()), "devices": ["phone-1"]}
    assert (await world.client.post(f"{API}/{runner_id}/autopilot/claim", headers=headers, json=claim)).status_code == 204

    def target(project_id, owner_id, asset):
        return local_autopilot.LocalAndroidTarget(
            runner_id=runner_id, owner_id=owner_id, project_id=project_id, asset_id=asset.id,
            device_name="phone-1", package_name="com.example.app", sha256="a" * 64,
        )

    asset = await _add_apk(world, world.project.id, world.user.id)
    with pytest.raises(local_autopilot.LocalDeviceUnavailable):
        await local_autopilot.LocalAutopilotTransport.open(
            get_settings(), target(world.project.id, stranger[0].id, asset),
        )
    session = await local_autopilot.LocalAutopilotTransport.open(
        get_settings(), target(world.project.id, world.user.id, asset),
    )
    claimed = await world.client.post(f"{API}/{runner_id}/autopilot/claim", headers=headers, json=claim)
    assert claimed.status_code == 200 and claimed.json()["session_id"] == str(session.session_id)
