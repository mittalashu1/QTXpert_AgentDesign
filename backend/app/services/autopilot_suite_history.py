"""Save and retrieve Autopilot suite snapshots by run ID."""

from collections import Counter
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models.autopilot_job import AutopilotJob
from app.database.models.autopilot_suite_iteration import AutopilotSuiteIteration
from app.schemas.autopilot import (
    AutopilotSuiteHistory,
    AutopilotSuiteIterationSummary,
    AutopilotSuiteRequest,
    AutopilotSuiteResult,
    AutopilotSuiteSelection,
    AutopilotSuiteTestResult,
)
from app.schemas.execution import DashboardRun


_ENDED = frozenset({"completed", "failed", "stopped"})


def queued_suite_iteration(job_id: str, run_id: str, request: AutopilotSuiteRequest) -> AutopilotSuiteIteration:
    return AutopilotSuiteIteration(
        run_id=run_id, job_id=job_id, started_at=datetime.now(timezone.utc), status="queued",
        summary={
            "provider": request.provider,
            "device_name": request.device_name,
            "execution_mode": request.execution_mode,
            # Lets a run continue after a server restart. Secrets are not part of it.
            "request": request.model_dump(mode="json"),
            "selection": AutopilotSuiteSelection.model_validate(request.model_dump()).model_dump(mode="json"),
        },
    )


async def save_suite_iteration(
    db: AsyncSession,
    job_id: str,
    run_id: str,
    status: str,
    *,
    result: AutopilotSuiteResult | None = None,
    error: str | None = None,
) -> None:
    iteration = await db.get(AutopilotSuiteIteration, run_id)
    if iteration is None:
        if result is None:
            return
        # The synchronous suite endpoint creates its history entry on completion.
        iteration = AutopilotSuiteIteration(
            run_id=run_id, job_id=job_id,
            started_at=datetime.fromisoformat(result.started_at.replace("Z", "+00:00")),
            status=status, summary={},
        )
        db.add(iteration)
    elif iteration.job_id != job_id or iteration.status in {"completed", "failed"}:
        return
    iteration.status = status
    if result is not None:
        iteration.result = result.model_dump(mode="json")
        iteration.summary = {
            **iteration.summary,
            **result.model_dump(mode="json", exclude={"tests", "target_url", "continuation_token"}),
        }
    if error:
        iteration.summary = {
            **iteration.summary, "error": error, "finished_at": datetime.now(timezone.utc).isoformat(),
        }


def _history_scope(record: AutopilotJob):
    if not record.surface_key or record.project_id is None:
        return AutopilotSuiteIteration.job_id == record.job_id
    report_jobs = select(AutopilotJob.job_id).where(
        AutopilotJob.owner_id == record.owner_id,
        AutopilotJob.project_id == record.project_id,
        AutopilotJob.surface_key == record.surface_key,
    )
    return AutopilotSuiteIteration.job_id.in_(report_jobs)


def case_counts(summary: dict) -> dict[str, int]:
    """Split a run's cases so that the parts always add up to the total."""
    def count(field: str) -> int:
        value = summary.get(field)
        return max(0, value) if isinstance(value, int) else 0

    passed, failed = count("passed_count"), count("failed_count")
    total = max(count("selected_count"), passed + failed)
    # A run saves blocked cases in its skipped count.
    blocked = min(count("skipped_count"), total - passed - failed)
    return {
        "total": total, "passed": passed, "failed": failed, "blocked": blocked,
        "not_run": total - passed - failed - blocked,
    }


async def recent_project_runs(
    db: AsyncSession, owner_id: UUID, project_id: UUID, *, limit: int,
) -> list[DashboardRun]:
    """The project's newest Autopilot runs, without their case results."""
    iteration = AutopilotSuiteIteration
    rows = (await db.execute(
        select(
            iteration.run_id, iteration.job_id, iteration.started_at, iteration.status, iteration.summary,
            AutopilotJob.filename, AutopilotJob.target_url,
        )
        .join(AutopilotJob, AutopilotJob.job_id == iteration.job_id)
        .where(AutopilotJob.owner_id == owner_id, AutopilotJob.project_id == project_id)
        .order_by(iteration.started_at.desc(), iteration.run_id.desc())
        .limit(limit)
    )).mappings().all()
    return [DashboardRun(
        source="autopilot",
        run_id=row["run_id"],
        job_id=row["job_id"],
        name=row["target_url"] or row["filename"],
        status=row["status"],
        started_at=row["started_at"],
        finished_at=row["summary"].get("finished_at") if row["status"] in _ENDED else None,
        provider=row["summary"].get("provider"),
        device_name=row["summary"].get("device_name"),
        **case_counts(row["summary"]),
    ) for row in rows]


