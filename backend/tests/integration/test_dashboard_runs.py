"""The Dashboard and the run history report the same runs and the same totals."""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app.database.models.autopilot_job import AutopilotJob
from app.database.models.autopilot_suite_iteration import AutopilotSuiteIteration
from app.database.models.execution import ExecutionStatus
from app.services.autopilot_suite_history import list_suite_iterations

NOW = datetime.now(timezone.utc)
COUNTS = {
    "provider": "local_runner", "device_name": "0D64", "selected_count": 93, "passed_count": 49,
    "failed_count": 1, "skipped_count": 31, "executed_count": 57, "remaining_count": 12,
}


def phone_run(job, started_at, **values):
    summary = {**COUNTS, "started_at": (started_at + timedelta(minutes=21)).isoformat(),
               "finished_at": (started_at + timedelta(minutes=67)).isoformat()}
    return AutopilotSuiteIteration(**{
        "run_id": str(uuid4()), "job_id": job.job_id, "started_at": started_at,
        "status": "stopped", "summary": summary, **values,
    })


async def add_job(world, **values):
    async with world.sessions() as db:
        job = AutopilotJob(**{
            "job_id": str(uuid4()), "owner_id": world.user.id, "project_id": world.project.id, "filename": "notes.apk",
            "status": "analyzed", "phase": "partial", "surface_key": "notes",
            "analysis": {"tests": [{"id": str(index)} for index in range(93)]}, **values,
        })
        db.add(job)
        await db.commit()
        return job


async def dashboard(world):
    response = await world.client.get("/api/v1/dashboard", params={"project_id": str(world.project.id)})
    assert response.status_code == 200, response.text
    return response.json()


async def test_dashboard_shows_the_latest_phone_run_with_the_totals_of_its_history(world):
    await world.add_run(status=ExecutionStatus.COMPLETED)
    job = await add_job(world)
    async with world.sessions() as db:
        run = phone_run(job, NOW + timedelta(minutes=5))
        db.add(run)
        await db.commit()

    data = await dashboard(world)
    latest = data["latest_run"]
    assert (latest["source"], latest["run_id"], latest["status"]) == ("autopilot", run.run_id, "stopped")
    counts = {key: latest[key] for key in ("total", "passed", "failed", "blocked", "not_run")}
    assert counts == {"total": 93, "passed": 49, "failed": 1, "blocked": 31, "not_run": 12}
    assert [item["source"] for item in data["recent_activity"]] == ["autopilot", "execution"]
    assert data["autopilot"]["active_jobs"] == 0
    # The two Test Design cases were not copied from Autopilot.
    assert data["designed_cases"] == 95

    async with world.sessions() as db:
        history = (await list_suite_iterations(db, job, limit=5, offset=0)).iterations[0]
    assert (history.selected_count, history.passed_count, history.failed_count, history.blocked_count) == (93, 49, 1, 31)
    # The run started when it was requested, not at its first case.
    assert datetime.fromisoformat(history.started_at) == run.started_at
    assert datetime.fromisoformat(latest["started_at"]) == run.started_at
    assert history.finished_at


async def test_dashboard_counts_a_run_that_is_exploring_and_keeps_the_last_results(world):
    run_id = str(uuid4())
    job = await add_job(world, suite_run={
        "run_id": run_id, "status": "running", "activity": "discovery", "updated_at": NOW.isoformat(),
        "completed_cases": 0, "remaining_cases": 0,
    })
    async with world.sessions() as db:
        finished = phone_run(job, NOW - timedelta(days=1), status="completed")
        exploring = phone_run(job, NOW, run_id=run_id, status="running", summary={"provider": "local_runner"})
        lost = phone_run(job, NOW - timedelta(hours=2), status="running", summary={"provider": "local_runner"})
        db.add_all([finished, exploring, lost])
        await db.commit()

    data = await dashboard(world)
    assert data["autopilot"]["active_jobs"] == 1
    assert data["latest_run"]["run_id"] == finished.run_id
    assert [(item["run_id"], item["status"]) for item in data["recent_activity"]] == [
        (run_id, "running"), (lost.run_id, "failed"), (finished.run_id, "completed"),
    ]


async def test_cases_copied_to_test_design_are_counted_once(world):
    await add_job(world, shared_generation_run_id=world.design.id)
    data = await dashboard(world)
    assert (data["test_cases"], data["designed_cases"]) == (2, 93)


async def test_runs_copied_into_the_history_get_their_start_time(world, monkeypatch):
    path = Path(__file__).parents[2] / "alembic/versions/0039_first_run_start_times.py"
    spec = importlib.util.spec_from_file_location("first_run_start_times", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    job = await add_job(world)
    started = NOW - timedelta(days=30)
    async with world.sessions() as db:
        copied = phone_run(job, NOW, run_id=str(job.id), summary={**COUNTS, "started_at": started.isoformat()})
        recorded = phone_run(job, NOW - timedelta(days=2))
        db.add_all([copied, recorded])
        await db.commit()
        recorded_at = recorded.started_at

        def upgrade(connection):
            monkeypatch.setattr(migration.op, "get_bind", lambda: connection, raising=False)
            migration.upgrade()

        await (await db.connection()).run_sync(upgrade)
        await db.commit()
        for row in (copied, recorded):
            await db.refresh(row)
    assert copied.started_at == started
    assert recorded.started_at == recorded_at


async def test_saved_analyses_add_up_to_the_designed_cases(world):
    await add_job(world)
    await add_job(world, analysis={"tests": [{"id": "1"}]}, surface_key="another")
    await add_job(world, analysis=None, surface_key="not analyzed")
    saved = await world.client.get("/api/v1/autopilot/report-tabs", headers={"X-QTXpert-Project-Id": str(world.project.id)})
    assert sorted(item["case_count"] or 0 for item in saved.json()) == [0, 1, 93]
    # Test Design holds two more.
    assert (await dashboard(world))["designed_cases"] == 94 + 2
