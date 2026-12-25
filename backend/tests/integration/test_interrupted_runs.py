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

from app.api.routes import executions
from app.auth.jwt import create_token
from app.config import get_settings
from app.database.models.document_intelligence import DocumentAnalysisRun
from app.database.models.execution import ExecutionResult, ExecutionRun, ExecutionStatus, ResultStatus
from app.database.models.execution_plan import ExecutionPlan
from app.database.models.generation_run import GenerationRun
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

    yield SimpleNamespace(client=client, sessions=sessions, project=project, user=user, add_run=add_run)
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
