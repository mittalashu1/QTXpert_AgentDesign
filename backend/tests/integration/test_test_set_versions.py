"""Autopilot's newest cases reach Test Design, and a changed plan becomes a new version."""
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select

from app.api.routes import autopilot
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.generation_run import GenerationRun
from app.database.models.test_case import TestCase
from app.schemas.autopilot import AutopilotAnalysis, AutopilotTest


def plan(job_id, *titles):
    return AutopilotAnalysis(
        job_id=job_id, filename="notes.apk", app_name="Notes", version_name="1.7.0",
        sha256="0" * 64,
        tests=[AutopilotTest(id=f"CASE-{title}", suite="Smoke", title=title, objective=title, steps=[title]) for title in titles],
    )


class Jobs:
    """The saved job, without the server's own storage."""

    def __init__(self, job):
        self.job = job

    async def update_job(self, _job_id, **changes):
        self.job.update(changes)


async def hand_over(world, job, *titles, selected=None):
    async with world.sessions() as db:
        test_set, _, already_there = await autopilot._hand_cases_to_test_design(
            Jobs(job), db, job, job["job_id"], world.user.id, world.project.id, plan(job["job_id"], *titles), selected,
        )
        row = await db.scalar(select(AutopilotJob).where(AutopilotJob.job_id == job["job_id"]))
        row.shared_generation_run_id = test_set.id
        await db.commit()
        return test_set, already_there


async def add_job(world):
    async with world.sessions() as db:
        job_id = str(uuid4())
        db.add(AutopilotJob(
            job_id=job_id, owner_id=world.user.id, project_id=world.project.id, filename="notes.apk",
            status="analyzed", phase="partial", surface_key="notes", target_kind="android",
        ))
        await db.commit()
    return {"job_id": job_id, "surface_key": "notes", "target_kind": "android", "filename": "notes.apk"}


async def scenarios(world, test_set):
    async with world.sessions() as db:
        return list(await db.scalars(
            select(TestCase.scenario).where(TestCase.generation_run_id == test_set.id).order_by(TestCase.created_at)
        ))


async def test_changed_cases_become_a_new_version_and_the_same_cases_do_not(world):
    job = await add_job(world)
    first, _ = await hand_over(world, job, "Open", "Create a note")
    again, already_there = await hand_over(world, job, "Open", "Create a note")
    assert again.id == first.id and len(already_there) == 2
    assert first.title == "Notes 1.7.0 · Autopilot cases · version 1"

    second, _ = await hand_over(world, job, "Open", "Create a note", "Delete a note")
    assert (second.version, second.title) == (2, "Notes 1.7.0 · Autopilot cases · version 2")
    assert await scenarios(world, first) == ["Open", "Create a note"]
    assert await scenarios(world, second) == ["Open", "Create a note", "Delete a note"]

    summaries = (await world.client.get(
        "/api/v1/history-summaries", params={"project_id": str(world.project.id)},
    )).json()
    assert {item["version"]: item["is_superseded"] for item in summaries if item["llm_provider"] == "autopilot"} == {
        1: True, 2: False,
    }
    # Two cases of the fixture, and three of the current version.
    data = (await world.client.get("/api/v1/dashboard", params={"project_id": str(world.project.id)})).json()
    assert data["test_cases"] == 5


async def test_a_new_analysis_of_the_same_application_continues_its_versions(world):
    job = await add_job(world)
    await hand_over(world, job, "Open")
    newer = await add_job(world)
    test_set, _ = await hand_over(world, newer, "Open", "Search")
    assert test_set.version == 2


async def test_selected_cases_are_added_to_the_current_version(world):
    job = await add_job(world)
    first, _ = await hand_over(world, job, "Open", "Search", selected={"CASE-Open"})
    second, _ = await hand_over(world, job, "Open", "Search", selected={"CASE-Search"})
    assert second.id == first.id
    assert await scenarios(world, first) == ["Open", "Search"]


async def test_a_failed_hand_over_does_not_lose_the_exploration(world, monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("storage")

    service = SimpleNamespace(load_job=broken)
    async with world.sessions() as db:
        await autopilot._send_newest_cases_to_test_design(service, db, "job", world.user.id)
        assert not list(await db.scalars(select(GenerationRun).where(GenerationRun.llm_provider == "autopilot")))


async def test_a_plan_is_suggested_the_app_that_autopilot_explored(world):
    job = await add_job(world)
    async with world.sessions() as db:
        row = await db.scalar(select(AutopilotJob).where(AutopilotJob.job_id == job["job_id"]))
        row.discovery = {"provider": "local_runner", "device_name": "0D64", "local_runner_id": "laptop", "screens": [{}]}
        await db.commit()
    test_set, _ = await hand_over(world, job, "Open")
    created = (await world.client.post("/api/v1/execution-plans/import", json={
        "project_id": str(world.project.id), "generation_run_id": str(test_set.id), "suite_type": "regression",
    })).json()
    target = (await world.client.get(f"/api/v1/execution-plans/{created['id']}/suggested-target")).json()
    assert (target["source"], target["target_kind"], target["provider"], target["device_name"]) == (
        "autopilot", "android", "local_runner", "0D64",
    )
    assert target["explored"] is True
