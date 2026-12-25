"""Liveness and recovery for Test Execution runs hosted by the web process.

Web and hosted-device runs execute as in-process background tasks, so a deploy
or crash ends them without a terminal status. A live worker therefore refreshes
its run every few seconds, and any later read closes runs whose worker has gone
quiet. Interrupted runs are never restarted automatically: a case may already
have submitted something to the system under test.

Paired-device runs (``local_runner``) have their own lease and are left alone.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

from app.database.models.execution import ExecutionResult, ExecutionRun, ExecutionStatus, ResultStatus
from app.database.models.execution_plan import ExecutionPlan
from app.database.session import AsyncSessionLocal

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 30
ACTIVE_STATUSES = (ExecutionStatus.QUEUED, ExecutionStatus.RUNNING)
INTERRUPTED_MESSAGE = (
    "The run stopped before this result was saved, probably because the service restarted. "
    "The test may have partly run, so check the target before running it again."
)


async def _beat(run_id: UUID) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(ExecutionRun)
                    .where(ExecutionRun.id == run_id, ExecutionRun.status == ExecutionStatus.RUNNING)
                    .values(updated_at=datetime.now(timezone.utc))
                )
                await db.commit()
        except Exception as exc:
            # A brief database outage must not stop the run or the next beat.
            logger.warning("Execution heartbeat skipped run_id=%s: %s", run_id, exc)


@asynccontextmanager
async def execution_heartbeat(run_id: UUID) -> AsyncIterator[None]:
    """Keep a running execution marked as alive while its worker is working."""
    task = asyncio.create_task(_beat(run_id))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def close_interrupted_executions(db: AsyncSession, project_id: UUID, stale_after_seconds: int) -> int:
    """Fail this project's hosted runs whose worker stopped reporting."""
    now = datetime.now(timezone.utc)
    runs = (await db.scalars(
        select(ExecutionRun)
        .options(
            selectinload(ExecutionRun.results).options(
                lazyload(ExecutionResult.test_case),
                lazyload(ExecutionResult.execution_plan_case),
                lazyload(ExecutionResult.defects),
            ),
        )
        .where(
            ExecutionRun.project_id == project_id,
            ExecutionRun.status.in_(ACTIVE_STATUSES),
            ExecutionRun.provider != "local_runner",
            ExecutionRun.updated_at < now - timedelta(seconds=stale_after_seconds),
        )
        .with_for_update(of=ExecutionRun, skip_locked=True)
    )).all()
    if not runs:
        return 0
    for run in runs:
        for result in run.results:
            if result.status == ResultStatus.PENDING:
                result.status = ResultStatus.BLOCKED
                result.error_message = INTERRUPTED_MESSAGE
        run.status = ExecutionStatus.FAILED
        run.completed_at = now
        run.passed_tests = sum(item.status == ResultStatus.PASSED for item in run.results)
        run.failed_tests = sum(item.status == ResultStatus.FAILED for item in run.results)
        run.blocked_tests = sum(item.status == ResultStatus.BLOCKED for item in run.results)
        logger.warning("Closed interrupted execution run_id=%s", run.id)
    await db.flush()
    for plan_id in {run.execution_plan_id for run in runs if run.execution_plan_id}:
        still_active = await db.scalar(
            select(ExecutionRun.id)
            .where(ExecutionRun.execution_plan_id == plan_id, ExecutionRun.status.in_(ACTIVE_STATUSES))
            .limit(1)
        )
        if still_active is None:
            await db.execute(
                update(ExecutionPlan)
                .where(ExecutionPlan.id == plan_id, ExecutionPlan.status.in_(("queued", "running")))
                .values(status="failed")
            )
    await db.commit()
    # The caller re-reads runs with their full relationships.
    db.expunge_all()
    return len(runs)
