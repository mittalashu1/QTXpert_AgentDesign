"""Shared project, plan and runner rows on a real PostgreSQL schema."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.middleware import AuditTrailMiddleware
from app.api.routes.local_runners import _digest
from app.auth.jwt import create_token
from app.config import get_settings
from app.database.models.config_and_audit import AuditLog
from app.database.models.execution import ExecutionResult, ExecutionRun, ExecutionStatus, ResultStatus
from app.database.models.execution_plan import ExecutionPlan
from app.database.models.generation_run import GenerationRun
from app.database.models.local_runner import LocalDeviceRunner, LocalRunnerJob
from app.database.models.project import Project
from app.database.models.test_case import Priority, Severity, TestCase, TestCaseType
from app.database.models.user import User, UserRole
from app.database.session import get_db_session
from app.main import app

DATABASE_URL = os.environ.get("TEST_POSTGRES_URL")
LONG_AGO = datetime.now(timezone.utc) - timedelta(hours=1)


@pytest.fixture
async def world(client, monkeypatch):
    if not DATABASE_URL:
        pytest.skip("TEST_POSTGRES_URL is not set")

    async def not_saved(_entry):
        """The users below are deleted again. test_access_control covers the audit trail."""

    monkeypatch.setattr(AuditTrailMiddleware, "_write", staticmethod(not_saved))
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

    yield SimpleNamespace(client=client, sessions=sessions, project=project, user=user, design=design, add_run=add_run,
                          add_runner=add_runner, add_paired_run=add_paired_run)
    app.dependency_overrides.clear()
    async with sessions() as db:
        # Results reference cases without a cascade, so remove runs first.
        await db.execute(ExecutionRun.__table__.delete().where(ExecutionRun.project_id == project.id))
        await db.execute(Project.__table__.delete().where(Project.id == project.id))
        await db.execute(AuditLog.__table__.delete().where(AuditLog.user_id == user.id))
        await db.execute(User.__table__.delete().where(User.id == user.id))
        await db.commit()
    await engine.dispose()