async def list_suite_iterations(
    db: AsyncSession, record: AutopilotJob, *, limit: int, offset: int, case_id: str | None = None,
) -> AutopilotSuiteHistory:
    iteration = AutopilotSuiteIteration
    scope = _history_scope(record)
    order = (iteration.started_at, iteration.run_id)
    query = select(
        iteration.run_id, iteration.job_id, iteration.started_at, iteration.status, iteration.summary,
        func.row_number().over(order_by=order).label("position"),
        func.count().over().label("total"),
    )
    if case_id:
        query = query.add_columns(iteration.result)
    query = query.where(scope).order_by(iteration.started_at.desc(), iteration.run_id.desc()).limit(limit).offset(offset)
    rows = (await db.execute(query)).mappings().all()
    summaries = []
    for row in rows:
        summary = row["summary"]
        case_result = None
        if case_id:
            case_result = next(
                (case for case in (row["result"] or {}).get("tests") or [] if case.get("test_id") == case_id),
                None,
            )
        summaries.append(AutopilotSuiteIterationSummary.model_validate({
            **summary,
            "run_id": row["run_id"],
            "job_id": row["job_id"],
            "iteration": row["position"],
            "status": row["status"],
            "outcome": summary.get("status"),
            # The result starts at the first case. The run started before that, to explore the app.
            "started_at": row["started_at"].isoformat(),
            "finished_at": summary.get("finished_at") if row["status"] in _ENDED else None,
            "blocked_count": case_counts(summary)["blocked"],
            "case_result": case_result,
        }))
    total = rows[0]["total"] if rows else 0
    if not rows and offset:
        total = await db.scalar(select(func.count()).select_from(iteration).where(scope)) or 0
    return AutopilotSuiteHistory(iterations=summaries, total=total)


async def get_suite_iteration(
    db: AsyncSession, record: AutopilotJob, run_id: str,
) -> AutopilotSuiteIteration | None:
    return await db.scalar(select(AutopilotSuiteIteration).where(
        AutopilotSuiteIteration.run_id == run_id, _history_scope(record),
    ))


async def latest_case_outcomes(
    db: AsyncSession, latest: AutopilotSuiteResult, current_case_ids: set[str],
) -> AutopilotSuiteResult:
    """Keep each current case's newest outcome within the same analysis."""
    if not current_case_ids:
        return latest
    outcomes = {case.test_id: case for case in latest.tests if case.test_id in current_case_ids}
    iteration = AutopilotSuiteIteration
    if current_case_ids.difference(outcomes):
        query = (
            # The whole result: Postgres reads one field only from fully valid text.
            select(iteration.result)
            .where(iteration.job_id == latest.job_id, iteration.status.in_([
                "completed", "failed", "stopped", "waiting_for_input",
            ]))
            .order_by(iteration.started_at.desc(), iteration.run_id.desc())
        )
        rows = await db.stream_scalars(query.execution_options(yield_per=10))
        try:
            async for result in rows:
                for case in (result or {}).get("tests") or []:
                    case_id = case.get("test_id")
                    if case_id in current_case_ids and case_id not in outcomes:
                        outcomes[case_id] = AutopilotSuiteTestResult.model_validate(case)
                if not current_case_ids.difference(outcomes):
                    break
        finally:
            await rows.close()

    counts = Counter(case.status for case in outcomes.values())
    pending = len(current_case_ids.difference(outcomes))
    if counts["failed"]:
        status = "partial" if counts["passed"] else "failed"
    elif counts["blocked"] or counts["skipped"] or pending:
        status = "partial" if counts["passed"] else "blocked"
    else:
        status = "passed"
    return latest.model_copy(update={
        "tests": list(outcomes.values()),
        "status": status,
        "selected_count": len(current_case_ids),
        "executed_count": counts["passed"] + counts["failed"],
        "passed_count": counts["passed"],
        "failed_count": counts["failed"],
        "deferred_count": counts["blocked"],
        "skipped_count": counts["skipped"],
        "remaining_count": pending,
    })
