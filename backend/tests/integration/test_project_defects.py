"""The list of defects holds exactly those that the Dashboard counts as open."""
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from app.auth.jwt import create_token
from app.config import get_settings
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.execution import Defect, ExecutionResult
from app.database.models.user import User, UserRole


@pytest.fixture(autouse=True)
async def remove_defects(world):
    yield
    async with world.sessions() as db:
        await db.execute(delete(Defect).where(Defect.logged_by_id == world.user.id))
        await db.commit()


async def _project_with_defects(world) -> dict:
    run_id, _ = await world.add_run()
    async with world.sessions() as db:
        job = AutopilotJob(job_id=str(uuid4()), owner_id=world.user.id, project_id=world.project.id,
                           filename="shop.apk", status="analyzed", phase="complete", surface_key="shop")
        db.add(job)
        await db.flush()
        result = await db.scalar(select(ExecutionResult).where(ExecutionResult.execution_run_id == run_id))
        for source in ({"execution_result_id": result.id}, {"autopilot_job_id": job.id, "autopilot_test_id": "T-1"}):
            db.add(Defect(defect_key=uuid4().hex, title="Basket is empty", description="-", severity="major",
                          logged_by_id=world.user.id, **source))
        await db.commit()
        return {"run": str(run_id), "job": job.job_id}


async def _open_on_dashboard(world) -> int:
    return (await world.client.get("/api/v1/dashboard", params={"project_id": str(world.project.id)})).json()["open_defects"]


async def test_each_counted_defect_is_listed_with_the_place_where_it_was_found(world):
    found = await _project_with_defects(world)
    answer = await world.client.get("/api/v1/defects", params={"project_id": str(world.project.id)})
    assert answer.status_code == 200, answer.text
    assert len(answer.json()) == await _open_on_dashboard(world) == 2
    assert {(item["execution_run_id"], item["job_id"]) for item in answer.json()} == {(found["run"], None), (None, found["job"])}


async def test_a_resolved_defect_is_no_longer_counted(world):
    await _project_with_defects(world)
    params = {"project_id": str(world.project.id)}
    for item in (await world.client.get("/api/v1/defects", params=params)).json():
        answer = await world.client.patch(f"/api/v1/defects/{item['id']}", json={"status": "resolved"})
        assert answer.status_code == 200 and answer.json()["status"] == "resolved"
    assert await _open_on_dashboard(world) == 0
    assert len((await world.client.get("/api/v1/defects", params=params)).json()) == 2


async def test_another_persons_defect_stays_as_it_is(world):
    await _project_with_defects(world)
    async with world.sessions() as db:
        defect = await db.scalar(select(Defect).where(Defect.logged_by_id == world.user.id))
        other = User(email=f"{uuid4()}@example.com", full_name="Other", role=UserRole.QA_ENGINEER)
        db.add(other)
        await db.commit()
    stranger = {"Authorization": f"Bearer {create_token(get_settings(), str(other.id), 'access', 0)}"}
    answer = await world.client.patch(f"/api/v1/defects/{defect.id}", json={"status": "closed"}, headers=stranger)
    assert answer.status_code == 404
    answer = await world.client.get("/api/v1/defects", params={"project_id": str(world.project.id)}, headers=stranger)
    assert answer.status_code == 404
    async with world.sessions() as db:
        await db.delete(await db.get(User, other.id))
        await db.commit()
