"""Runs orphaned by a restart are closed, on a real PostgreSQL schema.

Set TEST_POSTGRES_URL to a disposable, migrated database to run these tests.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.routes import autopilot, executions
from app.auth.jwt import create_token
from app.api.routes.local_runners import _digest
from app.config import get_settings
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.document_intelligence import DocumentAnalysisRun
from app.database.models.execution import ExecutionResult, ExecutionRun, ExecutionStatus, ResultStatus
from app.database.models.execution_plan import ExecutionPlan
from app.database.models.generation_run import GenerationRun
from app.database.models.local_runner import LocalDeviceRunner, LocalRunnerJob
from app.database.models.project import Project
from app.database.models.test_case import Priority, Severity, TestCase, TestCaseType
from app.database.models.user import User, UserRole
from app.database.session import get_db_session
from app.main import app
from app.services import execution_recovery

DATABASE_URL = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_POSTGRES_URL is not set")
LONG_AGO = datetime.now(timezone.utc) - timedelta(hours=1)


@pytest.fixture
async def world(client):
    engine = create_async_engine(DATABASE_URL, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    async def session_dependency():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db_session] = session_dependency
    async with sessions() as db:
        user = User(email=f"{uuid4()}@example.com", full_name="QA", role=UserRole.QA_ENGINEER)
        db.add(user)
        await db.flush()
        project = Project(name="Recovery", owner_id=user.id)
        db.add(project)
        await db.flush()
        design = GenerationRun(project_id=project.id, requested_by_id=user.id, llm_provider="test", llm_model="test")
        db.add(design)
        await db.flush()
        cases = [
            TestCase(
                generation_run_id=design.id, test_case_key=f"TC-{index}", scenario="Scenario",
                objective="Objective", expected_result="Result", steps=[],
                test_type=TestCaseType.FUNCTIONAL, priority=Priority.MEDIUM, severity=Severity.MAJOR,
            )
            for index in range(2)
        ]
        db.add_all(cases)
        await db.commit()
    client.headers["Authorization"] = f"Bearer {create_token(get_settings(), str(user.id), 'access', 0)}"

    async def add_runner():
        token = "qtxrunner_" + uuid4().hex * 2
        async with sessions() as db:
            runner = LocalDeviceRunner(
                owner_id=user.id, project_id=project.id, name="Laptop", status="active",
                capabilities={"platforms": ["android"]}, runner_token_hash=_digest(token),
            )
            db.add(runner)
            await db.commit()
            return runner.id, {"Authorization": f"Bearer {token}"}

    async def add_paired_run(pinned_to, **job):
        run_id, plan_id = await add_run(provider="local_runner")
        async with sessions() as db:
            run = await db.get(ExecutionRun, run_id)
            run.target_kind = "android"
            run.target_metadata = {"selected_runner_id": str(pinned_to)}
            db.add(LocalRunnerJob(execution_run_id=run_id, **job))
            await db.commit()
        return run_id, plan_id

    async def add_run(*, status=ExecutionStatus.RUNNING, provider="playwright", updated_at=LONG_AGO):
        async with sessions() as db:
            plan = ExecutionPlan(project_id=project.id, created_by_id=user.id, name="Plan", status="running")
            db.add(plan)
            await db.flush()
            run = ExecutionRun(
                project_id=project.id, requested_by_id=user.id, execution_plan_id=plan.id, name="Run",
                status=status, browser="chromium", provider=provider, total_tests=2, updated_at=updated_at,
            )
            db.add(run)
            await db.flush()
            db.add_all([
                ExecutionResult(execution_run_id=run.id, test_case_id=cases[0].id, status=ResultStatus.PASSED),
                ExecutionResult(execution_run_id=run.id, test_case_id=cases[1].id),
            ])
            await db.commit()
            return run.id, plan.id

    yield SimpleNamespace(client=client, sessions=sessions, project=project, user=user, add_run=add_run,
                          add_runner=add_runner, add_paired_run=add_paired_run)
    app.dependency_overrides.clear()
    async with sessions() as db:
        # Results reference cases without a cascade, so remove runs first.
        await db.execute(ExecutionRun.__table__.delete().where(ExecutionRun.project_id == project.id))
        await db.execute(Project.__table__.delete().where(Project.id == project.id))
        await db.execute(User.__table__.delete().where(User.id == user.id))
        await db.commit()
    await engine.dispose()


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
