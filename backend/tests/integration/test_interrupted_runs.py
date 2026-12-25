"""Runs orphaned by a restart are closed, on a real PostgreSQL schema.

Set TEST_POSTGRES_URL to a disposable, migrated database to run these tests.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.api.routes import autopilot, executions
from app.auth.jwt import create_token
from app.config import get_settings
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.document_intelligence import DocumentAnalysisRun
from app.database.models.execution import ExecutionRun, ExecutionStatus
from app.database.models.execution_plan import ExecutionPlan
from app.main import app
from app.services import execution_recovery

DATABASE_URL = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_POSTGRES_URL is not set")
LONG_AGO = datetime.now(timezone.utc) - timedelta(hours=1)


@pytest.mark.parametrize("status", [ExecutionStatus.QUEUED, ExecutionStatus.RUNNING])
async def test_reading_an_orphaned_run_closes_it_and_releases_its_plan(world, status):
    run_id, plan_id = await world.add_run(status=status)

    run = (await world.client.get(f"/api/v1/executions/{run_id}")).json()

    assert run["status"] == "failed"
    assert run["completed_at"]
    assert (run["passed_tests"], run["blocked_tests"]) == (1, 1)
    outcomes = {item["status"]: item["error_message"] for item in run["results"]}
    assert outcomes == {"passed": None, "blocked": execution_recovery.INTERRUPTED_MESSAGE}
    plan = (await world.client.get(f"/api/v1/execution-plans/{plan_id}")).json()
    assert plan["status"] == "failed"


async def test_plan_can_be_run_again_after_its_worker_was_lost(world):
    _, plan_id = await world.add_run()

    response = await world.client.post(
        f"/api/v1/execution-plans/{plan_id}/execute", json={"base_url": "https://example.com"},
    )

    # The empty fixture plan has no cases to run, but it is no longer "already running".
    assert "already running" not in response.text
    async with world.sessions() as db:
        assert (await db.get(ExecutionPlan, plan_id)).status == "failed"


@pytest.mark.parametrize("run", [
    {"updated_at": datetime.now(timezone.utc)},
    {"provider": "local_runner"},
    {"status": ExecutionStatus.COMPLETED},
])
async def test_live_paired_and_finished_runs_are_left_alone(world, run):
    run_id, _ = await world.add_run(**run)

    listed = (await world.client.get("/api/v1/executions", params={"project_id": str(world.project.id)})).json()

    assert [(item["id"], item["status"]) for item in listed] == [
        (str(run_id), run.get("status", ExecutionStatus.RUNNING).value)
    ]


async def test_working_run_stays_alive_through_its_heartbeat(world, monkeypatch):
    run_id, _ = await world.add_run()
    monkeypatch.setattr(execution_recovery, "AsyncSessionLocal", world.sessions)
    monkeypatch.setattr(execution_recovery, "HEARTBEAT_SECONDS", 0.02)
    finish = asyncio.Event()

    async def worker(_):
        await finish.wait()

    monkeypatch.setattr(executions, "_run_execution_worker", worker)
    task = asyncio.create_task(executions._run_execution(run_id))
    await asyncio.sleep(0.5)
    alive = (await world.client.get(f"/api/v1/executions/{run_id}")).json()
    finish.set()
    await task

    assert alive["status"] == "running"
    # Once the worker is gone nothing refreshes the run any more.
    async with world.sessions() as db:
        await db.execute(update(ExecutionRun).where(ExecutionRun.id == run_id).values(updated_at=LONG_AGO))
        await db.commit()
    await asyncio.sleep(0.1)
    assert (await world.client.get(f"/api/v1/executions/{run_id}")).json()["status"] == "failed"


async def test_other_users_cannot_read_a_run(world):
    run_id, _ = await world.add_run()
    world.client.headers["Authorization"] = f"Bearer {create_token(get_settings(), str(uuid4()), 'access', 0)}"

    assert (await world.client.get(f"/api/v1/executions/{run_id}")).status_code == 401


async def test_interrupted_document_review_is_closed(world):
    async with world.sessions() as db:
        db.add(DocumentAnalysisRun(
            project_id=world.project.id, requested_by_id=world.user.id, status="analyzing", updated_at=LONG_AGO,
        ))
        await db.commit()

    review = (await world.client.get(
        "/api/v1/document-intelligence/runs/latest", params={"project_id": str(world.project.id)},
    )).json()

    assert review["status"] == "failed"
    assert "start it again" in review["error_message"]


async def _outcome(world, run_id, plan_id):
    run = (await world.client.get(f"/api/v1/executions/{run_id}")).json()
    plan = (await world.client.get(f"/api/v1/execution-plans/{plan_id}")).json()
    return run["status"], plan["status"], sorted(item["status"] for item in run["results"])


@pytest.mark.parametrize("lost_for, expected", [
    (timedelta(minutes=5), ("running", "running", ["passed", "pending"])),
    (timedelta(minutes=31), ("failed", "failed", ["blocked", "passed"])),
])
async def test_paired_run_waits_for_a_short_outage_only(world, lost_for, expected):
    runner_id, _ = await world.add_runner()
    run_id, plan_id = await world.add_paired_run(
        runner_id, runner_id=runner_id, status="leased", attempt_count=1,
        lease_expires_at=datetime.now(timezone.utc) - lost_for,
    )

    assert await _outcome(world, run_id, plan_id) == expected


async def test_removing_a_runner_closes_the_runs_only_it_could_take(world):
    runner_id, _ = await world.add_runner()
    run_id, plan_id = await world.add_paired_run(runner_id, status="queued")

    assert (await world.client.delete(f"/api/v1/local-runners/{runner_id}")).status_code == 204

    assert await _outcome(world, run_id, plan_id) == ("failed", "failed", ["blocked", "passed"])


async def test_exhausted_runner_retries_release_the_plan(world):
    runner_id, headers = await world.add_runner()
    run_id, plan_id = await world.add_paired_run(
        runner_id, runner_id=runner_id, status="leased", attempt_count=3,
        lease_expires_at=datetime.now(timezone.utc) - timedelta(minutes=2),
    )

    claimed = await world.client.post(f"/api/v1/local-runners/{runner_id}/jobs/claim", headers=headers)

    assert claimed.status_code == 204
    assert await _outcome(world, run_id, plan_id) == ("failed", "failed", ["blocked", "passed"])


async def _add_suite(world, *, quiet_for):
    beat = datetime.now(timezone.utc) - quiet_for
    run_id = str(uuid4())
    async with world.sessions() as db:
        job = AutopilotJob(
            job_id=str(uuid4()), owner_id=world.user.id, project_id=world.project.id, filename="app.apk",
            phase="exploring", status="analyzed", updated_at=beat,
            suite_run={"run_id": run_id, "status": "running", "updated_at": beat.isoformat(), "activity": "discovery"},
        )
        db.add(job)
        await db.commit()
        return job.job_id, run_id


async def _suite_guard(world, job_id):
    async with world.sessions() as db:
        record = await autopilot._safe_job_record(db, job_id, world.user.id)
        job = {"phase": record.phase, "updated_at": record.updated_at.isoformat()}
        autopilot._ensure_runtime_operation_available(job, record, "start case execution")


async def test_autopilot_can_restart_after_its_worker_was_lost_during_discovery(world):
    live, _ = await _add_suite(world, quiet_for=timedelta(minutes=1))
    lost, _ = await _add_suite(world, quiet_for=timedelta(minutes=6))

    with pytest.raises(autopilot.HTTPException, match="409"):
        await _suite_guard(world, live)
    await _suite_guard(world, lost)


async def test_autopilot_worker_keeps_a_long_discovery_alive(world, monkeypatch):
    job_id, run_id = await _add_suite(world, quiet_for=timedelta(minutes=6))
    monkeypatch.setattr(autopilot, "AsyncSessionLocal", world.sessions)
    monkeypatch.setattr(autopilot, "_SUITE_HEARTBEAT_SECONDS", 0.05)

    task = asyncio.create_task(autopilot._keep_suite_run_alive(job_id, run_id))
    await asyncio.sleep(0.5)
    task.cancel()

    async with world.sessions() as db:
        record = await autopilot._safe_job_record(db, job_id, world.user.id)
        assert autopilot._suite_run_state(record).status == "running"
        assert record.suite_run["activity"] == "discovery"
        assert record.updated_at < datetime.now(timezone.utc) - timedelta(minutes=5)


async def test_discovery_with_saved_sign_in_does_not_lock_its_own_job(world, monkeypatch):
    """Discovery updates the job from another session, so the request must not hold the row."""
    job_id, _ = await _add_suite(world, quiet_for=timedelta(hours=1))
    async with world.sessions() as db:
        record = await autopilot._safe_job_record(db, job_id, world.user.id)
        record.phase, record.suite_run = "plan_pending_review", None
        record.setup_profile = {"job_id": job_id, "reuse_existing_test_data": True, "safe_authentication_approved": True}
        await db.commit()
    monkeypatch.setattr(autopilot, "credential_value_available", lambda setup: True)
    monkeypatch.setattr(autopilot, "_require_owned_job", AsyncMock(return_value={"job_id": job_id, "phase": "plan_pending_review"}))

    async def discover(*_, **__):
        async with world.sessions() as other:
            await other.execute(select(AutopilotJob.id).where(AutopilotJob.job_id == job_id).with_for_update(nowait=True))
        raise autopilot.HTTPException(status_code=418, detail="reached the device")

    monkeypatch.setattr(autopilot, "_discover_autopilot_target", discover)

    response = await world.client.post(
        f"/api/v1/autopilot/{job_id}/discover", json={"provider": "local_runner", "reuse_existing_test_data": True},
    )

    assert response.status_code == 418, response.text
