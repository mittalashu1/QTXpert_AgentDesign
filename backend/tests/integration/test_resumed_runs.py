"""A website run goes on after its server was replaced, on a real PostgreSQL schema."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.api.routes import autopilot
from app.config import get_settings
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.autopilot_suite_iteration import AutopilotSuiteIteration
from app.schemas.autopilot import AutopilotSuiteRequest
from app.services import autopilot_resume
from app.services.autopilot_suite_history import queued_suite_iteration

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def lost_run(world, monkeypatch):
    continued = []

    async def execute(job_id, owner_id, run_id, request, settings, **options):
        continued.append((job_id, owner_id, request, options))
        autopilot._ACTIVE_SUITE_RUNS.discard(run_id)

    monkeypatch.setattr(autopilot_resume, "AsyncSessionLocal", world.sessions)
    monkeypatch.setattr(autopilot, "_execute_queued_suite", execute)

    async def add(*, silent_for=timedelta(minutes=3), target_kind="web", stop_requested=False, request=True, **run):
        job_id, run_id = str(uuid4()), str(uuid4())
        asked = AutopilotSuiteRequest(target_kind="web", target_url="https://shop.example", skip_sign_in=True)
        async with world.sessions() as db:
            db.add(AutopilotJob(
                job_id=job_id, owner_id=world.user.id, project_id=world.project.id, filename="Shop",
                target_kind=target_kind, target_url="https://shop.example", stop_requested=stop_requested,
                suite_run={
                    "run_id": run_id, "status": "running", "completed_cases": 42, "memory_mb": 440,
                    "updated_at": (datetime.now(timezone.utc) - silent_for).isoformat(), **run,
                },
            ))
            await db.flush()
            iteration = queued_suite_iteration(job_id, run_id, asked)
            iteration.summary = {**iteration.summary, "sign_in_failed": True}
            if not request:
                iteration.summary = {key: value for key, value in iteration.summary.items() if key != "request"}
            db.add(iteration)
            await db.commit()
        await autopilot_resume._continue_lost_runs(get_settings())
        async with world.sessions() as db:
            job = await db.scalar(AutopilotJob.__table__.select().with_only_columns(AutopilotJob.suite_run).where(
                AutopilotJob.job_id == job_id,
            ))
            return job_id, job, await db.get(AutopilotSuiteIteration, run_id), [
                item for item in continued if item[0] == job_id
            ]

    return add


async def test_a_lost_website_run_is_continued_with_its_own_request(world, lost_run):
    job_id, run, _, continued = await lost_run()

    [(_, owner_id, request, options)] = continued
    assert owner_id == world.user.id
    assert (request.target_url, request.skip_sign_in) == ("https://shop.example", True)
    assert options == {"sign_in_failed": True, "resumed": True}
    assert (run["status"], run["restarts"], run["cases_at_restart"]) == ("queued", 1, 42)


@pytest.mark.parametrize("run", [
    {"silent_for": timedelta(seconds=50)},
    {"silent_for": timedelta(hours=1)},
    {"stop_requested": True},
    {"target_kind": "android"},
    {"status": "completed"},
    {"request": False},
])
async def test_other_runs_are_left_alone(lost_run, run):
    _, saved, _, continued = await lost_run(**run)

    assert not continued
    assert saved["status"] == run.get("status", "running") and "restarts" not in saved


@pytest.mark.parametrize("restarts, cases_at_restart, continues", [(1, 30, True), (1, 42, False), (6, 30, False)])
async def test_a_run_that_restarts_the_server_again_and_again_ends(lost_run, restarts, cases_at_restart, continues):
    _, run, iteration, continued = await lost_run(restarts=restarts, cases_at_restart=cases_at_restart)

    assert bool(continued) is continues
    if not continues:
        assert run["status"] == iteration.status == "failed"
        assert "restarted" in run["error"] and "Completed results were kept" in run["error"]
