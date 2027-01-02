"""Authenticated API endpoints for the unified Autopilot target runner."""
import asyncio
import hashlib
import json
import logging
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Awaitable, Callable, Optional, TypeVar
from uuid import UUID, uuid4
from urllib.parse import urlparse
from zipfile import BadZipFile, ZipFile

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Header, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.api.deps.auth_deps import get_current_user
from app.config import Settings, get_settings
from app.database.models.autopilot_execution import AutopilotExecution
from app.database.models.autopilot_input import AutopilotInputRecord
from app.database.models.autopilot_job import AutopilotJob, AutopilotSetupDraft, job_list_options, saved_analysis_sha
from app.database.models.autopilot_plan import AutopilotPlan
from app.database.models.autopilot_suite_iteration import AutopilotSuiteIteration
from app.database.models.confirmed_test_target import ConfirmedTestTarget
from app.database.models.autopilot_application_map import AutopilotApplicationMap
from app.database.models.autopilot_context_source import AutopilotContextSource
from app.database.models.document_intelligence import DocumentAnalysisRun
from app.database.models.execution import Defect, DefectStatus
from app.database.models.test_case import TestCase
from app.database.models.generation_run import GenerationRun, RunStatus
from app.database.models.test_case import Priority, RiskLevel, Severity, TestCaseType
from app.database.models.uploaded_asset import UploadedAsset
from app.database.models.user import User
from app.database.repositories.requirement_repository import ProjectRepository
from app.database.session import AsyncSessionLocal, get_db_session
from app.schemas.autopilot import (
    AutopilotBusinessAnswer,
    AutopilotBusinessAnswerRequest,
    AutopilotRepositoryInput,
    AutopilotRunDraft,
    AutopilotTargetKind,
    AutopilotTestDataSelection,
    AutopilotAnalysis,
    AutopilotExecutionMode,
    AutopilotInitialInput,
    AutopilotInputSubmission,
    AutopilotFixtureBatch,
    AutopilotFixtureEntry,
    AutopilotApplicationMap as AutopilotApplicationMapSchema,
    AutopilotAnalysisRerunRequest,
    AutopilotAutomationBundle,
    AutopilotContextRequest,
    AutopilotContextResponse,
    AutopilotDiscoveryRequest,
    AutopilotDiscoveryResult,
    AutopilotExecutionRecord,
    AutopilotExecutionRequest,
    AutopilotExecutionResult,
    AutopilotInputRequest,
    AutopilotJobStatus,
    AutopilotProviderStatus,
    AutopilotProvider,
    AutopilotProfileOption,
    AutopilotGenerationPlan,
    AutopilotPlanUpdateRequest,
    AutopilotCaseReviewUpdateRequest,
    AutopilotCaseApprovalRequest,
    AutopilotCaseLibraryResult,
    AutopilotReportDeletionResult,
    AutopilotResumeRequest,
    AutopilotSurface,
    AutopilotTest,
    AutopilotSetupProfile,
    AutopilotSetupUpdateRequest,
    AutopilotScopeSource,
    AutopilotTestAuditReport,
    AutopilotSuiteRequest,
    AutopilotSuiteHistory,
    AutopilotSuiteResult,
    AutopilotActivityStatus,
    TestSystemConfirmation,
    TestSystemStatus,
    AutopilotSuiteRunStatus,
    AutopilotSuiteTestResult,
)
from app.schemas.execution import AutopilotDefectCreate, DefectOut
from app.schemas.upload_repository import ReuseUploadedAssetRequest
from app.services.autopilot import (
    AutopilotPrototypeService,
    AutopilotStorageUnavailable,
    AutopilotUploadInvalid,
    AutopilotUploadTooLarge,
    build_report_tab_key,
    _is_uuid,
    build_surface_key,
    normalize_surface_identity,
)
from app.services.autopilot_discovery import AutopilotDiscoveryService
from app.services.autopilot_web import _CRAWL_LOW_MEMORY, _CRAWL_TIME_LIMIT, AutopilotWebService
from app.services.autopilot_context import default_context, get_profile, list_profiles
from app.services.autopilot_handoff import prepared_steps
from app.services.autopilot_ir import (
    AutopilotIRCompiler,
    bound_input_metadata,
    build_input_requests,
    credential_value_available,
    is_credential_bundle_label,
    is_blocking_input_request,
    starting_field_for_request,
)
from app.services.autopilot_report import build_test_audit_report
from app.services.autopilot_repository_selection import load_test_data_selection
from app.services.autopilot_outcomes import with_execution_evidence
from app.services.autopilot_test_data_workbook import (
    MAX_WORKBOOK_BYTES,
    export_workbook,
    fixture_submissions,
    import_workbook,
    pending_fixture_requests,
)
from app.services.autopilot_quick_check import quick_check_order
from app.services.autopilot_suite import AutopilotSuiteService
from app.services.autopilot_stop import AutopilotStopped, check_stop_requested, stop_requested, watch_stop_request
from app.services.autopilot_resume import memory_now
from app.services.autopilot_suite_history import (
    get_suite_iteration,
    latest_case_outcomes,
    list_suite_iterations,
    queued_suite_iteration,
    save_suite_iteration,
)
from app.services.device_farm import DeviceFarmService
from app.services.local_autopilot import LocalAndroidTarget
from app.services.autopilot_workflow import (
    build_application_map,
    build_execution_control_payload,
    build_generation_plan,
    find_duplicate_cases,
    phase_for_job,
    status_phase_for_job,
    SUITE_RUNNABLE_PHASES,
    transition_phase,
)
from app.services.autopilot_instructions import (
    DOCUMENT_BASELINE_HEADER,
    PROFILE_CONTEXT_SEPARATOR,
    REPOSITORY_CONTEXT_SEPARATOR,
    SERVER_ADDRESS_PREFIX,
    auth_binding_key,
    field_identity,
    is_server_address,
    parse_run_instructions,
    saved_run_brief,
)
from app.services.autopilot_progress import build_business_findings
from app.services.autopilot_input_store import (
    AutopilotInputStoreError,
    apply_submissions,
    list_metadata,
    resolve_value,
    resolve_value_by_label,
)
from app.services.confirmed_targets import find_confirmation, settings_for_target, target_identity
from app.services.defect_logging import safe_target_reference, secret_safe_text
from app.services.document_processor import UnsupportedDocumentTypeError, extract_text
from app.services.document_intelligence import DocumentIntelligenceService
from app.services.upload_repository import (
    UploadRepositoryInvalid,
    UploadRepositoryService,
    UploadRepositoryStorageUnavailable,
    UploadRepositoryTooLarge,
)

router = APIRouter(prefix="/autopilot", tags=["autopilot"])
logger = logging.getLogger(__name__)

def _log_checkpoint_submission_rejection(
    *, job_id: str, submitted_count: int, error: AutopilotInputStoreError
) -> None:
    """Log a checkpoint rejection without field values, keys, or secrets."""
    error_code = (
        "stale_input_key"
        if "no longer part of this analysis" in str(error)
        else "invalid_checkpoint_submission"
    )
    logger.warning(
        "Autopilot checkpoint submission rejected job_id=%s submitted_count=%s error_code=%s",
        job_id,
        submitted_count,
        error_code,
    )

_REPOSITORY_MATERIALIZATION_TASKS: set[str] = set()
_ACTIVE_SUITE_RUNS: set[str] = set()
_SUITE_CASES_CHECKED: dict[str, int] = {}
_SUITE_CASES_TOTAL: dict[str, int] = {}
_SUITE_CASES_WAITING: dict[str, int] = {}
_SUITE_STARTED: dict[str, float] = {}
# When a quick check starts no further case, in monotonic time.
_SUITE_DEADLINES: dict[str, float] = {}
# For a run that explores first: when it began, and the actions done and links left after the last pass.
_SUITE_EXPLORING: dict[str, tuple[float, int, int]] = {}
# Exploring ends here. What is left is explored by the next run.
_EXPLORE_LIMIT_SECONDS = 60 * 60
# An open page asks for the next pass within a few seconds, or within 30 after a lost answer.
_PAGE_IS_GONE_SECONDS = 45
_SUITE_RESTING: dict[str, bool] = {}
# An estimate from fewer cases than this would jump around.
_ESTIMATE_AFTER_CASES = 5
# Running discovery again always looks at the website again.
_WEB_MAP_REUSE = timedelta(minutes=60)
# An app changes only with a new upload, but what its server shows can change.
_APP_MAP_REUSE = timedelta(hours=24)
_RUN_STALE_AFTER = timedelta(minutes=30)
# A suite worker refreshes its run while it works, so a quiet run was lost in a
# restart and can be started again without waiting for the general limit.
_SUITE_HEARTBEAT_SECONDS = 45
_SUITE_STALE_AFTER = timedelta(minutes=5)
# Discovery refreshes its record every 45 seconds, also while it is stopping.
_DISCOVERY_STALE_AFTER = timedelta(minutes=3)
_DISCOVERY_LOST = (
    "Discovery ended early because the QTXpert server restarted. Pages saved by earlier passes were kept. "
    "Start discovery again to continue."
)
_ACTIVE_SUITE_STATUSES = frozenset({"queued", "running"})


def _suite_run_state(record: Optional[AutopilotJob]) -> Optional[AutopilotSuiteRunStatus]:
    raw = getattr(record, "suite_run", None)
    if not raw:
        return None
    run = AutopilotSuiteRunStatus.model_validate(raw)
    if run.status in _ACTIVE_SUITE_STATUSES:
        run = run.model_copy(update={"stop_requested": bool(getattr(record, "stop_requested", False))})
    if run.status in _ACTIVE_SUITE_STATUSES and run.run_id not in _ACTIVE_SUITE_RUNS:
        updated = datetime.fromisoformat(run.updated_at)
        if datetime.now(timezone.utc) - updated > _SUITE_STALE_AFTER:
            if run.stop_requested:
                return run.model_copy(update={"status": "stopped"})
            return run.model_copy(update={
                "status": "failed",
                "error": "The execution worker stopped responding. Completed results were kept.",
            })
    return run


def _workspace_activity(record: AutopilotJob, now: datetime) -> AutopilotActivityStatus | None:
    run = _suite_run_state(record)
    discovery = getattr(record, "activity_detail", None)
    if run and run.status in _ACTIVE_SUITE_STATUSES:
        checked = max(run.completed_cases, _SUITE_CASES_CHECKED.get(run.run_id, 0))
        selected = _SUITE_CASES_TOTAL.get(run.run_id) or run.completed_cases + run.remaining_cases
        # Cases that need setup belong to the run and are already blocked.
        waiting = _SUITE_CASES_WAITING.get(run.run_id, 0)
        checked, selected = checked + waiting, selected + waiting
        return AutopilotActivityStatus(
            job_id=record.job_id,
            run_id=run.run_id,
            state="stopping" if run.stop_requested else (
                "discovering" if run.activity == "discovery" and run.status == "running" else run.status
            ),
            cases_checked=checked if run.activity == "execution" else None,
            total_cases=selected if selected >= checked and selected > 0 else None,
            discovery=discovery if run.activity == "discovery" else None,
        )
    updated_at = record.updated_at
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    # Analysis has a worker timeout of at most 30 minutes. Old drafts can
    # survive a restart in the database.
    if now - updated_at <= (_DISCOVERY_STALE_AFTER if record.phase == "exploring" else _RUN_STALE_AFTER):
        if getattr(record, "stop_requested", False) and (
            record.phase == "exploring" or record.status in {"uploaded", "analyzing"}
        ):
            return AutopilotActivityStatus(job_id=record.job_id, state="stopping", discovery=discovery)
        if record.phase == "exploring":
            return AutopilotActivityStatus(job_id=record.job_id, state="discovering", discovery=discovery)
        if record.status == "uploaded":
            return AutopilotActivityStatus(job_id=record.job_id, state="queued", stage=getattr(record, "stage", None))
        if record.status == "analyzing":
            return AutopilotActivityStatus(
                job_id=record.job_id, state="analyzing", percent=record.progress, stage=getattr(record, "stage", None),
            )
    if record.status == "waiting_for_input":
        return AutopilotActivityStatus(
            job_id=record.job_id, state="waiting_for_input",
            run_id=run.run_id if run and run.status == "waiting_for_input" else None,
        )
    if (record.status == "stopped" or getattr(record, "stage", None) == "stopped") and (
        now - updated_at <= timedelta(minutes=10)
    ):
        return AutopilotActivityStatus(job_id=record.job_id, state="stopped")
    if run and run.status in {"completed", "failed", "stopped", "waiting_for_input"}:
        if (now - datetime.fromisoformat(run.updated_at)).total_seconds() <= 600:
            return AutopilotActivityStatus(job_id=record.job_id, run_id=run.run_id, state=run.status)
    return None


def _service(settings: Settings) -> AutopilotPrototypeService:
    return AutopilotPrototypeService(settings)


def _device_worker_was_lost(job: dict[str, Any], record: Optional[AutopilotJob]) -> bool:
    """Whether a stored running/exploring phase outlived the worker that set it."""
    raw = job.get("phase_updated_at") or job.get("updated_at") or getattr(record, "updated_at", None)
    if not raw:
        return False
    entered = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if entered.tzinfo is None:
        entered = entered.replace(tzinfo=timezone.utc)
    saved_run = getattr(record, "suite_run", None) or {}
    if saved_run.get("status") in _ACTIVE_SUITE_STATUSES:
        run = _suite_run_state(record)
        if run and run.status in _ACTIVE_SUITE_STATUSES:
            return False
        last_beat = datetime.fromisoformat(saved_run["updated_at"])
        if entered <= last_beat + timedelta(seconds=2 * _SUITE_HEARTBEAT_SECONDS):
            return True
    last_beat = getattr(record, "updated_at", None)
    if job.get("phase") != "exploring" or last_beat is None:
        return datetime.now(timezone.utc) - entered > _RUN_STALE_AFTER
    if last_beat.tzinfo is None:
        last_beat = last_beat.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - max(entered, last_beat) > _DISCOVERY_STALE_AFTER


def _resolved_autopilot_phase(job: dict[str, Any], record: Optional[AutopilotJob]) -> str:
    suite = getattr(record, "suite_execution", None) if record is not None else None
    phase = status_phase_for_job(job, durable_suite_execution=suite)
    if phase in {"running", "exploring"} and _device_worker_was_lost(job, record):
        return "failed"
    return phase


def _ensure_runtime_operation_available(
    job: dict[str, Any],
    record: Optional[AutopilotJob],
    operation: str,
    *,
    owning_run_id: Optional[str] = None,
) -> None:
    """Prevent two device-owning Autopilot operations from overlapping."""
    phase = _resolved_autopilot_phase(job, record)
    suite_run = _suite_run_state(record)
    if suite_run and suite_run.run_id != owning_run_id and suite_run.status in {"queued", "running"}:
        phase = "running"
    if phase in {"running", "exploring"}:
        activity = "suite execution" if phase == "running" else "Runtime Discovery"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot {operation} while {activity} is active for this target. Wait for it to finish, then retry.",
        )


async def _close_lost_phase(service: AutopilotPrototypeService, job: dict[str, Any], *, lost: bool) -> None:
    """End a phase whose worker was lost, once the new operation is saved.

    Saving the new operation refreshes the record, which would otherwise make
    the lost phase look active again and refuse the operation it belongs to.
    """
    if lost:
        await service.update_job(job["job_id"], phase="failed")


def _build_resumed_full_uat_suite_request(request: AutopilotDiscoveryRequest) -> AutopilotSuiteRequest:
    """Convert approved discovery settings into a full-UAT suite request.

    ``confirm_isolated_uat`` is present on the discovery request and is set
    again here only after the resume worker has revalidated that confirmation.
    Exclude it from copied values so Pydantic receives the keyword once.
    """
    discovery_values = request.model_dump(
        exclude={"observe_only", "max_screens", "max_actions", "confirm_isolated_uat"}
    )
    return AutopilotSuiteRequest(
        **discovery_values,
        execution_mode="full_uat",
        run_all_eligible=True,
        confirm_isolated_uat=True,
        include_deferred=True,
    )


def _repository_materialization_needs_initial_analysis(job: dict[str, Any]) -> bool:
    """Recover repository APKs only while their initial analysis is pending.

    A checkpoint resume temporarily uses status=analyzing, but it must not
    enqueue a second materialize-and-analyze worker from the polling endpoint.
    Partial reports also retain their plan and should be resumed through the
    checkpoint-aware flow rather than sent back through preflight.
    """
    if str(job.get("status") or "").strip().lower() not in {"uploaded", "analyzing"}:
        return False
    stage = str(job.get("stage") or "").strip().lower()
    if stage in {
        "validating_inputs",
        "input_collection",
        "ready_for_discovery",
        "runtime_discovery",
        "exploring",
        "case_review",
    }:
        return False
    return phase_for_job(job) not in {"completed", "partial", "blocked", "failed"}


def _apply_durable_suite_phase(result: AutopilotJobStatus, job: dict[str, Any], record: Optional[AutopilotJob]) -> AutopilotJobStatus:
    """Use the durable database suite snapshot when a manifest still says running."""
    if getattr(record, "status", None) == "stopped":
        return result.model_copy(update={"status": "stopped", "stage": "stopped", "stop_requested": True})
    if getattr(record, "stop_requested", False):
        result = result.model_copy(update={"stop_requested": True})
    if str(job.get("phase") or "") not in {"running", "exploring"}:
        return result
    recovered_phase = _resolved_autopilot_phase(job, record)
    if recovered_phase == result.phase:
        return result
    analysis = result.analysis
    if analysis is not None:
        analysis = analysis.model_copy(update={"phase": recovered_phase})
    changes: dict[str, Any] = {"phase": recovered_phase, "analysis": analysis}
    if recovered_phase == "failed" and str(job.get("phase")) == "exploring":
        changes |= {"checkpoint_message": _DISCOVERY_LOST, "error": _DISCOVERY_LOST}
    return result.model_copy(update=changes)


async def _materialize_repository_asset_and_analyze(
    settings: Settings,
    job_id: str,
    asset_id: UUID,
    owner_id: UUID,
) -> None:
    """Materialize a reusable mobile build after the 202 response is sent.

    Stored APK/IPA reuse must not hold the HTTP request open while a large R2
    object is copied to the worker. The task is idempotent so a status poll or
    process-restart recovery can safely enqueue it again.
    """
    service = _service(settings)
    try:
        # Clear only orphaned atomic-write files before starting another large
        # repository copy. Durable job manifests and source assets remain
        # untouched and can be reused for a retry.
        await service.cleanup_local_staging()
        logger.info(
            "Autopilot repository materialization started job_id=%s asset_id=%s",
            job_id,
            asset_id,
        )
        job = await service.load_job(job_id)
        if not _repository_materialization_needs_initial_analysis(job):
            return
        target = Path(job.get("apk_path") or service.root / job_id / Path(job.get("filename") or "application.apk").name)
        if not target.is_file():
            await service.update_job(job_id, artifact_materialization="materializing")
            async with AsyncSessionLocal() as session:
                await UploadRepositoryService.materialize(
                    session,
                    asset_id,
                    owner_id,
                    target,
                    settings=settings,
                )
        await service.update_job(
            job_id,
            apk_path=str(target),
            artifact_materialization="complete",
        )
        latest_job = await service.load_job(job_id)
        if not _repository_materialization_needs_initial_analysis(latest_job):
            logger.info(
                "Autopilot repository materialization skipped duplicate analysis job_id=%s",
                job_id,
            )
            return
        await service.analyze_safely(job_id)
        final_job = await service.load_job(job_id)
        logger.info(
            "Autopilot repository materialization and analysis finished job_id=%s asset_id=%s status=%s",
            job_id,
            asset_id,
            final_job.get("status"),
        )
    except Exception as exc:  # pragma: no cover - provider/storage specific
        logger.exception("Autopilot repository materialization failed job_id=%s asset_id=%s", job_id, asset_id)
        try:
            await service.update_job(
                job_id,
                status="failed",
                stage="failed",
                progress=100,
                error=(
                    "The stored mobile artifact could not be materialized for analysis. "
                    f"{type(exc).__name__}: {str(exc)[:700]}"
                ),
                artifact_materialization="failed",
            )
        except Exception:  # pragma: no cover - defensive local fallback
            logger.exception("Autopilot repository materialization failure could not be recorded job_id=%s", job_id)
    finally:
        _REPOSITORY_MATERIALIZATION_TASKS.discard(job_id)


def _queue_repository_materialization(
    background_tasks: BackgroundTasks,
    settings: Settings,
    job_id: str,
    asset_id: UUID,
    owner_id: UUID,
) -> None:
    """Queue one materialization task per in-process job."""
    if job_id in _REPOSITORY_MATERIALIZATION_TASKS:
        return
    _REPOSITORY_MATERIALIZATION_TASKS.add(job_id)
    logger.info(
        "Autopilot repository materialization queued job_id=%s asset_id=%s",
        job_id,
        asset_id,
    )
    background_tasks.add_task(
        _materialize_repository_asset_and_analyze,
        settings,
        job_id,
        asset_id,
        owner_id,
    )


async def _prepare_resume_target(
    settings: Settings,
    job_id: str,
    owner_id: UUID,
) -> str:
    """Ensure a mobile source is present before a background resume.

    The HTTP request and its BackgroundTask can observe different lifecycle
    points around a Render restart.  Materializing here makes resume safe even
    when the request could read a durable analysis but the worker cannot see
    the disposable APK path.
    """
    service = _service(settings)
    async with AsyncSessionLocal() as db:
        user = await db.scalar(select(User).where(User.id == owner_id))
        if user is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Autopilot owner was not found")
        job = await _require_owned_job(service, job_id, user, owner_id=owner_id)
        target_kind = str(job.get("target_kind") or "android")
        if target_kind != "web":
            await _ensure_local_artifact(db, service, job_id, user, owner_id=owner_id)
        return target_kind


async def _resume_analysis_background(
    settings: Settings,
    job_id: str,
    owner_id: UUID,
) -> None:
    """Resume a checkpoint after preparing any repository-backed artifact."""
    service = _service(settings)
    try:
        await _prepare_resume_target(settings, job_id, owner_id)
        # Runtime Discovery must be able to start before static plan
        # references (account role, reset hook, UAT oracle, etc.) are known.
        # The live target is what reveals the concrete login and field
        # checkpoints. The service still hard-stops when a discovered
        # credential request is pending.
        async with watch_stop_request(job_id):
            check_stop_requested()
            await service.resume_analysis(job_id, allow_runtime_discovery=True)
            check_stop_requested()
    except AutopilotStopped:
        await service.update_job(job_id, status="analyzed", stage="stopped", error=None)
    except Exception as exc:  # pragma: no cover - provider/storage specific
        logger.exception("Autopilot background resume failed job_id=%s", job_id)
        try:
            await service.update_job(
                job_id,
                status="failed",
                stage="failed",
                progress=100,
                error=(
                    "Autopilot could not resume the saved checkpoint. "
                    f"{type(exc).__name__}: {str(exc)[:700]}"
                ),
            )
        except Exception:
            logger.exception("Autopilot background resume failure could not be recorded job_id=%s", job_id)


def _effective_context(
    value: Optional[str],
    profile_id: str = "uae_fintech",
    *,
    target_kind: str = "android",
    target_url: str | None = None,
    application_name: str | None = None,
) -> str:
    """Ensure every entry point uses a safe context, including direct API clients."""
    cleaned = (value or "").strip()
    if cleaned:
        # Context is copied to the durable job snapshot and sent to the
        # planning model.  Apply the same redaction boundary used by the
        # service before either operation so a pasted password/token cannot
        # survive in a manifest, rerun or prompt.
        return AutopilotPrototypeService._redact_context(cleaned[:8000])
    platform = "Web" if target_kind == "web" else "iOS" if target_kind == "ios" else "Android"
    generated = default_context(
        application_name=application_name,
        platform=platform,
        profile_id=profile_id,
        target_url=target_url,
    )
    return AutopilotPrototypeService._redact_context(generated[:8000])


def _parse_document_asset_ids(value: object) -> list[UUID]:
    """Parse the JSON form field used by the multipart Autopilot endpoint."""
    if value is None or value == "":
        return []
    parsed: object = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="document_asset_ids must be a JSON array") from exc
    if not isinstance(parsed, list):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="document_asset_ids must be a JSON array")
    if len(parsed) > 20:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Select at most 20 supporting documents")
    result: list[UUID] = []
    for item in parsed:
        try:
            asset_id = UUID(str(item))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="One or more supporting document IDs are invalid") from exc
        if asset_id not in result:
            result.append(asset_id)
    return result


def _merge_document_asset_ids(*groups: list[UUID] | None) -> list[UUID]:
    """Merge document selections while respecting Autopilot's 20-document limit.

    A Document Intelligence baseline can contribute its own source assets in
    addition to documents selected in the Autopilot form.  Keep the baseline
    first (so its reviewed evidence is never dropped), de-duplicate IDs, and
    cap the combined selection at the same limit enforced by the form parser.
    """
    result: list[UUID] = []
    for group in groups:
        for asset_id in group or []:
            if asset_id in result:
                continue
            result.append(asset_id)
            if len(result) >= 20:
                return result
    return result


def _redact_document_excerpt(value: str) -> str:
    """Keep obvious credential values out of the model context."""
    # Keep Autopilot's document excerpts on the same redaction path as
    # Document Intelligence. This covers plain text, JSON/YAML key-value
    # pairs and bearer tokens without duplicating divergent regexes.
    return DocumentIntelligenceService._redact_sensitive_text(value)


async def _document_context(
    db: AsyncSession,
    user: User,
    project_id: Optional[UUID],
    document_asset_ids: list[UUID],
    settings: Settings,
) -> tuple[list[UUID], str]:
    """Validate selected repository documents and build a bounded context excerpt."""
    if not document_asset_ids:
        return [], ""
    query = select(UploadedAsset).where(
        UploadedAsset.id.in_(document_asset_ids),
        UploadedAsset.owner_id == user.id,
        UploadedAsset.status == "ready",
    )
    if project_id is not None:
        query = query.where(UploadedAsset.project_id == project_id)
    assets = [asset for asset in (await db.scalars(query)).all() if UploadRepositoryService.is_reusable_document(asset)]
    assets_by_id = {asset.id: asset for asset in assets}
    if len(assets_by_id) != len(document_asset_ids):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="One or more supporting documents were not found in this project")

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    excerpts: list[str] = []
    total_bytes = 0
    for asset_id in document_asset_ids:
        asset = assets_by_id[asset_id]
        chunks: list[bytes] = []
        asset_bytes = 0
        try:
            async for chunk in UploadRepositoryService.iter_content(db, asset.id, settings=settings):
                asset_bytes += len(chunk)
                total_bytes += len(chunk)
                if asset_bytes > max_bytes or total_bytes > max_bytes * 2:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=f"Supporting documents exceed the {settings.MAX_UPLOAD_SIZE_MB * 2}MB analysis context limit",
                    )
                chunks.append(chunk)
            text = extract_text(asset.filename, b"".join(chunks))
        except UnsupportedDocumentTypeError:
            # Keep the asset auditable even if its contents are not text
            # extractable; the target and user context still drive analysis.
            text = ""
        except UploadRepositoryStorageUnavailable as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="File storage is temporarily unavailable; retry after repository access recovers.",
            ) from exc
        safe_text = _redact_document_excerpt(text).strip()
        if safe_text:
            excerpts.append(f"[Repository document: {asset.filename}]\n{safe_text[:5000]}")
        else:
            excerpts.append(f"[Repository document: {asset.filename}]\nContent is stored in the project repository; text extraction is unavailable for this asset.")

    return document_asset_ids, "\n\n".join(excerpts)


def _context_with_documents(
    base_context: Optional[str],
    profile_id: str,
    document_excerpt: str,
    *,
    run_instructions: str | None = None,
    baseline_context: str = "",
    target_kind: str = "android",
    target_url: str | None = None,
    application_name: str | None = None,
) -> str:
    context = _effective_context(
        base_context,
        profile_id,
        target_kind=target_kind,
        target_url=target_url,
        application_name=application_name,
    )
    if baseline_context and not context.startswith(DOCUMENT_BASELINE_HEADER):
        context = f"{context}\n\n{baseline_context}"
    if run_instructions:
        context = f"{run_instructions}{PROFILE_CONTEXT_SEPARATOR}{context}"
    if document_excerpt:
        # Keep the user's scope ahead of supporting material in the bounded prompt.
        context_limit = max(6000, len(run_instructions or ""))
        context = f"{context[:context_limit]}{REPOSITORY_CONTEXT_SEPARATOR}\n{document_excerpt}"
    return context[:8000]


async def _document_analysis_baseline(
    db: AsyncSession,
    user: User,
    settings: Settings,
    run_id: UUID | None,
    project_id: UUID | None,
) -> tuple[UUID | None, list[UUID], str]:
    """Load a completed Document Intelligence baseline for a downstream run."""
    if run_id is None:
        return None, [], ""
    try:
        analysis_run = await DocumentIntelligenceService(db, settings).get_run(run_id, user.id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document Intelligence baseline not found") from exc
    if project_id is not None and analysis_run.project_id != project_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document Intelligence baseline is not in this project")
    if analysis_run.status != "completed":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Complete the Document Intelligence review before using its baseline")
    payload = DocumentIntelligenceService(db, settings).build_context_payload(analysis_run)
    # Autopilot accepts at most twenty supporting documents per run. The
    # baseline itself remains complete and auditable; only the prompt-side
    # attachment list is bounded here.
    return run_id, list(payload.get("asset_ids") or [])[:20], str(payload.get("context") or "")


def _canonical_profile_id(profile_id: str | None) -> str:
    return get_profile(profile_id).id


def _profile_id_from_legacy_context(value: object, fallback: str | None = None) -> str:
    """Recover a profile for jobs created before surface columns existed."""
    text = str(value or "")
    marker = re.search(r"^Profile category:\s*(.+)$", text, re.IGNORECASE | re.MULTILINE)
    if marker:
        requested = marker.group(1).strip().casefold()
        for profile in list_profiles():
            if profile.name.casefold() == requested:
                return profile.id
    return _canonical_profile_id(fallback)


def _record_surface_key(record: AutopilotJob) -> tuple[str, str, str, str]:
    """Return profile, target kind, identity and key for old or new rows."""
    target_kind = str(getattr(record, "target_kind", None) or "android").lower()
    if target_kind not in {"android", "ios", "web"}:
        target_kind = "android"
    profile_id = _profile_id_from_legacy_context(
        getattr(record, "context", None), getattr(record, "profile_id", None)
    )
    identity = str(getattr(record, "surface_identity", None) or "")
    if not identity:
        identity = normalize_surface_identity(
            target_kind,
            target_url=getattr(record, "target_url", None),
            artifact_sha256=saved_analysis_sha(record),
            filename=getattr(record, "filename", None),
        )
    key = str(getattr(record, "surface_key", None) or build_surface_key(profile_id, target_kind, identity))
    return profile_id, target_kind, identity, key


def _local_surface_key(job: dict) -> tuple[str, str, str, str]:
    """Return the same surface identity for a filesystem-only legacy job."""
    target_kind = str(job.get("target_kind") or "android").lower()
    if target_kind not in {"android", "ios", "web"}:
        target_kind = "android"
    profile_id = _profile_id_from_legacy_context(job.get("context"), job.get("profile_id"))
    identity = str(job.get("surface_identity") or "")
    if not identity:
        analysis = job.get("analysis") or {}
        identity = normalize_surface_identity(
            target_kind,
            target_url=job.get("target_url"),
            artifact_sha256=(analysis.get("sha256") if isinstance(analysis, dict) else None) or job.get("_analysis_sha256"),
            filename=job.get("filename"),
        )
    key = str(job.get("surface_key") or build_surface_key(profile_id, target_kind, identity))
    return profile_id, target_kind, identity, key


def _surface_details(
    profile_id: str | None,
    target_kind: str,
    *,
    target_url: str | None = None,
    artifact_sha256: str | None = None,
    filename: str | None = None,
) -> tuple[str, str, str]:
    """Return canonical profile, human-readable identity and indexed key."""
    canonical_profile = _canonical_profile_id(profile_id)
    identity = normalize_surface_identity(
        target_kind,
        target_url=target_url,
        artifact_sha256=artifact_sha256,
        filename=filename,
    )
    return canonical_profile, identity, build_surface_key(canonical_profile, target_kind, identity)


def _validate_requested_target(requested: str | None, actual: str) -> None:
    if requested is None or requested == actual:
        return
    expected = {"android": "Choose an APK for Android.", "ios": "Choose an IPA for iOS.", "web": "Enter a website URL."}
    raise HTTPException(status_code=400, detail=expected[requested])


def _matches_mobile_archive(file, target_kind: str) -> bool:
    try:
        with ZipFile(file) as archive:
            if target_kind == "android":
                return "AndroidManifest.xml" in archive.NameToInfo
            return any(re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", name) for name in archive.NameToInfo)
    except (BadZipFile, OSError, ValueError):
        return False


async def _upload_sha256(upload: UploadFile, max_bytes: int = 0) -> str:
    """Hash an uploaded binary in bounded chunks and rewind it for persistence."""
    hasher = hashlib.sha256()
    await upload.seek(0)
    total = 0
    while chunk := await upload.read(1024 * 1024):
        total += len(chunk)
        if max_bytes and total > max_bytes:
            await upload.seek(0)
            raise AutopilotUploadTooLarge(
                f"Mobile artifact exceeds the {max_bytes // (1024 * 1024)}MB Autopilot upload limit"
            )
        hasher.update(chunk)
    await upload.seek(0)
    return hasher.hexdigest()


def _sha256_path(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


async def _surface_matches(
    *,
    db: AsyncSession,
    service: AutopilotPrototypeService,
    user: User,
    project_id: Optional[UUID],
    surface_key: str,
) -> tuple[list[AutopilotJob], list[dict]]:
    """Find active versions in Postgres, falling back to local manifests."""
    records: list[AutopilotJob] = []
    try:
        query = select(AutopilotJob).options(*job_list_options()).where(
            AutopilotJob.owner_id == user.id,
            or_(AutopilotJob.surface_key == surface_key, AutopilotJob.surface_key == ""),
            AutopilotJob.status != "superseded",
        )
        # Do not apply the project predicate before reconstructing legacy
        # rows.  Builds uploaded before project-aware repository metadata was
        # introduced have a null project on both the job and asset; filtering
        # those rows here made the exact same APK look like a new surface on
        # every run.  The bounded repair below still rejects an asset already
        # assigned to another project.
        candidates = list((await db.scalars(query.order_by(AutopilotJob.created_at.desc()).limit(500))).all())
        records = []
        changed = False
        for record in candidates:
            if _record_surface_key(record)[3] != surface_key:
                continue
            if project_id is not None and record.project_id not in (None, project_id):
                continue
            asset = await _repair_legacy_repository_link(
                db,
                service,
                record,
                user,
                project_id=project_id,
            )
            if project_id is not None and asset is not None and asset.project_id not in (None, project_id):
                continue
            if project_id is not None and record.project_id is None:
                record.project_id = project_id
                changed = True
            records.append(record)
        if changed:
            await db.commit()
    except Exception as exc:  # pragma: no cover - exercised by degraded storage
        try:
            await db.rollback()
        except Exception:
            pass
        logger.info("Autopilot surface lookup fell back to local manifests: %s", exc)
    if records:
        return records, []
    local = await service.list_local_jobs(str(user.id), str(project_id) if project_id else None)
    return [], [
        job for job in local
        if _local_surface_key(job)[3] == surface_key and job.get("status") != "superseded"
    ]


async def _guard_surface(
    *,
    db: AsyncSession,
    service: AutopilotPrototypeService,
    user: User,
    project_id: Optional[UUID],
    profile_id: str,
    target_kind: str,
    target_url: str | None,
    artifact_sha256: str | None,
    filename: str | None,
    surface_action: str,
) -> tuple[str, str, str, int]:
    """Require an explicit choice when a profile/target/build already exists."""
    canonical_profile, identity, key = _surface_details(
        profile_id,
        target_kind,
        target_url=target_url,
        artifact_sha256=artifact_sha256,
        filename=filename,
    )
    db_records, local_jobs = await _surface_matches(
        db=db, service=service, user=user, project_id=project_id, surface_key=key
    )
    match_count = len(db_records) + len(local_jobs)
    next_version = 1
    if db_records:
        next_version = max(int(getattr(record, "surface_version", 1) or 1) for record in db_records) + 1
    elif local_jobs:
        next_version = max(int(job.get("surface_version") or 1) for job in local_jobs) + 1
    if match_count and surface_action not in {"new", "override"}:
        latest = db_records[0] if db_records else local_jobs[0]
        latest_job_id = latest.job_id if db_records else str(latest.get("job_id"))
        latest_created = latest.created_at.isoformat() if db_records else str(latest.get("created_at", ""))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "duplicate_surface",
                "message": (
                    "A Test & Audit Report already exists for this profile, target and build/URL. "
                    "Choose whether to keep it and create a new report tab, or override the existing tab."
                ),
                "surface_key": key,
                "surface_identity": identity,
                "existing_job_id": latest_job_id,
                "existing_created_at": latest_created,
                "actions": ["new", "override"],
            },
        )
    if match_count and surface_action == "override":
        try:
            for record in db_records:
                record.status = "superseded"
                record.stage = "superseded"
                record.error = "Superseded by a newer run for the same Autopilot surface."
            if db_records:
                await db.commit()
        except Exception as exc:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The previous Autopilot result could not be superseded; retry after storage recovers.",
            ) from exc
        # Keep the same state in the local manifest when this instance still
        # has one. ``load_job`` prefers that manifest for fast polling.
        for record in db_records:
            try:
                await service.update_job(
                    str(record.job_id),
                    status="superseded",
                    stage="superseded",
                    error="Superseded by a newer run for the same Autopilot surface.",
                )
            except (FileNotFoundError, ValueError):
                pass
        for job in local_jobs:
            try:
                await service.update_job(
                    str(job["job_id"]),
                    status="superseded",
                    stage="superseded",
                    error="Superseded by a newer run for the same Autopilot surface.",
                )
            except Exception:
                logger.info("Could not mark local Autopilot job superseded: %s", job.get("job_id"))
    return canonical_profile, identity, key, next_version


async def _active_project(
    db: AsyncSession,
    user: User,
    header_project_id: Optional[str],
    settings: Settings,
) -> Optional[UUID]:
    if not header_project_id:
        return None
    try:
        project_id = UUID(header_project_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid project context") from exc
    try:
        if await ProjectRepository(db).get_for_owner(project_id, user.id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    except HTTPException:
        raise
    except Exception as exc:  # pragma: no cover - exercised by an unavailable provider
        try:
            await db.rollback()
        except Exception:
            pass
        if settings.AUTOPILOT_DEGRADED_MODE_ENABLED:
            logger.warning("Project context validation skipped in degraded mode: %s", exc)
            return None
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Project storage is temporarily unavailable; check the database plan/quota and retry.",
        ) from exc
    return project_id


async def _require_owned_job(
    service: AutopilotPrototypeService,
    job_id: str,
    user: User,
    *,
    owner_id: Optional[UUID] = None,
):
    """Load a job and verify ownership without refreshing an expired User row."""
    try:
        job = await service.load_job(job_id)
    except AutopilotStorageUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Autopilot job storage is temporarily busy. Wait briefly, then retry.",
        ) from exc
    except (FileNotFoundError, ValueError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Autopilot job not found")
    # A previous rollback can expire the ORM instance supplied by the auth
    # dependency.  Callers that cross a repository/DB boundary pass the
    # immutable UUID captured at request entry; ordinary callers retain the
    # existing behaviour.
    expected_owner = owner_id if owner_id is not None else user.id
    if job.get("owner_id") != str(expected_owner):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Autopilot job not found")
    return job


async def _job_record(db: AsyncSession, job_id: str, owner_id: UUID) -> Optional[AutopilotJob]:
    return await db.scalar(
        select(AutopilotJob).where(
            AutopilotJob.job_id == job_id,
            AutopilotJob.owner_id == owner_id,
        )
    )


async def _safe_job_record(db: AsyncSession, job_id: str, owner_id: UUID) -> Optional[AutopilotJob]:
    """Read the durable job when available without breaking local fallback paths."""
    try:
        return await _job_record(db, job_id, owner_id)
    except Exception as exc:  # pragma: no cover - exercised by unavailable production DBs
        try:
            await db.rollback()
        except Exception:
            pass
        logger.warning("Autopilot durable job read skipped: %s", exc)
        return None


async def _settings_for_job(
    db: AsyncSession, settings: Settings, record: Optional[AutopilotJob],
) -> Settings:
    """Apply the owner's confirmation that this app or website is a test system."""
    if record is None:
        return settings
    return await settings_for_target(db, settings, getattr(record, "project_id", None), *target_identity(record))


async def _link_repository_asset(
    db: AsyncSession,
    service: AutopilotPrototypeService,
    job_id: str,
    asset_id: UUID,
) -> None:
    await service.update_job(job_id, repository_asset_id=str(asset_id))
    try:
        record = await db.scalar(select(AutopilotJob).where(AutopilotJob.job_id == job_id))
        if record is not None:
            record.repository_asset_id = asset_id
            await db.commit()
    except Exception as exc:  # pragma: no cover - degraded DB fallback
        try:
            await db.rollback()
        except Exception:
            pass
        logger.warning("Autopilot repository link write skipped: %s", exc)


def _job_analysis_sha(job: object) -> str:
    """Read a content hash from either a durable row or a local manifest."""

    value = str(saved_analysis_sha(job) or "").strip().lower()
    return value if re.fullmatch(r"[0-9a-f]{64}", value) else ""


async def _repair_legacy_repository_link(
    db: AsyncSession,
    service: AutopilotPrototypeService,
    record: AutopilotJob,
    user: User,
    *,
    project_id: Optional[UUID] = None,
) -> Optional[UploadedAsset]:
    """Repair one old APK/IPA job without crossing project boundaries.

    The repository migration added ``repository_asset_id`` after older
    Autopilot jobs had already been created.  When that link is absent, use
    the immutable analysis hash (or exact filename as a last resort) to find
    the owner's existing binary, then attach it to both durable stores.  A
    project already assigned to another asset/job is never overwritten.
    """

    target_kind = str(getattr(record, "target_kind", None) or "android").lower()
    if target_kind == "web":
        return None
    active_project = project_id or getattr(record, "project_id", None)
    asset: Optional[UploadedAsset] = None
    raw_asset_id = getattr(record, "repository_asset_id", None)
    if raw_asset_id is not None:
        try:
            asset = await db.scalar(
                select(UploadedAsset).where(
                    UploadedAsset.id == raw_asset_id,
                    UploadedAsset.owner_id == user.id,
                    UploadedAsset.status == "ready",
                )
            )
        except Exception:
            await db.rollback()
            asset = None
    if asset is not None and active_project is not None and asset.project_id not in (None, active_project):
        # The stale foreign key points at another project.  Do not reuse it;
        # try an immutable-hash match scoped to the current project instead.
        asset = None
    if asset is None:
        asset = await UploadRepositoryService.find_owned_mobile_asset(
            db,
            user.id,
            project_id=active_project,
            sha256=_job_analysis_sha(record),
            filename=getattr(record, "filename", None),
        )
        if active_project is None and asset is not None and asset.project_id is not None:
            # An unscoped legacy job may only adopt an unscoped asset.  Never
            # infer a project from a binary that already belongs elsewhere.
            asset = None
    if asset is None:
        return None
    changed = False
    if active_project is not None and asset.project_id is None:
        asset.project_id = active_project
        changed = True
    if getattr(record, "repository_asset_id", None) != asset.id:
        record.repository_asset_id = asset.id
        changed = True
    if active_project is not None and getattr(record, "project_id", None) is None:
        record.project_id = active_project
        changed = True
    if changed:
        await db.commit()
        try:
            await db.refresh(record)
            await db.refresh(asset)
        except Exception:
            # The link is already durable.  A degraded refresh must not make
            # the caller lose the asset it just repaired.
            logger.info("Legacy repository link refresh skipped job_id=%s", record.job_id, exc_info=True)
        try:
            await service.update_job(
                record.job_id,
                repository_asset_id=str(asset.id),
                project_id=str(active_project) if active_project is not None else None,
            )
        except (FileNotFoundError, ValueError):
            logger.info("Legacy repository link manifest mirror skipped job_id=%s", record.job_id)
    return asset


async def _ensure_local_artifact(
    db: AsyncSession,
    service: AutopilotPrototypeService,
    job_id: str,
    user: User,
    *,
    owner_id: Optional[UUID] = None,
) -> Path:
    # R2 materialization releases the database session with a rollback before
    # copying a large object. Rollback expires ORM instances, so keep the
    # immutable owner id and never read ``user.id`` after that await.
    immutable_owner_id = owner_id or user.id
    job = await _require_owned_job(service, job_id, user, owner_id=immutable_owner_id)
    if str(job.get("target_kind") or "android") == "web":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Website jobs do not have a mobile artifact.")
    path_value = job.get("apk_path")
    if path_value and Path(path_value).is_file():
        return Path(path_value)

    record = await _safe_job_record(db, job_id, immutable_owner_id)
    # Older manifests may carry the project on the job while the durable
    # Autopilot row still has a null project_id.  Resolve that context once so
    # repository repair and materialisation cannot silently fall back to an
    # unscoped (or another project's) APK.
    active_project_id: Optional[UUID] = None
    raw_project_id = (
        getattr(record, "project_id", None)
        if record is not None
        else job.get("project_id")
    ) or job.get("project_id")
    if raw_project_id:
        try:
            active_project_id = UUID(str(raw_project_id))
        except (TypeError, ValueError):
            active_project_id = None
    # The local manifest is deliberately the first durable fallback after a
    # Render restart.  Older rows can have the repository link in that
    # manifest even when the ORM row is briefly unavailable or was written by
    # an earlier deployment, so accept either source after ownership has been
    # verified by ``_require_owned_job`` above.
    asset_id = record.repository_asset_id if record is not None else None
    if record is not None:
        repaired = await _repair_legacy_repository_link(
            db,
            service,
            record,
            user,
            project_id=active_project_id,
        )
        if repaired is not None:
            asset_id = repaired.id
    if asset_id is None:
        raw_asset_id = job.get("repository_asset_id")
        if raw_asset_id and _is_uuid(raw_asset_id):
            asset_id = UUID(str(raw_asset_id))
    if asset_id is not None:
        # A stale repository_asset_id must never cross project boundaries.  If
        # its owner/status/project no longer match, discard the link and let
        # the exact hash/filename repair below find the correct project asset.
        try:
            linked_asset = await db.scalar(
                select(UploadedAsset).where(
                    UploadedAsset.id == asset_id,
                    UploadedAsset.owner_id == immutable_owner_id,
                    UploadedAsset.status == "ready",
                )
            )
        except Exception:
            await db.rollback()
            linked_asset = None
        if linked_asset is None or (
            active_project_id is not None
            and linked_asset.project_id not in (None, active_project_id)
        ):
            asset_id = None
        elif active_project_id is not None and linked_asset.project_id is None:
            linked_asset.project_id = active_project_id
            await db.commit()
    if asset_id is None:
        # Filesystem-only manifests from the pre-repository deployment can
        # still be repaired when the corresponding owned object exists.
        manifest_project = active_project_id
        asset = await UploadRepositoryService.find_owned_mobile_asset(
            db,
            immutable_owner_id,
            project_id=manifest_project,
            sha256=_job_analysis_sha(job),
            filename=job.get("filename"),
        )
        if manifest_project is None and asset is not None and asset.project_id is not None:
            asset = None
        if asset is not None:
            asset_id = asset.id
            if manifest_project is not None and asset.project_id is None:
                asset.project_id = manifest_project
                await db.commit()
            try:
                await service.update_job(
                    job_id,
                    repository_asset_id=str(asset.id),
                    project_id=str(manifest_project) if manifest_project is not None else None,
                )
            except (FileNotFoundError, ValueError):
                logger.info("Legacy repository manifest repair skipped job_id=%s", job_id)
    if asset_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The original mobile artifact predates the Upload Repository and is no longer available. "
                "Upload it once more; future runs can reuse it from Test Data → Uploads."
            ),
        )

    target = service.root / job_id / Path(job.get("filename") or "application.apk").name
    try:
        await UploadRepositoryService.materialize(db, asset_id, immutable_owner_id, target, settings=service.settings)
    except FileNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stored APK was not found")
    await service.update_job(job_id, apk_path=str(target))
    return target


def _local_autopilot_options(
    record: AutopilotJob | None, request: AutopilotExecutionRequest, analysis: AutopilotAnalysis | None,
) -> dict:
    if request.provider != "local_runner":
        return {}
    if (
        record is None or record.target_kind != "android" or not record.project_id
        or not record.repository_asset_id or not request.local_runner_id
        or analysis is None or not analysis.package_name or not analysis.sha256
    ):
        raise HTTPException(
            status_code=409,
            detail="Select a paired Android device and analyze an APK stored in this project's repository.",
        )
    if request.appium_url or request.appium_app:
        raise HTTPException(status_code=400, detail="The paired runner uses the project APK and its configured local Appium.")
    return {"local_target": LocalAndroidTarget(
        runner_id=request.local_runner_id,
        owner_id=record.owner_id,
        project_id=record.project_id,
        asset_id=record.repository_asset_id,
        device_name=request.device_name,
        package_name=analysis.package_name,
        sha256=analysis.sha256,
        version_code=analysis.version_code,
    )}


async def _refresh_mobile_analysis_identity(
    service: AutopilotPrototypeService,
    job_id: str,
    analysis: Optional[AutopilotAnalysis],
    artifact_path: Path,
) -> Optional[AutopilotAnalysis]:
    """Recover launch identity for legacy jobs before Runtime Discovery.

    A job created by an older worker may have completed the 64 MB-safe APK
    analysis without a package/activity because it only inventoried the ZIP.
    Runtime Discovery cannot launch such a job deterministically and falls
    back to the Android system navigation surface.  Re-read only the bounded
    manifest (or the normal lightweight parser for small builds), fill missing
    identity fields, and persist the refreshed analysis before Appium is
    contacted.  Existing tests, context, documents and provenance are kept
    intact; this helper never reads or writes checkpoint values.
    """
    if analysis is None or not artifact_path.is_file():
        return analysis
    if analysis.target_kind == "web":
        return analysis
    needs_manifest_facts = (
        analysis.target_kind == "android"
        and not analysis.manifest_metadata_complete
    )
    if analysis.package_name and analysis.main_activity and not needs_manifest_facts:
        return analysis

    try:
        if needs_manifest_facts and analysis.package_name and analysis.main_activity:
            # Reuse only the bounded manifest reader for an already-identified
            # APK; refreshing security facts must not trigger the large
            # resource-table parser again.
            analyzer = service._bounded_apk_manifest_metadata
        else:
            analyzer = (
                service._analyze_ipa_sync
                if artifact_path.suffix.lower() == ".ipa"
                else service._analyze_apk_sync
            )
        metadata = await asyncio.to_thread(analyzer, artifact_path)
    except Exception as exc:  # pragma: no cover - corrupt/removed repository asset
        logger.warning(
            "Autopilot legacy identity refresh skipped job_id=%s: %s",
            job_id,
            type(exc).__name__,
        )
        return analysis
    if not metadata:
        return analysis

    # Never overwrite a value already established by a newer analysis.  Only
    # fill gaps that are necessary for the provider launch contract, plus
    # harmless static metadata that helps the report explain the target.
    updates: dict[str, object] = {}
    for field in (
        "app_name",
        "package_name",
        "version_name",
        "version_code",
        "min_sdk",
        "target_sdk",
        "main_activity",
        "activities",
        "services",
        "receivers",
        "permissions",
        "debuggable",
        "file_count",
        "size_bytes",
    ):
        value = metadata.get(field)
        current = getattr(analysis, field, None)
        if value in (None, "", []):
            continue
        if current in (None, "", []):
            updates[field] = value
    if metadata.get("manifest_metadata_complete") and not analysis.manifest_metadata_complete:
        updates["manifest_metadata_complete"] = True
        updates["manifest_components"] = metadata.get("manifest_components", [])
        updates["security_settings"] = metadata.get("security_settings")
        # A previously stored large-APK analysis may have only launch
        # identity. Replace those manifest-derived fields with facts from the
        # bounded parser while keeping all generated tests and provenance.
        if "permissions" in metadata:
            updates["permissions"] = metadata["permissions"]
        if "debuggable" in metadata:
            updates["debuggable"] = metadata["debuggable"]
    metadata_warnings = [str(item) for item in (metadata.get("warnings") or []) if str(item).strip()]
    if metadata_warnings:
        merged_warnings = list(dict.fromkeys([*(analysis.warnings or []), *metadata_warnings]))
        if merged_warnings != list(analysis.warnings or []):
            updates["warnings"] = merged_warnings[-40:]
    if not updates:
        return analysis

    refreshed = analysis.model_copy(update=updates)
    try:
        metadata_path = service._metadata_path(job_id)
        await asyncio.to_thread(
            metadata_path.write_text,
            refreshed.model_dump_json(indent=2),
            "utf-8",
        )
    except Exception as exc:  # pragma: no cover - filesystem/storage degraded
        logger.warning(
            "Autopilot legacy identity manifest write skipped job_id=%s: %s",
            job_id,
            type(exc).__name__,
        )
        return analysis

    # Keep the durable row in sync when it is available. The manifest write
    # above is sufficient for a same-instance discovery; this best-effort
    # mirror makes the repair survive a Render restart without making a
    # database outage block a valid device run.
    try:
        job = await service.load_job(job_id)
        await service._persist_job(job, analysis=refreshed.model_dump(mode="json"))
    except Exception:
        logger.info("Autopilot legacy identity durable mirror skipped job_id=%s", job_id, exc_info=True)
    return refreshed


async def _mark_repository_available(
    db: AsyncSession,
    result: AutopilotJobStatus,
    owner_id: UUID,
) -> AutopilotJobStatus:
    if result.artifact_available:
        return result
    record = await _safe_job_record(db, result.job_id, owner_id)
    if record is not None and record.repository_asset_id is not None:
        result.artifact_available = True
    return result


def _parse_initial_inputs(raw_value: str) -> list[AutopilotInitialInput]:
    """Validate write-only start inputs without reflecting their contents."""
    try:
        values = json.loads(raw_value or "[]")
        if not isinstance(values, list) or len(values) > 50:
            raise ValueError("invalid list")
        inputs = [AutopilotInitialInput.model_validate(value) for value in values]
        seen: set[tuple[str, str]] = set()
        credential_count = 0
        for item in inputs:
            label = " ".join(item.label.split()).casefold()
            identity = (item.category, label)
            if not label or identity in seen:
                raise ValueError("duplicate or empty label")
            seen.add(identity)
            if item.category == "credential":
                credential_count += 1
        if credential_count > 1:
            raise ValueError("multiple credential bundles")
        return inputs
    except Exception as exc:
        # Pydantic's detailed exception can include the submitted value. Keep
        # the response intentionally generic for this write-only boundary.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="One or more starting inputs are invalid. Check labels and values, then try again.",
        ) from exc


def _initial_input_identity(label: str) -> str:
    return " ".join(str(label or "").split()).casefold()


def _initial_input_key(item: AutopilotInitialInput) -> str:
    if item.category == "credential" and not item.credential_field:
        return "credential_reference"
    digest = hashlib.sha256(field_identity(item.label).encode("utf-8")).hexdigest()[:24]
    return f"{'initial_auth' if item.credential_field else 'initial_data'}_{digest}"


def _starting_instructions(
    raw: object,
    inputs: list[AutopilotInitialInput],
    reuse: bool,
) -> tuple[str | None, list[AutopilotInitialInput], bool, list[str] | None]:
    if raw is None:
        return None, inputs, reuse, None
    try:
        brief = parse_run_instructions(raw, initial_inputs=inputs)
    except ValueError as exc:
        # Do not return submitted values even when validation rejects the brief.
        detail = str(exc) if type(exc) is ValueError else "Check the labels and values in Run instructions."
        raise HTTPException(status_code=400, detail=detail) from None
    combined = {_initial_input_key(item): item for item in [*inputs, *brief.inputs]}
    if len(combined) > 50:
        raise HTTPException(status_code=400, detail="Use at most 50 starting inputs.")
    instructions = AutopilotPrototypeService._redact_context(brief.context)[:8000]
    return instructions, list(combined.values()), reuse if brief.reuse is None else brief.reuse, brief.modules


async def _save_initial_autopilot_inputs(
    *,
    db: AsyncSession,
    settings: Settings,
    service: AutopilotPrototypeService,
    job_id: str,
    owner_id: UUID,
    initial_inputs: list[AutopilotInitialInput],
    save_for_reuse: bool,
    reuse_existing_test_data: bool,
    safe_authentication_approved: bool,
    execution_mode: AutopilotExecutionMode,
    saved_run_instructions: str | None,
    scope_modules: list[str] | None = None,
    analysis_request_id: UUID | None = None,
    test_data_selection: AutopilotTestDataSelection | None = None,
    commit: bool = True,
) -> None:
    """Encrypt supplied values before analysis or device execution."""
    record = await _safe_job_record(db, job_id, owner_id)
    if record is None:
        if initial_inputs or reuse_existing_test_data or (
            test_data_selection and (test_data_selection.record_ids or test_data_selection.file_ids)
        ):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Secure Test Data storage is unavailable. No analysis was started; restore storage and retry.",
            )
        await service.update_job(job_id, setup_profile={
            "preferred_execution_mode": execution_mode,
            "reuse_existing_test_data": False,
            "safe_authentication_approved": False,
            "saved_inputs": [],
            "input_decisions": {},
            "scope_modules": scope_modules or [],
            "progressive_intake": scope_modules is not None,
            "saved_run_instructions": saved_run_instructions,
            "analysis_request_id": str(analysis_request_id) if analysis_request_id else None,
        })
        return

    prior_selection = (getattr(record, "setup_profile", None) or {}).get("test_data_selection")
    if test_data_selection is None and prior_selection is not None:
        test_data_selection = AutopilotTestDataSelection.model_validate(prior_selection)
    selected_records = {}
    if test_data_selection is not None:
        try:
            selected_records, file_inputs = await load_test_data_selection(db, settings, record, test_data_selection)
            combined = {_initial_input_key(item): item for item in [*file_inputs, *initial_inputs]}
            if len(combined) > 50:
                raise HTTPException(status_code=400, detail="Use at most 50 starting inputs across Run instructions and Test Data files.")
        except HTTPException as exc:
            if commit and record.status == "uploaded":
                await db.rollback()
                await service.update_job(job_id, status="failed", stage="failed", error=exc.detail)
            raise
        initial_inputs = list(combined.values())

    bound_at = datetime.now(timezone.utc)
    requests: dict[str, AutopilotInputRequest] = {}
    submissions: list[AutopilotInputSubmission] = []
    direct_identities: set[tuple[str, str]] = set()
    credential_available = False
    for item in initial_inputs:
        key = _initial_input_key(item)
        label = "UAT sign-in credentials" if key == "credential_reference" else " ".join(item.label.split())
        category = item.category
        requests[key] = AutopilotInputRequest(
            key=key,
            label=label,
            category=category,
            reason="Provided in Run Instructions for a matching observed input.",
            sensitive=category == "credential",
            source="runtime",
            question=(
                "Use this non-production account only when a live sign-in screen is observed."
                if category == "credential"
                else "Use this provided value only for a matching observed test-data field."
            ),
            format_hint="Encrypted at rest; excluded from analysis context, model prompts, logs and API responses.",
            credential_bundle=key == "credential_reference",
        )
        submissions.append(AutopilotInputSubmission(
            key=key,
            decision="provide",
            value=item.value,
            save_for_reuse=save_for_reuse or (saved_run_instructions is not None and category == "credential"),
        ))
        credential_available = credential_available or category == "credential"
        direct_identities.add((category, field_identity(label)))

    for key, item in selected_records.items():
        if (
            key in requests or (item.category, field_identity(item.label)) in direct_identities
            or ("credential_reference" in requests and item.category == "credential" and field_identity(item.label) in {"username", "password"})
        ):
            continue
        requests[key] = AutopilotInputRequest(
            key=key, category=item.category, label=item.label,
            reason="Selected from this project's Test Data repository.",
            source="plan" if item.source == "plan" else "runtime", reference_present=True, status="saved",
            sensitive=item.category == "credential",
            credential_bundle=key == "credential_reference" and item.category == "credential",
        )
        submissions.append(AutopilotInputSubmission(key=key, decision="reuse", save_for_reuse=False))
        credential_available = credential_available or item.category == "credential"
        direct_identities.add((item.category, field_identity(item.label)))

    if reuse_existing_test_data:
        try:
            saved = await list_metadata(
                db, record.owner_id, record.project_id, (record.surface_key or job_id)[:128],
                reuse_for_job=record,
            )
        except Exception as exc:
            await db.rollback()
            logger.warning("Autopilot saved-input lookup failed job_id=%s", job_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Saved Test Data could not be loaded. No analysis was started; retry when storage is available.",
            ) from exc
        for item in saved:
            if (
                not item.save_for_reuse
                or not item.has_value
                or item.category == "approval"
                or item.key in requests
                or (item.category, field_identity(item.label)) in direct_identities
                or (
                    "credential_reference" in requests
                    and item.category == "credential"
                    and field_identity(item.label) in {"username", "password"}
                )
            ):
                continue
            requests[item.key] = AutopilotInputRequest(
                key=item.key,
                label=item.label,
                category=item.category,
                reason="Previously saved encrypted Test Data selected for reuse on this app.",
                sensitive=item.category == "credential",
                status="saved",
                reference_present=True,
                source="plan" if item.source == "plan" else "runtime",
                credential_bundle=item.category == "credential" and item.key == "credential_reference",
            )
            submissions.append(AutopilotInputSubmission(
                key=item.key,
                decision="reuse",
                save_for_reuse=True,
            ))
            credential_available = credential_available or item.category == "credential"

    try:
        decisions, saved_metadata = await apply_submissions(
            db, settings, record, submissions, requests, prefer_last_used_credentials=True,
            **({"selected_records": selected_records} if selected_records else {}),
        )
        profile = dict(record.setup_profile or {})
        if test_data_selection is not None:
            profile["test_data_selection"] = test_data_selection.model_dump(mode="json")
        if analysis_request_id is not None:
            profile["analysis_request_id"] = str(analysis_request_id)
        if scope_modules is not None:
            profile["scope_modules"] = scope_modules
            profile["progressive_intake"] = True
            if record.surface_key:
                past_answers = await db.scalars(
                    select(AutopilotJob.setup_profile["business_answers"]).where(
                        AutopilotJob.owner_id == record.owner_id,
                        AutopilotJob.project_id == record.project_id,
                        AutopilotJob.surface_key == record.surface_key,
                        AutopilotJob.job_id != record.job_id,
                    ).order_by(AutopilotJob.updated_at.desc()).limit(50)
                )
                answers = dict()
                for history in [profile.get("business_answers"), *past_answers.all()]:
                    for item in history or []:
                        answer = AutopilotBusinessAnswer.model_validate(item)
                        prior = answers.get(answer.finding_id)
                        if prior is None or prior.saved_at < answer.saved_at:
                            answers[answer.finding_id] = answer
                profile["business_answers"] = [
                    answer.model_dump(mode="json")
                    for answer in sorted(answers.values(), key=lambda item: item.saved_at)[-50:]
                ]
        profile.pop("input_submissions", None)
        if decisions.get("credential_reference") in {"provide", "reuse"}:
            profile["sign_in_bundle_bound_at"] = bound_at.isoformat()
        elif not reuse_existing_test_data:
            profile.pop("sign_in_bundle_bound_at", None)
        prior_decisions = dict(profile.get("input_decisions") or {})
        prior_decisions.update(decisions)
        profile.update({
            "saved_run_instructions": saved_run_instructions,
            "preferred_execution_mode": execution_mode,
            "reuse_existing_test_data": reuse_existing_test_data,
            "safe_authentication_approved": bool(
                credential_available and (safe_authentication_approved or any(
                    item.category == "credential" for item in selected_records.values()
                ))
            ),
            "input_decisions": prior_decisions,
            "saved_inputs": [item.model_dump(mode="json") for item in saved_metadata],
            "skipped_input_keys": sorted(key for key, value in prior_decisions.items() if value == "skip"),
            "random_input_keys": sorted(key for key, value in prior_decisions.items() if value == "random"),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        safe_profile = _setup_profile(job_id, profile).model_dump(mode="json")
        safe_profile.pop("input_submissions", None)
        record.setup_profile = safe_profile
        if commit:
            await db.commit()
    except AutopilotInputStoreError as exc:
        await db.rollback()
        _log_checkpoint_submission_rejection(job_id=job_id, submitted_count=len(submissions), error=exc)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        await db.rollback()
        logger.exception("Autopilot starting-input persistence failed job_id=%s", job_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Starting inputs could not be saved securely. No analysis was started; retry when storage is available.",
        ) from exc

    # The local job manifest is a fallback for reads after a restart. It gets
    # safe metadata and decisions only; values stay exclusively in ciphertext.
    if commit:
        await service.update_job(job_id, setup_profile=safe_profile)


async def _prepare_runtime_test_data(
    db: AsyncSession,
    settings: Settings,
    service: AutopilotPrototypeService,
    record: AutopilotJob,
    payload: AutopilotExecutionRequest,
    *,
    commit: bool,
) -> None:
    """Bind instructions and saved inputs before the run is handed to a device."""
    if payload.run_instructions is None and payload.reuse_existing_test_data is None and payload.test_data_selection is None:
        return
    profile = record.setup_profile or {}
    reuse = payload.reuse_existing_test_data
    if reuse is None:
        reuse = profile.get("reuse_existing_test_data", True)
    if payload.run_instructions is None and (
        payload.test_data_selection is None
        or payload.test_data_selection.model_dump(mode="json") == profile.get("test_data_selection")
    ):
        # The automatic first pass must keep values supplied during analysis.
        setup = _setup_profile(record.job_id, profile)
        if (
            (reuse or not setup.reuse_existing_test_data)
            and setup.safe_authentication_approved
            and credential_value_available(setup)
        ):
            if commit:
                # Release the caller's row lock. Discovery updates this job from
                # another session and would otherwise wait for its own request.
                await db.commit()
            return

    instructions, inputs, reuse, modules = _starting_instructions(payload.run_instructions, [], reuse)
    await _save_initial_autopilot_inputs(
        db=db, settings=settings, service=service,
        job_id=record.job_id, owner_id=record.owner_id, initial_inputs=inputs,
        save_for_reuse=payload.save_initial_inputs_for_reuse,
        reuse_existing_test_data=reuse, safe_authentication_approved=True,
        execution_mode=(
            payload.execution_mode if isinstance(payload, AutopilotSuiteRequest)
            else profile.get("preferred_execution_mode") or "functional"
        ),
        saved_run_instructions=instructions or profile.get("saved_run_instructions") or (
            "" if payload.run_instructions is not None else None
        ),
        scope_modules=modules if instructions else None,
        test_data_selection=payload.test_data_selection,
        commit=commit,
    )


def _record_discovery(
    record: Optional[AutopilotJob],
    job_manifest: Optional[dict] = None,
) -> Optional[AutopilotDiscoveryResult]:
    """Return the newest valid discovery snapshot from durable job stores.

    New jobs keep a database row, while older/local jobs may only have the
    file-backed job manifest. Discovery writes update both stores when
    available, so use the timestamp to avoid restoring a stale database copy
    after a manifest-only write.
    """
    candidates = [getattr(record, "discovery", None)]
    if isinstance(job_manifest, dict):
        candidates.append(job_manifest.get("discovery"))

    valid: list[AutopilotDiscoveryResult] = []
    for candidate in candidates:
        if not candidate:
            continue
        try:
            valid.append(AutopilotDiscoveryResult.model_validate(candidate))
        except Exception:
            continue
    if not valid:
        return None

    def finished_timestamp(discovery: AutopilotDiscoveryResult) -> float:
        raw = discovery.finished_at or discovery.started_at
        if not raw:
            return 0.0
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            return 0.0

    return max(valid, key=finished_timestamp)


def _merge_discovery_snapshot(
    previous: Optional[AutopilotDiscoveryResult],
    latest: AutopilotDiscoveryResult,
) -> AutopilotDiscoveryResult:
    """Keep a usable map when a later provider attempt cannot attach.

    A provider can accept a session and expose only a launcher or sparse app
    surface. Do not overwrite a usable map with that attempt; retain its latest
    evidence and non-secret checkpoint separately.
    """
    if not previous or previous is latest:
        return latest
    prompt_map = {item.prompt_id: item for item in previous.runtime_prompts}
    prompt_map.update({item.prompt_id: item for item in latest.runtime_prompts})
    merged_prompts = list(prompt_map.values())
    if (
        latest.screens
        and latest.target_ready is not False
        and latest.interactive_surface_ready is not False
        and not _lost_part_of_the_map(previous, latest)
    ):
        # A successful crawl is a complete observation of the current target.
        # Its prompt branches are authoritative; carrying prompt records from
        # an older crawl can resurrect choices the current app no longer shows.
        return latest
    # ``interactive_surface_ready`` describes the latest attempt, not the
    # usefulness of the historical screen graph. A partial launch attempt can
    # set it to False while the prior graph still contains valid observed
    # screens. Keep that graph as evidence; the last-attempt status below keeps
    # it ineligible for execution until a later discovery verifies the target.
    if previous.screen_count <= 0:
        return latest.model_copy(update={"runtime_prompts": merged_prompts})
    if latest.target_kind != "web" and latest.discovery_modules is not None:
        previous = AutopilotDiscoveryService.mark_scope(previous, latest.discovery_modules)
    reason = (
        latest.checkpoint_message
        or latest.target_identity_reason
        or latest.error
        or latest.stop_reason
        or "The latest Runtime Discovery attempt did not expose a usable target."
    )
    diagnostic = f"Latest discovery attempt {latest.status}: {str(reason)[:500]}"
    warnings = list(previous.warnings or [])
    if diagnostic not in warnings:
        warnings.append(diagnostic)
    interactive_checkpoint = latest.target_ready is True and latest.interactive_surface_ready is False
    checkpoint_message = (
        latest.checkpoint_message or latest.target_identity_reason or latest.error
        if latest.target_ready is False
        else latest.checkpoint_message or previous.checkpoint_message
    )
    return previous.model_copy(
        update={
            "status": latest.status if interactive_checkpoint else previous.status,
            "stop_reason": latest.stop_reason if interactive_checkpoint else previous.stop_reason,
            "interactive_surface_ready": (
                latest.interactive_surface_ready if latest.target_ready is True else previous.interactive_surface_ready
            ),
            "checkpoint_message": checkpoint_message,
            "warnings": warnings[-20:],
            "runtime_prompts": merged_prompts,
            # A web pass that QTXpert's own server ended says nothing about the
            # saved pages, so they can still be tested.
            "last_attempt_status": None if _web_pass_was_cut_short(latest) else latest.status,
            "request_id": latest.request_id,
            "last_attempt_reason": str(reason)[:1200],
            "last_attempt_at": latest.finished_at,
            "last_attempt_screens": latest.screens,
            "local_session_interrupted": latest.local_session_interrupted,
            "skip_sign_in": latest.skip_sign_in,
        }
    )


def _app_modules_are_mapped(discovery: AutopilotDiscoveryResult, modules: list[str]) -> bool:
    return all(
        any(screen.in_requested_scope for screen in AutopilotDiscoveryService.mark_scope(discovery, [module]).screens)
        for module in modules
    )


def _smaller_app_map(previous: AutopilotDiscoveryResult, latest: AutopilotDiscoveryResult) -> bool:
    """Whether a crawl of an app left out screens that an earlier crawl had reached."""
    return (
        latest.target_kind in {"android", "ios"}
        and all(getattr(previous, field) == getattr(latest, field) for field in (
            "job_id", "target_kind", "provider", "device_name", "local_runner_id", "skip_sign_in",
        ))
        and _discovery_is_ready_for_cases(previous)
        and previous.screen_count > latest.screen_count
        # Signing in for the first time matters more than the number of screens.
        and (previous.authenticated_surface_observed or not latest.authenticated_surface_observed)
        # Cases from a map with transactions must not reach a run without them.
        and (latest.full_uat_exploration or not previous.full_uat_exploration)
        and (
            latest.unvisited_edge_count > 0 or latest.observe_only
            or bool(latest.discovery_modules) and previous.discovery_modules != latest.discovery_modules
            # Stopped between two passes: the links that are left are not always counted.
            or latest.can_continue
        )
        # A module that only the new crawl found is worth more than the old map.
        and (_app_modules_are_mapped(previous, latest.discovery_modules or [])
             or not _app_modules_are_mapped(latest, latest.discovery_modules or []))
    )


def _app_map_for_run(
    discovery: Optional[AutopilotDiscoveryResult], payload: AutopilotDiscoveryRequest,
) -> Optional[AutopilotDiscoveryResult]:
    """Return the saved map of an app when a test run can build on it instead of starting over."""
    if (
        discovery is None or payload.continuation_token or payload.observe_only or discovery.observe_only
        or discovery.target_kind not in {"android", "ios"} or not _discovery_is_ready_for_cases(discovery)
        or any(getattr(discovery, field) != getattr(payload, field) for field in (
            "provider", "device_name", "local_runner_id", "skip_sign_in",
        ))
        # Cases from a map with transactions must not reach a run without them.
        or discovery.full_uat_exploration and not payload.full_uat_exploration
        or not payload.skip_sign_in and not discovery.authenticated_surface_observed
        and any(item.category == "credential" for item in discovery.input_requests)
    ):
        return None
    finished = datetime.fromisoformat(str(discovery.finished_at).replace("Z", "+00:00"))
    if datetime.now(timezone.utc) - finished > _APP_MAP_REUSE:
        return None
    return AutopilotDiscoveryService.mark_scope(
        AutopilotDiscoveryService.with_page_entries(discovery), payload.scope_modules,
    )


def _app_map_is_complete(discovery: AutopilotDiscoveryResult, payload: AutopilotDiscoveryRequest) -> bool:
    """Whether a saved app map already holds everything that this crawl would look for."""
    return (
        not discovery.can_continue
        and discovery.full_uat_exploration == payload.full_uat_exploration
        and (discovery.transaction_journey_mapping_requested or not payload.include_transaction_journeys)
        and (not discovery.discovery_modules or discovery.discovery_modules == payload.scope_modules)
        and _app_modules_are_mapped(discovery, payload.scope_modules)
    )


def _lost_part_of_the_map(previous: AutopilotDiscoveryResult, latest: AutopilotDiscoveryResult) -> bool:
    """Whether a crawl that did not finish mapped less than the same crawl had saved before."""
    if _smaller_app_map(previous, latest):
        return True
    cut_short = (
        latest.local_session_interrupted or _web_pass_was_cut_short(latest)
        or latest.stop_reason == _DISCOVERY_STOPPED
        # A cloud device that disconnects leaves an error on a partial crawl.
        or latest.status == "partial" and bool(latest.error)
    )
    same_crawl = all(getattr(previous, field) == getattr(latest, field) for field in (
        "job_id", "target_kind", "target_url", "provider", "device_name", "local_runner_id",
        "observe_only", "skip_sign_in", "full_uat_exploration",
    )) and (
        previous.discovery_modules is None or latest.discovery_modules is None
        or previous.discovery_modules == latest.discovery_modules
    )
    return (
        cut_short and same_crawl and previous.target_ready is True
        and previous.interactive_surface_ready is not False
        and previous.screen_count > latest.screen_count
    )


def _web_pass_was_cut_short(discovery: AutopilotDiscoveryResult) -> bool:
    return discovery.target_kind == "web" and discovery.stop_reason in {_CRAWL_LOW_MEMORY, _CRAWL_TIME_LIMIT}


def _web_map_is_ready(
    discovery: Optional[AutopilotDiscoveryResult], payload: AutopilotDiscoveryRequest, *, for_cases: bool = False,
) -> bool:
    """Whether a crawl that just ended already mapped every page that this one would visit.

    That is a crawl that asked for sign-in when the person continues as a guest,
    and before a test run also the same crawl of pages that need no sign-in.
    """
    asked_for_sign_in = bool(discovery) and any(item.category == "credential" for item in discovery.input_requests)
    if (
        discovery is None or payload.continuation_token
        or not (
            payload.skip_sign_in and not discovery.skip_sign_in and asked_for_sign_in
            or for_cases and (payload.skip_sign_in or not asked_for_sign_in)
        )
        or discovery.target_kind != "web" or discovery.can_continue or discovery.observe_only
        or discovery.authenticated_surface_observed or not _discovery_is_ready_for_cases(discovery)
        or discovery.full_uat_exploration != payload.full_uat_exploration
        or (discovery.discovery_modules or []) != (payload.scope_modules or [])
        or _web_pass_was_cut_short(discovery)
    ):
        return False
    finished = datetime.fromisoformat(str(discovery.finished_at).replace("Z", "+00:00"))
    return datetime.now(timezone.utc) - finished < _WEB_MAP_REUSE


def _discovery_target_is_verified(discovery: Optional[AutopilotDiscoveryResult]) -> bool:
    """Require the latest attempt to verify the expected target attachment.

    Interactive readiness is checked separately by
    ``_discovery_is_ready_for_cases``. A retained prior map remains useful
    report evidence, but must not make a failed/latest device attachment look
    executable. The merge helper records the latest attachment result.
    """

    return bool(
        discovery
        and discovery.target_ready is True
        and discovery.status in {"completed", "partial"}
        and discovery.last_attempt_status not in {"blocked", "failed"}
    )


def _discovery_is_ready_for_cases(discovery: Optional[AutopilotDiscoveryResult]) -> bool:
    """Require both a verified app and an interactive observed surface.

    Missing readiness in older stored snapshots remains backward compatible;
    new discovery runs always set it explicitly.
    """
    return bool(
        _discovery_target_is_verified(discovery)
        and discovery is not None
        and discovery.interactive_surface_ready is not False
    )


def _discovery_supports_prompt_only_execution(
    discovery: Optional[AutopilotDiscoveryResult],
) -> bool:
    """Allow only verified mobile targets with a replayable observed prompt choice."""
    return bool(
        _discovery_target_is_verified(discovery)
        and discovery is not None
        and discovery.target_kind in {"android", "ios"}
        and any(
            choice.decision in {"allow", "deny"} and bool(choice.locators)
            for prompt in discovery.runtime_prompts
            for choice in prompt.choices
        )
    )


def _runtime_discovery_checkpoint_message(
    discovery: AutopilotDiscoveryResult,
    *,
    target_blocked: bool,
    surface_blocked: bool,
    pending_auth: list[AutopilotInputRequest],
    pending_inputs: bool,
    completed_message: str,
) -> str:
    if target_blocked:
        reason = discovery.target_identity_reason or discovery.error or "Retry the configured device session."
        if discovery.target_kind == "web":
            return reason
        return f"The latest Runtime Discovery attempt did not attach to the uploaded application. {reason}"
    if surface_blocked:
        diagnostic = " ".join(
            [
                discovery.stop_reason or "",
                discovery.target_identity_reason or "",
                discovery.last_attempt_reason or "",
                *(discovery.warnings or []),
            ]
        ).casefold()
        if discovery.target_kind == "android" and any(
            marker in diagnostic
            for marker in (
                "location-settings prompt",
                "location settings checker activity",
                "com.google.android.location.settings",
                "location was not enabled automatically",
            )
        ):
            return (
                "Android startup is blocked by Google Play Services' location-settings prompt. "
                "QTXpert did not enable device-wide location, and the remote Appium session has ended. "
                "Prepare the approved UAT device/session with its required location state or change the app's startup behavior, "
                "then retry Runtime Discovery. Functional journeys remain blocked until an interactive app screen is observed."
            )
        return discovery.checkpoint_message or (
            "Runtime Discovery reached the app but no interactive screen is available yet; "
            "resolve the startup state and retry."
        )
    if pending_auth:
        if all(item.input_hint == "otp" for item in pending_auth):
            return "This sign-in journey needs a one-time code. Other reachable journeys can continue."
        return "This sign-in journey needs the inputs listed in its checkpoint. Other reachable journeys can continue."
    if pending_inputs:
        return "Runtime checkpoint found. Review the exact field or setup item observed on the target before dependent cases continue."
    if discovery.target_kind == "android" and discovery.can_continue:
        return "Runtime Discovery saved its progress. Continue from the saved Android crawl in the Runtime discovery panel."
    if discovery.screens:
        return completed_message
    return "Runtime Discovery did not expose an interactive screen; review the captured evidence and retry."


async def _available_evidence_asset_ids(
    db: AsyncSession,
    user: User,
    record: Optional[AutopilotJob],
    asset_ids: set[UUID],
) -> set[UUID]:
    """Return evidence assets that can still be downloaded in this project.

    Retention and older deployments may leave an evidence UUID in a JSON
    snapshot after its upload row was removed.  Validate references at the
    read boundary so a stale report cannot cause a cascade of 404 requests in
    the browser.  The ownership and project predicates also preserve the same
    isolation enforced by ``GET /uploads/{id}/content``.
    """
    if not asset_ids:
        return set()
    query = select(UploadedAsset.id).where(
        UploadedAsset.id.in_(asset_ids),
        UploadedAsset.owner_id == user.id,
        UploadedAsset.status == "ready",
    )
    if record is not None and record.project_id is not None:
        query = query.where(UploadedAsset.project_id == record.project_id)
    try:
        return set((await db.scalars(query)).all())
    except Exception:
        # Evidence is supplementary.  A degraded database must not turn an
        # otherwise readable analysis into a 500; leave the original payload
        # for the caller's normal fallback handling.
        logger.info("Autopilot evidence availability check skipped", exc_info=True)
        return asset_ids


async def _sanitize_discovery_assets(
    db: AsyncSession,
    user: User,
    record: Optional[AutopilotJob],
    discovery: Optional[AutopilotDiscoveryResult],
) -> Optional[AutopilotDiscoveryResult]:
    """Remove stale screenshot/page-source IDs from a discovery response."""
    if discovery is None:
        return None
    asset_ids = {
        asset_id
        for screen in [*discovery.screens, *discovery.last_attempt_screens]
        for asset_id in (screen.screenshot_asset_id, screen.page_source_asset_id)
        if asset_id is not None
    }
    asset_ids.update(
        asset_id
        for prompt in discovery.runtime_prompts
        for asset_id in (prompt.screenshot_asset_id, prompt.page_source_asset_id)
        if asset_id is not None
    )
    available = await _available_evidence_asset_ids(db, user, record, asset_ids)
    changed = False
    def sanitize_screen(screen):
        nonlocal changed
        screenshot_asset_id = screen.screenshot_asset_id
        page_source_asset_id = screen.page_source_asset_id
        if screenshot_asset_id is not None and screenshot_asset_id not in available:
            screenshot_asset_id = None
            changed = True
        if page_source_asset_id is not None and page_source_asset_id not in available:
            page_source_asset_id = None
            changed = True
        return screen.model_copy(update={
            "screenshot_asset_id": screenshot_asset_id,
            "page_source_asset_id": page_source_asset_id,
        })

    screens = [sanitize_screen(screen) for screen in discovery.screens]
    last_attempt_screens = [sanitize_screen(screen) for screen in discovery.last_attempt_screens]
    prompts = []
    for prompt in discovery.runtime_prompts:
        screenshot_asset_id = prompt.screenshot_asset_id
        page_source_asset_id = prompt.page_source_asset_id
        if screenshot_asset_id is not None and screenshot_asset_id not in available:
            screenshot_asset_id = None
            changed = True
        if page_source_asset_id is not None and page_source_asset_id not in available:
            page_source_asset_id = None
            changed = True
        prompts.append(
            prompt.model_copy(
                update={
                    "screenshot_asset_id": screenshot_asset_id,
                    "page_source_asset_id": page_source_asset_id,
                }
            )
        )
    return (
        discovery.model_copy(
            update={
                "screens": screens,
                "last_attempt_screens": last_attempt_screens,
                "runtime_prompts": prompts,
            }
        )
        if changed
        else discovery
    )


def _setup_profile(
    job_id: str,
    value: Optional[dict],
    analysis: Optional[AutopilotAnalysis] = None,
    discovery: Optional[AutopilotDiscoveryResult] = None,
) -> AutopilotSetupProfile:
    """Normalize setup references and expose safe input-decision metadata.

    Raw input values are deliberately absent here.  They live only as
    encrypted records managed by ``autopilot_input_store``; this JSON snapshot
    contains decisions and masked metadata so it is safe to copy on reruns.
    """
    raw = dict(value or {})
    raw["job_id"] = job_id
    raw.setdefault("updated_at", None)
    raw.setdefault("input_decisions", {})
    raw.setdefault("saved_inputs", [])
    raw.setdefault("skipped_input_keys", [])
    raw.setdefault("random_input_keys", [])
    raw.pop("input_submissions", None)
    reference_fields = (
        "credential_reference",
        "account_role",
        "environment_name",
        "environment_url",
        "test_data_reference",
        "reset_hook_reference",
        "acceptance_criteria_reference",
        "api_oracle_reference",
        "navigation_notes",
    )
    provided = [name for name in reference_fields if str(raw.get(name) or "").strip()]
    approval_decision = (raw.get("input_decisions") or {}).get("safe_authentication_approved")
    if raw.get("safe_authentication_approved") or approval_decision in {"provide", "reuse"}:
        provided.append("safe_authentication_approved")
    if raw.get("approved_test_ids"):
        provided.append("approved_test_ids")
    if raw.get("runtime_input_references"):
        provided.append("runtime_input_references")
    raw["provided_fields"] = provided
    if analysis is not None:
        normalized_setup = AutopilotSetupProfile.model_validate({**raw, "job_id": job_id})
        # Static planning cannot prove that a target has a login form.  Never
        # turn profile wording (UAT role, fixture, oracle, environment URL)
        # into an upfront questionnaire.  The first pass must invoke the
        # target and let Runtime Discovery surface a concrete credential or
        # field.  If a runtime map is unavailable after a restart, retain only
        # already-persisted runtime requests; plan-level references are
        # re-hydrated after a screen is observed.
        discovered_requests_for_setup = (
            [
                item for item in AutopilotDiscoveryService.runtime_input_requests(discovery.screens)
                if item.key not in discovery.verified_otp_fields
            ]
            if discovery is not None
            else []
        )
        runtime_auth_observed = any(
            item.category == "credential"
            for item in discovered_requests_for_setup
        )
        requests = build_input_requests(analysis, normalized_setup) if discovery is not None else []
        if discovery is not None and not runtime_auth_observed:
            # The static plan may still contain a speculative authenticated
            # case from an older model response. A live public screen is the
            # source of truth: do not turn that stale plan wording into a
            # credential or approval prompt when no login controls were
            # observed.
            requests = [
                item
                for item in requests
                if item.key not in {"credential_reference", "safe_authentication_approved"}
            ]
        decisions = normalized_setup.input_decisions or {}
        saved_by_key = bound_input_metadata(normalized_setup)
        saved_bundle = saved_by_key.get("credential_reference")
        current_bundle_available = bool(saved_bundle and saved_bundle.has_value and is_credential_bundle_label(saved_bundle.label))
        saved_by_identity = {
            (item.category, _initial_input_identity(item.label)): item
            for item in saved_by_key.values()
            if item.label
        }
        normalized_requests = []
        for item in requests:
            decision = decisions.get(item.key)
            if decision == "skip":
                item = item.model_copy(update={"status": "skipped", "reference_present": False})
            elif decision == "random":
                # Random values are generated and encrypted by the input
                # store; the decision itself is therefore sufficient to mark
                # this non-secret field ready.
                item = item.model_copy(update={"status": "random", "reference_present": True})
            elif decision in {"provide", "reuse"}:
                # A decision is not proof that a value exists. Require an
                # actual non-secret reference, a runtime reference, or
                # encrypted-input metadata before a stale browser snapshot
                # can suppress the checkpoint. This is especially important
                # for credentials after a key rotation or expired saved row.
                direct_reference = str(getattr(normalized_setup, item.key, "") or "").strip()
                runtime_reference = str(
                    (normalized_setup.runtime_input_references or {}).get(item.key) or ""
                ).strip()
                saved_value = saved_by_key.get(item.key)
                reference_present = bool(
                    direct_reference
                    or runtime_reference
                    or (saved_value is not None and saved_value.has_value)
                )
                item = item.model_copy(update={
                    "status": "provided" if reference_present else "pending",
                    "reference_present": reference_present,
                })
            normalized_requests.append(item)
        raw["input_requests"] = [item.model_dump(mode="json") for item in normalized_requests]
        raw["missing_fields"] = [item.label for item in normalized_requests if item.status == "pending"]
        runtime_requests = []
        if discovery is not None:
            # Rebuild field-level requests from the current screen map so a
            # discovery captured by an older deployment receives the current
            # direct-input labels, password/OTP hints and safe actions.
            discovered_requests = discovered_requests_for_setup
            source_requests = discovered_requests or list(discovery.input_requests)
            credential_bundle_available = current_bundle_available
            for item in source_requests:
                runtime_hint = str(item.input_hint or "").strip().lower()
                if runtime_hint not in {"username", "password", "otp", "text"}:
                    item_label = str(item.label or "").lower()
                    runtime_hint = (
                        "otp"
                        if any(term in item_label for term in ("otp", "one-time", "one time", "mfa", "verification code"))
                        else "password"
                        if any(term in item_label for term in ("password", "passcode", "secure"))
                        else "username"
                        if any(term in item_label for term in ("user id", "username", "email"))
                        else "text"
                    )
                starting_value = starting_field_for_request(saved_by_key.values(), item)
                saved_runtime_value = saved_by_key.get(item.key) or saved_by_identity.get(
                    (item.category, _initial_input_identity(item.label))
                )
                runtime_reference_present = bool(
                    str(normalized_setup.runtime_input_references.get(item.key) or "").strip()
                    or starting_value is not None
                    or (
                        decisions.get(item.key) in {"provide", "reuse", "random"}
                        and saved_runtime_value is not None
                        and saved_runtime_value.has_value
                    )
                    # A saved plan-level credential bundle intentionally
                    # satisfies both the discovered username and password
                    # fields.  Generic test-data references do not hide a
                    # field-level prompt: each field must be mapped, provided
                    # or explicitly randomized on its own.
                    # A plan-level bundle contains only user ID/email and
                    # password. It must never mark a newly observed OTP/MFA
                    # field complete; that checkpoint remains supervised.
                    or (
                        item.category == "credential"
                        and credential_bundle_available
                        and runtime_hint in {"username", "password"}
                        and (not normalized_setup.progressive_intake
                             or field_identity(item.field_label or item.label) in {"username", "password"})
                    )
                )
                decision = decisions.get(item.key)
                # Runtime discovery can surface many ordinary fields (search,
                # address, amount, date, etc.).  Do not block the first pass
                # on each one: the IR compiler has a bounded, non-secret
                # synthetic-data strategy for test-data fields.  A user can
                # still open the checkpoint and replace this default with a
                # supplied, encrypted non-production value.  Credential and
                # OTP fields deliberately remain pending until provided,
                # reused, randomized explicitly, or skipped.
                auto_synthetic = (
                    item.category == "test_data"
                    and not item.sensitive
                    and not item.requires_seeded_value
                    and not decision
                    and not runtime_reference_present
                )
                reference_present = runtime_reference_present or auto_synthetic
                affected_cases = [
                    test.id for test in analysis.tests
                    if test.runtime_screen_id == item.screen_id and item.field_label
                    and any(item.field_label.casefold() in step.casefold() for step in test.steps)
                ] if item.requires_seeded_value else []
                runtime_requests.append(
                    item.model_copy(
                        update={
                            "reference_present": reference_present,
                            "required_for": affected_cases or item.required_for,
                            "status": (
                                "skipped"
                                if decision == "skip"
                                else "random"
                                if decision == "random" or auto_synthetic
                                else "provided"
                                if reference_present
                                else "pending"
                            ),
                        }
                    )
                )
        elif raw.get("runtime_input_requests"):
            # A restart may have a persisted runtime map but no fresh
            # discovery payload yet. Recompute each field's status from the
            # current encrypted metadata instead of trusting a stale
            # ``provided``/``random`` flag in the old job snapshot.
            credential_bundle_available = current_bundle_available
            runtime_requests = []
            for item in normalized_setup.runtime_input_requests:
                decision = decisions.get(item.key)
                starting_value = starting_field_for_request(saved_by_key.values(), item)
                saved_runtime_value = saved_by_key.get(item.key) or saved_by_identity.get(
                    (item.category, _initial_input_identity(item.label))
                )
                direct_reference = str(
                    (normalized_setup.runtime_input_references or {}).get(item.key) or ""
                ).strip()
                runtime_hint = str(item.input_hint or "").strip().lower()
                if runtime_hint not in {"username", "password", "otp", "text"}:
                    item_label = str(item.label or "").lower()
                    runtime_hint = (
                        "otp"
                        if any(term in item_label for term in ("otp", "one-time", "one time", "mfa", "verification code"))
                        else "password"
                        if any(term in item_label for term in ("password", "passcode", "secure"))
                        else "username"
                        if any(term in item_label for term in ("user id", "username", "email"))
                        else "text"
                    )
                runtime_reference_present = bool(
                    direct_reference
                    or starting_value is not None
                    or (
                        decision in {"provide", "reuse", "random"}
                        and saved_runtime_value is not None
                        and saved_runtime_value.has_value
                    )
                    # A current encrypted plan-level bundle maps to the
                    # discovered username/password fields only. OTP/MFA is a
                    # separate live checkpoint and must remain supervised.
                    or (
                        item.category == "credential"
                        and credential_bundle_available
                        and runtime_hint in {"username", "password"}
                        and (not normalized_setup.progressive_intake
                             or field_identity(item.field_label or item.label) in {"username", "password"})
                    )
                )
                auto_synthetic = (
                    item.category == "test_data"
                    and not item.sensitive
                    and not item.requires_seeded_value
                    and not decision
                    and not runtime_reference_present
                )
                reference_present = runtime_reference_present or auto_synthetic
                runtime_requests.append(
                    item.model_copy(
                        update={
                            "reference_present": reference_present,
                            "status": (
                                "skipped"
                                if decision == "skip"
                                else "random"
                                if ((decision == "random" and runtime_reference_present) or auto_synthetic)
                                else "provided"
                                if reference_present
                                else "pending"
                            ),
                        }
                    )
                )
        raw["runtime_input_requests"] = [item.model_dump(mode="json") for item in runtime_requests]
        pending_requests = [item for item in normalized_requests if item.status == "pending"]
        pending_runtime_requests = [item for item in runtime_requests if item.status == "pending"]
        runtime_signin_credentials = [
            item for item in runtime_requests if item.category == "credential" and item.input_hint != "otp"
        ]
        observed_auth_fields = {field_identity(item.field_label or item.label) for item in runtime_signin_credentials}
        pending_auth = [item for item in runtime_signin_credentials if item.status == "pending"]
        use_conventional_bundle = (
            not normalized_setup.progressive_intake or observed_auth_fields == {"username", "password"}
            and (len(pending_auth) == len(runtime_signin_credentials) or current_bundle_available)
        )
        if discovery is not None and runtime_auth_observed and not use_conventional_bundle:
            normalized_requests = [item for item in normalized_requests
                                   if item.key not in {"credential_reference", "safe_authentication_approved"}]
            raw["input_requests"] = [item.model_dump(mode="json") for item in normalized_requests]
            pending_requests = [item for item in normalized_requests if item.status == "pending"]
        if runtime_signin_credentials and discovery is not None and use_conventional_bundle:
            # Login is the first checkpoint in a live journey. Keep unrelated
            # UAT/SIT/data references out of the dialog until the user has
            # supplied (or explicitly skipped) the concrete sign-in fields.
            # They are recomputed on the next setup read once authentication
            # is complete, so no dependency is lost.
            # Prefer the single plan-level credential bundle when it exists.
            # It renders the exact User ID/email + Password pair in one
            # checkpoint instead of exposing two generic runtime text boxes.
            # The encrypted bundle is split only inside the discovery runner;
            # it is never returned or copied into the analysis context.
            credential_bundle_request = next(
                (
                    item
                    for item in normalized_requests
                    if item.key == "credential_reference"
                    and item.category == "credential"
                ),
                None,
            )
            # A saved bundle is already validated as containing both the
            # non-production user ID/email and password. Runtime discovery
            # can still return a field-level credential (especially after an
            # older job is resumed), so carry that durable decision onto the
            # compact user-facing bundle instead of recreating it as pending.
            credential_bundle_available = current_bundle_available or all(
                item.status == "provided" for item in runtime_signin_credentials
            )
            # Keep the single user-facing credential bundle, but carry the
            # location of the *observed* sign-in form onto it.  The compiler
            # intentionally creates ``credential_reference`` at plan level;
            # without this merge the UI treats it as a generic reference and
            # filters it out of the concrete checkpoint list.  The result was
            # the misleading flow where Runtime Discovery found a login but
            # “Resolve” opened the advanced setup form instead of User ID /
            # Password fields.  Only safe metadata is copied here; values are
            # still write-only and remain in the encrypted input store.
            primary_runtime_credential = next(
                (
                    item
                    for item in runtime_signin_credentials
                    if str(item.input_hint or "").strip().lower() == "username"
                ),
                runtime_signin_credentials[0],
            )
            if credential_bundle_request is None:
                # A runtime adapter can observe a login before the expanded
                # coverage plan has been persisted (for example after a
                # worker restart). Synthesize the same stable bundle so the
                # user still gets one clear authentication checkpoint.
                credential_bundle_request = AutopilotInputRequest(
                    key="credential_reference",
                    label="UAT sign-in credentials",
                    category="credential",
                    reason="A live sign-in form was observed. Enter the non-production User ID/email and password before authenticated journeys continue.",
                    required_for=sorted({
                        required
                        for item in runtime_signin_credentials
                        for required in item.required_for
                    }),
                    sensitive=True,
                    status="provided" if credential_bundle_available else "pending",
                    reference_present=credential_bundle_available,
                    source="runtime",
                    question="Enter the non-production User ID/email and password for the account Autopilot should use to sign in.",
                    placeholder="Enter the UAT User ID/email and password in the fields below",
                    format_hint="Use a test account only. The two values are encrypted together and never sent to the AI model or written to logs.",
                    credential_bundle=True,
                    input_hint="username",
                )
            runtime_required_for = {
                required
                for item in runtime_signin_credentials
                for required in item.required_for
            }
            credential_bundle_request = credential_bundle_request.model_copy(
                update={
                    "source": "runtime",
                    "screen_id": primary_runtime_credential.screen_id,
                    "control_id": primary_runtime_credential.control_id,
                    "field_type": "credential",
                    "status": "provided" if credential_bundle_available else "pending",
                    "reference_present": credential_bundle_available,
                    "input_hint": "username",
                    "locator": primary_runtime_credential.locator,
                    "question": "Enter the non-production User ID/email and password for the account Autopilot should use to sign in.",
                    "placeholder": "Enter the UAT User ID/email and password in the fields below",
                    "format_hint": "Use a test account only. The two values are encrypted together and never sent to the AI model or written to logs.",
                    "credential_bundle": True,
                    "required_for": sorted(set(credential_bundle_request.required_for) | runtime_required_for),
                    "journey": primary_runtime_credential.journey,
                    "page_label": primary_runtime_credential.page_label,
                    "page_url": primary_runtime_credential.page_url,
                    "field_label": "User ID / email + Password",
                    "screenshot_asset_id": primary_runtime_credential.screenshot_asset_id,
                    "page_source_asset_id": primary_runtime_credential.page_source_asset_id,
                    "probe_guidance": primary_runtime_credential.probe_guidance,
                }
            )
            credential_bundle_skipped = decisions.get("credential_reference") == "skip"
            # Keep the observed sign-in pair editable after it is saved.
            # Hide unrelated references only while the actual login gate is
            # unresolved, not forever after a successful credential save.
            normalized_requests = (
                [credential_bundle_request]
                if any(item.status == "pending" for item in runtime_signin_credentials)
                else [credential_bundle_request, *[
                    item for item in normalized_requests if item.key != "credential_reference"
                ]]
            )
            pending_requests = [item for item in normalized_requests if item.status == "pending"]
            runtime_requests = [
                item.model_copy(update={"status": "skipped", "reference_present": False})
                if credential_bundle_skipped and item.category == "credential" and item.input_hint != "otp"
                else item
                for item in runtime_requests
                if (
                    item.status != "pending"
                    or item.category != "credential"
                    or item.input_hint == "otp"
                    or credential_bundle_request is None
                    or credential_bundle_skipped
                )
            ]
            pending_runtime_requests = [
                item for item in runtime_requests if item.status == "pending"
            ]
            raw["runtime_input_requests"] = [item.model_dump(mode="json") for item in runtime_requests]
            raw["input_requests"] = [item.model_dump(mode="json") for item in normalized_requests]
            raw["missing_fields"] = [
                *[item.label for item in pending_requests],
                *[item.label for item in pending_runtime_requests],
            ]
        # ``missing_fields`` drives the compact dashboard badge as well as the
        # checkpoint dialog. Include field-level requests discovered at
        # runtime; otherwise a post-discovery sign-in/address prompt can be
        # present in the API response but appear as if setup were complete.
        raw["missing_fields"] = [
            *[item.label for item in pending_requests],
            *[item.label for item in pending_runtime_requests],
        ]
        # Only a live authentication/sensitive field or explicit approval is
        # allowed to pause the autonomous first pass.  UAT acceptance, oracle,
        # fixture and reset references remain visible as optional follow-ups;
        # keeping them in ``missing_fields`` preserves transparency without
        # presenting a misleading blocking checkpoint banner.
        blocking_pending_requests = [
            item
            for item in [*pending_requests, *pending_runtime_requests]
            if is_blocking_input_request(item)
        ]
        if blocking_pending_requests:
            raw["checkpoint_stage"] = "input_collection"
            raw["checkpoint_message"] = (
                "Authentication or sensitive input needs a decision before dependent cases continue."
            )
        elif pending_requests or pending_runtime_requests:
            raw["checkpoint_stage"] = "ready"
            raw["checkpoint_message"] = (
                "Ready to run. Cases that require additional UAT or SIT inputs will list them in the report."
            )
        elif normalized_requests and any(item.status == "skipped" for item in normalized_requests):
            raw["checkpoint_stage"] = "ready"
            raw["checkpoint_message"] = "Cases that depend on skipped inputs remain blocked. Other cases can continue."
        elif discovery is None or not discovery.screens:
            raw["checkpoint_stage"] = "runtime_discovery"
            raw["checkpoint_message"] = (
                "Setup references are complete. Run Runtime Discovery to map screens and controls before semantic execution."
            )
        else:
            raw["checkpoint_stage"] = "ready"
            raw["checkpoint_message"] = "Setup and runtime discovery are available for safe execution."
    else:
        raw.setdefault("missing_fields", [])
        raw.setdefault("input_requests", [])
        raw.setdefault("runtime_input_requests", [])
        raw.setdefault("checkpoint_stage", "input_collection")
    return AutopilotSetupProfile.model_validate(raw)


def _record_setup(
    record: Optional[AutopilotJob],
    job_id: str,
    analysis: Optional[AutopilotAnalysis] = None,
    discovery: Optional[AutopilotDiscoveryResult] = None,
) -> AutopilotSetupProfile:
    if record is None:
        return _setup_profile(job_id, None, analysis, discovery)
    try:
        return _setup_profile(job_id, record.setup_profile, analysis, discovery)
    except Exception:
        return _setup_profile(job_id, None, analysis, discovery)


async def _setup_with_input_metadata(
    db: AsyncSession,
    record: Optional[AutopilotJob],
    job_id: str,
    analysis: Optional[AutopilotAnalysis] = None,
    discovery: Optional[AutopilotDiscoveryResult] = None,
) -> AutopilotSetupProfile:
    """Build setup from the durable profile and encrypted-input metadata.

    The setup JSON is a safe cache, while ``AutopilotInputRecord`` is the
    source of truth for direct values and their decisions.  Keeping this merge
    in one helper prevents the setup dialog, automation compiler and resume
    endpoint from disagreeing after a prior tab, deploy or partial save.
    """
    profile = _record_setup(record, job_id, analysis, discovery)
    if record is None:
        return profile
    try:
        metadata = await list_metadata(
            db,
            record.owner_id,
            record.project_id,
            (record.surface_key or job_id)[:128],
            job_id=job_id,
        )
    except Exception:
        # A degraded database must not hide the safe setup snapshot. The
        # caller can still retry once storage recovers.
        logger.info("Autopilot input metadata merge skipped job_id=%s", job_id, exc_info=True)
        return profile

    # A previous checkpoint version called the credential field a generic
    # "credential-set reference" and allowed a placeholder/reference to be
    # marked as complete.  Keep those rows for audit history, but do not feed
    # them back into the active setup: the current flow must explicitly show
    # the UAT User ID/email + Password fields (or a freshly supplied vault
    # reference) before authenticated cases can continue.
    active_metadata = [
        item
        for item in metadata
        if not (
            item.key == "credential_reference"
            and not str(profile.credential_reference or "").strip()
            and not is_credential_bundle_label(item.label)
        )
    ]
    raw = profile.model_dump(mode="json")
    raw["saved_inputs"] = [item.model_dump(mode="json") for item in active_metadata]
    decisions = dict(raw.get("input_decisions") or {})
    request_keys = {
        item.key
        for item in [*(profile.input_requests or []), *(profile.runtime_input_requests or [])]
    }
    # Expired/deleted encrypted rows must not leave a stale ``provide`` or
    # ``reuse`` decision that falsely marks a required field as complete.
    for key in request_keys:
        decisions.pop(key, None)
    bindings = bound_input_metadata(profile.model_copy(update={"saved_inputs": active_metadata}))
    for item in bindings.values():
        decisions[item.key] = item.decision if item.job_id == job_id else "reuse"
    raw["input_decisions"] = decisions
    approval_decision = decisions.get("safe_authentication_approved")
    if approval_decision in {"provide", "reuse"}:
        raw["safe_authentication_approved"] = True
    elif approval_decision == "skip":
        raw["safe_authentication_approved"] = False
    elif any(
        item.job_id != job_id and item.category == "credential" and item.key != "account_role"
        for item in bindings.values()
    ):
        raw["safe_authentication_approved"] = True
    return _setup_profile(job_id, raw, analysis, discovery)


def _input_revision(metadata: Any) -> Optional[datetime]:
    try:
        stamp = datetime.fromisoformat(str(getattr(metadata, "updated_at", None)).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _bound_bundle_precedes_field(profile: AutopilotSetupProfile, field_revision: Optional[datetime]) -> bool:
    selected_at = getattr(profile, "sign_in_bundle_bound_at", None)
    if selected_at is None:
        return False
    if selected_at.tzinfo is None:
        selected_at = selected_at.replace(tzinfo=timezone.utc)
    return field_revision is None or field_revision < selected_at


async def _resolve_suite_input_values(
    db: AsyncSession,
    settings: Settings,
    record: Optional[AutopilotJob],
    setup: Optional[AutopilotSetupProfile],
    *,
    include_authentication: bool = True,
) -> tuple[dict[str, str], set[str]]:
    """Resolve encrypted checkpoint values for one in-memory safe-suite run.

    The runner needs real values to fill a discovered username, password or
    synthetic field, but those values must never cross an API response, job
    manifest, prompt or log line.  This helper is intentionally route-local:
    it decrypts only after ownership has been checked and returns the values
    to the service call in memory.  The password/OTP keys are tracked
    separately so the suite can suppress screenshots and UI hierarchies after
    sensitive input is entered.
    """
    if record is None or setup is None:
        return {}, set()
    surface_key = (record.surface_key or record.job_id or "autopilot")[:128]
    requests = [*(setup.input_requests or []), *(setup.runtime_input_requests or [])]
    by_key = {item.key: item for item in requests if item.key}
    bindings = bound_input_metadata(setup)
    decisions = getattr(setup, "input_decisions", None) or {}
    used_bindings = {}
    values: dict[str, str] = {}
    sensitive_keys: set[str] = set()

    def is_explicit(metadata) -> bool:
        return (
            getattr(metadata, "job_id", None) == record.job_id
            and getattr(metadata, "decision", None) == "provide"
        )

    def saved_at(key: str) -> Optional[datetime]:
        return _input_revision(used_bindings.get(key))

    async def read(key: str) -> Optional[str]:
        if decisions.get(key) == "skip":
            return None
        request = by_key.get(key)
        binding = bindings.get(key)
        starting = starting_field_for_request(bindings.values(), request) if request is not None else None
        sources = (binding,) if starting is None else (binding, starting)
        if (
            starting is not None
            and is_explicit(starting)
            and binding is not None
            and not is_explicit(binding)
        ):
            sources = (starting, binding)
        try:
            for source in sources:
                value = await resolve_value(
                    db, settings, record.owner_id, record.project_id, surface_key,
                    source.key if source is not None else key,
                    job_id=getattr(source, "job_id", None) or record.job_id,
                )
                if value is not None:
                    used_bindings[key] = source
                    return value
            if request is not None and request.category == "test_data":
                return await resolve_value_by_label(
                    db,
                    settings,
                    record.owner_id,
                    record.project_id,
                    surface_key,
                    record.job_id,
                    request.label,
                    request.category,
                )
            return None
        except Exception:
            # Missing/rotated encryption configuration should leave the case
            # blocked by the compiler rather than fail the whole suite or
            # expose a storage error containing secret material.
            logger.warning("Autopilot encrypted input resolution skipped key=%s", key, exc_info=True)
            return None

    # Direct field submissions (including generated random values) are keyed
    # by the stable runtime_* identifier produced by Runtime Discovery.
    for request in setup.runtime_input_requests or []:
        if request.input_hint == "otp" or (request.category == "credential" and not include_authentication):
            continue
        value = await read(request.key)
        if value is None or not value.strip():
            continue
        values[request.key] = value
        if request.sensitive or request.input_hint in {"password", "otp"}:
            sensitive_keys.add(request.key)

    # The checkpoint stores the User ID and password as one encrypted JSON
    # credential bundle. Split it only in memory and map each half to the
    # discovered field key; the bundle itself is never passed to the runner.
    credential_bundle = await read("credential_reference") if include_authentication else None
    if credential_bundle and credential_bundle.lstrip().startswith("{"):
        try:
            parsed = json.loads(credential_bundle)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            for request in setup.runtime_input_requests or []:
                if decisions.get(request.key) == "skip":
                    continue
                hint = str(request.input_hint or "").strip().lower()
                identity = field_identity(getattr(request, "field_label", None) or request.label)
                if identity not in {"username", "password"}:
                    continue
                if hint not in {"username", "password"}:
                    label = str(request.label or "").lower()
                    hint = "password" if "password" in label else "username" if any(term in label for term in ("user id", "username", "email")) else ""
                value = parsed.get(hint) if hint else None
                if value is None or not str(value).strip():
                    continue
                # Prefer a value entered for this run over saved Test Data.
                # If both are from the same source, use the latest revision.
                bundle_explicit = is_explicit(used_bindings.get("credential_reference"))
                field_explicit = is_explicit(used_bindings.get(request.key))
                bundle_time, field_time = saved_at("credential_reference"), saved_at(request.key)
                if (
                    _bound_bundle_precedes_field(setup, field_time)
                    or bundle_explicit and not field_explicit
                    or bundle_explicit == field_explicit
                    and bundle_time is not None and field_time is not None and bundle_time > field_time
                ):
                    values[request.key] = str(value)
                else:
                    values.setdefault(request.key, str(value))
                sensitive_keys.add(request.key)

    # Keep the local mapping limited to request keys. This protects against a
    # stale encrypted record accidentally being interpreted as an executable
    # input after a discovery refresh.
    values = {key: value for key, value in values.items() if key in by_key}
    sensitive_keys.intersection_update(values)

    # An app that asks for its server's address needs it before the sign-in,
    # also on a first start, when its field has not been observed yet.
    for request in setup.runtime_input_requests or []:
        if (
            request.category == "test_data" and request.key in values
            and decisions.get(request.key) != "random" and is_server_address(request.label)
        ):
            values[f"{SERVER_ADDRESS_PREFIX}{field_identity(request.label)}"] = values[request.key]
    for item in bindings.values():
        if item.key.startswith("initial_data_") and item.has_value and is_server_address(item.label):
            address = await read(item.key)
            if address and address.strip():
                values.setdefault(f"{SERVER_ADDRESS_PREFIX}{field_identity(item.label)}", address.strip())
    return values, sensitive_keys



def _discovery_observed_credential_rejection(discovery: AutopilotDiscoveryResult) -> bool:
    diagnostics = " ".join(
        str(value or "")
        for field in ("checkpoint_message", "stop_reason", "last_attempt_reason", "error")
        if (value := getattr(discovery, field, None))
    ).casefold()
    warnings = " ".join(getattr(discovery, "warnings", None) or []).casefold()
    return "rejected the saved uat sign-in details" in f"{diagnostics} {warnings}"


class AutopilotSignInRequired(HTTPException):
    def __init__(self, discovery: AutopilotDiscoveryResult):
        super().__init__(
            status_code=409,
            detail=discovery.checkpoint_message or "Sign-in could not be verified. Review the saved Test Data to continue.",
        )


def _require_verified_sign_in(
    discovery: Optional[AutopilotDiscoveryResult], request: AutopilotSuiteRequest,
) -> None:
    if discovery is None or request.skip_sign_in or request.prompt_only:
        return
    rejected = _discovery_observed_credential_rejection(discovery)
    if (not discovery.authenticated_surface_observed and (
        rejected or any(item.category == "credential" for item in discovery.input_requests)
    )) or (rejected and discovery.last_attempt_status in {"partial", "blocked", "failed"}):
        raise AutopilotSignInRequired(discovery)


def _sign_in_is_missing(discovery: AutopilotDiscoveryResult, request: AutopilotSuiteRequest) -> bool:
    try:
        _require_verified_sign_in(discovery, request)
    except AutopilotSignInRequired:
        return True
    return False


def _public_cases_can_run(discovery: AutopilotDiscoveryResult) -> bool:
    """Tell a sign-in that was sent and failed from one that still needs values."""
    if _discovery_observed_credential_rejection(discovery) or not _discovery_is_ready_for_cases(discovery):
        return False
    reason = str(discovery.stop_reason or "").casefold()
    if "authentication checkpoint" in reason or "otp checkpoint" in reason:
        return False
    # More than the sign-in form itself has to be reachable.
    return any(
        not any(control.input_capable and control.input_kind == "credential" for control in screen.controls)
        for screen in discovery.screens
    )


def _saved_authentication_was_rejected(
    discovery: Optional[AutopilotDiscoveryResult],
    setup: Optional[AutopilotSetupProfile],
) -> bool:
    """Wait for a corrected sign-in value after an observed credential rejection."""
    if discovery is None or setup is None or not _discovery_observed_credential_rejection(discovery):
        return False

    try:
        rejected_at = datetime.fromisoformat(
            str(discovery.last_attempt_at or discovery.finished_at).replace("Z", "+00:00")
        )
        if rejected_at.tzinfo is None:
            rejected_at = rejected_at.replace(tzinfo=timezone.utc)
        rejected_at = rejected_at.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return True

    saved_times: dict[str, datetime] = {}
    for item in setup.saved_inputs or []:
        if item.job_id != setup.job_id or not item.has_value:
            continue
        try:
            stamp = datetime.fromisoformat(str(item.updated_at).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            saved_times[item.key] = stamp.astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue

    if saved_times.get("credential_reference", datetime.min.replace(tzinfo=timezone.utc)) > rejected_at:
        return False
    credential_requests = [
        item
        for item in setup.runtime_input_requests or []
        if item.category == "credential" and str(item.input_hint or "").casefold() != "otp"
    ]
    if credential_requests:
        current = [item for item in setup.saved_inputs or [] if item.job_id == setup.job_id]
        bindings = [
            request.key if request.key in saved_times else getattr(
                starting_field_for_request(current, request), "key", None
            )
            for request in credential_requests
        ]
        if all(key in saved_times for key in bindings) and any(saved_times[key] > rejected_at for key in bindings):
            return False
    return True


async def _resolve_discovery_input_values(
    db: AsyncSession,
    settings: Settings,
    record: Optional[AutopilotJob],
    setup: Optional[AutopilotSetupProfile],
    discovery: Optional[AutopilotDiscoveryResult] = None,
    *,
    consume_otp: bool = True,
    include_authentication: bool = True,
) -> tuple[dict[str, str], set[str]]:
    """Resolve approved checkpoint values for live discovery and mobile replay.

    Discovery accepts the values only as an in-memory mapping.  The special
    ``__username``/``__password`` keys are internal hand-off aliases used by
    the web and mobile adapters; they never enter an API response, job
    manifest, prompt or log line. Authentication values are withheld until the
    explicit safe-authentication approval is present.
    """
    auth_rejected = _saved_authentication_was_rejected(discovery, setup)
    values, sensitive_keys = await _resolve_suite_input_values(
        db, settings, record, setup, include_authentication=include_authentication and not auth_rejected,
    )
    if not include_authentication or record is None or setup is None or auth_rejected or not setup.safe_authentication_approved:
        return values, sensitive_keys

    bindings = bound_input_metadata(setup)
    bundle_binding = bindings.get("credential_reference")
    for item in bindings.values():
        if not item.key.startswith("initial_auth_") or not item.has_value or item.category != "credential":
            continue
        if (
            bundle_binding and bundle_binding.has_value
            and field_identity(item.label) in {"username", "password"}
            and _bound_bundle_precedes_field(setup, _input_revision(item))
        ):
            continue
        try:
            supplied = await resolve_value(
                db, settings, record.owner_id, record.project_id,
                (record.surface_key or record.job_id)[:128], item.key, job_id=item.job_id,
            )
        except AutopilotInputStoreError:
            continue
        if supplied:
            key = auth_binding_key(item.label)
            values[key] = supplied
            sensitive_keys.add(key)

    consumed_otp = False
    one_time_requests = (setup.runtime_input_requests or []) if consume_otp else []
    for request in one_time_requests:
        if request.input_hint != "otp" or request.category != "credential":
            continue
        try:
            code = await resolve_value(
                db, settings, record.owner_id, record.project_id,
                (record.surface_key or record.job_id or "autopilot")[:128],
                request.key, job_id=record.job_id, consume=True,
            )
        except AutopilotInputStoreError:
            code = None
        if code:
            values[request.key] = code
            sensitive_keys.add(request.key)
            consumed_otp = True
    if consumed_otp:
        await db.commit()

    credential_hints = ("username", "password", "otp") if consume_otp else ("username", "password")
    # Runtime requests are the preferred source because they remain stable when
    # a login screen is rediscovered. Map each saved field to a private hint so
    # an adapter can fill a form before its first authenticated page is stored.
    for request in setup.runtime_input_requests or []:
        if request.category != "credential":
            continue
        value = values.get(request.key)
        if value is None or not value.strip():
            continue
        hint = str(request.input_hint or "").strip().lower()
        if hint not in {"username", "password", "otp"}:
            label = str(request.label or "").lower()
            hint = "password" if "password" in label else "username" if any(term in label for term in ("user id", "username", "email")) else "otp"
        if hint not in credential_hints:
            continue
        label = getattr(request, "field_label", None) or request.label
        if hint != "otp" and field_identity(label) != hint:
            values.setdefault(auth_binding_key(label), value)
            sensitive_keys.add(request.key)
            continue
        values.setdefault(f"__{hint}", value)
        sensitive_keys.add(request.key)

    # A plan-level credential bundle is split only inside this route. It is
    # useful when an older checkpoint was saved before runtime field keys were
    # generated, and remains encrypted at rest.
    try:
        surface_key = (record.surface_key or record.job_id or "autopilot")[:128]
        bundle = bindings.get("credential_reference")
        credential_bundle = await resolve_value(
            db,
            settings,
            record.owner_id,
            record.project_id,
            surface_key,
            "credential_reference",
            job_id=getattr(bundle, "job_id", None) or record.job_id,
        )
        if credential_bundle and credential_bundle.lstrip().startswith("{"):
            parsed = json.loads(credential_bundle)
            if isinstance(parsed, dict):
                for hint in credential_hints:
                    value = parsed.get(hint)
                    if value is not None and str(value).strip():
                        values.setdefault(f"__{hint}", str(value))
    except Exception:
        # A missing/rotated encryption key should surface as a normal input
        # checkpoint, not abort discovery or expose the storage exception.
        logger.info("Autopilot discovery credential resolution skipped job_id=%s", record.job_id, exc_info=True)

    values["__auth_approved"] = "1"
    return values, sensitive_keys


def _pending_runtime_auth_requests(setup: Optional[AutopilotSetupProfile]) -> list[AutopilotInputRequest]:
    """Return unresolved live or bundled sign-in checkpoints.

    A plan-level ``credential_reference`` is the compact UI bundle shown for
    a discovered login form.  It may temporarily replace the individual
    runtime username/password requests, so checking only
    ``runtime_input_requests`` would incorrectly auto-run a suite before the
    first credential checkpoint was answered.
    """
    if setup is None:
        return []
    return [
        item
        for item in [*(setup.input_requests or []), *(setup.runtime_input_requests or [])]
        if item.status == "pending"
        and item.category == "credential"
        and (item.key == "credential_reference" or item.source == "runtime")
    ]


def _auth_discovery_needs_retry(
    discovery: Optional[AutopilotDiscoveryResult],
    setup: Optional[AutopilotSetupProfile],
) -> bool:
    """Retry a partial login crawl after approved credentials are available.

    A saved report can retain an incomplete sign-in attempt without a pending
    credential request (for example, after the login field was previously
    misclassified). In that state, ordinary input confirmation must retry the
    live crawl rather than only refreshing the static plan.
    """
    if discovery is None or setup is None or not setup.safe_authentication_approved:
        return False
    if str(discovery.status or "").casefold() == "completed":
        return False
    if _discovery_observed_credential_rejection(discovery):
        return not _saved_authentication_was_rejected(discovery, setup) and not _pending_runtime_auth_requests(setup)
    reason = str(discovery.stop_reason or "").casefold()
    return any(
        marker in reason
        for marker in (
            "credentials were supplied, but no safe sign-in control was found",
            "sign-in returned to the same screen",
            "authentication could not be completed safely",
            "sign-in button did not become enabled",
            "no enabled observed sign-in action was available",
        )
    )


def _resume_should_run_discovery(
    requested: bool,
    discovery: Optional[AutopilotDiscoveryResult],
    setup: Optional[AutopilotSetupProfile],
) -> bool:
    """Make the first live map and an approved incomplete login resumable."""
    return bool(requested or discovery is None or _auth_discovery_needs_retry(discovery, setup))


def _pending_checkpoint_requests(setup: Optional[AutopilotSetupProfile]) -> list:
    """Return every unresolved plan or live-field checkpoint."""
    if setup is None:
        return []
    return [
        item
        for item in [*(setup.input_requests or []), *(setup.runtime_input_requests or [])]
        if item.status == "pending"
    ]


def _blocking_checkpoint_requests(setup: Optional[AutopilotSetupProfile]) -> list:
    """Return only checkpoints that must pause autonomous exploration.

    A live credential, OTP or explicit authentication approval is a real
    safety boundary. UAT acceptance criteria, oracle, fixture and reset
    references are useful follow-ups, but they must not stop the evidence-led
    functional/UI first pass after the user has supplied the initial login.
    """
    if setup is None:
        return []
    return [
        item
        for item in _pending_checkpoint_requests(setup)
        if is_blocking_input_request(item)
    ]


async def _resume_and_discover_background(
    job_id: str,
    owner_id: UUID,
    settings: Settings,
    resume_payload: AutopilotResumeRequest,
) -> None:
    async with watch_stop_request(job_id):
        await _resume_and_discover(job_id, owner_id, settings, resume_payload)


async def _resume_and_discover(
    job_id: str,
    owner_id: UUID,
    settings: Settings,
    resume_payload: AutopilotResumeRequest,
) -> None:
    """Resume a validated checkpoint and immediately map the target safely.

    This runs in a background task so the resume endpoint remains responsive.
    A fresh database session is deliberately used because the request-scoped
    session is closed before BackgroundTasks execute. The same helper is used
    for web and mobile targets and persists discovery plus the updated,
    field-level checkpoint when it completes.
    """
    service = _service(settings)
    try:
        check_stop_requested()
        await _prepare_resume_target(settings, job_id, owner_id)
        # Static UAT/SIT references are intentionally collected after the live
        # target has revealed its real sign-in and form controls. The resume
        # gate still stops on any pending credential field, but it must not
        # prevent this first Runtime Discovery pass from starting.
        await service.resume_analysis(job_id, allow_runtime_discovery=True)
        check_stop_requested()
        current = await service.get_job_status(job_id)
        if current.status != "analyzed":
            logger.info(
                "Autopilot chained discovery skipped job_id=%s status=%s",
                job_id,
                current.status,
            )
            return
        await service.update_job(
            job_id,
            stage="runtime_discovery",
            checkpoint_stage="runtime_discovery",
            checkpoint_message="Setup references validated. Runtime Discovery is mapping safe screens and controls.",
            phase="exploring",
            error=None,
        )
        async with AsyncSessionLocal() as db:
            user = await db.scalar(select(User).where(User.id == owner_id))
            if user is None:
                logger.warning("Autopilot chained discovery owner was not found job_id=%s", job_id)
                return
            job = await _require_owned_job(service, job_id, user, owner_id=owner_id)
            target_kind = str(job.get("target_kind") or "android")
            # Rehydrate the current setup and decrypt approved values only for
            # this live discovery call. They are never copied to the job JSON.
            # ``UploadRepositoryService.materialize`` may roll back this
            # session while copying a large APK.  Rollback expires ORM
            # attributes, so use the immutable owner id passed to this
            # background task for every subsequent query and evidence write.
            record = await _safe_job_record(db, job_id, owner_id)
            if target_kind != "web":
                artifact_path = await _ensure_local_artifact(db, service, job_id, user, owner_id=owner_id)
                record = await _safe_job_record(db, job_id, owner_id)
            analysis_for_discovery = await service.load_analysis(job_id)
            if target_kind != "web":
                analysis_for_discovery = await _refresh_mobile_analysis_identity(
                    service,
                    job_id,
                    analysis_for_discovery,
                    artifact_path,
                )
            existing_discovery = _record_discovery(record, job)
            setup_for_discovery = await _setup_with_input_metadata(
                db,
                record,
                job_id,
                analysis_for_discovery,
                existing_discovery,
            )
            discovery_input_values, _ = await _resolve_discovery_input_values(
                db,
                settings,
                record,
                setup_for_discovery,
                existing_discovery,
            )
            provider = resume_payload.discovery_provider
            if target_kind == "web":
                provider = "playwright"
            elif provider is None:
                provider = "browserstack" if settings.browserstack_configured else "appium"
            request = AutopilotDiscoveryRequest(
                target_kind=target_kind,
                target_url=job.get("target_url"),
                provider=provider,
                local_runner_id=resume_payload.discovery_local_runner_id,
                appium_url=resume_payload.discovery_appium_url,
                appium_app=resume_payload.discovery_appium_app,
                device_name=resume_payload.discovery_device_name or ("iPhone 15" if target_kind == "ios" else "Google Pixel 8"),
                platform_version=resume_payload.discovery_platform_version,
                auto_grant_permissions=resume_payload.discovery_auto_grant_permissions,
                observe_only=False,
                scope_modules=setup_for_discovery.scope_modules,
                # Traverse a broad app surface, not just a representative
                # sample. The device-side safety policy still excludes
                # transactional/destructive actions; the compiler retains all
                # distinct cases derived from observed evidence.
                max_screens=120,
                max_actions=300,
                include_transaction_journeys=resume_payload.include_transaction_journeys,
                full_uat_exploration=resume_payload.auto_run_full_uat,
                confirm_isolated_uat=resume_payload.confirm_isolated_uat,
            )
            if target_kind == "web":
                result = await AutopilotWebService(settings, service).discover(
                    job_id,
                    request,
                    input_values=discovery_input_values,
                )
            else:
                previous = (
                    existing_discovery if target_kind == "android" and existing_discovery
                    and existing_discovery.target_ready is True and existing_discovery.screens
                    and existing_discovery.provider == request.provider
                    and existing_discovery.device_name == request.device_name
                    and existing_discovery.local_runner_id == request.local_runner_id
                    and existing_discovery.full_uat_exploration == request.full_uat_exploration
                    and existing_discovery.transaction_journey_mapping_requested == request.include_transaction_journeys
                    else None
                )
                result = await _run_without_db_connection(
                    db,
                    AutopilotDiscoveryService(settings, service).run,
                    job_id,
                    request,
                    input_values=discovery_input_values,
                    **({"previous_discovery": previous} if previous else {}),
                    **_local_autopilot_options(record, request, analysis_for_discovery),
                )
                result = result.model_copy(update={"transaction_journey_mapping_requested": request.include_transaction_journeys})
            record = await _safe_job_record(db, job_id, owner_id)
            stopped = stop_requested() or bool(getattr(record, "stop_requested", False))
            if stopped:
                result = _stopped_discovery(result)
            # Do not replace a real screen graph with an empty provider/system
            # UI response.  The latest attempt is still returned to the
            # caller through its job diagnostic, while the durable report
            # keeps the last usable evidence and records the attempt metadata.
            persisted_discovery = _merge_discovery_snapshot(
                _record_discovery(record, job),
                result,
            )
            # Expand coverage from the same graph the report and runner will use.
            expanded_analysis = None
            if _discovery_is_ready_for_cases(result) or result.runtime_prompts:
                try:
                    discovered_analysis = await service.load_analysis(job_id)
                    expanded_analysis = service.expand_discovered_coverage(discovered_analysis, persisted_discovery)
                except Exception:
                    logger.warning(
                        "Autopilot runtime coverage expansion skipped job_id=%s",
                        job_id,
                        exc_info=True,
                    )
            else:
                logger.info(
                    "Autopilot coverage expansion skipped: no verified interactive target surface job_id=%s",
                    job_id,
                )
            previous_map = job.get("application_map")
            map_version = int(previous_map.get("version") or 0) + 1 if isinstance(previous_map, dict) else 1
            application_map = build_application_map(
                job_id=job_id,
                target_kind=target_kind,
                target_identity=result.target_identity or job.get("surface_identity"),
                screens=persisted_discovery.screens,
                transitions=persisted_discovery.transitions,
                login_observed=bool(
                    any(item.category == "credential" for item in persisted_discovery.input_requests)
                    or _pending_runtime_auth_requests(setup_for_discovery)
                ),
                authenticated_surface_observed=persisted_discovery.authenticated_surface_observed,
                version=map_version,
            )
            if record is not None:
                repository_asset_id = record.repository_asset_id
                for screen in result.screens:
                    screen.screenshot_asset_id = await _persist_evidence_asset(
                        db,
                        user,
                        record,
                        settings,
                        screen.screenshot_path,
                        filename=f"discovery-{job_id[:8]}-{screen.screen_id}.png",
                        content_type="image/png",
                        repository_asset_id=repository_asset_id,
                        owner_id=owner_id,
                    )
                    screen.page_source_asset_id = await _persist_evidence_asset(
                        db,
                        user,
                        record,
                        settings,
                        screen.page_source_path,
                        filename=f"discovery-{job_id[:8]}-{screen.screen_id}.{'html' if result.target_kind == 'web' else 'xml'}",
                        content_type="text/html" if result.target_kind == "web" else "application/xml",
                        repository_asset_id=repository_asset_id,
                        owner_id=owner_id,
                    )
                for prompt in result.runtime_prompts:
                    prompt.screenshot_asset_id = await _persist_evidence_asset(
                        db,
                        user,
                        record,
                        settings,
                        prompt.screenshot_path,
                        filename=f"discovery-{job_id[:8]}-prompt-{prompt.prompt_id}.png",
                        content_type="image/png",
                        repository_asset_id=repository_asset_id,
                        owner_id=owner_id,
                    )
                    prompt.page_source_asset_id = await _persist_evidence_asset(
                        db,
                        user,
                        record,
                        settings,
                        prompt.page_source_path,
                        filename=f"discovery-{job_id[:8]}-prompt-{prompt.prompt_id}.xml",
                        content_type="application/xml",
                        repository_asset_id=repository_asset_id,
                        owner_id=owner_id,
                    )
                if persisted_discovery is not result and result.interactive_surface_ready is False:
                    persisted_discovery.last_attempt_screens = list(result.screens)
                # Evidence asset ids are assigned while the snapshot is being
                # persisted. Re-project the map afterwards so its durable
                # screen records link to the same redacted screenshot/source
                # artifacts shown in Test Reports.
                application_map = build_application_map(
                    job_id=job_id,
                    target_kind=target_kind,
                    target_identity=result.target_identity or job.get("surface_identity"),
                    screens=persisted_discovery.screens,
                    transitions=persisted_discovery.transitions,
                    login_observed=bool(
                        any(item.category == "credential" for item in persisted_discovery.input_requests)
                        or _pending_runtime_auth_requests(setup_for_discovery)
                    ),
                    authenticated_surface_observed=persisted_discovery.authenticated_surface_observed,
                    version=map_version,
                )
                record = await _safe_job_record(db, job_id, owner_id)
                if record is not None:
                    record.discovery = persisted_discovery.model_dump(mode="json")
                    try:
                        analysis = expanded_analysis or await service.load_analysis(job_id)
                        if expanded_analysis is not None:
                            record.analysis = expanded_analysis.model_dump(mode="json")
                        record.setup_profile = _setup_profile(
                            job_id,
                            record.setup_profile,
                            analysis,
                            persisted_discovery,
                        ).model_dump(mode="json")
                    except FileNotFoundError:
                        pass
                    await db.commit()
            job_changes: dict[str, object] = {
                "discovery": persisted_discovery.model_dump(mode="json"),
                "application_map": application_map.model_dump(mode="json"),
            }
            latest_discovery_ready = _discovery_is_ready_for_cases(result)
            latest_target_blocked = not _discovery_target_is_verified(result)
            latest_surface_blocked = _discovery_target_is_verified(result) and not latest_discovery_ready
            discovery_phase = (
                "partial" if stopped else "cases_pending_review" if latest_discovery_ready
                else "partial" if latest_surface_blocked
                else "blocked"
            )
            persisted_analysis = expanded_analysis
            persisted_setup = None
            pending_checkpoints: list = []
            if record is not None:
                try:
                    persisted_analysis = expanded_analysis or await service.load_analysis(job_id)
                    persisted_setup = await _setup_with_input_metadata(
                        db,
                        record,
                        job_id,
                        persisted_analysis,
                        persisted_discovery,
                    )
                    pending_checkpoints = _blocking_checkpoint_requests(persisted_setup)
                    if pending_checkpoints:
                        persisted_analysis = persisted_analysis.model_copy(
                            update={
                                "checkpoint_stage": "input_collection" if latest_discovery_ready else "runtime_discovery",
                                "input_requests": pending_checkpoints if latest_discovery_ready else [],
                                "application_map": application_map,
                                "phase": discovery_phase,
                            }
                        )
                    else:
                        persisted_analysis = persisted_analysis.model_copy(
                            update={
                                "checkpoint_stage": "ready_for_execution" if latest_discovery_ready else "runtime_discovery",
                                "input_requests": [],
                                "application_map": application_map,
                                "phase": discovery_phase,
                            }
                        )
                    record.setup_profile = persisted_setup.model_dump(mode="json")
                    record.analysis = persisted_analysis.model_dump(mode="json")
                    job_changes["setup_profile"] = record.setup_profile
                    job_changes["analysis"] = record.analysis
                except FileNotFoundError:
                    pass
            if persisted_analysis is not None:
                persisted_analysis = persisted_analysis.model_copy(
                    update={
                        "phase": discovery_phase,
                        "checkpoint_stage": (
                            "input_collection" if pending_checkpoints and latest_discovery_ready
                            else "ready_for_execution" if latest_discovery_ready
                            else "runtime_discovery"
                        ),
                        "input_requests": pending_checkpoints if pending_checkpoints and latest_discovery_ready else [],
                        "application_map": application_map,
                    }
                )
                job_changes["analysis"] = persisted_analysis.model_dump(mode="json")
            pending_auth = _pending_runtime_auth_requests(persisted_setup)
            await service.update_job(
                job_id,
                **job_changes,
                status="waiting_for_input" if not stopped and pending_checkpoints and latest_discovery_ready else "analyzed",
                stage="stopped" if stopped else (
                    "input_collection" if pending_checkpoints and latest_discovery_ready
                    else "ready_for_execution" if latest_discovery_ready else "runtime_discovery"
                ),
                progress=85 if (pending_checkpoints and latest_discovery_ready) or latest_surface_blocked else 100,
                phase=discovery_phase,
                checkpoint_stage="input_collection" if pending_checkpoints and latest_discovery_ready else "ready" if latest_discovery_ready else "runtime_discovery",

                checkpoint_message=_runtime_discovery_checkpoint_message(
                    result,
                    target_blocked=latest_target_blocked,
                    surface_blocked=latest_surface_blocked,
                    pending_auth=pending_auth,
                    pending_inputs=bool(pending_checkpoints),
                    completed_message="Runtime Discovery completed. Review the discovered map and run eligible cases.",
                ),
                input_requests=(
                    [item.model_dump(mode="json") for item in pending_checkpoints]
                    if pending_checkpoints and latest_discovery_ready
                    else []
                ),
            )
            logger.info(
                "Autopilot chained discovery finished job_id=%s status=%s screens=%s inputs=%s",
                job_id,
                result.status,
                result.screen_count,
                len(result.input_requests),
            )
            if result.target_kind == "android" and result.can_continue:
                return
            # Plan-level UAT/SIT references (role, acceptance criteria, API
            # oracle or reset hook) are a second-stage checkpoint. They must
            # not hold up the safe, evidence-backed functional/UI subset once
            # Runtime Discovery has completed and no live credential field is
            # still unresolved. The suite compiler keeps those dependent
            # cases deferred and reports their exact dependencies.
            if stopped:
                return
            if (
                resume_payload.auto_run_full_uat
                and resume_payload.confirm_isolated_uat
                and latest_discovery_ready
                and result.screens
            ):
                suite_request = _build_resumed_full_uat_suite_request(request)
                user = await db.get(User, owner_id)
                await execute_autopilot_suite(
                    job_id, suite_request, user, settings, db,
                )
            elif resume_payload.auto_run_safe_suite and latest_discovery_ready and result.screens and not pending_auth:
                user = await db.get(User, owner_id)
                await execute_autopilot_suite(
                    job_id,
                    AutopilotSuiteRequest(
                        **request.model_dump(include=set(AutopilotExecutionRequest.model_fields)),
                        execution_mode="safe_navigation",
                    ),
                    user, settings, db,
                )
    except AutopilotStopped:
        await service.update_job(job_id, status="analyzed", stage="stopped", error=None)
    except AutopilotSignInRequired:
        logger.info("Autopilot resume paused at sign-in job_id=%s", job_id)
    except Exception as exc:  # pragma: no cover - provider-specific background path
        logger.exception("Autopilot chained resume/discovery failed job_id=%s", job_id)
        try:
            await service.update_job(
                job_id,
                stage="runtime_discovery",
                checkpoint_stage="runtime_discovery",
                checkpoint_message="Runtime Discovery could not complete; review the error and retry safely.",
                error=f"{type(exc).__name__}: {str(exc)[:800]}",
            )
        except Exception:
            logger.exception("Autopilot chained discovery failure could not be recorded job_id=%s", job_id)


async def _start_analysis_from_asset(
    *,
    background_tasks: BackgroundTasks,
    db: AsyncSession,
    settings: Settings,
    user: User,
    asset: UploadedAsset,
    context: Optional[str],
    profile_id: str = "uae_fintech",
    project_id: Optional[UUID] = None,
    document_asset_ids: Optional[list[UUID]] = None,
    document_analysis_run_id: Optional[UUID] = None,
    canonical_profile_id: str = "uae_fintech",
    surface_key: str = "",
    surface_identity: str = "",
    surface_version: int = 1,
    setup_profile: Optional[dict] = None,
    initial_inputs: Optional[list[AutopilotInitialInput]] = None,
    save_initial_inputs_for_reuse: bool = True,
    reuse_existing_test_data: bool = True,
    safe_authentication_approved: bool = False,
    execution_mode: AutopilotExecutionMode = "functional",
    saved_run_instructions: str | None = None,
    scope_modules: list[str] | None = None,
    analysis_request_id: UUID | None = None,
    test_data_selection: AutopilotTestDataSelection | None = None,
) -> AutopilotJobStatus:
    """Create an analysis job from a durable repository APK or IPA.

    Return the queued job before materializing the file. The repository asset
    remains the source of truth and can be used again after a Render restart;
    the worker copies it into its disposable working directory in the
    background.
    """
    service = _service(settings)
    job_id, _ = await service.save_reused_asset_job(
        asset.filename,
        str(user.id),
        asset.id,
        context=_effective_context(
            context,
            profile_id,
            target_kind="ios" if asset.extension == "ipa" else "android",
            application_name=asset.filename.rsplit(".", 1)[0],
        ),
        target_kind="ios" if asset.extension == "ipa" else "android",
        project_id=str(project_id or asset.project_id) if (project_id or asset.project_id) else None,
        document_asset_ids=[str(value) for value in (document_asset_ids or [])],
        document_analysis_run_id=str(document_analysis_run_id) if document_analysis_run_id else None,
        profile_id=canonical_profile_id,
        surface_key=surface_key,
        surface_identity=surface_identity,
        surface_version=surface_version,
    )

    await _link_repository_asset(db, service, job_id, asset.id)
    if setup_profile:
        await service.update_job(job_id, setup_profile=setup_profile)
    await _save_initial_autopilot_inputs(
        db=db,
        settings=settings,
        service=service,
        job_id=job_id,
        owner_id=user.id,
        initial_inputs=initial_inputs or [],
        save_for_reuse=save_initial_inputs_for_reuse,
        reuse_existing_test_data=reuse_existing_test_data,
        safe_authentication_approved=safe_authentication_approved,
        execution_mode=execution_mode,
        saved_run_instructions=saved_run_instructions,
        scope_modules=scope_modules,
        analysis_request_id=analysis_request_id,
        test_data_selection=test_data_selection,
    )
    _queue_repository_materialization(background_tasks, settings, job_id, asset.id, user.id)
    result = await service.get_job_status(job_id)
    return await _mark_repository_available(db, result, user.id)


async def _start_analysis_from_local_path(
    *,
    background_tasks: BackgroundTasks,
    db: AsyncSession,
    settings: Settings,
    user: User,
    source_path: Path,
    filename: str,
    context: Optional[str],
    profile_id: str = "uae_fintech",
    project_id: Optional[UUID] = None,
    document_asset_ids: Optional[list[UUID]] = None,
    document_analysis_run_id: Optional[UUID] = None,
    canonical_profile_id: str = "uae_fintech",
    surface_key: str = "",
    surface_identity: str = "",
    surface_version: int = 1,
    setup_profile: Optional[dict] = None,
    initial_inputs: Optional[list[AutopilotInitialInput]] = None,
    save_initial_inputs_for_reuse: bool = True,
    reuse_existing_test_data: bool = True,
    safe_authentication_approved: bool = False,
    execution_mode: AutopilotExecutionMode = "functional",
    saved_run_instructions: str | None = None,
    scope_modules: list[str] | None = None,
    analysis_request_id: UUID | None = None,
    test_data_selection: AutopilotTestDataSelection | None = None,
) -> AutopilotJobStatus:
    """Rerun a same-instance job while the durable database is unavailable."""
    if not source_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The previous APK is not available on this instance. Upload the build again before rerunning it.",
        )
    if test_data_selection and (test_data_selection.record_ids or test_data_selection.file_ids):
        raise HTTPException(status_code=503, detail="Selected Test Data requires an available project repository.")
    service = _service(settings)
    reader = _AsyncPathReader(source_path)
    try:
        job_id, _ = await service.save_upload_stream(
            filename,
            reader,
            str(user.id),
            context=_effective_context(
                context,
                profile_id,
                target_kind="ios" if filename.lower().endswith(".ipa") else "android",
                application_name=Path(filename).stem,
            ),
            max_bytes=settings.AUTOPILOT_MAX_UPLOAD_SIZE_MB * 1024 * 1024,
            target_kind="ios" if filename.lower().endswith(".ipa") else "android",
            project_id=str(project_id) if project_id else None,
            document_asset_ids=[str(value) for value in (document_asset_ids or [])],
            document_analysis_run_id=str(document_analysis_run_id) if document_analysis_run_id else None,
            profile_id=canonical_profile_id,
            surface_key=surface_key,
            surface_identity=surface_identity,
            surface_version=surface_version,
        )
    finally:
        await reader.close()
    if setup_profile:
        await service.update_job(job_id, setup_profile=setup_profile)
    await _save_initial_autopilot_inputs(
        db=db,
        settings=settings,
        service=service,
        job_id=job_id,
        owner_id=user.id,
        initial_inputs=initial_inputs or [],
        save_for_reuse=save_initial_inputs_for_reuse,
        reuse_existing_test_data=reuse_existing_test_data,
        safe_authentication_approved=safe_authentication_approved,
        execution_mode=execution_mode,
        saved_run_instructions=saved_run_instructions,
        scope_modules=scope_modules,
        analysis_request_id=analysis_request_id,
    )
    background_tasks.add_task(service.analyze_safely, job_id)
    return await service.get_job_status(job_id)


def _parse_iso_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def _persist_evidence_asset(
    db: AsyncSession,
    user: User,
    job_record: AutopilotJob,
    settings: Settings,
    path_value: Optional[str],
    *,
    filename: str,
    content_type: str,
    repository_asset_id: Optional[UUID] = None,
    max_bytes: Optional[int] = None,
    owner_id: Optional[UUID] = None,
) -> Optional[UUID]:
    """Copy bounded execution evidence into the durable Upload Repository.

    Evidence is best-effort: a storage outage must never turn a completed
    device run into an HTTP 500.  Snapshot the repository asset id before any
    database rollback so the second evidence file and execution row can still
    be persisted when the object store rejects an upload.
    """
    if not path_value:
        return None
    # Evidence persistence may roll back on a storage failure. Snapshot the
    # scalar owner id so fallback paths cannot trigger an implicit ORM refresh
    # (which raises MissingGreenlet in async background work).
    # A preceding repository materialization may have rolled back the shared
    # session and expired the request-scoped User object.  Callers that cross
    # that boundary pass the immutable owner id captured before the rollback;
    # ordinary callers can continue to derive it from the User instance.
    owner_id = owner_id or user.id
    path = Path(path_value)
    if not path.is_file():
        return None
    try:
        project_id = getattr(job_record, "project_id", None)
        resolved_repository_asset_id = repository_asset_id
        if resolved_repository_asset_id is None:
            try:
                resolved_repository_asset_id = job_record.repository_asset_id
            except Exception as exc:  # pragma: no cover - detached ORM row
                logger.warning("Autopilot evidence metadata unavailable: %s", exc)
                resolved_repository_asset_id = None
        if resolved_repository_asset_id and project_id is None:
            source = await db.scalar(
                select(UploadedAsset).where(UploadedAsset.id == resolved_repository_asset_id)
            )
            project_id = source.project_id if source is not None else None
        asset = await UploadRepositoryService.create_from_path(
            db,
            path,
            owner_id,
            filename=filename,
            content_type=content_type,
            project_id=project_id,
            source_module="autopilot",
            category="autopilot_evidence",
            max_bytes=max_bytes or 25 * 1024 * 1024,
            minimum_bytes=1,
            settings=settings,
        )
        return asset.id
    except Exception as exc:  # pragma: no cover - storage failures are defensive
        try:
            await db.rollback()
        except Exception as rollback_error:  # pragma: no cover - defensive
            logger.warning("Autopilot evidence rollback skipped: %s", rollback_error)
        logger.warning("Autopilot evidence persistence skipped: %s", exc)
        return None


async def _persist_execution(
    service: AutopilotPrototypeService,
    db: AsyncSession,
    user: User,
    job_record: AutopilotJob,
    request: AutopilotExecutionRequest,
    result: AutopilotExecutionResult,
    *,
    owner_id: Optional[UUID] = None,
) -> AutopilotExecutionResult:
    """Persist the result and durable evidence references without masking it."""
    execution_id = result.execution_id or uuid4()
    # Rollbacks in evidence persistence expire ORM attributes.  Capture the
    # scalar identifiers before attempting either object-store upload.
    owner_id = owner_id or user.id
    job_record_id = job_record.id
    repository_asset_id = job_record.repository_asset_id
    screenshot_asset_id = await _persist_evidence_asset(
        db,
        user,
        job_record,
        service.settings,
        result.screenshot_path,
        filename=f"launch-{execution_id}.png",
        content_type="image/png",
        repository_asset_id=repository_asset_id,
        owner_id=owner_id,
    )
    page_source_asset_id = await _persist_evidence_asset(
        db,
        user,
        job_record,
        service.settings,
        result.page_source_path,
        filename=f"page-source-{execution_id}.{'html' if result.target_kind == 'web' else 'xml'}",
        content_type="text/html" if result.target_kind == "web" else "application/xml",
        repository_asset_id=repository_asset_id,
        owner_id=owner_id,
    )
    evidence = dict(result.evidence or {})
    if request.local_runner_id:
        evidence["local_runner_id"] = str(request.local_runner_id)
    if screenshot_asset_id:
        evidence["screenshot_asset_id"] = str(screenshot_asset_id)
    if page_source_asset_id:
        evidence["page_source_asset_id"] = str(page_source_asset_id)
    result = result.model_copy(
        update={
            "execution_id": execution_id,
            "screenshot_asset_id": screenshot_asset_id,
            "page_source_asset_id": page_source_asset_id,
            "evidence": evidence,
        }
    )
    # Keep the filesystem fallback in sync with evidence IDs in case the
    # database is temporarily unavailable on a later history read.
    await service._persist_execution_file(result, request)
    execution = AutopilotExecution(
        id=execution_id,
        autopilot_job_id=job_record_id,
        owner_id=owner_id,
        repository_asset_id=repository_asset_id,
        provider=request.provider,
        device_name=request.device_name,
        platform_version=request.platform_version,
        appium_url=request.appium_url,
        appium_app=request.appium_app,
        no_reset=request.no_reset,
        auto_grant_permissions=request.auto_grant_permissions,
        status=result.status,
        started_at=_parse_iso_datetime(result.started_at),
        finished_at=_parse_iso_datetime(result.finished_at),
        duration_seconds=result.duration_seconds,
        current_package=result.current_package,
        current_activity=result.current_activity,
        screenshot_asset_id=screenshot_asset_id,
        page_source_asset_id=page_source_asset_id,
        error=result.error,
        evidence=evidence,
    )
    try:
        db.add(execution)
        await db.commit()
    except Exception as exc:  # pragma: no cover - database outage fallback
        await db.rollback()
        logger.warning("Autopilot execution durable write skipped: %s", exc)
    return result


def _execution_record_from_db(row: AutopilotExecution, job_id: str) -> AutopilotExecutionRecord:
    evidence = dict(row.evidence or {})
    if row.screenshot_asset_id:
        evidence.setdefault("screenshot_asset_id", str(row.screenshot_asset_id))
    if row.page_source_asset_id:
        evidence.setdefault("page_source_asset_id", str(row.page_source_asset_id))
    target_kind = str(evidence.get("target_kind") or "android")
    target_url = evidence.get("target_url")
    request = AutopilotExecutionRequest(
        target_kind=target_kind,
        target_url=str(target_url) if target_url else None,
        provider=row.provider,
        local_runner_id=evidence.get("local_runner_id"),
        appium_url=row.appium_url,
        device_name=row.device_name,
        platform_version=row.platform_version,
        appium_app=row.appium_app,
        no_reset=row.no_reset,
        auto_grant_permissions=row.auto_grant_permissions,
    )
    return AutopilotExecutionRecord(
        execution_id=row.id,
        job_id=job_id,
        status=row.status,
        target_kind=target_kind,
        target_url=str(target_url) if target_url else None,
        provider=row.provider,
        started_at=row.started_at.isoformat(),
        finished_at=row.finished_at.isoformat(),
        duration_seconds=row.duration_seconds,
        device_name=row.device_name,
        current_package=row.current_package,
        current_activity=row.current_activity,
        screenshot_asset_id=row.screenshot_asset_id,
        page_source_asset_id=row.page_source_asset_id,
        error=row.error,
        evidence=evidence,
        request=request,
        created_at=row.created_at,
    )


def _execution_record_from_file(payload: dict, job_id: str) -> Optional[AutopilotExecutionRecord]:
    result = payload.get("result")
    request = payload.get("request")
    if not isinstance(result, dict) or not isinstance(request, dict):
        return None
    try:
        started_at = str(result["started_at"])
        result_payload = dict(result)
        result_payload["execution_id"] = UUID(str(result["execution_id"]))
        result_payload["job_id"] = job_id
        return AutopilotExecutionRecord.model_validate(
            {
                **result_payload,
                "request": AutopilotExecutionRequest.model_validate(request),
                "created_at": _parse_iso_datetime(started_at),
            }
        )
    except (KeyError, TypeError, ValueError):
        return None


async def _execute_and_persist(
    *,
    service: AutopilotPrototypeService,
    db: AsyncSession,
    user: User,
    job_id: str,
    request: AutopilotExecutionRequest,
) -> AutopilotExecutionResult:
    # Repository materialization and evidence persistence can roll back the
    # request session, expiring the auth ORM instance. Capture the scalar
    # owner id before crossing either boundary and use it for every later
    # ownership check/read in this request.
    owner_id = user.id
    job = await _require_owned_job(service, job_id, user, owner_id=owner_id)
    if (job.get("setup_profile") or {}).get("scope_modules"):
        raise HTTPException(status_code=409, detail="Run a case from the selected module for a scoped smoke check.")
    target_kind = str(job.get("target_kind") or "android")
    local_options = {}
    if target_kind == "web":
        request = request.model_copy(update={
            "target_kind": "web",
            "provider": "playwright",
            "target_url": request.target_url or job.get("target_url"),
        })
    else:
        if request.target_kind != target_kind:
            request = request.model_copy(update={"target_kind": target_kind})
        artifact_path = await _ensure_local_artifact(db, service, job_id, user, owner_id=owner_id)
        try:
            analysis_for_smoke = await service.load_analysis(job_id)
        except FileNotFoundError:
            analysis_for_smoke = None
        analysis_for_smoke = await _refresh_mobile_analysis_identity(
            service,
            job_id,
            analysis_for_smoke,
            artifact_path,
        )
        if request.provider == "local_runner":
            record = await _safe_job_record(db, job_id, owner_id)
            local_options = _local_autopilot_options(record, request, analysis_for_smoke)
    result = await _run_without_db_connection(db, service.execute_smoke, job_id, request, **local_options)
    record = await _safe_job_record(db, job_id, owner_id)
    if record is not None:
        result = await _persist_execution(
            service,
            db,
            user,
            record,
            request,
            result,
            owner_id=owner_id,
        )
    return result


class _AsyncPathReader:
    def __init__(self, path: Path):
        self._handle = path.open("rb")

    async def read(self, size: int) -> bytes:
        return await asyncio.to_thread(self._handle.read, size)

    async def close(self) -> None:
        await asyncio.to_thread(self._handle.close)


@router.get("/providers", response_model=AutopilotProviderStatus)
async def get_autopilot_providers(
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    _ = user
    configured = settings.browserstack_configured
    device_farm_configured = settings.device_farm_configured
    configured_appium_url = (settings.AUTOPILOT_CUSTOM_APPIUM_URL or "").strip() or None
    if configured_appium_url:
        parsed_appium = urlparse(configured_appium_url)
        if parsed_appium.username or parsed_appium.password:
            # Never echo credentials back to the browser.
            configured_appium_url = None
    custom_available = settings.APP_ENV == "local" or configured_appium_url is not None
    reason = None
    if not custom_available:
        reason = (
            "No reachable Appium endpoint is configured for this hosted service. "
            "Use AWS Device Farm, BrowserStack, or set AUTOPILOT_CUSTOM_APPIUM_URL to an authenticated HTTPS endpoint."
        )
    device_farm_reason = None
    if not device_farm_configured:
        device_farm_reason = (
            "AWS Device Farm is not enabled for this backend. Set DEVICE_FARM_ENABLED=true "
            "and provide the existing Device Farm project ARN."
        )
    # BrowserStack is the standard mobile execution provider. Keep the legacy
    # provider fields in the response for older clients, but never recommend
    # AWS Device Farm or a custom Appium endpoint for the primary workflow.
    recommended = _primary_execution_provider("android")

    return AutopilotProviderStatus(
        full_uat_sandbox_verified=settings.AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED,
        browserstack_configured=configured,
        device_farm_configured=device_farm_configured,
        device_farm_region=settings.DEVICE_FARM_REGION if device_farm_configured else None,
        device_farm_device_name=settings.DEVICE_FARM_DEVICE_NAME if device_farm_configured else None,
        device_farm_reason=device_farm_reason,
        custom_appium_available=custom_available,
        playwright_available=True,
        custom_appium_reason=reason,
        custom_appium_url=configured_appium_url,
        recommended_provider=recommended,
    )


def _primary_execution_provider(target_kind: str) -> AutopilotProvider:
    return "playwright" if target_kind == "web" else "browserstack"


@router.post("/context/generate", response_model=AutopilotContextResponse)
async def generate_autopilot_context(
    payload: AutopilotContextRequest,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
):
    """Return an AI-refined context and its structured, source-aware scope."""
    project_id = await _active_project(db, user, x_qtxpert_project_id, settings)
    brief, _, _, _ = _starting_instructions(payload.current_context, [], True)
    selected_document_ids = list(dict.fromkeys(payload.document_asset_ids or []))[:20]
    baseline_id, baseline_asset_ids, baseline_context = await _document_analysis_baseline(
        db, user, settings, payload.document_analysis_run_id, project_id
    )
    selected_document_ids = _merge_document_asset_ids(baseline_asset_ids, selected_document_ids)
    if selected_document_ids:
        selected_document_ids, document_excerpt = await _document_context(
            db, user, project_id, selected_document_ids, settings
        )
        document_context = "\n\n".join(
            item for item in (baseline_context, document_excerpt, payload.document_context) if item
        )[:8000]
    else:
        document_context = "\n\n".join(
            item for item in (baseline_context, payload.document_context) if item
        )[:8000]
    enriched_payload = payload.model_copy(update={
        "document_asset_ids": selected_document_ids,
        "document_analysis_run_id": baseline_id,
        "document_context": document_context,
        "current_context": brief or "",
    })
    return await _service(settings).generate_context(enriched_payload)


@router.get("/run-setup-draft", response_model=AutopilotRunDraft | None)
async def get_autopilot_run_draft(
    target: Annotated[str, Query(min_length=1, max_length=2048)],
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    project_id: Annotated[Optional[str], Query()] = None,
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
):
    project_id = await _active_project(db, user, project_id or x_qtxpert_project_id, settings)
    if project_id is None:
        return None
    key = hashlib.sha256(target.encode("utf-8")).hexdigest()
    draft = await db.get(AutopilotSetupDraft, (project_id, key))
    return draft.setup if draft else None


@router.put("/run-setup-draft", response_model=AutopilotRunDraft)
async def save_autopilot_run_draft(
    target: Annotated[str, Query(min_length=1, max_length=2048)],
    payload: AutopilotRunDraft,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    project_id: Annotated[Optional[str], Query()] = None,
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
):
    project_id = await _active_project(db, user, project_id or x_qtxpert_project_id, settings)
    if project_id is None:
        raise HTTPException(status_code=400, detail="Select a project before saving Run Setup.")
    instructions, _, _, _ = _starting_instructions(payload.run_instructions, [], payload.reuse_existing_test_data)
    safe = payload.model_copy(update={"run_instructions": instructions or ""})
    key = hashlib.sha256(target.encode("utf-8")).hexdigest()
    await db.execute(
        insert(AutopilotSetupDraft)
        .values(project_id=project_id, target_key=key, setup=safe.model_dump(mode="json"))
        .on_conflict_do_update(
            index_elements=["project_id", "target_key"], set_={"setup": safe.model_dump(mode="json")},
        ),
    )
    await db.commit()
    return safe


@router.get("/profiles", response_model=list[AutopilotProfileOption])
async def get_autopilot_profiles(
    user: Annotated[User, Depends(get_current_user)],
):
    """Return the selectable profile categories used to seed brief context."""
    _ = user
    return list_profiles()


@router.get("/activity", response_model=AutopilotActivityStatus | None)
async def get_workspace_autopilot_activity(
    project_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Read current Autopilot progress without loading case data."""
    now = datetime.now(timezone.utc)
    active_record = or_(
        AutopilotJob.suite_run["status"].as_string().in_(("queued", "running")),
        AutopilotJob.status.in_(("uploaded", "analyzing")),
        AutopilotJob.phase == "exploring",
    )
    active = or_(
        and_(AutopilotJob.updated_at >= now - _RUN_STALE_AFTER, active_record),
        AutopilotJob.suite_run["run_id"].as_string().in_(tuple(_ACTIVE_SUITE_RUNS)),
    )
    records = await db.scalars(
        select(AutopilotJob)
        .options(load_only(
            AutopilotJob.job_id, AutopilotJob.status, AutopilotJob.phase, AutopilotJob.stage,
            AutopilotJob.progress, AutopilotJob.suite_run, AutopilotJob.updated_at, AutopilotJob.stop_requested,
            AutopilotJob.activity_detail,
        ))
        .where(AutopilotJob.owner_id == user.id, AutopilotJob.project_id == project_id)
        .order_by(case((active, 0), else_=1), AutopilotJob.updated_at.desc())
        .limit(8)
    )
    for index, record in enumerate(records):
        activity = _workspace_activity(record, now)
        if activity and (index == 0 or activity.state in {"analyzing", "discovering", "queued", "running", "stopping"}):
            return activity
    return None


@router.get("/report-tabs", response_model=list[AutopilotSurface])
@router.get("/surfaces", response_model=list[AutopilotSurface], include_in_schema=False)
async def get_autopilot_report_tabs(
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
):
    """List retained Test & Audit Report tabs for the active project.

    ``/surfaces`` remains as a hidden compatibility alias for older clients.
    Unlike the original implementation, every non-superseded analysis is
    returned as a tab.  That means an explicit ``new`` choice retains the
    previous report and creates a separately selectable tab; ``override`` is
    the only action that supersedes the previous tab.
    """
    service = _service(settings)
    project_id = await _active_project(db, user, x_qtxpert_project_id, settings)
    records: list[AutopilotJob] = []
    case_counts: dict[str, Optional[int]] = {}
    try:
        query = select(AutopilotJob).options(*job_list_options()).where(
            AutopilotJob.owner_id == user.id,
            AutopilotJob.status != "superseded",
        )
        if project_id is not None:
            query = query.where(or_(AutopilotJob.project_id == project_id, AutopilotJob.project_id.is_(None)))
        candidates = list((await db.scalars(query.order_by(AutopilotJob.created_at.desc()).limit(500))).all())
        records = []
        changed = False
        for record in candidates:
            if project_id is not None and record.project_id not in (None, project_id):
                continue
            asset = await _repair_legacy_repository_link(
                db,
                service,
                record,
                user,
                project_id=project_id,
            )
            if project_id is not None and asset is not None and asset.project_id not in (None, project_id):
                continue
            if project_id is not None and record.project_id is None:
                record.project_id = project_id
                changed = True
            records.append(record)
        if changed:
            await db.commit()
        # Counted by the database, because the analyses are too large to load for a list.
        cases = AutopilotJob.analysis["tests"]
        case_counts = dict((await db.execute(
            select(AutopilotJob.job_id, case((func.json_typeof(cases) == "array", func.json_array_length(cases))))
            .where(AutopilotJob.job_id.in_([record.job_id for record in records]))
        )).all())
    except Exception as exc:  # pragma: no cover - exercised by degraded storage
        try:
            await db.rollback()
        except Exception:
            pass
        logger.info("Autopilot surface list fell back to local manifests: %s", exc)

    rows: list[dict] = []
    if records:
        for record in records:
            profile_id, target_kind, identity, key = _record_surface_key(record)
            rows.append({
                "report_tab_key": build_report_tab_key(
                    key,
                    int(getattr(record, "surface_version", None) or 1),
                    record.job_id,
                ),
                "surface_key": key,
                "surface_identity": identity,
                "profile_id": profile_id,
                "target_kind": target_kind,
                "target_url": record.target_url,
                "filename": record.filename,
                "latest_job_id": record.job_id,
                "latest_status": record.status,
                "latest_created_at": record.created_at.isoformat(),
                "latest_updated_at": record.updated_at.isoformat(),
                "surface_version": int(getattr(record, "surface_version", None) or 1),
                "case_count": case_counts.get(record.job_id),
            })
    else:
        for job in await service.list_local_jobs(str(user.id), str(project_id) if project_id else None):
            if job.get("status") == "superseded":
                continue
            profile_id, target_kind, identity, key = _local_surface_key(job)
            rows.append({
                "report_tab_key": build_report_tab_key(
                    key,
                    int(job.get("surface_version") or 1),
                    str(job.get("job_id")),
                ),
                "surface_key": key,
                "surface_identity": identity,
                "profile_id": profile_id,
                "target_kind": target_kind,
                "target_url": job.get("target_url"),
                "filename": job.get("filename", ""),
                "latest_job_id": str(job.get("job_id")),
                "latest_status": job.get("status", "uploaded"),
                "latest_created_at": str(job.get("created_at", "")),
                "latest_updated_at": str(job.get("updated_at", job.get("created_at", ""))),
                "surface_version": int(job.get("surface_version") or 1),
            })

    version_counts: dict[str, int] = {}
    for row in rows:
        version_counts[row["surface_key"]] = version_counts.get(row["surface_key"], 0) + 1
    result: list[AutopilotSurface] = []
    for row in rows:
        key = row["surface_key"]
        result.append(
            AutopilotSurface(
                version_count=version_counts.get(key, 1),
                is_current=row["latest_status"] != "superseded",
                **row,
            )
        )
    result.sort(key=lambda item: item.latest_updated_at, reverse=True)
    return result


async def _load_or_build_autopilot_plan(
    service: AutopilotPrototypeService,
    job_id: str,
) -> tuple[dict, AutopilotAnalysis]:
    job = await service.load_job(job_id)
    analysis = await service.load_analysis(job_id)
    raw_plan = job.get("plan")
    if isinstance(raw_plan, dict):
        try:
            # Validate persisted JSON before returning it. A partial write or
            # an older manifest should fall back to the versioned analysis
            # plan instead of surfacing a generic response-validation error.
            validated = AutopilotGenerationPlan.model_validate(raw_plan)
            return validated.model_dump(mode="json"), analysis
        except (TypeError, ValueError):
            pass
    if analysis.generation_plan is not None:
        return analysis.generation_plan.model_dump(mode="json"), analysis
    plan = build_generation_plan(analysis)
    return plan.model_dump(mode="json"), analysis


@router.get("/{job_id}/plan", response_model=AutopilotGenerationPlan)
async def get_autopilot_generation_plan(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Return the editable, source-backed plan for one Autopilot surface."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    raw_plan, analysis = await _load_or_build_autopilot_plan(service, job_id)
    plan = AutopilotGenerationPlan.model_validate(raw_plan)
    if not isinstance((await service.load_job(job_id)).get("plan"), dict):
        await service.update_job(job_id, plan=plan.model_dump(mode="json"))
    return plan


@router.put("/{job_id}/plan", response_model=AutopilotGenerationPlan)
async def update_autopilot_generation_plan(
    job_id: str,
    payload: AutopilotPlanUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Save a new plan revision without accepting credentials or raw data."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    raw_plan, _analysis = await _load_or_build_autopilot_plan(service, job_id)
    current = AutopilotGenerationPlan.model_validate(raw_plan)
    next_version = current.version + 1
    updates = payload.model_dump(exclude_none=True)
    plan = current.model_copy(
        update={
            **updates,
            "version": next_version,
            "status": "pending_review",
            "plan_id": f"plan-{job_id}-v{next_version}",
            "editable": True,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    await service.update_job(job_id, plan=plan.model_dump(mode="json"), phase="plan_pending_review")
    return plan


@router.post("/{job_id}/plan/approve", response_model=AutopilotGenerationPlan)
async def approve_autopilot_generation_plan(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Approve the generated scope before Runtime Discovery may proceed."""
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    raw_plan, _analysis = await _load_or_build_autopilot_plan(service, job_id)
    plan = AutopilotGenerationPlan.model_validate(raw_plan).model_copy(
        update={"status": "approved", "approval_required": False}
    )
    # Approval is an idempotent gate, not a request to rewind the workflow.
    # A resumed/legacy run can already be exploring when its plan still reads
    # pending_review. Persist the approval while keeping that forward phase;
    # Runtime Discovery will then continue from the current phase.
    current_phase = phase_for_job(job)
    phase_update: dict[str, str] = {}
    try:
        approved_phase = transition_phase(current_phase, "plan_approved")
    except ValueError:
        logger.info(
            "Autopilot plan approved without phase rewind job_id=%s phase=%s",
            job_id,
            current_phase,
        )
    else:
        if approved_phase != current_phase:
            phase_update["phase"] = approved_phase
    try:
        await service.update_job(
            job_id,
            plan=plan.model_dump(mode="json"),
            **phase_update,
        )
    except ValueError as exc:
        # The phase may advance between the owner-scoped read and this write.
        # Retry the plan-only update only when the new phase is already beyond
        # the approval gate; never replace a concurrent workflow transition.
        if phase_update and "Invalid Autopilot phase transition" in str(exc):
            latest_job = await service.load_job(job_id)
            latest_phase = phase_for_job(latest_job)
            try:
                transition_phase(latest_phase, "plan_approved")
            except ValueError:
                await service.update_job(job_id, plan=plan.model_dump(mode="json"))
                return plan
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return plan

@router.get("/{job_id}/context-sources", response_model=list[AutopilotScopeSource])
async def get_autopilot_context_sources(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Return the provenance-aware context pack used by one Autopilot run."""

    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    job = await service.load_job(job_id)
    try:
        rows = list(
            (
                await db.scalars(
                    select(AutopilotContextSource)
                    .where(
                        AutopilotContextSource.job_id == job_id,
                        AutopilotContextSource.owner_id == user.id,
                    )
                    .order_by(AutopilotContextSource.created_at.asc())
                )
            ).all()
        )
    except Exception:
        await db.rollback()
        rows = []
    if rows:
        return [
            AutopilotScopeSource(
                source_id=row.source_id,
                kind=row.kind,  # type: ignore[arg-type]
                label=row.label,
                reference=row.reference,
                summary=row.summary,
                observed=row.observed,
                confidence=row.confidence,
                trust_level=row.trust_level,  # type: ignore[arg-type]
                used=row.used,
                influenced_plan_items=list(row.influenced_plan_items or []),
                influenced_test_ids=list(row.influenced_test_ids or []),
                retrieved_at=row.retrieved_at.isoformat() if row.retrieved_at else None,
            )
            for row in rows
        ]
    try:
        analysis = await service.load_analysis(job_id)
    except FileNotFoundError:
        return []
    return list(analysis.scope.sources)


@router.get("/{job_id}/application-map", response_model=AutopilotApplicationMapSchema)
async def get_autopilot_application_map(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Return the latest observed screen/control graph for the surface."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    job = await service.load_job(job_id)
    raw_map = job.get("application_map")
    if isinstance(raw_map, dict):
        return AutopilotApplicationMapSchema.model_validate(raw_map)
    record = await _safe_job_record(db, job_id, user.id)
    discovery = _record_discovery(record, job)
    if discovery is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Runtime Discovery has not produced an application map yet.")
    result = build_application_map(
        job_id=job_id,
        target_kind=str(job.get("target_kind") or "android"),
        target_identity=discovery.target_identity or job.get("surface_identity"),
        screens=discovery.screens,
        transitions=discovery.transitions,
        login_observed=bool(any(item.category == "credential" for item in discovery.input_requests)),
        authenticated_surface_observed=discovery.authenticated_surface_observed,
    )
    await service.update_job(job_id, application_map=result.model_dump(mode="json"))
    return result


@router.get("/{job_id}/execution-control")
async def get_autopilot_execution_control(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Expose the framework-neutral handoff consumed by Test Execution."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    job = await service.load_job(job_id)
    analysis = await service.load_analysis(job_id)
    record = await _safe_job_record(db, job_id, user.id)
    return build_execution_control_payload(
        analysis.tests,
        run_id=job_id,
    ) | {
        "application_map_id": (
            job.get("application_map", {}).get("map_id")
            if isinstance(job.get("application_map"), dict)
            else None
        ),
        "discovery_used": bool(record and record.discovery),
    }


@router.get("/{job_id}/duplicates")
async def get_autopilot_duplicates(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Compare generated coverage with the shared Test Design library."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    job = await service.load_job(job_id)
    analysis = await service.load_analysis(job_id)
    existing: list[TestCase] = []
    project_id = job.get("project_id")
    if project_id and _is_uuid(project_id):
        try:
            query = (
                select(TestCase)
                .join(GenerationRun, TestCase.generation_run_id == GenerationRun.id)
                .where(GenerationRun.project_id == UUID(str(project_id)))
                .order_by(TestCase.created_at.desc())
                .limit(5000)
            )
            existing = list((await db.scalars(query)).all())
            current_surface_key = str(job.get("surface_key") or "")
            if current_surface_key:
                # Manual Test Design rows remain eligible for similarity
                # checks. Autopilot rows carry an immutable surface key so a
                # case from another profile/platform/build cannot appear in
                # this target's duplicate report.
                existing = [
                    row
                    for row in existing
                    if not isinstance(row.test_data, dict)
                    or not row.test_data.get("autopilot_job_id")
                    or str(row.test_data.get("autopilot_surface_key") or "") == current_surface_key
                ]
        except Exception:
            await db.rollback()
            logger.info("Autopilot duplicate lookup fell back to generated cases only", exc_info=True)
    duplicates = find_duplicate_cases(analysis.tests, existing)
    return {
        "job_id": job_id,
        "candidate_count": len(analysis.tests),
        "existing_count": len(existing),
        "duplicates": duplicates,
        "counts": {
            "unique": sum(item.get("status") == "unique" for item in duplicates.values()),
            "similar": sum(item.get("status") == "similar" for item in duplicates.values()),
            "duplicate": sum(item.get("status") == "duplicate" for item in duplicates.values()),
        },
    }


@router.patch("/{job_id}/cases/{case_id}/review")
async def review_autopilot_case(
    job_id: str,
    case_id: str,
    payload: AutopilotCaseReviewUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Store an explicit case-review decision before suite execution."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    analysis = await service.load_analysis(job_id)
    if not any(test.id == case_id for test in analysis.tests):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Autopilot case was not found in this plan.")
    job = await service.load_job(job_id)
    reviews = dict(job.get("case_reviews") or {})
    reviews[case_id] = payload.decision
    await service.update_job(job_id, case_reviews=reviews)
    return {"job_id": job_id, "case_id": case_id, "decision": payload.decision, "note": payload.note}


def _autopilot_test_case_type(bucket: str) -> TestCaseType:
    """Map the user-facing Autopilot coverage bucket to Test Design's enum."""

    mapping = {
        "installation": TestCaseType.MOBILE,
        "page_level": TestCaseType.FUNCTIONAL,
        "functional": TestCaseType.FUNCTIONAL,
        "functional_positive": TestCaseType.FUNCTIONAL,
        "functional_negative": TestCaseType.NEGATIVE,
        "uat": TestCaseType.WORKFLOW,
        "ui": TestCaseType.USABILITY,
        "ui_positive": TestCaseType.USABILITY,
        "ui_negative": TestCaseType.USABILITY,
        "accessibility": TestCaseType.ACCESSIBILITY,
        "integration": TestCaseType.INTEGRATION,
        "sit": TestCaseType.INTEGRATION,
        "performance": TestCaseType.PERFORMANCE,
        "security": TestCaseType.SECURITY,
        "compatibility": TestCaseType.CROSS_PLATFORM,
        "resilience": TestCaseType.ERROR_HANDLING,
        "permissions": TestCaseType.PERMISSION,
        "regression": TestCaseType.REGRESSION,
    }
    return mapping.get(str(bucket or "functional").strip().lower(), TestCaseType.FUNCTIONAL)


def _autopilot_safe_case_metadata(
    test,
    job_id: str,
    *,
    scope: Optional[dict] = None,
) -> dict:
    """Build bounded, non-secret provenance for a shared TestCase row."""

    metadata = {
        "autopilot_job_id": job_id,
        "autopilot_test_id": test.id,
        "journey": test.journey,
        "page_label": test.page_label,
        "page_url": test.page_url,
        "source_refs": list(dict.fromkeys([*test.source_refs, *[
            item.reference for item in test.provenance if item.reference
        ]]))[:50],
        "observation_refs": list(dict.fromkeys(test.observation_refs))[:100],
        "test_data_refs": list(dict.fromkeys(test.test_data_refs))[:50],
        "data_probes": [probe.model_dump(mode="json") for probe in test.data_probes[:20]],
        "safety_classification": test.safety_classification,
        "confidence": test.confidence,
        "duplicate_status": test.duplicate_status,
        "duplicate_of": test.duplicate_of,
    }
    if isinstance(scope, dict):
        # These are immutable, non-secret routing keys.  Keeping them on each
        # shared TestCase lets Test Execution reject a case copied from a
        # different profile/platform/build instead of silently mixing suites
        # that happen to live in the same project.
        metadata.update({
            key: str(value)[:500]
            for key, value in scope.items()
            if value not in (None, "") and key in {
                "autopilot_surface_key",
                "autopilot_surface_identity",
                "autopilot_profile_id",
                "autopilot_target_kind",
                "autopilot_repository_asset_id",
            }
        })
    # Redact before JSON is written so a future generator cannot accidentally
    # turn an input-like provenance string into a persisted secret.
    safe_text = AutopilotPrototypeService._redact_context(json.dumps(metadata, ensure_ascii=False))
    try:
        return json.loads(safe_text)
    except json.JSONDecodeError:
        return {"autopilot_job_id": job_id, "autopilot_test_id": test.id}


async def _prepared_steps_for_cases(
    service: AutopilotPrototypeService, db: AsyncSession, job: dict, job_id: str, owner_id: UUID,
    analysis: AutopilotAnalysis, selected_ids: set[str],
) -> dict[str, dict]:
    """Prepared steps for the approved cases whose controls Autopilot saw on the device."""
    target_kind = str(job.get("target_kind") or "android")
    record = await _safe_job_record(db, job_id, owner_id)
    discovery = _record_discovery(record, job)
    if discovery is None:
        return {}
    setup = await _setup_with_input_metadata(db, record, job_id, analysis, discovery)
    bundle = AutopilotIRCompiler().compile_bundle(analysis, discovery, setup)
    page_urls = {screen.screen_id: screen.url for screen in discovery.screens if screen.url}
    prepared = {
        test.test_id: prepared_steps(test, target_kind, page_urls)
        for test in bundle.tests if test.test_id in selected_ids
    }
    return {test_id: automation for test_id, automation in prepared.items() if automation is not None}


def _handed_over_case(
    test: AutopilotTest, job_id: str, scope: dict | None, automation: dict | None, *, order: int,
) -> TestCase:
    """Copy one Autopilot case as a Test Design case, without credentials or raw runtime values."""
    redact = AutopilotPrototypeService._redact_context
    expected = "\n".join(redact(str(item)) for item in test.expected).strip()
    return TestCase(
        test_case_key=str(test.id)[:50],
        requirement_traceability=", ".join(test.requirement_refs)[:255] or None,
        test_type=_autopilot_test_case_type(test.bucket),
        scenario=redact(test.title)[:500],
        objective=redact(test.objective)[:10000],
        priority=Priority(test.priority),
        severity=Severity(test.severity),
        preconditions="\n".join(test.preconditions)[:10000] or None,
        test_data=_autopilot_safe_case_metadata(test, job_id, scope=scope),
        steps=[redact(str(step))[:4000] for step in test.steps]
        or ["Use the observed journey and controls recorded for this case."],
        expected_result=expected or "The observed expected outcome is satisfied.",
        post_conditions="\n".join([*test.postconditions, *test.cleanup_requirements])[:10000] or None,
        is_automation_candidate=bool(test.autonomous_candidate or test.autonomous),
        automation_type="qtx-ir" if test.autonomous_candidate or test.autonomous else None,
        automation=automation,
        risk_level=RiskLevel(test.risk_level),
        # Test Design lists cases by creation time. Keep the order of the plan.
        created_at=datetime.now(timezone.utc) + timedelta(microseconds=order),
    )


def _cases_signature(cases: list[TestCase]) -> str:
    """Identify what the cases say, so that a repeated hand-off makes no new version."""
    content = sorted(
        json.dumps([case.test_case_key, case.scenario, case.steps, case.expected_result, case.automation], sort_keys=True)
        for case in cases
    )
    return hashlib.sha256("\n".join(content).encode("utf-8")).hexdigest()


def _test_set_title(job: dict, analysis: AutopilotAnalysis, version: int) -> str:
    name = analysis.app_name or job.get("filename") or job.get("target_url") or "Autopilot"
    release = f" {analysis.version_name}" if analysis.version_name and analysis.app_name else ""
    return f"{str(name)[:400]}{release} · Autopilot cases · version {version}"


async def _current_test_set(
    db: AsyncSession, job: dict, project_id: UUID, owner_id: UUID,
) -> GenerationRun | None:
    """Return the newest Test Design version of this application's cases."""
    owned = (GenerationRun.project_id == project_id, GenerationRun.requested_by_id == owner_id)
    shared_run_id = job.get("shared_generation_run_id")
    if shared_run_id and _is_uuid(shared_run_id):
        current = await db.scalar(select(GenerationRun).where(GenerationRun.id == UUID(str(shared_run_id)), *owned))
        if current is not None:
            return current
    surface_key = str(job.get("surface_key") or "")
    if not surface_key:
        return None
    # A newer analysis of the same application continues its versions.
    return await db.scalar(
        select(GenerationRun)
        .join(AutopilotJob, AutopilotJob.shared_generation_run_id == GenerationRun.id)
        .where(AutopilotJob.owner_id == owner_id, AutopilotJob.surface_key == surface_key, *owned)
        .order_by(GenerationRun.version.desc(), GenerationRun.created_at.desc())
        .limit(1)
    )


async def _hand_cases_to_test_design(
    service: AutopilotPrototypeService, db: AsyncSession, job: dict, job_id: str, owner_id: UUID,
    project_id: UUID, analysis: AutopilotAnalysis, selected_ids: set[str] | None = None,
) -> tuple[GenerationRun, list[UUID], list[str]]:
    """Copy Autopilot's cases to Test Design and return the set, its case ids and the cases it already had.

    The whole plan (``selected_ids`` is None) becomes a new version when it
    changed since the last hand-off. A selection is added to the current version.
    """
    tests = [test for test in analysis.tests if selected_ids is None or test.id in selected_ids]
    scope = {
        "autopilot_surface_key": job.get("surface_key"),
        "autopilot_surface_identity": job.get("surface_identity"),
        "autopilot_profile_id": job.get("profile_id"),
        "autopilot_target_kind": job.get("target_kind"),
        "autopilot_repository_asset_id": job.get("repository_asset_id"),
    }
    automation = await _prepared_steps_for_cases(service, db, job, job_id, owner_id, analysis, {test.id for test in tests})
    cases = [
        _handed_over_case(test, job_id, scope, automation.get(test.id), order=index) for index, test in enumerate(tests)
    ]
    signature = _cases_signature(cases) if selected_ids is None else None
    current = await _current_test_set(db, job, project_id, owner_id)
    if current is not None:
        # Two hand-offs of one application may not both make the next version.
        await db.refresh(current, with_for_update=True)
    existing = {} if current is None else {
        row.test_case_key: row
        for row in await db.scalars(select(TestCase).where(TestCase.generation_run_id == current.id))
    }
    if current is None or (selected_ids is None and existing and current.source_signature != signature):
        version = current.version + 1 if current is not None else 1
        analysis_run_id = job.get("document_analysis_run_id")
        previous, current = current, GenerationRun(
            project_id=project_id,
            requested_by_id=owner_id,
            source_document_analysis_id=UUID(str(analysis_run_id)) if analysis_run_id and _is_uuid(analysis_run_id) else None,
            status=RunStatus.COMPLETED,
            llm_provider="autopilot",
            llm_model="evidence-first",
            generation_profile="autopilot",
            title=_test_set_title(job, analysis, version),
            version=version,
            requirement_summary=(analysis.scope.summary or analysis.app_summary or "Autopilot evidence-backed coverage")[:1000],
        )
        if previous is not None:
            previous.is_superseded = True
        db.add(current)
        await db.flush()
        existing = {}
    if signature is not None:
        current.source_signature = signature

    rows: list[TestCase] = []
    already_there: list[str] = []
    for test, case in zip(tests, cases, strict=True):
        row = existing.get(case.test_case_key)
        if row is None:
            case.generation_run_id = current.id
            db.add(case)
            existing[case.test_case_key] = row = case
        else:
            if row.automation is None:
                row.automation = case.automation
            already_there.append(test.id)
        rows.append(row)
    await db.flush()
    set_id, case_ids = current.id, [row.id for row in rows]
    await db.commit()
    await service.update_job(job_id, shared_generation_run_id=str(set_id))
    return current, case_ids, already_there


async def _send_newest_cases_to_test_design(
    service: AutopilotPrototypeService, db: AsyncSession, job_id: str, owner_id: UUID,
) -> None:
    """Keep Test Design up to date after an exploration. A failure must not lose the exploration."""
    try:
        job = await service.load_job(job_id)
        if not job.get("project_id") or not _is_uuid(job["project_id"]):
            return
        analysis = await service.load_analysis(job_id)
        if analysis.tests:
            await _hand_cases_to_test_design(service, db, job, job_id, owner_id, UUID(str(job["project_id"])), analysis)
    except Exception:
        await db.rollback()
        logger.warning("Autopilot cases could not be sent to Test Design job_id=%s", job_id, exc_info=True)


@router.post("/{job_id}/cases/approve", response_model=AutopilotCaseLibraryResult)
async def approve_autopilot_cases(
    job_id: str,
    payload: AutopilotCaseApprovalRequest,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Mark cases as reviewed and make them available in Test Design.

    Retrying the request changes nothing: the same cases stay in the same version.
    """

    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    try:
        project_id = UUID(str(job.get("project_id"))) if job.get("project_id") else None
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="A project is required before cases can be approved.") from exc
    if project_id is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="A project is required before cases can be approved.")
    try:
        if await ProjectRepository(db).get_for_owner(project_id, user.id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    except HTTPException:
        raise
    except Exception as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Project storage is temporarily unavailable; retry after storage recovers.") from exc

    analysis = await service.load_analysis(job_id)
    candidates = {test.id for test in analysis.tests}
    selected_ids = set(candidates) if payload.approve_all else {str(item).strip() for item in payload.case_ids if str(item).strip()}
    if not selected_ids:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Select at least one generated case or approve the complete suite.")
    unknown_ids = sorted(selected_ids - candidates)
    if unknown_ids:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Autopilot case was not found: {unknown_ids[0]}")

    current_phase = phase_for_job(job)
    if current_phase not in {"cases_pending_review", "cases_approved", "execution_ready", "running", "completed", "partial"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Cases can be approved after exploration. Current phase is {current_phase}.")

    shared_run, persisted_ids, skipped_ids = await _hand_cases_to_test_design(
        service, db, job, job_id, user.id, project_id, analysis, None if payload.approve_all else selected_ids,
    )
    reviews = {**(job.get("case_reviews") or {}), **dict.fromkeys(selected_ids, "approve")}
    # Persist the reviews independently of the workflow transition, which an
    # already-running suite may refuse.
    await service.update_job(
        job_id,
        case_reviews=reviews,
        analysis=analysis.model_copy(update={"case_reviews": reviews, "phase": "cases_approved"}).model_dump(mode="json"),
        checkpoint_message="Approved cases are now available in the shared Test Design library.",
    )
    try:
        await service.update_job(job_id, phase="cases_approved")
    except ValueError as exc:
        logger.info("Autopilot case approval phase update deferred job_id=%s: %s", job_id, exc)

    return AutopilotCaseLibraryResult(
        job_id=job_id,
        generation_run_id=shared_run.id,
        persisted_case_ids=persisted_ids,
        persisted_count=len(persisted_ids),
        skipped_case_ids=skipped_ids,
        message=f"{len(persisted_ids)} cases are in Test design as “{shared_run.title}”.",
    )


@router.post("/analyze", response_model=AutopilotJobStatus, status_code=status.HTTP_202_ACCEPTED)
async def analyze_autopilot_target(
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    file: UploadFile | None = File(default=None),
    target_kind: Annotated[AutopilotTargetKind | None, Form()] = None,
    context: str = Form(default=""),
    run_instructions: Annotated[str | None, Form()] = None,
    profile_id: str = Form(default="uae_fintech"),
    target_url: str = Form(default=""),
    surface_action: str = Form(default="ask"),
    document_asset_ids: str = Form(default=""),
    document_analysis_run_id: str = Form(default=""),
    initial_inputs: str = Form(default="[]"),
    test_data_selection: Optional[str] = Form(default=None),
    save_initial_inputs_for_reuse: bool = Form(default=True),
    reuse_existing_test_data: bool = Form(default=True),
    safe_authentication_approved: bool = Form(default=False),
    execution_mode: AutopilotExecutionMode = Form(default="functional"),
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
    x_qtxpert_analysis_request_id: Annotated[Optional[UUID], Header()] = None,
):
    """Analyze a website URL, Android APK or iOS IPA as one Autopilot job."""
    project_id = await _active_project(db, user, x_qtxpert_project_id, settings)
    service = _service(settings)
    parsed_initial_inputs = _parse_initial_inputs(initial_inputs)
    try:
        selection = AutopilotTestDataSelection.model_validate_json(test_data_selection) if test_data_selection else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Check the selected Test Data values and files.") from None
    saved_instructions, parsed_initial_inputs, reuse_existing_test_data, scope_modules = _starting_instructions(
        run_instructions, parsed_initial_inputs, reuse_existing_test_data,
    )
    safe_authentication_approved = bool(
        safe_authentication_approved
        or reuse_existing_test_data
        or any(item.category == "credential" for item in parsed_initial_inputs)
    )
    if surface_action not in {"ask", "new", "override"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="surface_action must be ask, new or override")
    profile_id = _canonical_profile_id(profile_id)
    selected_document_ids = _parse_document_asset_ids(document_asset_ids)
    baseline_id: UUID | None = None
    if document_analysis_run_id.strip():
        try:
            baseline_id = UUID(document_analysis_run_id.strip())
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="document_analysis_run_id is invalid") from exc
    baseline_id, baseline_asset_ids, baseline_context = await _document_analysis_baseline(
        db, user, settings, baseline_id, project_id
    )
    selected_document_ids = _merge_document_asset_ids(baseline_asset_ids, selected_document_ids)
    selected_document_ids, document_excerpt = await _document_context(
        db, user, project_id, selected_document_ids, settings
    )
    normalized_url = target_url.strip()
    inferred_kind = "web" if normalized_url else (
        "ios" if file is not None and str(file.filename or "").lower().endswith(".ipa") else "android"
    )
    _validate_requested_target(target_kind, inferred_kind)
    analysis_context = _context_with_documents(
        context,
        profile_id,
        document_excerpt,
        run_instructions=saved_instructions,
        baseline_context=baseline_context,
        target_kind=inferred_kind,
        target_url=normalized_url or None,
        application_name=Path(file.filename).stem if file is not None and file.filename else None,
    )
    if normalized_url:
        try:
            normalized_url = service.validate_web_url(
                normalized_url,
                allow_private=settings.APP_ENV == "local",
            )
            profile_id, surface_identity, surface_key, surface_version = await _guard_surface(
                db=db,
                service=service,
                user=user,
                project_id=project_id,
                profile_id=profile_id,
                target_kind="web",
                target_url=normalized_url,
                artifact_sha256=None,
                filename=None,
                surface_action=surface_action,
            )
            job_id = await service.save_web_target(
                normalized_url,
                str(user.id),
                context=analysis_context,
                project_id=str(project_id) if project_id else None,
                document_asset_ids=[str(value) for value in selected_document_ids],
                document_analysis_run_id=str(baseline_id) if baseline_id else None,
                profile_id=profile_id,
                surface_key=surface_key,
                surface_identity=surface_identity,
                surface_version=surface_version,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        await _save_initial_autopilot_inputs(
            db=db,
            settings=settings,
            service=service,
            job_id=job_id,
            owner_id=user.id,
            initial_inputs=parsed_initial_inputs,
            save_for_reuse=save_initial_inputs_for_reuse,
            reuse_existing_test_data=reuse_existing_test_data,
            safe_authentication_approved=safe_authentication_approved,
            execution_mode=execution_mode,
            saved_run_instructions=saved_instructions,
            scope_modules=scope_modules,
            analysis_request_id=x_qtxpert_analysis_request_id,
            test_data_selection=selection,
        )
        background_tasks.add_task(service.analyze_safely, job_id)
        result = await service.get_job_status(job_id)
        return await _mark_repository_available(db, result, user.id)

    if file is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide a website URL or upload an Android APK/iOS IPA before starting Autopilot.",
        )

    filename = Path(file.filename or "application.apk").name
    extension = Path(filename).suffix.lower()
    if extension not in {".apk", ".ipa"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Autopilot accepts Android .apk and iOS .ipa files, or a website URL.",
        )
    if target_kind is not None:
        try:
            matches = await asyncio.to_thread(_matches_mobile_archive, file.file, target_kind)
        finally:
            await file.seek(0)
        if not matches:
            raise HTTPException(status_code=400, detail=f"The selected file is not a valid .{extension[1:]} mobile build.")
    target_kind = "ios" if extension == ".ipa" else "android"
    max_bytes = settings.AUTOPILOT_MAX_UPLOAD_SIZE_MB * 1024 * 1024
    try:
        artifact_sha256 = await _upload_sha256(file, max_bytes=max_bytes)
    except AutopilotUploadTooLarge as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)) from exc
    profile_id, surface_identity, surface_key, surface_version = await _guard_surface(
        db=db,
        service=service,
        user=user,
        project_id=project_id,
        profile_id=profile_id,
        target_kind=target_kind,
        target_url=None,
        artifact_sha256=artifact_sha256,
        filename=filename,
        surface_action=surface_action,
    )
    try:
        job_id, apk_path = await service.save_upload_stream(
            filename,
            file,
            str(user.id),
            context=analysis_context,
            max_bytes=max_bytes,
            target_kind=target_kind,
            project_id=str(project_id) if project_id else None,
            document_asset_ids=[str(value) for value in selected_document_ids],
            document_analysis_run_id=str(baseline_id) if baseline_id else None,
            profile_id=profile_id,
            surface_key=surface_key,
            surface_identity=surface_identity,
            surface_version=surface_version,
        )
    except AutopilotUploadTooLarge as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc))
    except AutopilotUploadInvalid as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    asset: Optional[UploadedAsset] = None
    if settings.AUTOPILOT_DEGRADED_MODE_ENABLED:
        # The database provider is explicitly unavailable. Keep the APK and
        # all analysis evidence on this instance so the user can complete a
        # smoke run; normal durable repository writes resume when the flag is
        # disabled after the provider quota is restored.
        logger.warning(
            "Autopilot APK repository write bypassed in degraded mode job_id=%s",
            job_id,
        )
    else:
        try:
            asset = await UploadRepositoryService.create_from_path(
                db,
                apk_path,
                user.id,
                filename=filename,
                content_type=file.content_type or ("application/octet-stream" if target_kind == "ios" else "application/vnd.android.package-archive"),
                project_id=project_id,
                source_module="autopilot",
                category=extension.lstrip(".") or "apk",
                max_bytes=max_bytes,
                minimum_bytes=1024,
                settings=settings,
            )
        except UploadRepositoryTooLarge as exc:
            await asyncio.to_thread(shutil.rmtree, service.root / job_id, True)
            raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)) from exc
        except UploadRepositoryInvalid as exc:
            await asyncio.to_thread(shutil.rmtree, service.root / job_id, True)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except Exception as exc:
            # PostgreSQL chunk storage can be exhausted by a large APK. Return
            # a useful actionable response instead of leaving the browser
            # waiting for a 500/timeout, and discard only this local job.
            try:
                await db.rollback()
            except Exception:
                pass
            await asyncio.to_thread(shutil.rmtree, service.root / job_id, True)
            logger.exception("Autopilot APK repository write failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
                detail=(
                    "The mobile upload was received but could not be saved to the Upload Repository. "
                    "Increase repository/database capacity or configure object storage, then retry."
                ),
            ) from exc
    if asset is not None:
        await _link_repository_asset(db, service, job_id, asset.id)
    await _save_initial_autopilot_inputs(
        db=db,
        settings=settings,
        service=service,
        job_id=job_id,
        owner_id=user.id,
        initial_inputs=parsed_initial_inputs,
        save_for_reuse=save_initial_inputs_for_reuse,
        reuse_existing_test_data=reuse_existing_test_data,
        safe_authentication_approved=safe_authentication_approved,
        execution_mode=execution_mode,
        saved_run_instructions=saved_instructions,
        scope_modules=scope_modules,
        analysis_request_id=x_qtxpert_analysis_request_id,
        test_data_selection=selection,
    )
    background_tasks.add_task(service.analyze_safely, job_id)
    result = await service.get_job_status(job_id)
    return await _mark_repository_available(db, result, user.id)


@router.post("/analyze-existing", response_model=AutopilotJobStatus, status_code=status.HTTP_202_ACCEPTED)
async def analyze_existing_mobile_app(
    payload: ReuseUploadedAssetRequest,
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
    x_qtxpert_analysis_request_id: Annotated[Optional[UUID], Header()] = None,
):
    """Start a new mobile analysis from an APK or IPA in the active project."""
    project_id = await _active_project(db, user, x_qtxpert_project_id, settings)
    saved_instructions, initial_inputs, reuse_saved, scope_modules = _starting_instructions(
        payload.run_instructions, payload.initial_inputs, payload.reuse_existing_test_data,
    )
    try:
        asset = await UploadRepositoryService.get_owned(db, payload.upload_id, user.id)
    except Exception as exc:  # pragma: no cover - exercised by an unavailable provider
        try:
            await db.rollback()
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Stored APK reuse is temporarily unavailable; upload the APK file again or restore database access.",
        ) from exc
    if asset is None or asset.extension not in {"apk", "ipa"} or (project_id is not None and asset.project_id != project_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reusable APK/IPA not found in this project")
    _validate_requested_target(payload.target_kind, "ios" if asset.extension == "ipa" else "android")
    max_bytes = settings.AUTOPILOT_MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if asset.size_bytes and asset.size_bytes > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                f"Stored mobile artifact exceeds the {settings.AUTOPILOT_MAX_UPLOAD_SIZE_MB}MB "
                "Autopilot upload limit. Choose a smaller build or raise the configured limit."
            ),
        )
    canonical_profile, surface_identity, surface_key, surface_version = await _guard_surface(
        db=db,
        service=_service(settings),
        user=user,
        project_id=project_id,
        profile_id=payload.profile_id,
        target_kind="ios" if asset.extension == "ipa" else "android",
        target_url=None,
        artifact_sha256=asset.sha256,
        filename=asset.filename,
        surface_action=payload.surface_action,
    )
    baseline_id, baseline_asset_ids, baseline_context = await _document_analysis_baseline(
        db, user, settings, payload.document_analysis_run_id, project_id
    )
    selected_document_ids = _merge_document_asset_ids(baseline_asset_ids, payload.document_asset_ids)
    selected_document_ids, document_excerpt = await _document_context(
        db, user, project_id, selected_document_ids, settings
    )
    analysis_context = _context_with_documents(
        payload.context,
        canonical_profile,
        document_excerpt,
        run_instructions=saved_instructions,
        baseline_context=baseline_context,
        target_kind="ios" if asset.extension == "ipa" else "android",
        application_name=asset.filename.rsplit(".", 1)[0],
    )
    return await _start_analysis_from_asset(
        background_tasks=background_tasks,
        db=db,
        settings=settings,
        user=user,
        asset=asset,
        context=analysis_context,
        profile_id=canonical_profile,
        project_id=project_id,
        document_asset_ids=selected_document_ids,
        document_analysis_run_id=baseline_id,
        canonical_profile_id=canonical_profile,
        surface_key=surface_key,
        surface_identity=surface_identity,
        surface_version=surface_version,
        initial_inputs=initial_inputs,
        save_initial_inputs_for_reuse=payload.save_initial_inputs_for_reuse,
        reuse_existing_test_data=reuse_saved,
        safe_authentication_approved=(
            payload.safe_authentication_approved
            or reuse_saved
            or any(item.category == "credential" for item in initial_inputs)
        ),
        execution_mode=payload.execution_mode,
        saved_run_instructions=saved_instructions,
        scope_modules=scope_modules,
        analysis_request_id=x_qtxpert_analysis_request_id,
        test_data_selection=payload.test_data_selection,
    )


def _resolve_rerun_execution_mode(
    requested: Optional[AutopilotExecutionMode],
    saved_setup_profile: Optional[dict[str, Any]],
    target_kind: str,
) -> AutopilotExecutionMode:
    """Honor explicit choices and retain an explicitly requested smoke run."""
    if requested:
        return "functional" if target_kind == "web" and requested == "full_uat" else requested
    saved = saved_setup_profile.get("preferred_execution_mode") if isinstance(saved_setup_profile, dict) else None
    return "safe_smoke" if saved == "safe_smoke" else "functional"


@router.post("/{job_id}/rerun-analysis", response_model=AutopilotJobStatus, status_code=status.HTTP_202_ACCEPTED)
async def rerun_autopilot_analysis(
    job_id: str,
    payload: AutopilotAnalysisRerunRequest,
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
    x_qtxpert_analysis_request_id: Annotated[Optional[UUID], Header()] = None,
):
    """Create a new analysis from the previous APK or a replacement asset."""
    service = _service(settings)
    original = await _require_owned_job(service, job_id, user)
    original_record = await _safe_job_record(db, job_id, user.id)
    original_setup = (getattr(original_record, "setup_profile", None) or original.get("setup_profile") or {})
    project_id = await _active_project(db, user, x_qtxpert_project_id, settings)
    effective_project_id = project_id or (UUID(str(original["project_id"])) if original.get("project_id") and _is_uuid(original.get("project_id")) else None)
    same_project = str(effective_project_id or "") == str(getattr(original_record, "project_id", None) or original.get("project_id") or "")
    previous_instructions, previous_context = saved_run_brief(
        {**original, "setup_profile": original_setup},
    ) if same_project else (None, "")
    saved_instructions, initial_inputs, reuse_saved, scope_modules = _starting_instructions(
        payload.run_instructions, payload.initial_inputs,
        payload.setup_action != "fresh" and (payload.reuse_existing_test_data or payload.setup_action == "reuse"),
    )
    if scope_modules is None:
        saved_instructions = previous_instructions
        scope_modules = list(original_setup.get("scope_modules") or []) if same_project else []
    payload = payload.model_copy(update={
        "initial_inputs": initial_inputs,
        "reuse_existing_test_data": reuse_saved,
        "setup_action": payload.setup_action if reuse_saved else "fresh",
    })
    # The saved input store applies the reuse choice to both new analyses and reruns.
    setup_profile_to_copy = (
        dict(original_record.setup_profile)
        if reuse_saved and same_project and original_record is not None and original_record.setup_profile
        else None
    )
    if setup_profile_to_copy is not None:
        # A rerun must never silently carry forward values that the user chose
        # not to save.  Keep only encrypted repository-backed metadata and
        # turn those entries into an explicit ``reuse`` decision; the setup
        # checkpoint will ask for every other input again.
        saved_inputs = [
            item
            for item in (setup_profile_to_copy.get("saved_inputs") or [])
            if isinstance(item, dict) and item.get("save_for_reuse") and item.get("key")
        ]
        saved_keys = {str(item["key"]) for item in saved_inputs}
        setup_profile_to_copy["saved_inputs"] = saved_inputs
        setup_profile_to_copy["input_decisions"] = {
            key: "reuse" for key in saved_keys
        }
        setup_profile_to_copy["skipped_input_keys"] = []
        setup_profile_to_copy["random_input_keys"] = []
    def setup_for_rerun(target_scope: str) -> dict | None:
        same_target = target_scope == (getattr(original_record, "surface_key", None) or original.get("surface_key"))
        profile = dict(setup_profile_to_copy or {}) if same_target and same_project else {}
        profile.pop("analysis_request_id", None)
        profile["business_answers"] = original_setup.get("business_answers", []) if same_target and same_project else []
        return profile

    canonical_profile_id = _canonical_profile_id(payload.profile_id)
    original_target_kind = str(original.get("target_kind") or "android")
    if payload.upload_id is None:
        _validate_requested_target(payload.target_kind, original_target_kind)
    effective_execution_mode = _resolve_rerun_execution_mode(
        payload.execution_mode,
        getattr(original_record, "setup_profile", None),
        original_target_kind,
    )
    original_document_ids: list[UUID] = []
    for value in original.get("document_asset_ids", []) or []:
        try:
            asset_id = UUID(str(value))
        except (TypeError, ValueError):
            continue
        if asset_id not in original_document_ids:
            original_document_ids.append(asset_id)
    original_baseline_id: UUID | None = None
    raw_baseline_id = original.get("document_analysis_run_id")
    if not raw_baseline_id and original_record is not None:
        raw_baseline_id = getattr(original_record, "document_analysis_run_id", None)
    if raw_baseline_id and _is_uuid(raw_baseline_id):
        original_baseline_id = UUID(str(raw_baseline_id))
    baseline_id = payload.document_analysis_run_id or (original_baseline_id if payload.document_asset_ids is None else None)
    baseline_id, baseline_asset_ids, baseline_context = await _document_analysis_baseline(
        db, user, settings, baseline_id, effective_project_id
    )
    selected_document_ids = _merge_document_asset_ids(
        baseline_asset_ids, original_document_ids if payload.document_asset_ids is None else payload.document_asset_ids,
    )
    selected_document_ids, document_excerpt = await _document_context(
        db, user, effective_project_id, selected_document_ids, settings
    )
    rerun_context = _context_with_documents(
        payload.context if payload.context is not None else previous_context,
        canonical_profile_id,
        document_excerpt,
        run_instructions=saved_instructions,
        baseline_context=baseline_context,
        target_kind=original_target_kind,
        target_url=payload.target_url or original.get("target_url"),
        application_name=Path(str(original.get("filename", ""))).stem or None,
    )
    if original_target_kind == "web" and payload.upload_id is None:
        target_url = payload.target_url or str(original.get("target_url") or "")
        try:
            target_url = service.validate_web_url(target_url, allow_private=settings.APP_ENV == "local")
            canonical_profile_id, surface_identity, surface_key, surface_version = await _guard_surface(
                db=db,
                service=service,
                user=user,
                project_id=effective_project_id,
                profile_id=canonical_profile_id,
                target_kind="web",
                target_url=target_url,
                artifact_sha256=None,
                filename=None,
                surface_action=payload.surface_action,
            )
            new_job_id = await service.save_web_target(
                target_url,
                str(user.id),
                context=rerun_context,
                project_id=str(effective_project_id) if effective_project_id else None,
                document_asset_ids=[str(value) for value in selected_document_ids],
                document_analysis_run_id=str(baseline_id) if baseline_id else None,
                profile_id=canonical_profile_id,
                surface_key=surface_key,
                surface_identity=surface_identity,
                surface_version=surface_version,
            )
            await service.update_job(new_job_id, setup_profile=setup_for_rerun(surface_key))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        await _save_initial_autopilot_inputs(
            db=db,
            settings=settings,
            service=service,
            job_id=new_job_id,
            owner_id=user.id,
            initial_inputs=payload.initial_inputs,
            save_for_reuse=payload.save_initial_inputs_for_reuse,
            reuse_existing_test_data=(payload.reuse_existing_test_data or payload.setup_action == "reuse"),
            safe_authentication_approved=(
                payload.safe_authentication_approved
                or payload.reuse_existing_test_data
                or payload.setup_action == "reuse"
                or any(item.category == "credential" for item in payload.initial_inputs)
            ),
            execution_mode=effective_execution_mode,
            saved_run_instructions=saved_instructions,
            scope_modules=scope_modules,
            analysis_request_id=x_qtxpert_analysis_request_id,
            test_data_selection=payload.test_data_selection,
        )
        background_tasks.add_task(service.analyze_safely, new_job_id)
        return await service.get_job_status(new_job_id)
    if settings.AUTOPILOT_DEGRADED_MODE_ENABLED and payload.upload_id is None:
        local_sha = str((original.get("analysis") or {}).get("sha256") or "")
        if not local_sha and Path(str(original.get("apk_path", ""))).is_file():
            local_sha = await asyncio.to_thread(_sha256_path, Path(str(original.get("apk_path"))))
        canonical_profile_id, surface_identity, surface_key, surface_version = await _guard_surface(
            db=db,
            service=service,
            user=user,
            project_id=effective_project_id,
            profile_id=canonical_profile_id,
            target_kind=original_target_kind,
            target_url=None,
            artifact_sha256=local_sha,
            filename=Path(str(original.get("filename", "application.apk"))).name,
            surface_action=payload.surface_action,
        )
        return await _start_analysis_from_local_path(
            background_tasks=background_tasks,
            db=db,
            settings=settings,
            user=user,
            source_path=Path(str(original.get("apk_path", ""))),
            filename=Path(str(original.get("filename", "application.apk"))).name,
            context=rerun_context,
            profile_id=canonical_profile_id,
            project_id=effective_project_id,
            document_asset_ids=selected_document_ids,
            document_analysis_run_id=baseline_id,
            canonical_profile_id=canonical_profile_id,
            surface_key=surface_key,
            surface_identity=surface_identity,
            surface_version=surface_version,
            setup_profile=setup_for_rerun(surface_key),
            initial_inputs=payload.initial_inputs,
            save_initial_inputs_for_reuse=payload.save_initial_inputs_for_reuse,
            reuse_existing_test_data=payload.reuse_existing_test_data or payload.setup_action == "reuse",
            safe_authentication_approved=(
                payload.safe_authentication_approved
                or payload.reuse_existing_test_data
                or payload.setup_action == "reuse"
                or any(item.category == "credential" for item in payload.initial_inputs)
            ),
            execution_mode=effective_execution_mode,
            saved_run_instructions=saved_instructions,
            scope_modules=scope_modules,
            analysis_request_id=x_qtxpert_analysis_request_id,
            test_data_selection=payload.test_data_selection,
        )
    asset_id = payload.upload_id
    if asset_id is None and original_record is not None:
        asset_id = original_record.repository_asset_id
    if asset_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This analysis has no reusable APK. Upload the build again before rerunning it.",
        )
    try:
        asset = await UploadRepositoryService.get_owned(db, asset_id, user.id)
    except Exception as exc:  # pragma: no cover - exercised by an unavailable provider
        try:
            await db.rollback()
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Stored APK reuse is temporarily unavailable; restore database access and retry.",
        ) from exc
    if asset is None or (effective_project_id is not None and asset.project_id != effective_project_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reusable APK not found in this project")
    if asset.extension not in {"apk", "ipa"}:
        raise HTTPException(status_code=400, detail="Choose an APK or IPA build from the repository.")
    _validate_requested_target(payload.target_kind, "ios" if asset.extension == "ipa" else "android")
    canonical_profile_id, surface_identity, surface_key, surface_version = await _guard_surface(
        db=db,
        service=service,
        user=user,
        project_id=effective_project_id,
        profile_id=canonical_profile_id,
        target_kind="ios" if asset.extension == "ipa" else "android",
        target_url=None,
        artifact_sha256=asset.sha256,
        filename=asset.filename,
        surface_action=payload.surface_action,
    )
    return await _start_analysis_from_asset(
        background_tasks=background_tasks,
        db=db,
        settings=settings,
        user=user,
        asset=asset,
        context=rerun_context,
        profile_id=canonical_profile_id,
        project_id=effective_project_id,
        document_asset_ids=selected_document_ids,
        document_analysis_run_id=baseline_id,
        canonical_profile_id=canonical_profile_id,
        surface_key=surface_key,
        surface_identity=surface_identity,
        surface_version=surface_version,
        setup_profile=setup_for_rerun(surface_key),
        initial_inputs=payload.initial_inputs,
        save_initial_inputs_for_reuse=payload.save_initial_inputs_for_reuse,
        reuse_existing_test_data=payload.reuse_existing_test_data or payload.setup_action == "reuse",
        safe_authentication_approved=(
            payload.safe_authentication_approved
            or payload.reuse_existing_test_data
            or payload.setup_action == "reuse"
            or any(item.category == "credential" for item in payload.initial_inputs)
        ),
        execution_mode=effective_execution_mode,
        saved_run_instructions=saved_instructions,
        scope_modules=scope_modules,
        analysis_request_id=x_qtxpert_analysis_request_id,
        test_data_selection=payload.test_data_selection,
    )


@router.get("/jobs/by-request/{request_id}", response_model=AutopilotJobStatus | None)
async def get_autopilot_job_by_request(
    request_id: UUID,
    project_id: UUID,
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Find the job created by a start request whose response was lost."""
    job_id = await db.scalar(
        select(AutopilotJob.job_id)
        .where(
            AutopilotJob.owner_id == user.id,
            AutopilotJob.project_id == project_id,
            AutopilotJob.setup_profile["analysis_request_id"].as_string() == str(request_id),
        )
        .order_by(AutopilotJob.created_at.desc())
        .limit(1)
    )
    if job_id is None:
        return None
    return await get_autopilot_job_status(job_id, background_tasks, user, settings, db, project_id)


@router.get("/jobs/latest", response_model=AutopilotJobStatus | None)
async def get_latest_autopilot_job(
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
    surface_key: Optional[str] = Query(default=None, max_length=64),
):
    """Restore the latest Autopilot result for the active project."""
    service = _service(settings)
    project_id = await _active_project(db, user, x_qtxpert_project_id, settings)
    query = select(AutopilotJob).options(*job_list_options()).where(
        AutopilotJob.owner_id == user.id,
        AutopilotJob.status != "superseded",
    )
    if project_id is not None:
        query = query.where(or_(AutopilotJob.project_id == project_id, AutopilotJob.project_id.is_(None)))
    if surface_key:
        # Include legacy rows whose surface key was added by migration 0019;
        # their profile/target identity is reconstructed below.
        query = query.where(or_(AutopilotJob.surface_key == surface_key, AutopilotJob.surface_key == ""))
    try:
        raw_candidates = list((await db.scalars(query.order_by(AutopilotJob.created_at.desc()).limit(500))).all())
        candidates = []
        changed = False
        for item in raw_candidates:
            if project_id is not None and item.project_id not in (None, project_id):
                continue
            asset = await _repair_legacy_repository_link(
                db,
                service,
                item,
                user,
                project_id=project_id,
            )
            if project_id is not None and asset is not None and asset.project_id not in (None, project_id):
                continue
            if project_id is not None and item.project_id is None:
                item.project_id = project_id
                changed = True
            candidates.append(item)
        if changed:
            await db.commit()
        record = next(
            (item for item in candidates if not surface_key or _record_surface_key(item)[3] == surface_key),
            None,
        )
        if record is not None:
            # The list left the documents out. Only this job needs them.
            record = await _job_record(db, record.job_id, user.id)
    except Exception as exc:  # pragma: no cover - exercised by an unavailable provider
        try:
            await db.rollback()
        except Exception:
            pass
        if not settings.AUTOPILOT_DEGRADED_MODE_ENABLED:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Autopilot history is temporarily unavailable; check the database plan/quota and retry.",
            ) from exc
        logger.warning("Autopilot latest-job durable read skipped in degraded mode: %s", exc)
        if surface_key:
            local_jobs = [
                item for item in await service.list_local_jobs(str(user.id), str(project_id) if project_id else None)
                if _local_surface_key(item)[3] == surface_key and item.get("status") != "superseded"
            ]
            return await service.get_job_status(str(local_jobs[0]["job_id"])) if local_jobs else None
        return await service.get_latest_job_status(str(user.id))
    if record is None:
        # The filesystem fallback is owner-wide and therefore only safe when no
        # project context exists (legacy/local clients).
        if surface_key:
            local_jobs = [
                item for item in await service.list_local_jobs(str(user.id), str(project_id) if project_id else None)
                if _local_surface_key(item)[3] == surface_key and item.get("status") != "superseded"
            ]
            return await service.get_job_status(str(local_jobs[0]["job_id"])) if local_jobs else None
        return await service.get_latest_job_status(str(user.id)) if project_id is None else None

    job = await _require_owned_job(service, record.job_id, user)
    local_path = job.get("apk_path")
    if (
        _repository_materialization_needs_initial_analysis(job)
        and record.status in {"uploaded", "analyzing"}
        and record.target_kind != "web"
        and record.repository_asset_id is not None
        and (not local_path or not Path(local_path).is_file())
    ):
        # Never block a status request on an R2/DB download. This also makes
        # recovery after a Render restart asynchronous for legacy jobs whose
        # queued/materializing marker was only present on the old filesystem.
        _queue_repository_materialization(
            background_tasks,
            settings,
            record.job_id,
            record.repository_asset_id,
            user.id,
        )

    result = await service.get_job_status(record.job_id)
    result = _apply_durable_suite_phase(result, job, record)
    return await _mark_repository_available(db, result, user.id)


@router.get("/jobs/{job_id}", response_model=AutopilotJobStatus)
async def get_autopilot_job_status(
    job_id: str,
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    project_id: Optional[UUID] = None,
):
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    local_path = job.get("apk_path")
    record = await _safe_job_record(db, job_id, user.id)
    if project_id is not None and str(record.project_id if record else job.get("project_id")) != str(project_id):
        raise HTTPException(status_code=404, detail="This analysis is outside the current project.")
    if (
        _repository_materialization_needs_initial_analysis(job)
        and not getattr(record, "stop_requested", False)
        and str(job.get("target_kind") or "android") != "web"
        and record is not None
        and record.repository_asset_id is not None
        and (not local_path or not Path(local_path).is_file())
    ):
        _queue_repository_materialization(
            background_tasks,
            settings,
            job_id,
            record.repository_asset_id,
            user.id,
        )

    result = await service.get_job_status(job_id)
    result = _apply_durable_suite_phase(result, job, record)
    return await _mark_repository_available(db, result, user.id)


@router.get("/test-data", response_model=list[AutopilotRepositoryInput])
async def list_autopilot_test_data(
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    project_id: Annotated[Optional[str], Query()] = None,
    selected_id: Annotated[list[UUID] | None, Query(max_length=50)] = None,
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
):
    project_id = await _active_project(db, user, project_id or x_qtxpert_project_id, settings)
    if project_id is None:
        return []
    inputs = AutopilotInputRecord
    jobs = AutopilotJob
    available = (
        select(inputs.id, inputs.input_key, inputs.label, inputs.category, inputs.updated_at,
               jobs.filename, jobs.target_kind, jobs.surface_identity)
        .join(jobs, jobs.job_id == inputs.job_id)
        .where(
            inputs.owner_id == user.id, inputs.project_id == project_id,
            jobs.owner_id == user.id, jobs.project_id == project_id,
            inputs.category.in_(("credential", "test_data", "acceptance", "integration", "environment")),
            inputs.save_for_reuse.is_(True), inputs.encrypted_value.is_not(None),
            or_(inputs.expires_at.is_(None), inputs.expires_at > datetime.now(timezone.utc)),
        )
    )
    latest = await db.execute(
        available
        .distinct(inputs.surface_key, inputs.input_key)
        .order_by(inputs.surface_key, inputs.input_key, inputs.updated_at.desc(), inputs.id.desc())
    )
    rows = {row.id: row for row in latest.all()}
    omitted = set(selected_id or ()) - rows.keys()
    if omitted:
        rows.update((row.id, row) for row in (await db.execute(available.where(inputs.id.in_(omitted)))).all())
    return [AutopilotRepositoryInput(
        id=row.id, label=row.label,
        category="credential" if row.category == "credential" and row.input_key != "account_role" else "test_data",
        updated_at=row.updated_at,
        application=row.surface_identity if row.target_kind == "web" and row.surface_identity else row.filename,
    ) for row in sorted(rows.values(), key=lambda item: item.updated_at, reverse=True)]


@router.get("/{job_id}", response_model=AutopilotAnalysis)
async def get_autopilot_analysis(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    try:
        return await service.load_analysis(job_id)
    except FileNotFoundError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Autopilot analysis is not complete")


@router.get("/{job_id}/automation", response_model=AutopilotAutomationBundle)
async def get_autopilot_automation(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Compile QTX Test IR, consuming durable Runtime Discovery when available."""
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    try:
        analysis = await service.load_analysis(job_id)
    except FileNotFoundError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Autopilot analysis is not complete")
    record = await _safe_job_record(db, job_id, user.id)
    discovery = _record_discovery(record, job)
    setup = await _setup_with_input_metadata(db, record, job_id, analysis, discovery)
    input_values, _ = await _resolve_suite_input_values(db, settings, record, setup)
    return AutopilotIRCompiler().compile_bundle(
        analysis,
        discovery,
        setup,
        input_values=input_values,
    )


@router.get("/{job_id}/setup", response_model=AutopilotSetupProfile)
async def get_autopilot_setup(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Return only non-secret references used to resolve deferred tests."""
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    record = await _safe_job_record(db, job_id, user.id)
    try:
        analysis = await service.load_analysis(job_id)
    except FileNotFoundError:
        analysis = None
    discovery = _record_discovery(record, job)
    return await _setup_with_input_metadata(db, record, job_id, analysis, discovery)


@router.put("/{job_id}/setup", response_model=AutopilotSetupProfile)
async def update_autopilot_setup(
    job_id: str,
    payload: AutopilotSetupUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Persist the runner setup and encrypt any submitted checkpoint values."""
    return await _update_autopilot_setup(job_id, payload, user, settings, db)


@router.get("/{job_id}/setup/test-data-workbook")
async def download_autopilot_fixture_workbook(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    case_id: Annotated[list[str] | None, Query()] = None,
    request_key: Annotated[list[str] | None, Query()] = None,
):
    setup = await get_autopilot_setup(job_id, user, settings, db)
    requests = pending_fixture_requests(setup, set(case_id) if case_id is not None else None)
    if request_key is not None:
        keys = set(request_key)
        requests = {key: request for key, request in requests.items() if key in keys}
    return Response(
        content=await asyncio.to_thread(export_workbook, job_id, requests),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="autopilot-test-data.xlsx"'},
    )


@router.post("/{job_id}/setup/test-data-workbook", response_model=AutopilotSetupProfile)
async def upload_autopilot_fixture_workbook(
    job_id: str,
    workbook: Annotated[UploadFile, File()],
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    await _require_owned_job(_service(settings), job_id, user)
    try:
        entries = await asyncio.to_thread(
            import_workbook, await workbook.read(MAX_WORKBOOK_BYTES + 1), job_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return await _update_autopilot_setup(job_id, None, user, settings, db, fixture_entries=entries)


@router.put("/{job_id}/setup/test-data", response_model=AutopilotSetupProfile)
async def save_autopilot_fixtures(
    job_id: str,
    payload: AutopilotFixtureBatch,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    return await _update_autopilot_setup(job_id, None, user, settings, db, fixture_entries=payload.entries)


async def _update_autopilot_setup(
    job_id: str,
    payload: AutopilotSetupUpdateRequest | None,
    user: User,
    settings: Settings,
    db: AsyncSession,
    *,
    fixture_entries: list[AutopilotFixtureEntry] | None = None,
) -> AutopilotSetupProfile:
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    record = await _safe_job_record(db, job_id, user.id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Autopilot setup storage is temporarily unavailable.",
        )
    try:
        analysis = await service.load_analysis(job_id)
    except FileNotFoundError:
        analysis = None
    if fixture_entries is not None:
        await db.refresh(record, with_for_update=True)
    discovery = _record_discovery(record, job)
    current_profile = await _setup_with_input_metadata(db, record, job_id, analysis, discovery)
    if fixture_entries is not None:
        try:
            submissions = fixture_submissions(fixture_entries, pending_fixture_requests(current_profile))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        payload = AutopilotSetupUpdateRequest(
            **current_profile.model_dump(exclude={"input_submissions"}),
            input_submissions=submissions,
        )
    assert payload is not None
    reference_fields = (
        "credential_reference",
        "environment_url",
        "test_data_reference",
        "reset_hook_reference",
        "acceptance_criteria_reference",
        "api_oracle_reference",
    )
    normalized_references: dict[str, str] = {}
    secret_markers = ("password=", "passwd=", "token=", "secret=", "bearer ", "otp=")
    for field_name in reference_fields:
        value = str(getattr(payload, field_name, "") or "").strip()
        if any(marker in value.lower() for marker in secret_markers):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Enter vault/fixture references only; passwords, tokens and OTPs are not stored here.",
            )
        normalized_references[field_name] = value
    runtime_references: dict[str, str] = {}
    for key, raw_value in (payload.runtime_input_references or {}).items():
        normalized_key = str(key).strip()
        value = str(raw_value or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", normalized_key):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A runtime input reference key is invalid.")
        if len(value) > 500:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A runtime input reference is too long.")
        if any(marker in value.lower() for marker in secret_markers):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Enter vault/fixture references only; passwords, tokens and OTPs are not stored here.",
            )
        if value:
            runtime_references[normalized_key] = value
    if len(runtime_references) > 50:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At most 50 runtime input references may be saved per checkpoint.",
        )
    request_map = {
        item.key: item
        for item in [*(current_profile.input_requests or []), *(current_profile.runtime_input_requests or [])]
    }
    if payload.input_submissions and not request_map:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Input checkpoints are not available until the analysis has produced its plan.",
        )
    try:
        decisions, saved_inputs = await apply_submissions(
            db,
            settings,
            record,
            payload.input_submissions,
            request_map,
        )
    except AutopilotInputStoreError as exc:
        await db.rollback()
        _log_checkpoint_submission_rejection(
            job_id=job_id,
            submitted_count=len(payload.input_submissions or []),
            error=exc,
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    stored = payload.model_dump(exclude={"input_submissions"})
    stored["scope_modules"] = current_profile.scope_modules
    stored["saved_run_instructions"] = current_profile.saved_run_instructions
    if current_profile.test_data_selection is not None:
        stored["test_data_selection"] = current_profile.test_data_selection.model_dump(mode="json")
    stored["analysis_request_id"] = str(current_profile.analysis_request_id) if current_profile.analysis_request_id else None
    stored["progressive_intake"] = current_profile.progressive_intake
    stored["business_answers"] = [answer.model_dump(mode="json") for answer in current_profile.business_answers]
    stored.update(normalized_references)
    stored["runtime_input_references"] = runtime_references
    prior_decisions = dict(current_profile.input_decisions or {})
    prior_decisions.update(decisions)
    stored["input_decisions"] = prior_decisions
    # Safe authentication is an explicit boolean checkpoint.  Older clients
    # represented it only as an input decision, so normalize both shapes to
    # the same durable flag before compiling/resuming the analysis.
    approval_decision = prior_decisions.get("safe_authentication_approved")
    if approval_decision in {"provide", "reuse"}:
        stored["safe_authentication_approved"] = True
    elif approval_decision == "skip":
        stored["safe_authentication_approved"] = False
    elif any(decision in {"provide", "reuse"} and request_map[key].category == "credential" and key != "account_role"
             for key, decision in decisions.items()):
        stored["safe_authentication_approved"] = True
    stored["saved_inputs"] = [item.model_dump(mode="json") for item in saved_inputs]
    stored["skipped_input_keys"] = sorted(key for key, value in prior_decisions.items() if value == "skip")
    stored["random_input_keys"] = sorted(key for key, value in prior_decisions.items() if value == "random")
    stored["updated_at"] = datetime.now(timezone.utc).isoformat()
    profile = _setup_profile(job_id, stored, analysis, discovery)
    # Keep checkpoint diagnostics useful without ever logging submitted
    # values. This makes a save-versus-resume handoff observable in production
    # and distinguishes a user-facing approval gate from a persistence error.
    pending = [
        item for item in [*(profile.input_requests or []), *(profile.runtime_input_requests or [])]
        if item.status == "pending"
    ]
    logger.info(
        "Autopilot setup checkpoint saved job_id=%s submitted_count=%s submitted_keys=%s "
        "pending_count=%s pending_categories=%s auth_approved=%s",
        job_id,
        len(payload.input_submissions or []),
        sorted(decisions.keys()),
        len(pending),
        sorted({item.category for item in pending}),
        profile.safe_authentication_approved,
    )
    try:
        record.setup_profile = profile.model_dump(mode="json")
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.exception("Autopilot setup persistence failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Autopilot setup could not be saved; retry after storage is available.",
        ) from exc
    # Mirror the checkpoint into the job manifest as well as the ORM row.  The
    # manifest makes a same-instance retry immediate; the row is the durable
    # source of truth after a Render restart.
    try:
        await service.update_job(job_id, setup_profile=profile.model_dump(mode="json"))
    except Exception:
        logger.warning("Autopilot setup manifest update skipped job_id=%s", job_id, exc_info=True)
    return profile


@router.post("/{job_id}/resume", response_model=AutopilotJobStatus, status_code=status.HTTP_202_ACCEPTED)
async def resume_autopilot_checkpoint(
    job_id: str,
    payload: AutopilotResumeRequest,
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Continue a run only after its checkpoint references are confirmed."""

    service = _service(settings)
    # Snapshot this before any database operation.  A rollback while
    # rehydrating a repository-backed APK expires the request-scoped User ORM
    # instance; reading ``user.id`` afterwards raises MissingGreenlet.
    owner_id = user.id
    job = await _require_owned_job(service, job_id, user, owner_id=owner_id)
    record = await _safe_job_record(db, job_id, owner_id)
    if payload.auto_run_full_uat:
        settings = await _settings_for_job(db, settings, record)
        if not payload.confirm_isolated_uat:
            raise HTTPException(status_code=409, detail="Select Full UAT and confirm the isolated target for this run before continuing.")
        try:
            resume_analysis = await service.load_analysis(job_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=409, detail="Full UAT requires the analyzed mobile app identity.") from exc
        target_kind = str(job.get("target_kind") or resume_analysis.target_kind or "android")
        if target_kind not in {"android", "ios"} or not settings.full_uat_target_is_allowed(
            target_kind, resume_analysis.package_name, resume_analysis.package_name,
        ):
            raise HTTPException(
                status_code=409,
                detail="Full UAT continuation is not enabled for this exact allowlisted app package.",
            )
    _ensure_runtime_operation_available(job, record, "resume the checkpoint")
    lost_phase = phase_for_job(job) in {"running", "exploring"} and _device_worker_was_lost(job, record)
    try:
        analysis = await service.load_analysis(job_id)
    except FileNotFoundError as exc:
        # A Render restart can remove the local analysis snapshot while the
        # uploaded APK remains durable in the repository. Rehydrate the
        # artifact and restart the bounded analysis instead of turning a safe
        # checkpoint confirmation into a failed run.
        recovered_job = await service.load_job(job_id)
        recovered_asset_id = record.repository_asset_id if record is not None else None
        if recovered_asset_id is None:
            raw_asset_id = recovered_job.get("repository_asset_id")
            if raw_asset_id and _is_uuid(raw_asset_id):
                recovered_asset_id = UUID(str(raw_asset_id))
        if recovered_asset_id is not None and str(recovered_job.get("target_kind") or "android") != "web":
            await _ensure_local_artifact(db, service, job_id, user, owner_id=owner_id)
            await service.update_job(
                job_id,
                status="uploaded",
                stage="queued",
                progress=5,
                checkpoint_stage="input_collection",
                checkpoint_message="Rehydrating the stored mobile build before validating checkpoint inputs.",
                error=None,
            )
            recovered_discovery = _record_discovery(record, recovered_job)
            recovered_setup = await _setup_with_input_metadata(
                db,
                record,
                job_id,
                None,
                recovered_discovery,
            )
            if _resume_should_run_discovery(
                payload.run_runtime_discovery,
                recovered_discovery,
                recovered_setup,
            ):
                # Rebuild a missing analysis snapshot and continue through the
                # checkpoint-aware discovery path. Do not stop at a fresh
                # static analysis after the user has already supplied inputs.
                background_tasks.add_task(
                    _resume_and_discover_background,
                    job_id,
                    owner_id,
                    settings,
                    payload,
                )
            else:
                background_tasks.add_task(service.analyze_safely, job_id)
            return await service.get_job_status(job_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Autopilot analysis is not ready for input validation yet. Re-run analysis from the stored target.",
        ) from exc
    current_discovery = _record_discovery(record, job)
    setup = await _setup_with_input_metadata(db, record, job_id, analysis, current_discovery)
    if not payload.confirm_saved_inputs:
        return await service.get_job_status(job_id)
    run_runtime_discovery = _resume_should_run_discovery(
        payload.run_runtime_discovery,
        current_discovery,
        setup,
    )
    pending_inputs = _blocking_checkpoint_requests(setup)
    pending_runtime_credentials = [
        item
        for item in (setup.runtime_input_requests or [])
        if item.category == "credential" and item.status == "pending"
    ]
    # A first discovery pass is intentionally allowed with non-credential
    # plan references still pending. Those references describe UAT/SIT data
    # and reset hooks, but they cannot reveal whether the target actually has
    # a login form or which exact fields it exposes. Once Runtime Discovery
    # has found credentials, they remain a hard stop until the user supplies
    # or explicitly skips them.
    allow_discovery_with_pending_setup = bool(run_runtime_discovery and not pending_runtime_credentials)
    if pending_inputs and not allow_discovery_with_pending_setup:
        current = await service.get_job_status(job_id)
        current.checkpoint_stage = "input_collection"
        current.checkpoint_message = "Choose Enter, Skip, Reuse or Random for each pending input before continuing."
        current.input_requests = pending_inputs
        return current
    if record is not None:
        record.stop_requested = False
        record.activity_detail = None
        await db.commit()
    await _close_lost_phase(service, job, lost=lost_phase)
    await service.update_job(
        job_id,
        status="analyzing",
        stage="validating_inputs",
        progress=85,
        checkpoint_stage="validating_inputs",
        checkpoint_message="Validating approved setup references before continuing.",
        input_requests=[],
        error=None,
    )
    if run_runtime_discovery:
        background_tasks.add_task(
            _resume_and_discover_background,
            job_id,
            owner_id,
            settings,
            payload,
        )
    else:
        background_tasks.add_task(
            _resume_analysis_background,
            settings,
            job_id,
            owner_id,
        )
    return await service.get_job_status(job_id)


@router.post("/{job_id}/discover", response_model=AutopilotDiscoveryResult)
async def run_autopilot_discovery(
    job_id: str,
    payload: AutopilotDiscoveryRequest,
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    x_qtxpert_run_request_id: Annotated[Optional[UUID], Header()] = None,
):
    has_runtime_inputs = not payload.continuation_token and not payload.observe_only and (
        payload.run_instructions is not None or payload.reuse_existing_test_data is not None
        or payload.test_data_selection is not None
    )
    # Not a setting of the crawl, so that it is not saved with it.
    finish_without_page = payload.finish_without_page and not payload.observe_only
    service = _service(settings)
    # The exploration can roll back this session, which expires the user.
    owner_id = user.id
    job = await _require_owned_job(service, job_id, user)
    record = await db.scalar(select(AutopilotJob).where(
        AutopilotJob.job_id == job_id, AutopilotJob.owner_id == owner_id,
    ).with_for_update())
    _ensure_runtime_operation_available(job, record, "start Runtime Discovery")
    lost_phase = phase_for_job(job) in {"running", "exploring"} and _device_worker_was_lost(job, record)
    if has_runtime_inputs and record is None:
        raise HTTPException(status_code=503, detail="Secure Test Data storage is unavailable. Try again when storage is online.")
    if record is not None:
        record.stop_requested = False
        record.activity_detail = None
    if has_runtime_inputs and record is not None:
        await _prepare_runtime_test_data(db, settings, service, record, payload, commit=True)
        payload = AutopilotDiscoveryRequest.model_validate(payload.model_dump())
    elif record is not None:
        await db.commit()
    await _close_lost_phase(service, job, lost=lost_phase)
    if payload.full_uat_exploration:
        settings = await _settings_for_job(db, settings, record)
    previous = _record_discovery(record, job) if payload.continuation_token else None
    async with watch_stop_request(job_id, enabled=record is not None):
        result = await _discover_autopilot_target(
            job_id, payload, user, settings, db,
            request_id=str(x_qtxpert_run_request_id) if x_qtxpert_run_request_id else None,
        )
    # The page asks for the next pass while there is more to explore.
    if record is not None and not result.can_continue and _discovery_is_ready_for_cases(result):
        await _send_newest_cases_to_test_design(service, db, job_id, owner_id)
    if record is not None and finish_without_page and _may_explore_further(previous, result):
        background_tasks.add_task(_finish_exploring_without_page, job_id, owner_id, payload, settings, result)
    return result


def _may_explore_further(previous: Optional[AutopilotDiscoveryResult], result: AutopilotDiscoveryResult) -> bool:
    """The page's own rule for asking for another pass."""
    advanced = previous is None or (
        result.screen_count > previous.screen_count
        or result.control_count > previous.control_count
        or len(result.transitions) > len(previous.transitions)
        or result.unvisited_edge_count < previous.unvisited_edge_count
    )
    waits_for_input = any(map(is_blocking_input_request, result.input_requests))
    return bool(
        advanced and result.can_continue and result.exploration_cursor
        and (result.target_kind == "web" or result.authenticated_surface_observed or not waits_for_input)
    )


async def _finish_exploring_without_page(
    job_id: str, owner_id: UUID, payload: AutopilotDiscoveryRequest, settings: Settings,
    result: AutopilotDiscoveryResult,
) -> None:
    """Explore the rest when the page that asked for it was closed or lost its connection."""
    started = time.monotonic()
    while time.monotonic() - started < _EXPLORE_LIMIT_SECONDS:
        # An open page asks for the next pass at once, and that pass then has a successor of its own.
        await asyncio.sleep(_PAGE_IS_GONE_SECONDS)
        try:
            async with AsyncSessionLocal() as db:
                user = await db.get(User, owner_id)
                record = await db.scalar(select(AutopilotJob).where(
                    AutopilotJob.job_id == job_id, AutopilotJob.owner_id == owner_id,
                ))
                if user is None or record is None or record.stop_requested:
                    return
                service = _service(settings)
                job = await service.load_job(job_id)
                saved = _record_discovery(record, job)
                if saved is None or saved.exploration_cursor != result.exploration_cursor:
                    return
                _ensure_runtime_operation_available(job, record, "start Runtime Discovery")
                logger.info("autopilot_exploring_without_page job_id=%s screens=%s", job_id, saved.screen_count)
                previous = result
                async with watch_stop_request(job_id):
                    result = await _discover_autopilot_target(
                        job_id, payload.model_copy(update={"continuation_token": previous.exploration_cursor}),
                        user, settings, db,
                    )
                if not result.can_continue and _discovery_is_ready_for_cases(result):
                    await _send_newest_cases_to_test_design(service, db, job_id, owner_id)
        except HTTPException as exc:
            logger.info("autopilot_exploring_without_page_ended job_id=%s: %s", job_id, exc.detail)
            return
        except Exception:
            logger.exception("Autopilot could not explore the rest job_id=%s", job_id)
            return
        if not _may_explore_further(previous, result):
            return


_DISCOVERY_STOPPED = "Discovery stopped. Observed screens and evidence were saved."


def _stopped_discovery(result: AutopilotDiscoveryResult) -> AutopilotDiscoveryResult:
    return result.model_copy(update={
        "status": "partial", "stop_reason": _DISCOVERY_STOPPED, "checkpoint_message": _DISCOVERY_STOPPED,
        "can_continue": False,
    })


async def _discover_autopilot_target(
    job_id: str,
    payload: AutopilotDiscoveryRequest,
    user: User,
    settings: Settings,
    db: AsyncSession,
    *,
    run_id: Optional[str] = None,
    request_id: Optional[str] = None,
) -> AutopilotDiscoveryResult:
    """Perform bounded safe navigation and persist the discovered app map."""
    service = _service(settings)
    # Materialising a large repository asset can roll back the request
    # session.  Keep the scalar owner id outside the ORM object so all later
    # reads remain safe in async SQLAlchemy.
    owner_id = user.id
    job = await _require_owned_job(service, job_id, user, owner_id=owner_id)
    record = await _safe_job_record(db, job_id, owner_id)
    stored_setup = getattr(record, "setup_profile", None) or job.get("setup_profile") or {}
    stored_modules = list(stored_setup.get("scope_modules") or [])
    # Only an owned queued suite can override the saved instructions.
    explicit_scope = run_id is not None and (payload.full_application or payload.scope_modules)
    payload = payload.model_copy(update={
        "scope_modules": payload.scope_modules if explicit_scope else stored_modules,
    })
    _ensure_runtime_operation_available(job, record, "start Runtime Discovery", owning_run_id=run_id)
    target_kind = str(job.get("target_kind") or "android")
    continuation = None
    if payload.continuation_token:
        continuation = _record_discovery(record, job)
        if payload.observe_only:
            raise HTTPException(status_code=409, detail="Saved crawl continuation requires navigation discovery.")
        if (
            continuation is None or not continuation.can_continue or not continuation.screens
            or continuation.job_id != job_id or continuation.target_kind != target_kind
            or continuation.target_ready is not True or continuation.observe_only
            or continuation.exploration_cursor != payload.continuation_token
        ):
            raise HTTPException(status_code=409, detail="The discovery checkpoint has changed. Refresh this run before continuing.")
        if (
            continuation.provider != payload.provider
            or target_kind != "web" and continuation.device_name != payload.device_name
            or continuation.local_runner_id != payload.local_runner_id
            or continuation.full_uat_exploration != payload.full_uat_exploration
            or continuation.transaction_journey_mapping_requested != payload.include_transaction_journeys
            or continuation.skip_sign_in != payload.skip_sign_in
            or continuation.discovery_modules is not None and continuation.discovery_modules != payload.scope_modules
        ):
            raise HTTPException(
                status_code=409,
                detail="Select the original provider, device, and discovery settings to continue this saved crawl.",
            )
    if payload.include_transaction_journeys and target_kind == "web":
        raise HTTPException(status_code=409, detail="Transaction-module mapping is currently available for mobile app targets only.")
    if payload.full_uat_exploration:
        if not payload.confirm_isolated_uat:
            raise HTTPException(status_code=409, detail="Confirm the isolated UAT target before exploring affirmative confirmation branches.")
        if target_kind == "web":
            exploration_identity = target_identity(record)[1]
        else:
            try:
                exploration_identity = (await service.load_analysis(job_id)).package_name
            except FileNotFoundError as exc:
                raise HTTPException(status_code=409, detail="Full UAT exploration requires the analyzed app identity.") from exc
        if not settings.full_uat_target_is_allowed(target_kind, exploration_identity, exploration_identity):
            raise HTTPException(
                status_code=409,
                detail="Confirm that this app or website is a test system before exploring its transactions.",
            )
    # Clicking Run discovery is an explicit approval of the generated plan.
    # Keep the transition visible while preserving the legacy stage strings.
    try:
        current_phase = phase_for_job(job)
        if current_phase == "plan_pending_review":
            await service.update_job(job_id, phase="plan_approved")
        await service.update_job(job_id, phase="exploring")
        job = await service.load_job(job_id)
    except ValueError:
        logger.info("Autopilot discovery phase transition skipped for legacy job_id=%s", job_id)
    target_kind = str(job.get("target_kind") or "android")
    record = await _safe_job_record(db, job_id, owner_id)
    try:
        analysis_for_discovery = await service.load_analysis(job_id)
    except FileNotFoundError:
        analysis_for_discovery = None
    existing_discovery = _record_discovery(record, job)
    setup_for_discovery = await _setup_with_input_metadata(
        db,
        record,
        job_id,
        analysis_for_discovery,
        existing_discovery,
    )
    discovery_input_values, _ = await _resolve_discovery_input_values(
        db,
        settings,
        record,
        setup_for_discovery,
        existing_discovery,
        **({"include_authentication": False} if payload.skip_sign_in else {}),
    )
    saved_map = None
    map_is_ready = _web_map_is_ready(existing_discovery, payload, for_cases=bool(run_id))
    if map_is_ready and not existing_discovery.unopened_links:
        reason = "The previous pass had just mapped these pages."
        result = existing_discovery.model_copy(deep=True, update={
            "status": "completed", "stop_reason": reason, "checkpoint_message": None,
            "started_at": datetime.now(timezone.utc).isoformat(), "finished_at": datetime.now(timezone.utc).isoformat(),
            "warnings": [item for item in existing_discovery.warnings if not item.startswith("Authentication checkpoint")],
        })
    elif target_kind == "web":
        web_request = payload.model_copy(update={
            "target_kind": "web",
            "provider": "playwright",
            "target_url": job.get("target_url") if stored_setup.get("progressive_intake") else payload.target_url or job.get("target_url"),
        })
        result = await _run_without_db_connection(
            db,
            AutopilotWebService(settings, service).discover,
            job_id,
            web_request,
            input_values=discovery_input_values,
            # A map that is ready but for a few pages is completed, not made again.
            **({"previous_discovery": continuation or existing_discovery} if continuation or map_is_ready else {}),
        )
    else:
        artifact_path = await _ensure_local_artifact(db, service, job_id, user, owner_id=owner_id)
        # Repository materialization can expire the SQLAlchemy row; reload the
        # scalar job record before resolving encrypted checkpoint values.
        record = await _safe_job_record(db, job_id, owner_id)
        try:
            analysis_for_discovery = await service.load_analysis(job_id)
        except FileNotFoundError:
            analysis_for_discovery = None
        analysis_for_discovery = await _refresh_mobile_analysis_identity(
            service,
            job_id,
            analysis_for_discovery,
            artifact_path,
        )
        existing_discovery = _record_discovery(record, job)
        setup_for_discovery = await _setup_with_input_metadata(
            db,
            record,
            job_id,
            analysis_for_discovery,
            existing_discovery,
        )
        discovery_input_values, _ = await _resolve_discovery_input_values(
            db,
            settings,
            record,
            setup_for_discovery,
            existing_discovery,
            **({"include_authentication": False} if payload.skip_sign_in else {}),
        )
        if target_kind == "ios" and payload.provider == "appium" and not payload.appium_app:
            # A hosted Appium endpoint cannot see a Render-local IPA path. The
            # BrowserStack adapter materializes the repository asset itself;
            # custom remote labs must provide their own reachable app reference.
            record = await _safe_job_record(db, job_id, owner_id)
            if settings.APP_ENV != "local" and record is not None and record.repository_asset_id and not payload.appium_app:
                raise HTTPException(status_code=400, detail="Hosted custom Appium requires a remote IPA reference for iOS discovery.")
        saved_map = _app_map_for_run(existing_discovery, payload) if run_id else None
        if saved_map and _app_map_is_complete(saved_map, payload):
            result = saved_map
        else:
            starting_map = continuation
            if saved_map:
                # Continue the saved map, also when that crawl had come to its end.
                starting_map = saved_map.model_copy(update={"exploration_cursor": saved_map.exploration_cursor or run_id})
                payload = payload.model_copy(update={"continuation_token": starting_map.exploration_cursor})
            known_screens = existing_discovery.screens if existing_discovery and not starting_map else None
            result = await _run_without_db_connection(
                db,
                AutopilotDiscoveryService(settings, service).run,
                job_id,
                payload,
                input_values=discovery_input_values,
                **({"previous_discovery": starting_map} if starting_map else {}),
                **({"known_screens": known_screens} if known_screens else {}),
                **_local_autopilot_options(record, payload, analysis_for_discovery),
            )
            if payload.scope_modules and not any(screen.in_requested_scope for screen in result.screens):
                result = AutopilotDiscoveryService.mark_scope(result, payload.scope_modules)
    record = await _safe_job_record(db, job_id, owner_id)
    if continuation is not None:
        job = await service.load_job(job_id)
        current_checkpoint = _record_discovery(record, job)
        if current_checkpoint is None or current_checkpoint.exploration_cursor != continuation.exploration_cursor:
            raise HTTPException(status_code=409, detail="A newer discovery pass was saved. Refresh this run to continue from it.")
    result = result.model_copy(update={
        "request_id": request_id,
        "skip_sign_in": payload.skip_sign_in,
        # A map that was used again keeps the scope that it was made with.
        **({} if result is saved_map else {
            "transaction_journey_mapping_requested": payload.include_transaction_journeys,
            "discovery_modules": payload.scope_modules,
        }),
    })
    stopped = stop_requested() or bool(getattr(record, "stop_requested", False))
    if stopped:
        result = _stopped_discovery(result)
    # A transient provider failure (or a session stuck on Android system UI)
    # must not erase a previously successful screen graph. Keep the prior map
    # for reports/execution and expose the failed attempt through the durable
    # discovery diagnostic fields.
    persisted_discovery = _merge_discovery_snapshot(
        _record_discovery(record, job),
        result,
    )
    # Expand coverage from the same graph the report and runner will use.
    expanded_analysis = None
    if _discovery_is_ready_for_cases(result) or result.runtime_prompts:
        try:
            discovered_analysis = await service.load_analysis(job_id)
            if run_id and payload.full_application and _discovery_is_ready_for_cases(result):
                discovered_analysis = discovered_analysis.model_copy(update={"scope_modules": []})
            expanded_analysis = service.expand_discovered_coverage(discovered_analysis, persisted_discovery)
        except Exception:
            logger.warning("Autopilot runtime coverage expansion skipped job_id=%s", job_id, exc_info=True)
    else:
        logger.info(
            "Autopilot coverage expansion skipped: no verified interactive target surface job_id=%s",
            job_id,
        )
    previous_map = job.get("application_map")
    map_version = int(previous_map.get("version") or 0) + 1 if isinstance(previous_map, dict) else 1
    application_map = build_application_map(
        job_id=job_id,
        target_kind=target_kind,
        target_identity=result.target_identity or job.get("surface_identity"),
        screens=persisted_discovery.screens,
        transitions=persisted_discovery.transitions,
        login_observed=bool(any(item.category == "credential" for item in persisted_discovery.input_requests)),
        authenticated_surface_observed=persisted_discovery.authenticated_surface_observed,
        version=map_version,
    )
    if record is not None and (result.screens or result.runtime_prompts):
        repository_asset_id = record.repository_asset_id
        for screen in result.screens:
            screen.screenshot_asset_id = await _persist_evidence_asset(
                db,
                user,
                record,
                settings,
                screen.screenshot_path,
                filename=f"discovery-{job_id[:8]}-{screen.screen_id}.png",
                content_type="image/png",
                repository_asset_id=repository_asset_id,
                owner_id=owner_id,
            ) or screen.screenshot_asset_id
            screen.page_source_asset_id = await _persist_evidence_asset(
                db,
                user,
                record,
                settings,
                screen.page_source_path,
                filename=f"discovery-{job_id[:8]}-{screen.screen_id}.{'html' if result.target_kind == 'web' else 'xml'}",
                content_type="text/html" if result.target_kind == "web" else "application/xml",
                repository_asset_id=repository_asset_id,
                owner_id=owner_id,
            ) or screen.page_source_asset_id
            for prompt in result.runtime_prompts:
                prompt.screenshot_asset_id = await _persist_evidence_asset(
                    db,
                    user,
                    record,
                    settings,
                    prompt.screenshot_path,
                    filename=f"discovery-{job_id[:8]}-prompt-{prompt.prompt_id}.png",
                    content_type="image/png",
                    repository_asset_id=repository_asset_id,
                    owner_id=owner_id,
                ) or prompt.screenshot_asset_id
                prompt.page_source_asset_id = await _persist_evidence_asset(
                    db,
                    user,
                    record,
                    settings,
                    prompt.page_source_path,
                    filename=f"discovery-{job_id[:8]}-prompt-{prompt.prompt_id}.xml",
                    content_type="application/xml",
                    repository_asset_id=repository_asset_id,
                    owner_id=owner_id,
                ) or prompt.page_source_asset_id
        if persisted_discovery is not result and result.interactive_surface_ready is False:
            persisted_discovery.last_attempt_screens = list(result.screens)
        # The evidence links are attached during persistence. Re-project the
        # map after that step so callers can navigate from an observed screen
        # directly to its redacted screenshot and UI/source artifact.
        application_map = build_application_map(
            job_id=job_id,
            target_kind=target_kind,
            target_identity=result.target_identity or job.get("surface_identity"),
            screens=persisted_discovery.screens,
            transitions=persisted_discovery.transitions,
            login_observed=bool(any(item.category == "credential" for item in persisted_discovery.input_requests)),
            authenticated_surface_observed=persisted_discovery.authenticated_surface_observed,
            version=map_version,
        )
        record = await _safe_job_record(db, job_id, owner_id)
    if record is not None:
        try:
            record.discovery = persisted_discovery.model_dump(mode="json")
            # Runtime discovery is also the source for field-level setup
            # prompts. Refresh the durable checkpoint immediately so a page
            # refresh (or another worker) sees the same entry points.
            try:
                analysis = expanded_analysis or await service.load_analysis(job_id)
                if expanded_analysis is not None:
                    record.analysis = expanded_analysis.model_dump(mode="json")
                profile = await _setup_with_input_metadata(db, record, job_id, analysis, persisted_discovery)
                record.setup_profile = profile.model_dump(mode="json")
            except FileNotFoundError:
                pass
            await db.commit()
        except Exception:
            await db.rollback()
            logger.warning("Autopilot discovery durable write skipped", exc_info=True)
    try:
        job_changes: dict[str, object] = {
            "discovery": persisted_discovery.model_dump(mode="json"),
            "application_map": application_map.model_dump(mode="json"),
        }
        usable = persisted_discovery if _web_pass_was_cut_short(result) else result
        latest_discovery_ready = _discovery_is_ready_for_cases(usable)
        latest_target_blocked = not _discovery_target_is_verified(usable)
        latest_surface_blocked = _discovery_target_is_verified(usable) and not latest_discovery_ready
        discovery_phase = (
            "partial" if stopped else "cases_pending_review" if latest_discovery_ready
            else "partial" if latest_surface_blocked
            else "blocked"
        )
        persisted_analysis = expanded_analysis
        persisted_setup = None
        pending_checkpoints: list = []
        if record is not None:
            try:
                persisted_analysis = expanded_analysis or await service.load_analysis(job_id)
                persisted_setup = await _setup_with_input_metadata(
                    db,
                    record,
                    job_id,
                    persisted_analysis,
                    persisted_discovery,
                )
                pending_checkpoints = _blocking_checkpoint_requests(persisted_setup)
                if pending_checkpoints:
                    persisted_analysis = persisted_analysis.model_copy(
                        update={
                            "checkpoint_stage": "input_collection" if latest_discovery_ready else "runtime_discovery",
                            "input_requests": pending_checkpoints if latest_discovery_ready else [],
                            "application_map": application_map,
                            "phase": discovery_phase,
                        }
                    )
                else:
                    persisted_analysis = persisted_analysis.model_copy(
                        update={
                            "checkpoint_stage": "ready_for_execution" if latest_discovery_ready else "runtime_discovery",
                            "input_requests": [],
                            "application_map": application_map,
                            "phase": discovery_phase,
                        }
                    )
                record.setup_profile = persisted_setup.model_dump(mode="json")
                record.analysis = persisted_analysis.model_dump(mode="json")
                job_changes["setup_profile"] = record.setup_profile
                job_changes["analysis"] = record.analysis
            except FileNotFoundError:
                pass
        if persisted_analysis is not None:
            persisted_analysis = persisted_analysis.model_copy(
                update={
                    "phase": discovery_phase,
                    "checkpoint_stage": (
                        "input_collection" if pending_checkpoints and latest_discovery_ready
                        else "ready_for_execution" if latest_discovery_ready
                        else "runtime_discovery"
                    ),
                    "input_requests": pending_checkpoints if pending_checkpoints and latest_discovery_ready else [],
                    "application_map": application_map,
                }
            )
            job_changes["analysis"] = persisted_analysis.model_dump(mode="json")
        pending_auth = _pending_runtime_auth_requests(persisted_setup)
        await service.update_job(
            job_id,
            **job_changes,
            status="waiting_for_input" if not stopped and pending_checkpoints and latest_discovery_ready else "analyzed",
            stage="stopped" if stopped else (
                "input_collection" if pending_checkpoints and latest_discovery_ready
                else "ready_for_execution" if latest_discovery_ready else "runtime_discovery"
            ),
            progress=85 if (pending_checkpoints and latest_discovery_ready) or latest_surface_blocked else 100,
            phase=discovery_phase,
            checkpoint_stage="input_collection" if pending_checkpoints and latest_discovery_ready else "ready" if latest_discovery_ready else "runtime_discovery",

            checkpoint_message=_runtime_discovery_checkpoint_message(
                result,
                target_blocked=latest_target_blocked,
                surface_blocked=latest_surface_blocked,
                pending_auth=pending_auth,
                pending_inputs=bool(pending_checkpoints),
                completed_message="Runtime Discovery mapped the observed journeys. The test plan is ready for execution.",
            ),
            input_requests=[item.model_dump(mode="json") for item in pending_checkpoints] if pending_checkpoints and latest_discovery_ready else [],
        )
    except Exception:
        logger.warning("Autopilot discovery manifest update skipped job_id=%s", job_id, exc_info=True)
    # Return the same durable snapshot used by reports and the execution
    # compiler.  When a retry only sees provider/system UI, this preserves the
    # last usable map while exposing the latest attempt diagnostic fields.
    return persisted_discovery


def _strip_suite_case_evidence_paths(test: AutopilotSuiteTestResult) -> AutopilotSuiteTestResult:
    evidence = dict(test.evidence)
    for path_key in ("evidence_dir", "screenshot_path", "page_source_path", "video_path"):
        evidence.pop(path_key, None)
    observed_prompts = [
        prompt.model_copy(update={"screenshot_path": None, "page_source_path": None})
        if prompt.screenshot_path or prompt.page_source_path else prompt
        for prompt in test.observed_runtime_prompts
    ]
    if evidence == test.evidence and observed_prompts == test.observed_runtime_prompts:
        return test
    return test.model_copy(update={"evidence": evidence, "observed_runtime_prompts": observed_prompts})


def _strip_suite_evidence_paths(result: AutopilotSuiteResult) -> AutopilotSuiteResult:
    """Expose repository asset IDs while removing worker-local paths."""
    sanitized = [_strip_suite_case_evidence_paths(test) for test in result.tests]
    return result.model_copy(update={"tests": sanitized}) if sanitized != result.tests else result


# Enough for a screenshot and the page of about 300 cases. Cases that look at the
# same page share one stored copy.
_MAX_SUITE_EVIDENCE = 600


async def _persist_suite_evidence(
    db: AsyncSession,
    user: User,
    job_record: AutopilotJob,
    settings: Settings,
    result: AutopilotSuiteResult,
    *,
    owner_id: Optional[UUID] = None,
) -> AutopilotSuiteResult:
    """Make bounded safe-suite screenshots, hierarchies and videos report-downloadable.

    The suite runner deliberately writes evidence into a per-test temporary
    directory so one Appium session can execute a batch efficiently.  Those
    local paths are not useful after a Render restart and must never be
    exposed to the browser.  Copy at most a small, deterministic evidence
    set for each executed case into the same repository used by discovery and
    smoke, then replace the path with opaque asset metadata in the result. A
    functional recording is short and size-capped so it does not become a
    second artifact archive.
    Deferred cases have no evidence directory and remain untouched.
    """
    repository_asset_id = job_record.repository_asset_id
    owner_id = owner_id or user.id
    persisted = []
    saved_assets = [
        asset for test in result.tests for asset in (test.evidence.get("evidence_assets") or [])
        if isinstance(asset, dict) and asset.get("asset_id")
    ]
    total_assets = len({asset["asset_id"] for asset in saved_assets})
    video_assets = sum(asset.get("kind") == "video" for asset in saved_assets)
    stored_copies = {asset["sha256"]: asset["asset_id"] for asset in saved_assets if asset.get("sha256")}
    evidence_prefix = f"suite-{result.run_id or result.job_id}"
    for test in result.tests:
        evidence = dict(test.evidence or {})
        raw_directory = evidence.pop("evidence_dir", None)
        directory = Path(str(raw_directory)) if raw_directory else None
        direct_paths: list[Path] = []
        for path_key in ("screenshot_path", "page_source_path", "video_path"):
            raw_path = evidence.pop(path_key, None)
            if raw_path:
                direct_paths.append(Path(str(raw_path)))
        assets = list(evidence.get("evidence_assets") or [])
        failure_image_saved = any(isinstance(asset, dict) and asset.get("kind") == "screenshot" for asset in assets)
        candidates: list[Path] = []
        if directory is not None and directory.is_dir():
            try:
                candidates = sorted(
                    (path for path in directory.iterdir()
                     if path.is_file() and path.suffix.lower() in {".png", ".xml", ".html", ".mp4", ".webm", ".mov"}),
                    key=lambda path: (path.name != "failure.png", path.name),
                )[:8]
            except OSError:
                candidates = []
        seen_paths: set[str] = set()
        persistence_failed = False
        observed_prompts = []
        for prompt in test.observed_runtime_prompts:
            prompt_updates: dict[str, Any] = {
                "screenshot_path": None,
                "page_source_path": None,
            }
            for path_key, asset_key, kind, content_type in (
                ("screenshot_path", "screenshot_asset_id", "screenshot", "image/png"),
                ("page_source_path", "page_source_asset_id", "page_source", "application/xml"),
            ):
                raw_path = getattr(prompt, path_key, None)
                path = Path(str(raw_path)) if raw_path else None
                if path is None or not path.is_file():
                    continue
                resolved_path = str(path.resolve())
                seen_paths.add(resolved_path)
                prompt_updates[path_key] = None
                if total_assets >= _MAX_SUITE_EVIDENCE:
                    continue
                asset_id = await _persist_evidence_asset(
                    db,
                    user,
                    job_record,
                    settings,
                    str(path),
                    filename=f"{evidence_prefix}-{test.test_id[:80]}-prompt-{prompt.prompt_id[:40]}-{path.name}",
                    content_type=content_type,
                    repository_asset_id=repository_asset_id,
                    owner_id=owner_id,
                )
                if asset_id is not None:
                    prompt_updates[asset_key] = asset_id
                    prompt_updates[path_key] = None
                    assets.append({
                        "asset_id": str(asset_id),
                        "filename": path.name,
                        "kind": kind,
                    })
                    total_assets += 1
                else:
                    persistence_failed = True
            observed_prompts.append(prompt.model_copy(update=prompt_updates))
        for path in [*direct_paths, *candidates[:8]]:
            suffix = path.suffix.lower()
            is_failure_image = test.status == "failed" and suffix == ".png" and not failure_image_saved
            if (total_assets >= _MAX_SUITE_EVIDENCE and not is_failure_image) or not path.is_file():
                continue
            resolved_path = str(path.resolve())
            if resolved_path in seen_paths:
                continue
            seen_paths.add(resolved_path)
            if suffix not in {".png", ".xml", ".html", ".mp4", ".webm", ".mov"}:
                continue
            is_video = suffix in {".mp4", ".webm", ".mov"}
            if is_video and video_assets >= settings.AUTOPILOT_VIDEO_MAX_ASSETS:
                # Keep the run bounded even when a large plan contains many
                # functional/UAT cases. The user can still see that recording
                # was intentionally omitted from this case.
                evidence["video_status"] = "not_persisted_limit"
                continue
            if is_video:
                # Reject an over-sized recording before handing it to the
                # repository adapter.  This avoids a second read of a large
                # file and lets the normal staging cleanup remove it.
                try:
                    if path.stat().st_size > settings.AUTOPILOT_VIDEO_MAX_BYTES:
                        evidence["video_status"] = "too_large"
                        continue
                except OSError:
                    continue
            content_type = (
                "video/mp4" if suffix == ".mp4"
                else "video/webm" if suffix == ".webm"
                else "video/quicktime" if suffix == ".mov"
                else "image/png" if suffix == ".png"
                else "text/html" if suffix == ".html"
                else "application/xml"
            )
            digest = None if is_video else await asyncio.to_thread(
                lambda file: hashlib.sha256(file.read_bytes()).hexdigest(), path,
            )
            asset_id = stored_copies.get(digest) if digest else None
            stored_before = asset_id is not None
            if asset_id is None:
                asset_id = await _persist_evidence_asset(
                    db,
                    user,
                    job_record,
                    settings,
                    str(path),
                    filename=f"{evidence_prefix}-{test.test_id[:100]}-{path.name}",
                    content_type=content_type,
                    repository_asset_id=repository_asset_id,
                    max_bytes=settings.AUTOPILOT_VIDEO_MAX_BYTES if is_video else None,
                    owner_id=owner_id,
                )
            if asset_id is not None:
                if digest:
                    stored_copies[digest] = str(asset_id)
                assets.append({
                    "asset_id": str(asset_id),
                    "filename": path.name,
                    "kind": "video" if is_video else "screenshot" if suffix == ".png" else "page_source",
                    **({"sha256": digest} if digest else {}),
                })
                total_assets += not stored_before
                failure_image_saved = failure_image_saved or suffix == ".png"
                if is_video:
                    video_assets += 1
            else:
                persistence_failed = True
        if assets:
            evidence["evidence_assets"] = assets
        if test.status == "failed" and not failure_image_saved:
            evidence.setdefault("screenshot_status", "not_saved" if persistence_failed else "capture_unavailable")
        # Evidence is staged locally only long enough to copy it into the
        # configured repository. Leave it for the retention sweep if an upload
        # failed so a transient storage outage does not destroy the only copy.
        if directory is not None and directory.is_dir() and not persistence_failed:
            try:
                await asyncio.to_thread(shutil.rmtree, directory)
            except OSError:
                logger.debug("Autopilot suite evidence cleanup skipped path=%s", directory)
        updated = test.model_copy(update={
            "evidence": evidence,
            "observed_runtime_prompts": observed_prompts,
        })
        persisted.append(updated)
    if not persisted:
        return result
    return result.model_copy(update={"tests": persisted})


SuiteRunT = TypeVar("SuiteRunT")


async def _run_without_db_connection(
    db: AsyncSession,
    runner: Callable[..., Awaitable[SuiteRunT]],
    *args: Any,
    **kwargs: Any,
) -> SuiteRunT:
    """Release a request DB transaction before long mobile or web work.

    Device Farm discovery and suites can hold a request open for minutes. The
    endpoint keeps its AsyncSession for persistence after the runner returns,
    but this releases its checked-out connection while the remote operation
    runs. The caller reloads durable rows in a fresh transaction afterward.
    """
    await db.rollback()
    return await runner(*args, **kwargs)


async def _run_suite_without_db_connection(
    db: AsyncSession,
    runner: Callable[..., Awaitable[SuiteRunT]],
    *args: Any,
    **kwargs: Any,
) -> SuiteRunT:
    """Compatibility wrapper for the safe-suite lifecycle helper."""
    return await _run_without_db_connection(db, runner, *args, **kwargs)


@router.get("/{job_id}/discovery", response_model=AutopilotDiscoveryResult | None)
async def get_autopilot_discovery(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Restore the latest durable runtime discovery result for this job."""
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    record = await _safe_job_record(db, job_id, user.id)
    return await _sanitize_discovery_assets(db, user, record, _record_discovery(record, job))


async def _advance_suite_job_to_running(
    service,
    job_id: str,
    phase: str,
    *,
    persisted_phase: str | None = None,
) -> None:
    """Move an approved suite job into the running phase without relying on UI state."""
    if persisted_phase == "running" and phase != "running":
        # A completed legacy run can leave its manifest marked running. The
        # caller recovered the terminal phase from durable results, so refresh
        # the running timestamp before retrying to keep duplicate guards sound.
        await service.update_job(job_id, phase="running")
        return
    current_phase = phase
    try:
        if current_phase == "plan_pending_review":
            await service.update_job(job_id, phase="plan_approved")
            current_phase = "plan_approved"
        if current_phase == "cases_pending_review":
            await service.update_job(job_id, phase="cases_approved")
        await service.update_job(job_id, phase="execution_ready")
        await service.update_job(job_id, phase="running")
    except ValueError:
        logger.info("Autopilot suite phase transition skipped for legacy job_id=%s", job_id)

@router.post("/{job_id}/suite", response_model=AutopilotSuiteResult)
async def execute_autopilot_suite(
    job_id: str,
    payload: AutopilotSuiteRequest,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    settings = await _settings_for_job(db, settings, await _safe_job_record(db, job_id, user.id))
    return await _execute_autopilot_suite(job_id, payload, user, settings, db)


async def _execute_autopilot_suite(
    job_id: str,
    payload: AutopilotSuiteRequest,
    user: User,
    settings: Settings,
    db: AsyncSession,
    *,
    run_id: Optional[str] = None,
    discovery_for_replay: Optional[AutopilotDiscoveryResult] = None,
    resumed: bool = False,
):
    """Execute eligible QTX IR cases and record cases awaiting setup or review."""
    service = _service(settings)
    # Capture the immutable owner id before any repository operation can roll
    # back the request session and expire the User ORM instance.
    owner_id = user.id
    job = await _require_owned_job(service, job_id, user, owner_id=owner_id)
    if payload.run_all_eligible and payload.execution_mode == "safe_navigation":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="run_all_eligible requires functional or full UAT execution.",
        )
    if payload.execution_mode == "full_uat" and not payload.confirm_isolated_uat:
        raise HTTPException(
            status_code=409,
            detail="Confirm that this target and its downstream services are isolated UAT before requesting full transactions.",
        )
    if payload.execution_mode == "full_uat" and str(job.get("target_kind") or "android") not in {"android", "ios"}:
        raise HTTPException(status_code=409, detail="Full transaction mode is currently restricted to Android/iOS UAT apps.")
    if payload.prompt_only and (
        payload.execution_mode == "full_uat"
        or str(job.get("target_kind") or "android") not in {"android", "ios"}
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Prompt-only execution is available for Android and iOS.",
        )
    record = await _safe_job_record(db, job_id, owner_id)
    if run_id is None:
        _ensure_runtime_operation_available(job, record, "start case execution")
    phase = _resolved_autopilot_phase(job, record)
    latest_discovery = discovery_for_replay or _record_discovery(record, job)
    _require_verified_sign_in(latest_discovery, payload)
    prior_suite = getattr(record, "suite_execution", None) or job.get("suite_execution")
    retrying_local_suite = (
        phase == "blocked"
        and payload.provider == "local_runner"
        and payload.execution_mode != "full_uat"
        and isinstance(prior_suite, dict)
        and prior_suite.get("provider") == "local_runner"
        and prior_suite.get("status") == "blocked"
        # Blocked results are counted in executed_count even if the case
        # never reached its own steps. A selected retry may replay those cases.
        and (bool(payload.test_ids) or prior_suite.get("executed_count") == 0)
        and _discovery_is_ready_for_cases(latest_discovery)
    )
    if phase not in SUITE_RUNNABLE_PHASES and not retrying_local_suite and discovery_for_replay is None and not resumed:
        raise HTTPException(
            status_code=409,
            detail=f"Case execution cannot start while Autopilot is in the {phase} phase.",
        )
    prompt_only_discovery_ready = (
        payload.prompt_only
        and _discovery_supports_prompt_only_execution(latest_discovery)
    )
    if not _discovery_is_ready_for_cases(latest_discovery) and not prompt_only_discovery_ready:
        reason = (
            (
                latest_discovery.checkpoint_message
                or latest_discovery.last_attempt_reason
                or latest_discovery.target_identity_reason
                or latest_discovery.error
            )
            if latest_discovery
            else None
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "Case execution is waiting for Runtime Discovery to expose an interactive screen in the selected app. "
                f"{reason or 'Retry discovery after the app is attached in the foreground.'}"
            ),
        )


    if payload.execution_mode == "full_uat":
        try:
            full_uat_analysis = await service.load_analysis(job_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=409, detail="Full UAT mode requires the analyzed mobile build identity.") from exc
        if not settings.full_uat_target_is_allowed(
            str(job.get("target_kind") or full_uat_analysis.target_kind or "android"),
            latest_discovery.target_identity,
            full_uat_analysis.package_name,
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Full UAT transactions are not enabled for this exact app. An administrator must verify "
                    "the isolated sandbox and allowlist its observed Android package or iOS bundle ID."
                ),
            )

    time_limit: dict[str, float] = {}
    if payload.time_limit_minutes:
        time_limit = {"run_deadline": time.perf_counter() + payload.time_limit_minutes * 60}
        if run_id:
            _SUITE_DEADLINES[run_id] = time.monotonic() + payload.time_limit_minutes * 60

    # Phase transitions use the phase read from the persisted job, not UI state.
    await _advance_suite_job_to_running(
        service,
        job_id,
        phase,
        persisted_phase=str(job.get("phase") or ""),
    )
    if str(job.get("target_kind") or "android") == "web":
        analysis = await service.load_analysis(job_id)
        discovery = discovery_for_replay or _record_discovery(record, job)
        setup = await _setup_with_input_metadata(db, record, job_id, analysis, discovery)
        if setup.progressive_intake:
            input_values, sensitive_input_keys = await _resolve_discovery_input_values(
                db, settings, record, setup, discovery, consume_otp=False,
                **({"include_authentication": False} if payload.skip_sign_in else {}),
            )
        else:
            input_values, sensitive_input_keys = await _resolve_suite_input_values(
                db, settings, record, setup, include_authentication=not payload.skip_sign_in,
            )
        bundle = AutopilotIRCompiler().compile_bundle(
            analysis,
            discovery,
            setup,
            input_values=input_values,
            full_uat=AutopilotSuiteService(settings, service)._verified_uat_enabled(
                payload.model_copy(update={"target_kind": "web"}), discovery, target_identity(record)[1],
            ),
        )
        selected = AutopilotSuiteService._select_tests(bundle.tests, payload)
        selected.sort(key=quick_check_order if payload.time_limit_minutes else (
            lambda item: not (item.readiness == "executable" and item.steps)
        ))
        if not payload.run_all_eligible:
            selected = selected[: payload.max_tests]
        if payload.skip_sign_in and not discovery.authenticated_surface_observed:
            # A guest cannot do these, and asking for an account in each of them says nothing new.
            selected = [item for item in selected if item.readiness == "executable" or not (
                item.requires_auth or item.bucket in {"uat", "sit", "integration"}
            )]
        candidates = [item for item in selected if item.readiness == "executable" and item.steps]
        deferred = [item for item in selected if item not in candidates]
        if not candidates:
            now = datetime.now(timezone.utc).isoformat()
            result = AutopilotSuiteResult(
                job_id=job_id,
                target_kind="web",
                target_url=job.get("target_url"),
                provider="playwright",
                status="blocked",
                started_at=now,
                finished_at=now,
                duration_seconds=0,
                device_name="Chromium (headless)",
                selected_count=len(selected),
                deferred_count=len(deferred),
                skipped_count=len(deferred),
                bucket_counts={item.bucket: sum(candidate.bucket == item.bucket for candidate in selected) for item in selected},
                error="No executable website checks are available. Review the dependencies of the selected cases.",
                tests=AutopilotSuiteService._deferred_results(deferred) if payload.include_deferred else [],
            )
        else:
            web_request = payload.model_copy(update={
                "target_kind": "web",
                "provider": "playwright",
                "target_url": job.get("target_url") if setup.progressive_intake else payload.target_url or job.get("target_url"),
            })
            progress: dict[str, Any] = {}
            earlier = None
            if resumed and (getattr(record, "suite_execution", None) or {}).get("run_id") == run_id:
                earlier = AutopilotSuiteResult.model_validate(record.suite_execution)
            if run_id:
                _SUITE_CASES_TOTAL[run_id] = len(candidates)
                _SUITE_CASES_WAITING[run_id] = len(deferred) if payload.include_deferred else 0
                _SUITE_STARTED[run_id] = time.monotonic() - (earlier.duration_seconds if earlier else 0)
                progress = {
                    **({"earlier": earlier} if earlier else {}),
                    "on_case_progress": partial(_SUITE_CASES_CHECKED.__setitem__, run_id),
                    "on_rest": partial(_SUITE_RESTING.__setitem__, run_id),
                    "on_results": lambda results: _save_suite_run_progress(job_id, owner_id, run_id, results, settings),
                }
            result = await _run_suite_without_db_connection(
                db,
                AutopilotWebService(settings, service).safe_suite,
                job_id,
                web_request,
                candidates,
                input_values=input_values,
                sensitive_input_keys=sensitive_input_keys,
                discovery=discovery,
                **progress,
                **time_limit,
            )
            deferred_results = AutopilotSuiteService._deferred_results(deferred) if payload.include_deferred else []
            result = result.model_copy(update={
                "selected_count": len(selected),
                "deferred_count": len(deferred),
                "skipped_count": result.skipped_count + len(deferred_results),
                "tests": result.tests + deferred_results,
            })
    else:
        artifact_path = await _ensure_local_artifact(db, service, job_id, user, owner_id=owner_id)
        # Materializing a repository-backed APK may commit/rollback on the
        # shared session.  That expires ORM attributes on the row fetched
        # above; reload it before reading discovery/setup so async SQLAlchemy
        # does not attempt an implicit IO from a synchronous attribute access
        # (which surfaces as MissingGreenlet in the suite endpoint).
        record = await _safe_job_record(db, job_id, owner_id)
        try:
            analysis_for_setup = await service.load_analysis(job_id)
        except FileNotFoundError:
            analysis_for_setup = None
        analysis_for_setup = await _refresh_mobile_analysis_identity(
            service,
            job_id,
            analysis_for_setup,
            artifact_path,
        )
        discovery = discovery_for_replay or _record_discovery(record, job)
        setup = await _setup_with_input_metadata(db, record, job_id, analysis_for_setup, discovery)
        if payload.provider == "local_runner":
            input_values, sensitive_input_keys = await _resolve_discovery_input_values(
                db, settings, record, setup, discovery, consume_otp=False,
                **({"include_authentication": False} if payload.skip_sign_in else {}),
            )
        else:
            input_values, sensitive_input_keys = await _resolve_suite_input_values(
                db, settings, record, setup, include_authentication=not payload.skip_sign_in,
            )
        batch_progress = None
        case_progress = None
        if run_id:
            async def batch_progress(partial: AutopilotSuiteResult) -> AutopilotSuiteResult | None:
                return await _save_suite_run_progress(job_id, owner_id, run_id, partial, settings)

            loop = asyncio.get_running_loop()

            def remember_progress(count: int) -> None:
                if run_id in _ACTIVE_SUITE_RUNS:
                    _SUITE_CASES_CHECKED[run_id] = max(count, _SUITE_CASES_CHECKED.get(run_id, 0))

            def case_progress(count: int) -> None:
                loop.call_soon_threadsafe(remember_progress, count)

        result = await _run_suite_without_db_connection(
            db,
            AutopilotSuiteService(settings, service).run,
            job_id,
            payload,
            discovery,
            setup,
            input_values=input_values,
            sensitive_input_keys=sensitive_input_keys,
            **({"on_batch_complete": batch_progress} if batch_progress else {}),
            **({"on_case_progress": case_progress} if case_progress else {}),
            **time_limit,
            **_local_autopilot_options(record, payload, analysis_for_setup),
        )
    result = with_execution_evidence(result).model_copy(update={
        "execution_mode": payload.execution_mode,
        "run_id": run_id or str(uuid4()),
    })
    # A remote run can outlive the database server's idle-connection window.
    # Rehydrate the durable row on a fresh transaction before saving evidence.
    record = await _safe_job_record(db, job_id, owner_id)
    # Safe-suite evidence is created per case inside the worker. Persist the
    # bounded screenshots/UI hierarchies before saving the suite snapshot so
    # the Autopilot report can offer durable downloads after a Render restart.
    if record is not None:
        try:
            result = await _persist_suite_evidence(
                db,
                user,
                record,
                settings,
                result,
                owner_id=owner_id,
            )
            # Evidence uploads commit their own transactions. Reload the job
            # row before writing the suite snapshot so an expired ORM object
            # cannot raise a MissingGreenlet on the next access.
            record = await _safe_job_record(db, job_id, owner_id)
        except Exception:
            logger.warning("Autopilot suite evidence persistence skipped job_id=%s", job_id, exc_info=True)
            result = _strip_suite_evidence_paths(result)
    else:
        # Never expose the temporary worker directory if the durable job row
        # is unavailable (for example during a transient database outage).
        result = _strip_suite_evidence_paths(result)
    if record is not None and result.discovery_update is not None:
        try:
            discovery_update = result.discovery_update.model_copy(deep=True)
            observed_assets = {
                prompt.prompt_id: prompt
                for test in result.tests
                for prompt in test.observed_runtime_prompts
            }
            discovery_prompts = []
            for prompt in discovery_update.runtime_prompts:
                observed = observed_assets.get(prompt.prompt_id)
                updates: dict[str, Any] = {
                    "screenshot_path": None,
                    "page_source_path": None,
                }
                if observed is not None:
                    updates["screenshot_asset_id"] = observed.screenshot_asset_id or prompt.screenshot_asset_id
                    updates["page_source_asset_id"] = observed.page_source_asset_id or prompt.page_source_asset_id
                discovery_prompts.append(prompt.model_copy(update=updates))
            discovery_update.runtime_prompts = discovery_prompts
            discovery_update = _merge_discovery_snapshot(
                _record_discovery(record, job),
                discovery_update,
            )
            analysis = await service.load_analysis(job_id)
            expanded_analysis = service.expand_discovered_coverage(analysis, discovery_update)
            previous_map = job.get("application_map")
            map_version = int(previous_map.get("version") or 0) + 1 if isinstance(previous_map, dict) else 1
            application_map = build_application_map(
                job_id=job_id,
                target_kind=discovery_update.target_kind,
                target_identity=discovery_update.target_identity or job.get("surface_identity"),
                screens=discovery_update.screens,
                transitions=discovery_update.transitions,
                login_observed=bool(any(item.category == "credential" for item in discovery_update.input_requests)),
                authenticated_surface_observed=discovery_update.authenticated_surface_observed,
                version=map_version,
            )
            expanded_analysis = expanded_analysis.model_copy(update={"application_map": application_map})
            profile = await _setup_with_input_metadata(
                db,
                record,
                job_id,
                expanded_analysis,
                discovery_update,
            )
            record.discovery = discovery_update.model_dump(mode="json")
            record.analysis = expanded_analysis.model_dump(mode="json")
            record.setup_profile = profile.model_dump(mode="json")
            await db.commit()
            await service.update_job(
                job_id,
                discovery=record.discovery,
                application_map=application_map.model_dump(mode="json"),
                analysis=record.analysis,
                setup_profile=record.setup_profile,
            )
            result = result.model_copy(update={"discovery_update": None})
        except Exception:
            await db.rollback()
            logger.warning("Autopilot suite prompt discovery update skipped job_id=%s", job_id, exc_info=True)
            result = result.model_copy(update={"discovery_update": None})
    if record is not None:
        try:
            record.suite_execution = result.model_dump(mode="json")
            if run_id is None:
                await save_suite_iteration(db, job_id, result.run_id, "completed", result=result)
            await db.commit()
        except Exception:
            await db.rollback()
            logger.warning("Autopilot suite durable write skipped", exc_info=True)
    try:
        result_phase = (
            "partial"
            if stop_requested() or result.sign_in_required
            else "completed"
            if result.status == "passed"
            else "partial"
            if result.status == "partial"
            else "blocked"
            if result.status == "blocked"
            else "failed"
        )
        await service.update_job(job_id, suite_execution=result.model_dump(mode="json"))
    except Exception:
        logger.warning("Autopilot suite manifest result mirror skipped job_id=%s", job_id, exc_info=True)
    try:
        await service.update_job(job_id, phase=result_phase)
    except ValueError:
        logger.info("Autopilot suite terminal phase update skipped for legacy job_id=%s", job_id)
    return result


async def _save_suite_run_progress(
    job_id: str, owner_id: UUID, run_id: str, result: AutopilotSuiteResult, settings: Settings,
) -> AutopilotSuiteResult | None:
    saved = None
    result = with_execution_evidence(result)
    try:
        async with AsyncSessionLocal() as db:
            record = await _safe_job_record(db, job_id, owner_id)
            current = _suite_run_state(record)
            if record is None or current is None or current.run_id != run_id or current.status != "running":
                return None
            actor = await db.get(User, owner_id)
            if actor is not None:
                saved = await _persist_suite_evidence(
                    db, actor, record, settings, result.model_copy(update={"run_id": run_id}), owner_id=owner_id,
                )
                record = await _safe_job_record(db, job_id, owner_id)
                current = _suite_run_state(record)
                if record is None or current is None or current.run_id != run_id or current.status != "running":
                    return saved
            snapshot = saved or _strip_suite_evidence_paths(result).model_copy(update={"run_id": run_id})
            record.suite_execution = snapshot.model_dump(mode="json")
            _SUITE_CASES_WAITING.setdefault(
                run_id, max(0, result.selected_count - result.executed_count - result.remaining_count),
            )
            await save_suite_iteration(db, job_id, run_id, "running", result=snapshot)
            record.suite_run = current.model_copy(update={
                "completed_cases": result.executed_count,
                "remaining_cases": result.remaining_count,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }).model_dump(mode="json")
            await db.commit()
            return saved
    except Exception:
        logger.warning("Autopilot batch progress could not be saved job_id=%s", job_id, exc_info=True)
        return saved


async def _discover_for_queued_suite(
    job_id: str, owner_id: UUID, run_id: str, request: AutopilotSuiteRequest,
    settings: Settings, db: AsyncSession,
) -> tuple[AutopilotSuiteRequest, Optional[AutopilotDiscoveryResult]]:
    """Keep the crawl and execution in the same server operation."""
    # Guided discovery maps forms before execution. Older callers retain
    # their existing full-UAT exploration setting.
    legacy_exploration = request.include_transaction_submissions is None
    explore_isolated_uat = legacy_exploration and request.execution_mode == "full_uat" and request.confirm_isolated_uat
    # Asking for transactions on a verified UAT app also lets the crawl accept
    # the app's own confirmations; declining them would hide what follows.
    if (
        (legacy_exploration or request.include_transaction_submissions and request.confirm_isolated_uat)
        and request.execution_mode == "functional" and request.run_all_eligible and not request.prompt_only
        and request.target_kind == "web" and settings.AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED
    ):
        website = target_identity(await _safe_job_record(db, job_id, owner_id))[1]
        explore_isolated_uat = settings.full_uat_target_is_allowed("web", website, website)
    elif (
        (legacy_exploration or request.include_transaction_submissions and request.confirm_isolated_uat)
        and request.execution_mode == "functional" and request.run_all_eligible and not request.prompt_only
        and request.target_kind in {"android", "ios"} and settings.AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED
    ):
        try:
            analyzed = await _service(settings).load_analysis(job_id)
        except FileNotFoundError:
            analyzed = None
        if analyzed is not None:
            explore_isolated_uat = settings.full_uat_target_is_allowed(
                request.target_kind, analyzed.package_name, analyzed.package_name,
            )
    discovery_request = AutopilotDiscoveryRequest.model_validate(request.model_dump()).model_copy(update={
        "max_screens": 120,
        "max_actions": 300,
        "include_transaction_journeys": request.target_kind != "web" and request.run_all_eligible,
        "full_uat_exploration": explore_isolated_uat,
        "confirm_isolated_uat": explore_isolated_uat,
        "scope_modules": request.coverage_modules,
        "full_application": request.full_application,
    })
    if not legacy_exploration and not request.coverage_modules:
        existing_record = await _safe_job_record(db, job_id, owner_id)
        existing_job = await _service(settings).load_job(job_id)
        saved = _record_discovery(existing_record, existing_job)
        stored_modules = (getattr(existing_record, "setup_profile", None) or existing_job.get("setup_profile") or {}).get("scope_modules") or []
        effective_modules = [] if request.full_application else stored_modules
        if (
            saved and saved.can_continue and saved.exploration_cursor
            and saved.provider == discovery_request.provider
            and (saved.target_kind == "web" or saved.device_name == discovery_request.device_name)
            and saved.local_runner_id == discovery_request.local_runner_id and saved.skip_sign_in == request.skip_sign_in
            and saved.full_uat_exploration == explore_isolated_uat and not saved.observe_only
            and saved.transaction_journey_mapping_requested == discovery_request.include_transaction_journeys
            and (saved.discovery_modules if saved.discovery_modules is not None else stored_modules) == effective_modules
        ):
            discovery_request = discovery_request.model_copy(update={"continuation_token": saved.exploration_cursor})
    cursors: set[str] = set()
    previous = None
    local_recoveries = 0
    explore_started, actions_done = time.monotonic(), 0
    _SUITE_EXPLORING[run_id] = (explore_started, 0, 0)
    while True:
        sign_in_needed: Optional[AutopilotSignInRequired] = None
        check_stop_requested()
        actor = await db.get(User, owner_id)
        if actor is None:
            raise HTTPException(status_code=404, detail="The saved run no longer has an owner.")
        result = await _discover_autopilot_target(
            job_id, discovery_request, actor, settings, db, run_id=run_id,
        )
        check_stop_requested()
        # Losing the phone says nothing about the sign-in. Reconnect first.
        phone_lost = result.local_session_interrupted and not _discovery_observed_credential_rejection(result)
        if not phone_lost:
            try:
                _require_verified_sign_in(result, request)
            except AutopilotSignInRequired as exc:
                if result.target_kind == "web" and result.can_continue and result.exploration_cursor:
                    # Finish the pages a guest can reach, then ask.
                    sign_in_needed = exc
                elif not _public_cases_can_run(result):
                    raise
            if sign_in_needed is None and _sign_in_is_missing(result, request):
                # One failed sign-in is enough. Test what needs no account, then
                # ask the person about the sign-in with those results in hand.
                logger.info("autopilot_pipeline_continues_without_sign_in job_id=%s", job_id)
                request = request.model_copy(update={"skip_sign_in": True})
                break
        advanced = previous is None or (
            result.screen_count > previous.screen_count
            or result.control_count > previous.control_count
            or len(result.transitions) > len(previous.transitions)
            or result.unvisited_edge_count < previous.unvisited_edge_count
            or (result.authenticated_surface_observed and not previous.authenticated_surface_observed)
        )
        cursor = result.exploration_cursor
        actions_done += result.actions_attempted
        _SUITE_EXPLORING[run_id] = (explore_started, actions_done, result.unvisited_edge_count)
        out_of_time = time.monotonic() - explore_started >= _EXPLORE_LIMIT_SECONDS
        recover_local = result.local_session_interrupted and local_recoveries < 2
        if recover_local:
            local_recoveries += 1
            if not cursor and not discovery_request.continuation_token:
                logger.info("autopilot_pipeline_retry_local_discovery job_id=%s attempt=%s", job_id, local_recoveries)
                continue
        continue_crawl = not out_of_time and (advanced or recover_local) and result.can_continue and cursor and cursor not in cursors
        logger.info(
            "autopilot_pipeline_discovery job_id=%s status=%s screens=%s authenticated=%s resumable=%s",
            job_id, result.status, result.screen_count, result.authenticated_surface_observed,
            bool(continue_crawl),
        )
        if not continue_crawl:
            if sign_in_needed is not None:
                raise sign_in_needed
            break
        cursors.add(cursor)
        previous = result
        discovery_request = discovery_request.model_copy(update={"continuation_token": cursor})

    if phone_lost:
        try:
            _require_verified_sign_in(result, request)
        except AutopilotSignInRequired as exc:
            raise HTTPException(
                status_code=409,
                detail=result.last_attempt_reason or result.error or "The Android phone disconnected during discovery.",
            ) from exc

    discovery_for_replay = None
    job = await _service(settings).load_job(job_id)
    record = await _safe_job_record(db, job_id, owner_id)
    if not _discovery_is_ready_for_cases(result):
        saved = _record_discovery(record, job)
        diagnostics = " ".join(filter(None, [result.last_attempt_reason, result.error, result.stop_reason])).casefold()
        if (
            request.execution_mode == "functional"
            and (result.local_session_interrupted or "timeout" in diagnostics or "timed out" in diagnostics)
            and saved
            and saved.job_id == job_id
            and saved.provider == request.provider
            and saved.target_kind == request.target_kind
            and saved.device_name == request.device_name
            and saved.local_runner_id == request.local_runner_id
        ):
            candidate = saved.model_copy(update={"last_attempt_status": None})
            if _discovery_is_ready_for_cases(candidate):
                # Keep the failed attempt in the report. The executor still
                # has to verify the app in its new session before replay.
                discovery_for_replay = candidate
                logger.info("autopilot_pipeline_saved_map_replay job_id=%s", job_id)

        if _discovery_supports_prompt_only_execution(result):
            return request.model_copy(update={"prompt_only": True, "run_all_eligible": False}), None
        if discovery_for_replay is None:
            raise HTTPException(
                status_code=409,
                detail=result.checkpoint_message or result.last_attempt_reason or result.error or result.stop_reason,
            )

    if _resolved_autopilot_phase(job, record) == "cases_pending_review":
        actor = await db.get(User, owner_id)
        if actor is None:
            raise HTTPException(status_code=404, detail="The saved run no longer has an owner.")
        await approve_autopilot_cases(
            job_id, AutopilotCaseApprovalRequest(approve_all=True), actor, settings, db,
        )
    elif discovery_for_replay is None:
        await _send_newest_cases_to_test_design(_service(settings), db, job_id, owner_id)
    return request, discovery_for_replay


async def _execute_queued_suite(
    job_id: str, owner_id: UUID, run_id: str, request: AutopilotSuiteRequest, settings: Settings,
    **resuming: bool,
) -> None:
    heartbeat = asyncio.create_task(_keep_suite_run_alive(job_id, run_id))
    try:
        async with watch_stop_request(job_id):
            await _run_queued_suite(job_id, owner_id, run_id, request, settings, **resuming)
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)


async def _keep_suite_run_alive(job_id: str, run_id: str) -> None:
    """Record that this worker still owns the run, whichever phase it is in."""
    while True:
        await asyncio.sleep(_SUITE_HEARTBEAT_SECONDS)
        try:
            async with AsyncSessionLocal() as db:
                saved = await db.scalar(
                    select(AutopilotJob.suite_run).where(AutopilotJob.job_id == job_id).with_for_update()
                )
                if saved and saved.get("run_id") == run_id and saved.get("status") in _ACTIVE_SUITE_STATUSES:
                    await db.execute(
                        update(AutopilotJob).where(AutopilotJob.job_id == job_id).values(
                            suite_run={**saved, **memory_now(), "updated_at": datetime.now(timezone.utc).isoformat()},
                            # Workspace ordering follows user-visible changes, not heartbeats.
                            updated_at=AutopilotJob.updated_at,
                        )
                    )
                await db.commit()
        except Exception as exc:
            logger.warning("Autopilot suite heartbeat skipped job_id=%s: %s", job_id, exc)


async def _run_queued_suite(
    job_id: str, owner_id: UUID, run_id: str, request: AutopilotSuiteRequest, settings: Settings,
    *, sign_in_failed: bool = False, resumed: bool = False,
) -> None:
    result = None
    error = None
    run_status = "completed"
    discovery_for_replay = None
    # When the crawl itself was interrupted, nothing of the run has been executed yet.
    crawl_was_lost = resumed and request.discover_first
    resumed = resumed and not request.discover_first
    try:
        async with AsyncSessionLocal() as db:
            record = await _safe_job_record(db, job_id, owner_id)
            current = _suite_run_state(record)
            if record is None or current is None or current.run_id != run_id or current.status != "queued":
                return
            check_stop_requested()
            record.suite_run = current.model_copy(update={
                "status": "running", "updated_at": datetime.now(timezone.utc).isoformat(),
            }).model_dump(mode="json")
            await save_suite_iteration(db, job_id, run_id, "running")
            await db.commit()
            settings = await _settings_for_job(db, settings, record)
            if request.discover_first:
                if crawl_was_lost:
                    # The phase of the lost crawl would refuse the new one.
                    service = _service(settings)
                    job = await service.load_job(job_id)
                    await _close_lost_phase(service, job, lost=phase_for_job(job) in {"running", "exploring"})
                without_sign_in = request.skip_sign_in
                request, discovery_for_replay = await _discover_for_queued_suite(
                    job_id, owner_id, run_id, request, settings, db,
                )
                sign_in_failed = request.skip_sign_in and not without_sign_in
                record = await _safe_job_record(db, job_id, owner_id)
                current = _suite_run_state(record)
                if record is None or current is None or current.run_id != run_id:
                    return
                record.suite_run = current.model_copy(update={
                    "activity": "execution", "updated_at": datetime.now(timezone.utc).isoformat(),
                }).model_dump(mode="json")
                iteration = await db.get(AutopilotSuiteIteration, run_id)
                if iteration is not None:
                    iteration.summary = {
                        **iteration.summary, "sign_in_failed": sign_in_failed,
                        "request": request.model_copy(update={"discover_first": False}).model_dump(mode="json"),
                    }
                await db.commit()
            check_stop_requested()
            user = await db.get(User, owner_id)
            if user is None:
                return
            result = await _execute_autopilot_suite(
                job_id, request, user, settings, db, run_id=run_id, discovery_for_replay=discovery_for_replay,
                resumed=resumed,
            )
            if sign_in_failed:
                result = result.model_copy(update={"sign_in_required": True})
                run_status = "waiting_for_input"
                error = (
                    "Sign-in could not be verified, so only the cases that need no sign-in were run. "
                    "Review the saved Test Data, then run again."
                )
            elif result.sign_in_required:
                run_status = "waiting_for_input"
                error = "Sign-in could not be verified. Review the saved Test Data, then run discovery again."
    except AutopilotStopped:
        run_status = "stopped"
    except AutopilotSignInRequired as exc:
        run_status = "waiting_for_input"
        error = str(exc.detail)
    except HTTPException as exc:
        run_status = "waiting_for_input" if sign_in_failed else "failed"
        error = (
            "Sign-in could not be verified. Review the saved Test Data to continue." if sign_in_failed else str(exc.detail)
        )
    except Exception:
        run_status = "failed"
        error = "Execution was interrupted. Completed results are available in the report."
        logger.exception("Autopilot background suite interrupted job_id=%s", job_id)
    finally:
        _ACTIVE_SUITE_RUNS.discard(run_id)
        _SUITE_CASES_CHECKED.pop(run_id, None)
        _SUITE_CASES_TOTAL.pop(run_id, None)
        _SUITE_CASES_WAITING.pop(run_id, None)
        _SUITE_STARTED.pop(run_id, None)
        _SUITE_DEADLINES.pop(run_id, None)
        _SUITE_EXPLORING.pop(run_id, None)
        _SUITE_RESTING.pop(run_id, None)

    async with AsyncSessionLocal() as db:
        record = await db.scalar(
            select(AutopilotJob).where(
                AutopilotJob.job_id == job_id, AutopilotJob.owner_id == owner_id,
            ).with_for_update()
        )
        current = _suite_run_state(record)
        if record is None or current is None or current.run_id != run_id:
            return
        if record.stop_requested:
            run_status = "stopped"
            error = None
        if result is not None:
            record.suite_execution = result.model_dump(mode="json")
        await save_suite_iteration(
            db, job_id, run_id, run_status, result=result, error=error,
        )
        record.suite_run = current.model_copy(update={
            "status": run_status,
            "error": error,
            "completed_cases": result.executed_count if result else current.completed_cases,
            "remaining_cases": result.remaining_count if result else current.remaining_cases,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).model_dump(mode="json")
        await db.commit()


@router.post("/{job_id}/suite/start", response_model=AutopilotSuiteRunStatus, status_code=202)
async def start_autopilot_suite(
    job_id: str,
    payload: AutopilotSuiteRequest,
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    x_qtxpert_run_request_id: Annotated[Optional[UUID], Header()] = None,
):
    """Schedule a single report's suite without a long HTTP connection."""
    owner_id = user.id
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user, owner_id=owner_id)
    record = await db.scalar(
        select(AutopilotJob).where(
            AutopilotJob.job_id == job_id, AutopilotJob.owner_id == owner_id,
        ).with_for_update()
    )
    if record is None:
        raise HTTPException(status_code=503, detail="The saved Autopilot run is unavailable. Try again when storage is online.")
    current = _suite_run_state(record)
    request_id = str(x_qtxpert_run_request_id) if x_qtxpert_run_request_id else None
    if current and request_id and current.request_id == request_id:
        return current
    if current and current.status in {"queued", "running"}:
        return current
    _ensure_runtime_operation_available(job, record, "start case execution")
    lost_phase = phase_for_job(job) in {"running", "exploring"} and _device_worker_was_lost(job, record)
    if current and current.status == "failed" and current.error:
        await save_suite_iteration(db, job_id, current.run_id, "failed", error=current.error)
    record.stop_requested = False
    record.activity_detail = None
    await _prepare_runtime_test_data(db, settings, service, record, payload, commit=False)
    run = AutopilotSuiteRunStatus(
        run_id=str(uuid4()), status="queued", updated_at=datetime.now(timezone.utc).isoformat(),
        request_id=request_id,
        activity="discovery" if payload.discover_first else "execution",
    )
    record.suite_run = run.model_dump(mode="json")
    db.add(queued_suite_iteration(job_id, run.run_id, payload))
    await db.commit()
    await _close_lost_phase(service, job, lost=lost_phase)
    _ACTIVE_SUITE_RUNS.add(run.run_id)
    execution = AutopilotSuiteRequest.model_validate(payload.model_dump())
    background_tasks.add_task(_execute_queued_suite, job_id, owner_id, run.run_id, execution, settings)
    return run


def _suite_seconds_left(run_id: str) -> Optional[int]:
    """Estimate the time left from the average time of the cases checked so far."""
    estimate = _case_seconds_left(run_id)
    if run_id not in _SUITE_DEADLINES:
        return estimate
    limit = max(0, round(_SUITE_DEADLINES[run_id] - time.monotonic()))
    return limit if estimate is None else min(limit, estimate)


def _explore_seconds_left(run_id: str) -> tuple[Optional[int], bool]:
    """The time left to explore, and whether that is only the limit because too little is known."""
    if run_id not in _SUITE_EXPLORING:
        return None, False
    started, actions, links_left = _SUITE_EXPLORING[run_id]
    spent = time.monotonic() - started
    limit = max(0, round(_EXPLORE_LIMIT_SECONDS - spent))
    if not actions:
        return limit, True
    # The links of the pages still to be found are not known, so the estimate can grow.
    estimate = round(spent / actions * links_left)
    return min(limit, estimate), False


def _case_seconds_left(run_id: str) -> Optional[int]:
    checked, total = _SUITE_CASES_CHECKED.get(run_id, 0), _SUITE_CASES_TOTAL.get(run_id, 0)
    if run_id not in _SUITE_STARTED or checked < _ESTIMATE_AFTER_CASES or total <= checked:
        return None
    return round((time.monotonic() - _SUITE_STARTED[run_id]) / checked * (total - checked))


@router.get("/{job_id}/suite/run", response_model=AutopilotSuiteRunStatus | None)
async def get_autopilot_suite_run(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    owner_id = user.id
    # The page asks this every few seconds, so read only the run itself.
    record = await db.scalar(
        select(AutopilotJob)
        .options(load_only(AutopilotJob.suite_run, AutopilotJob.stop_requested))
        .where(AutopilotJob.job_id == job_id, AutopilotJob.owner_id == owner_id)
    )
    if record is None:
        await _require_owned_job(_service(settings), job_id, user, owner_id=owner_id)
    run = _suite_run_state(record)
    if run and run.status == "running" and run.activity == "discovery":
        left, is_limit = _explore_seconds_left(run.run_id)
        return run.model_copy(update={"seconds_left": left, "seconds_left_is_limit": is_limit})
    if run and run.status == "running":
        return run.model_copy(update={
            "cases_checked": max(run.completed_cases, _SUITE_CASES_CHECKED.get(run.run_id, 0)),
            "total_cases": _SUITE_CASES_TOTAL.get(run.run_id) or run.completed_cases + run.remaining_cases,
            "waiting_cases": _SUITE_CASES_WAITING.get(run.run_id, 0),
            "resting": _SUITE_RESTING.get(run.run_id, False),
            "seconds_left": _suite_seconds_left(run.run_id),
        })
    return run


async def _confirmable_target(
    db: AsyncSession, job_id: str, user: User,
) -> tuple[AutopilotJob, str, Optional[str]]:
    record = await _job_record(db, job_id, user.id)
    if record is None:
        raise HTTPException(status_code=404, detail="Autopilot job not found")
    if record.project_id is None:
        raise HTTPException(status_code=409, detail="Save this analysis in a project first.")
    return record, *target_identity(record)


@router.get("/{job_id}/test-system", response_model=TestSystemStatus)
async def get_test_system_status(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Whether full transactions may run on this app or website."""
    record, kind, identity = await _confirmable_target(db, job_id, user)
    saved = await find_confirmation(db, record.project_id, kind, identity)
    by_server = settings.full_uat_target_is_allowed(kind, identity, identity)
    return TestSystemStatus(
        target_kind=kind, identity=identity, confirmed=by_server or saved is not None, set_by_server=by_server,
        confirmed_at=saved.created_at.isoformat() if saved else None,
    )


@router.put("/{job_id}/test-system", response_model=TestSystemStatus)
async def confirm_test_system(
    job_id: str,
    payload: TestSystemConfirmation,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Record or withdraw the owner's word that this exact target holds no real customers or money."""
    record, kind, identity = await _confirmable_target(db, job_id, user)
    if identity is None or payload.identity.strip().casefold() != identity:
        raise HTTPException(status_code=409, detail="The app or website changed. Refresh the page and check its name again.")
    saved = await find_confirmation(db, record.project_id, kind, identity)
    if payload.confirmed and saved is None:
        db.add(ConfirmedTestTarget(
            project_id=record.project_id, target_key=f"{kind}:{identity}", confirmed_by_id=user.id,
        ))
    elif not payload.confirmed and saved is not None:
        await db.delete(saved)
    try:
        await db.commit()
    except IntegrityError:
        # A second tab saved the same confirmation.
        await db.rollback()
    return await get_test_system_status(job_id, user, settings, db)


@router.post("/{job_id}/stop", response_model=AutopilotActivityStatus)
async def stop_autopilot_run(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    run_id: Optional[UUID] = None,
):
    record = await db.scalar(
        select(AutopilotJob).where(
            AutopilotJob.job_id == job_id, AutopilotJob.owner_id == user.id,
        ).with_for_update()
    )
    if record is None:
        raise HTTPException(status_code=404, detail="Autopilot run not found.")
    now = datetime.now(timezone.utc)
    activity = _workspace_activity(record, now)
    if activity and activity.run_id != (str(run_id) if run_id else None):
        raise HTTPException(status_code=409, detail="The active run changed. Check its current status before stopping it.")
    if activity and activity.state in {"stopping", "stopped"}:
        return activity
    if not activity or activity.state not in {"queued", "analyzing", "discovering", "running"}:
        raise HTTPException(status_code=409, detail="This Autopilot run has already finished or is waiting for input.")

    record.stop_requested = True
    state = "stopping"
    run = _suite_run_state(record)
    if activity.state == "queued":
        state = "stopped"
        if run and run.status == "queued":
            record.suite_run = run.model_copy(update={
                "status": "stopped", "updated_at": now.isoformat(),
            }).model_dump(mode="json")
            await save_suite_iteration(db, job_id, run.run_id, "stopped")
        else:
            record.status = "stopped"
            record.stage = "stopped"
    await db.commit()
    return activity.model_copy(update={"state": state})


@router.get("/{job_id}/suite", response_model=AutopilotSuiteResult | None)
async def get_autopilot_suite(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Restore the latest durable safe-suite result for this build."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    record = await _safe_job_record(db, job_id, user.id)
    if record is None or record.suite_execution is None:
        return None
    try:
        result = AutopilotSuiteResult.model_validate(record.suite_execution)
        if result.run_id is None:
            # The migration uses the saved report's database ID for its legacy suite.
            result = result.model_copy(update={"run_id": str(record.id)})
        return _strip_suite_evidence_paths(result)
    except ValueError:
        return None


@router.get("/{job_id}/suite/history", response_model=AutopilotSuiteHistory)
async def get_autopilot_suite_history(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    case_id: str | None = Query(default=None, min_length=1, max_length=200),
):
    owner_id = user.id
    await _require_owned_job(_service(settings), job_id, user, owner_id=owner_id)
    record = await _safe_job_record(db, job_id, owner_id)
    if record is None:
        return AutopilotSuiteHistory()
    history = await list_suite_iterations(db, record, limit=limit, offset=offset, case_id=case_id)
    current = _suite_run_state(record)
    for iteration in history.iterations:
        if iteration.case_result is not None:
            iteration.case_result = _strip_suite_case_evidence_paths(iteration.case_result)
        if current and current.status == "failed" and iteration.run_id == current.run_id and iteration.status in {"queued", "running"}:
            iteration.status = "failed"
            iteration.error = current.error
    return history


@router.get("/{job_id}/suite/history/{run_id}", response_model=AutopilotSuiteResult | None)
async def get_autopilot_suite_iteration(
    job_id: str,
    run_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    owner_id = user.id
    await _require_owned_job(_service(settings), job_id, user, owner_id=owner_id)
    record = await _safe_job_record(db, job_id, owner_id)
    iteration = await get_suite_iteration(db, record, str(run_id)) if record is not None else None
    if iteration is None:
        raise HTTPException(status_code=404, detail="Autopilot run not found.")
    if iteration.result is None:
        return None
    return _strip_suite_evidence_paths(
        AutopilotSuiteResult.model_validate({**iteration.result, "run_id": iteration.run_id}),
    )


def _suite_defect_evidence(test: dict) -> list[dict]:
    """Normalize opaque evidence references for a defect attachment list."""
    evidence = test.get("evidence") if isinstance(test, dict) else None
    if not isinstance(evidence, dict):
        return []
    raw_assets = evidence.get("evidence_assets")
    if not isinstance(raw_assets, list):
        return []
    assets: list[dict] = []
    seen: set[str] = set()
    for raw in raw_assets:
        if not isinstance(raw, dict) or not raw.get("asset_id"):
            continue
        try:
            asset_id = UUID(str(raw["asset_id"]))
        except (TypeError, ValueError):
            continue
        normalized_id = str(asset_id)
        if normalized_id in seen:
            continue
        seen.add(normalized_id)
        kind = str(raw.get("kind") or "other")
        if kind not in {"screenshot", "page_source", "video", "other"}:
            kind = "other"
        assets.append(
            {
                "asset_id": normalized_id,
                "kind": kind,
                "filename": str(raw.get("filename") or f"evidence-{normalized_id}")[:255],
            }
        )
    return assets[:20]


def _autopilot_execution_snapshot(
    suite: dict,
    test: dict,
    smoke_history: list[AutopilotExecution],
) -> dict:
    """Build a bounded, secret-free snapshot for issue triage and Jira."""
    snapshot = {
        "source": "autopilot_suite",
        "suite_status": suite.get("status"),
        "suite_started_at": suite.get("started_at"),
        "suite_finished_at": suite.get("finished_at"),
        "suite_duration_seconds": suite.get("duration_seconds"),
        "provider": suite.get("provider"),
        "device_name": suite.get("device_name"),
        "target_kind": suite.get("target_kind"),
        "target_url": safe_target_reference(suite.get("target_url")),
        "test_id": test.get("test_id"),
        "test_title": secret_safe_text(test.get("title"), 500),
        "test_bucket": test.get("bucket"),
        "test_status": test.get("status"),
        "duration_seconds": test.get("duration_seconds"),
        "error": secret_safe_text(test.get("error"), 1200) or None,
        "smoke_history": [
            {
                "execution_id": str(item.id),
                "status": item.status,
                "provider": item.provider,
                "device_name": item.device_name,
                "platform_version": item.platform_version,
                "started_at": item.started_at.isoformat() if item.started_at else None,
                "finished_at": item.finished_at.isoformat() if item.finished_at else None,
                "duration_seconds": item.duration_seconds,
                "error": secret_safe_text(item.error, 1200) or None,
                "screenshot_asset_id": str(item.screenshot_asset_id) if item.screenshot_asset_id else None,
                "page_source_asset_id": str(item.page_source_asset_id) if item.page_source_asset_id else None,
            }
            for item in smoke_history[:20]
        ],
    }
    # Never persist worker-local paths, raw evidence bytes, or any checkpoint
    # input values in a defect snapshot.
    return snapshot


@router.get("/{job_id}/defects", response_model=list[DefectOut])
async def list_autopilot_defects(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """List evidence-linked defects logged from this Autopilot report tab."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    record = await _safe_job_record(db, job_id, user.id)
    if record is None:
        return []
    return list(
        (
            await db.scalars(
                select(Defect)
                .where(
                    Defect.autopilot_job_id == record.id,
                    Defect.logged_by_id == user.id,
                )
                .order_by(Defect.created_at.desc())
                .limit(100)
            )
        ).all()
    )


@router.post("/{job_id}/defects", response_model=DefectOut, status_code=status.HTTP_201_CREATED)
async def create_autopilot_defect(
    job_id: str,
    payload: AutopilotDefectCreate,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Create a local defect from a failed safe-suite case.

    The API derives execution history and evidence references from the durable
    suite instead of trusting client-supplied attachment IDs.  Selecting Jira
    only changes the integration status to a draft boundary; it never performs
    an unsolicited external write.
    """
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    record = await _safe_job_record(db, job_id, user.id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Report storage is temporarily unavailable; retry defect logging after storage recovers.",
        )
    suite = record.suite_execution if isinstance(record.suite_execution, dict) else None
    if suite is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Run the Autopilot safe suite before logging a defect.")
    tests = suite.get("tests") if isinstance(suite.get("tests"), list) else []
    test = next((item for item in tests if isinstance(item, dict) and str(item.get("test_id")) == payload.test_id), None)
    if test is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Autopilot test result not found in this report.")
    if str(test.get("status")) != "failed":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Defects can only be logged from failed Autopilot test results.")
    # Treat one failed case in one report tab as one defect.  This keeps a
    # double-click/retry from creating duplicate tracker drafts while still
    # allowing the same test ID in a later report tab to be logged separately.
    existing = await db.scalar(
        select(Defect)
        .where(
            Defect.autopilot_job_id == record.id,
            Defect.autopilot_test_id == payload.test_id,
            Defect.logged_by_id == user.id,
            # A case that fails again after its defect was closed is a new defect.
            Defect.status.in_([DefectStatus.OPEN, DefectStatus.IN_PROGRESS]),
        )
        .order_by(Defect.created_at.desc())
    )
    if existing is not None:
        return existing

    evidence_assets = _suite_defect_evidence(test)
    smoke_history = list(
        (
            await db.scalars(
                select(AutopilotExecution)
                .where(
                    AutopilotExecution.autopilot_job_id == record.id,
                    AutopilotExecution.owner_id == user.id,
                )
                .order_by(AutopilotExecution.created_at.desc())
                .limit(20)
            )
        ).all()
    )
    title = secret_safe_text(payload.title or str(test.get("title") or payload.test_id), 500)
    error = secret_safe_text(test.get("error") or "No failure message was returned by the safe-suite runner.", 1200)
    description = secret_safe_text(payload.description or (
        f"Observed failure in Autopilot test {payload.test_id}: {error}\n\n"
        f"Bucket: {test.get('bucket') or 'unspecified'}\n"
        f"Target: {suite.get('target_kind') or job.get('target_kind') or 'unknown'}\n"
        f"Provider: {suite.get('provider') or 'unknown'}\n"
        f"Evidence assets attached: {len(evidence_assets)}."
    ), 10000)
    sequence = (await db.scalar(select(func.count(Defect.id)))) or 0
    integration_status = "pending_configuration" if payload.integration_provider == "jira" else "local"
    defect = Defect(
        autopilot_job_id=record.id,
        autopilot_test_id=payload.test_id,
        source="autopilot_suite",
        test_title=str(test.get("title") or payload.test_id)[:500],
        test_bucket=str(test.get("bucket") or "")[:40] or None,
        target_kind=str(suite.get("target_kind") or job.get("target_kind") or "")[:20] or None,
        provider=str(suite.get("provider") or "")[:30] or None,
        defect_key=f"QTX-{sequence + 1:05d}",
        title=title,
        description=description,
        severity=payload.severity,
        status=DefectStatus.OPEN,
        logged_by_id=user.id,
        evidence_assets=evidence_assets,
        execution_snapshot=_autopilot_execution_snapshot(suite, test, smoke_history),
        integration_provider=payload.integration_provider,
        integration_status=integration_status,
    )
    db.add(defect)
    await db.commit()
    await db.refresh(defect)
    logger.info(
        "Autopilot defect logged job_id=%s test_id=%s defect_key=%s evidence=%d integration=%s",
        job_id,
        payload.test_id,
        defect.defect_key,
        len(evidence_assets),
        payload.integration_provider,
    )
    return defect


async def _execution_records_for_job(
    job_id: str,
    user: User,
    settings: Settings,
    db: AsyncSession,
) -> list[AutopilotExecutionRecord]:
    """Load durable execution history with a same-instance fallback."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    job_record = await _safe_job_record(db, job_id, user.id)
    records: list[AutopilotExecutionRecord] = []
    if job_record is not None:
        try:
            rows = await db.scalars(
                select(AutopilotExecution)
                .where(
                    AutopilotExecution.autopilot_job_id == job_record.id,
                    AutopilotExecution.owner_id == user.id,
                )
                .order_by(AutopilotExecution.created_at.desc())
                .limit(50)
            )
            records = [_execution_record_from_db(row, job_id) for row in rows.all()]
        except Exception as exc:  # pragma: no cover - fallback for a degraded DB
            await db.rollback()
            logger.warning("Autopilot execution history read skipped: %s", exc)
    if records:
        return records
    fallback = await service.list_execution_files(job_id)
    for payload in fallback:
        record = _execution_record_from_file(payload, job_id)
        if record is not None:
            records.append(record)
    return records


@router.get("/{job_id}/executions", response_model=list[AutopilotExecutionRecord])
async def list_autopilot_executions(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Return durable smoke history, newest first."""
    return await _execution_records_for_job(job_id, user, settings, db)


@router.get("/{job_id}/report", response_model=AutopilotTestAuditReport)
async def get_autopilot_report(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Build an executive Test and Audit Report from the latest evidence."""
    service = _service(settings)
    # Prefer the owner's durable row for the report. Loading a manifest and
    # then loading analysis separately creates two extra database checkouts
    # during the page's parallel report/plan/discovery requests.
    record = await _safe_job_record(db, job_id, user.id)
    if record is not None:
        job = {"context": str(record.context or "")}
    else:
        job = await _require_owned_job(service, job_id, user)

    try:
        if record is not None and record.analysis is not None:
            analysis = AutopilotAnalysis.model_validate(record.analysis)
        else:
            analysis = await service.load_analysis(job_id)
    except FileNotFoundError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Autopilot analysis is not complete")

    discovery = await _sanitize_discovery_assets(db, user, record, _record_discovery(record, job))
    suite = None
    latest_suite = None
    if record is not None and record.suite_execution is not None:
        try:
            latest_suite = AutopilotSuiteResult.model_validate(record.suite_execution)
            suite = await latest_case_outcomes(db, latest_suite, {test.id for test in analysis.tests})
        except ValueError:
            suite = None
    run = _suite_run_state(record)
    activity = _workspace_activity(record, datetime.now(timezone.utc)) if record is not None else None
    stopped = bool(getattr(record, "stop_requested", False))
    setup = _record_setup(record, job_id, analysis, discovery)
    new_discovery = False
    if discovery and latest_suite:
        try:
            new_discovery = _parse_iso_datetime(discovery.last_attempt_at or discovery.finished_at) > _parse_iso_datetime(latest_suite.finished_at)
        except (AttributeError, TypeError, ValueError):
            pass
    executions = await _execution_records_for_job(job_id, user, settings, db)
    defect_count: int | None = None
    if record is not None:
        try:
            defect_count = int(
                await db.scalar(
                    select(func.count(Defect.id)).where(
                        Defect.autopilot_job_id == record.id,
                        Defect.logged_by_id == user.id,
                    )
                )
                or 0
            )
        except Exception as exc:  # pragma: no cover - migration/degraded DB fallback
            await db.rollback()
            logger.warning("Autopilot defect count unavailable job_id=%s: %s", job_id, exc)
    pending_reason = None
    if activity and activity.state in {"queued", "analyzing", "discovering", "running", "stopping"}:
        pending_reason = "The release decision is pending until this run concludes."
    elif (
        (activity and activity.state == "waiting_for_input")
        or (run and run.status == "waiting_for_input")
        or (discovery and not discovery.authenticated_surface_observed and any(
            item.category == "credential" for item in discovery.input_requests
        ))
    ):
        pending_reason = "The release decision is pending while the run needs input to continue."
    elif (
        stopped
        or new_discovery
        or (run and run.status in {"stopped", "failed"})
        or (latest_suite and latest_suite.remaining_count > 0)
    ):
        pending_reason = "The release decision is pending until the unfinished execution is completed."
    report = build_test_audit_report(
        analysis,
        str(job.get("context", "")),
        discovery=discovery,
        suite=suite,
        executions=executions,
        defect_count=defect_count,
        pending_reason=pending_reason,
    )
    return report.model_copy(update={"business_findings": build_business_findings(
        analysis, discovery, suite, setup.business_answers,
        AutopilotPrototypeService._redact_context, report.evidence_assets,
    )})


@router.put("/{job_id}/findings/{finding_id}", response_model=AutopilotBusinessAnswer)
async def save_autopilot_business_answer(
    job_id: str,
    finding_id: str,
    payload: AutopilotBusinessAnswerRequest,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    record = await _safe_job_record(db, job_id, user.id)
    _ensure_runtime_operation_available(job, record, "save a business answer")
    if record is None:
        raise HTTPException(status_code=503, detail="Business feedback storage is temporarily unavailable.")
    report = await get_autopilot_report(job_id, user, settings, db)
    finding = next((item for item in report.business_findings if item.id == finding_id), None)
    if finding is None:
        raise HTTPException(status_code=404, detail="The finding was not found in this report.")
    expected = AutopilotPrototypeService._redact_context(payload.expected_behavior).strip()
    if not expected:
        raise HTTPException(status_code=400, detail="Describe the expected behavior.")
    answer = AutopilotBusinessAnswer(
        finding_id=finding.id, title=finding.title, case_id=finding.case_id, case_title=finding.case_title,
        expected_behavior=expected[:1500],
        visible_text=AutopilotPrototypeService._redact_context(payload.visible_text).strip()[:240],
        saved_at=datetime.now(timezone.utc).isoformat(),
    )
    locked = await db.scalar(
        select(AutopilotJob).where(AutopilotJob.job_id == job_id, AutopilotJob.owner_id == user.id)
        .execution_options(populate_existing=True).with_for_update()
    )
    if locked is None:
        raise HTTPException(status_code=404, detail="Autopilot job not found")
    profile = dict(locked.setup_profile or {})
    answers = [item for item in profile.get("business_answers", []) if item.get("finding_id") != finding_id]
    profile["business_answers"] = [*answers, answer.model_dump(mode="json")]
    locked.setup_profile = profile
    await db.commit()
    await service.update_job(job_id, setup_profile=profile)
    return answer


async def _remove_local_report_data(
    service: AutopilotPrototypeService,
    job_id: str,
    job: dict,
    *,
    preserve_source: bool,
) -> tuple[bool, bool]:
    """Remove report derivatives without escaping the Autopilot storage root.

    Repository-backed APK/IPA files are disposable materializations, so their
    per-job copy can be removed.  A legacy/degraded job without a repository
    asset keeps its source file while its manifest, analysis and execution
    derivatives are removed.
    """
    try:
        job_dir = service._job_dir(job_id).resolve()
        root = service.root.resolve()
        if job_dir.parent != root or not job_dir.exists():
            return False, False

        source_name = Path(str(job.get("apk_path") or job.get("filename") or "")).name
        if not preserve_source:
            await asyncio.to_thread(shutil.rmtree, job_dir)
            return True, False

        source_preserved = False
        for child in await asyncio.to_thread(lambda: list(job_dir.iterdir())):
            # Keep only the legacy source artifact.  Everything else is report
            # state or generated evidence and is safe to remove.
            if child.is_file() and source_name and child.name == source_name:
                source_preserved = True
                continue
            try:
                if child.is_dir():
                    await asyncio.to_thread(shutil.rmtree, child)
                else:
                    await asyncio.to_thread(child.unlink)
            except OSError:
                logger.warning("Could not remove local Autopilot report path %s", child, exc_info=True)
        try:
            await asyncio.to_thread(job_dir.rmdir)
        except OSError:
            # The source artifact intentionally keeps the directory alive.
            pass
        return True, source_preserved
    except (FileNotFoundError, OSError, ValueError) as exc:
        logger.warning("Local Autopilot report cleanup skipped job_id=%s: %s", job_id, exc)
        return False, False


def _uuid_values(values: object) -> set[UUID]:
    """Extract UUID-shaped repository references from report metadata."""
    if values is None:
        return set()
    if isinstance(values, (list, tuple, set)):
        candidates = values
    else:
        candidates = [values]
    result: set[UUID] = set()
    for value in candidates:
        try:
            result.add(UUID(str(value)))
        except (TypeError, ValueError):
            continue
    return result


@router.delete("/{job_id}/report", response_model=AutopilotReportDeletionResult)
async def delete_autopilot_report(
    job_id: str,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Delete one Test & Audit Report while preserving repository uploads.

    This endpoint never calls the Upload Repository delete path.  Original
    APK/IPA, documents and captured evidence assets remain reusable; only the
    selected report's job, setup/checkpoint metadata, smoke history and local
    generated derivatives are removed.
    """
    service = _service(settings)
    try:
        job = await _require_owned_job(service, job_id, user)
    except HTTPException:
        raise

    record: AutopilotJob | None = None
    if service._durable_results_enabled:
        try:
            record = await _job_record(db, job_id, user.id)
        except Exception as exc:
            await db.rollback()
            logger.exception("Autopilot report deletion could not read durable job job_id=%s", job_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Report storage is temporarily unavailable; retry the delete after storage recovers.",
            ) from exc

    current_status = str(getattr(record, "status", None) or job.get("status") or "")
    if current_status in {"uploaded", "analyzing"}:
        # A live analysis can still write its manifest/row after a delete. Do
        # not race it; the UI can retry once the run reaches a terminal state.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This report is still running. Wait for analysis to finish before deleting it.",
        )

    preserved_upload_ids = _uuid_values(job.get("repository_asset_id"))
    preserved_upload_ids.update(_uuid_values(job.get("document_asset_ids")))
    execution_rows: list[AutopilotExecution] = []
    deleted = {"autopilot_inputs": 0, "autopilot_executions": 0, "autopilot_job": 0}
    preserved_shared_input_records = 0
    if record is not None:
        preserved_upload_ids.update(_uuid_values(record.repository_asset_id))
        try:
            execution_rows = list(
                (
                    await db.scalars(
                        select(AutopilotExecution).where(
                            AutopilotExecution.autopilot_job_id == record.id,
                            AutopilotExecution.owner_id == user.id,
                        )
                    )
                ).all()
            )
            for execution in execution_rows:
                preserved_upload_ids.update(
                    _uuid_values(
                        [
                            execution.repository_asset_id,
                            execution.screenshot_asset_id,
                            execution.page_source_asset_id,
                        ]
                    )
                )

            # Saved checkpoint values are surface-scoped so a second report
            # version can reuse them. Do not erase those encrypted records when
            # another non-superseded report for the same surface still exists.
            shared_surface_job = None
            if record.surface_key:
                project_scope = (
                    AutopilotJob.project_id == record.project_id
                    if record.project_id is not None
                    else AutopilotJob.project_id.is_(None)
                )
                shared_surface_job = await db.scalar(
                    select(AutopilotJob.id)
                    .where(
                        AutopilotJob.owner_id == user.id,
                        project_scope,
                        AutopilotJob.surface_key == record.surface_key,
                        AutopilotJob.id != record.id,
                        AutopilotJob.status != "superseded",
                    )
                    .limit(1)
                )
            if shared_surface_job is not None:
                input_rows = list(
                    (
                        await db.scalars(
                            select(AutopilotInputRecord.id).where(
                                AutopilotInputRecord.owner_id == user.id,
                                AutopilotInputRecord.job_id == job_id,
                            )
                        )
                    ).all()
                )
                preserved_shared_input_records = len(input_rows)
            else:
                input_result = await db.execute(
                    delete(AutopilotInputRecord).where(
                        AutopilotInputRecord.owner_id == user.id,
                        AutopilotInputRecord.job_id == job_id,
                    )
                )
                deleted["autopilot_inputs"] = max(0, int(input_result.rowcount or 0))
            if execution_rows:
                execution_result = await db.execute(
                    delete(AutopilotExecution).where(
                        AutopilotExecution.id.in_([item.id for item in execution_rows]),
                        AutopilotExecution.owner_id == user.id,
                    )
                )
                deleted["autopilot_executions"] = max(0, int(execution_result.rowcount or 0))
            job_result = await db.execute(
                delete(AutopilotJob).where(
                    AutopilotJob.id == record.id,
                    AutopilotJob.owner_id == user.id,
                )
            )
            deleted["autopilot_job"] = max(0, int(job_result.rowcount or 0))
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.exception("Autopilot report deletion failed job_id=%s", job_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The report could not be deleted because report storage is temporarily unavailable.",
            ) from exc

    preserve_source = not bool(job.get("repository_asset_id") or getattr(record, "repository_asset_id", None))
    local_removed, local_source_preserved = await _remove_local_report_data(
        service,
        job_id,
        job,
        preserve_source=preserve_source,
    )
    logger.info(
        "Autopilot report deleted job_id=%s owner_id=%s deleted=%s preserved_uploads=%d local_removed=%s",
        job_id,
        user.id,
        deleted,
        len(preserved_upload_ids),
        local_removed,
    )
    return AutopilotReportDeletionResult(
        job_id=job_id,
        deleted=deleted,
        preserved_upload_ids=sorted(preserved_upload_ids, key=str),
        preserved_shared_input_records=preserved_shared_input_records,
        local_report_data_removed=local_removed,
        local_source_preserved=local_source_preserved,
    )


@router.post("/{job_id}/smoke", response_model=AutopilotExecutionResult)
async def execute_autopilot_smoke(
    job_id: str,
    payload: AutopilotExecutionRequest,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Run safe smoke; re-materialize the stored APK if Render has restarted."""
    service = _service(settings)
    await _require_owned_job(service, job_id, user)
    return await _execute_and_persist(
        service=service,
        db=db,
        user=user,
        job_id=job_id,
        request=payload,
    )


@router.post(
    "/{job_id}/executions/{execution_id}/rerun",
    response_model=AutopilotExecutionResult,
)
async def rerun_autopilot_smoke(
    job_id: str,
    execution_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    """Repeat a previous smoke, routing mobile targets through BrowserStack."""
    service = _service(settings)
    job = await _require_owned_job(service, job_id, user)
    target_kind = str(job.get("target_kind") or "android")
    provider = _primary_execution_provider(target_kind)
    job_record = await _safe_job_record(db, job_id, user.id)
    stored = None
    if job_record is not None:
        try:
            stored = await db.scalar(
                select(AutopilotExecution).where(
                    AutopilotExecution.id == execution_id,
                    AutopilotExecution.autopilot_job_id == job_record.id,
                    AutopilotExecution.owner_id == user.id,
                )
            )
        except Exception as exc:  # pragma: no cover - migration/DB outage fallback
            try:
                await db.rollback()
            except Exception:
                pass
            logger.warning("Autopilot execution lookup skipped: %s", exc)

    if stored is not None:
        request = AutopilotExecutionRequest(
            target_kind=target_kind,
            target_url=str(job.get("target_url")) if job.get("target_url") else None,
            provider="local_runner" if stored.provider == "local_runner" else provider,
            local_runner_id=(stored.evidence or {}).get("local_runner_id") if stored.provider == "local_runner" else None,
            device_name=stored.device_name,
            platform_version=stored.platform_version,
            no_reset=stored.no_reset,
            auto_grant_permissions=stored.auto_grant_permissions,
        )
    else:
        # A same-instance run can still be rerun if the database is briefly
        # unavailable or the new table has not been migrated yet.
        fallback = await service.list_execution_files(job_id)
        fallback_record = next(
            (
                _execution_record_from_file(payload, job_id)
                for payload in fallback
                if str(payload.get("execution_id")) == str(execution_id)
            ),
            None,
        )
        if fallback_record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Autopilot execution not found")
        request = fallback_record.request.model_copy(
            update={"target_kind": target_kind, "provider": "local_runner" if fallback_record.request.local_runner_id else provider}
        )
    return await _execute_and_persist(
        service=service,
        db=db,
        user=user,
        job_id=job_id,
        request=request,
    )
