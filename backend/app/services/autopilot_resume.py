"""Continue website runs whose server process was replaced.

The finished cases and the request of a run are saved while it works. A phone
run is not continued here, because the phone may be in use or in any state.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.config import Settings
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.autopilot_suite_iteration import AutopilotSuiteIteration
from app.database.session import AsyncSessionLocal
from app.schemas.autopilot import AutopilotSuiteRequest, AutopilotSuiteRunStatus
from app.services.autopilot_suite_history import save_suite_iteration
from app.services.memory_limit import memory_report

logger = logging.getLogger(__name__)

# A worker that is alive refreshes its run every 45 seconds. During a release
# the old process still works while the new one starts.
_LOST_AFTER = timedelta(seconds=110)
# The person has moved on from anything older.
_TOO_OLD = timedelta(minutes=30)
_LOOK_EVERY_SECONDS = 20
_LOOK_FOR = timedelta(minutes=10)
_MOST_RESTARTS = 6
_NO_PROGRESS = (
    "The QTXpert server restarted {times} times during this run, the last time without finishing another case, "
    "so the run was ended. Completed results were kept."
)


async def _claim(job_id: str, run_id: str) -> tuple | None:
    """Take over one lost run, or end it when continuing does not help."""
    async with AsyncSessionLocal() as db:
        record = await db.scalar(select(AutopilotJob).where(AutopilotJob.job_id == job_id).with_for_update())
        if record is None or not record.suite_run or record.stop_requested:
            return None
        run = AutopilotSuiteRunStatus.model_validate(record.suite_run)
        age = datetime.now(timezone.utc) - datetime.fromisoformat(run.updated_at)
        if run.run_id != run_id or run.status not in {"queued", "running"} or not _LOST_AFTER < age < _TOO_OLD:
            return None
        iteration = await db.get(AutopilotSuiteIteration, run_id)
        saved_request = (iteration.summary or {}).get("request") if iteration else None
        if not saved_request:
            return None
        logger.warning(
            "Autopilot run lost its server job_id=%s cases=%s memory_mb=%s highest_mb=%s restarts=%s",
            job_id, run.completed_cases, run.memory_mb, run.highest_memory_mb, run.restarts,
        )
        restarts = run.restarts + 1
        stuck = run.restarts > 0 and run.activity == "execution" and run.completed_cases <= run.cases_at_restart
        now = datetime.now(timezone.utc).isoformat()
        if stuck or restarts > _MOST_RESTARTS:
            error = _NO_PROGRESS.format(times=restarts)
            record.suite_run = run.model_copy(update={
                "status": "failed", "error": error, "updated_at": now, "restarts": restarts,
            }).model_dump(mode="json")
            await save_suite_iteration(db, job_id, run_id, "failed", error=error)
            await db.commit()
            return None
        record.suite_run = run.model_copy(update={
            "status": "queued", "updated_at": now, "restarts": restarts, "cases_at_restart": run.completed_cases,
        }).model_dump(mode="json")
        await db.commit()
        request = AutopilotSuiteRequest.model_validate(saved_request)
        return record.owner_id, request, bool(iteration.summary.get("sign_in_failed"))


async def _continue_lost_runs(settings: Settings) -> None:
    from app.api.routes import autopilot

    async with AsyncSessionLocal() as db:
        status = AutopilotJob.suite_run["status"].as_string()
        rows = (await db.execute(
            select(AutopilotJob.job_id, AutopilotJob.suite_run["run_id"].as_string())
            .where(
                AutopilotJob.target_kind == "web", status.in_(["queued", "running"]),
                AutopilotJob.stop_requested.is_(False),
            )
            # Runs that ended without a word long ago must not hide the recent ones.
            .order_by(AutopilotJob.updated_at.desc()).limit(20)
        )).all()
    for job_id, run_id in rows:
        if run_id in autopilot._ACTIVE_SUITE_RUNS:
            continue
        claimed = await _claim(job_id, run_id)
        if claimed is None:
            continue
        owner_id, request, sign_in_failed = claimed
        autopilot._ACTIVE_SUITE_RUNS.add(run_id)
        logger.warning("Continuing Autopilot run job_id=%s", job_id)
        await autopilot._execute_queued_suite(
            job_id, owner_id, run_id, request, settings, sign_in_failed=sign_in_failed, resumed=True,
        )


async def resume_lost_web_runs(settings: Settings) -> None:
    """Look for lost runs for some minutes after a start, and continue them one by one."""
    until = datetime.now(timezone.utc) + _LOOK_FOR
    while datetime.now(timezone.utc) < until:
        try:
            await _continue_lost_runs(settings)
        except Exception:
            logger.warning("Lost Autopilot runs could not be checked", exc_info=True)
        await asyncio.sleep(_LOOK_EVERY_SECONDS)


def memory_now() -> dict[str, int | None]:
    """What a run records with each sign of life, to explain a restart afterwards."""
    report = memory_report()
    return {"memory_mb": report["used_mb"], "highest_memory_mb": report["highest_mb"]}
