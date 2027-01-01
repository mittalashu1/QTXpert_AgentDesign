"""Web and mobile execution, reporting, and embedded defect logging."""
import asyncio
import ipaddress
import logging
import tempfile
import socket
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urljoin, urlparse
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload

from app.api.deps.auth_deps import get_current_user
from app.api.routes.autopilot import _ACTIVE_SUITE_STATUSES, _suite_run_state, _workspace_activity
from app.config import Settings, get_settings
from app.database.models.autopilot_execution import AutopilotExecution
from app.database.models.autopilot_job import AutopilotJob, job_list_options
from app.database.models.execution import Defect, DefectStatus, ExecutionResult, ExecutionRun, ExecutionStatus, ResultStatus, in_plan_order
from app.database.models.local_runner import LocalDeviceRunner, LocalRunnerJob
from app.database.models.generation_run import GenerationRun
from app.database.models.project import Project
from app.database.models.requirement import Requirement
from app.database.models.test_case import TestCase
from app.database.models.user import User
from app.database.session import AsyncSessionLocal, get_db_session
from app.schemas.autopilot import AutopilotExecutionRequest
from app.schemas.authored_execution import SignedLedgerEvidence
from app.schemas.execution import (
    AutopilotDashboardSummary,
    DashboardRun,
    DashboardSummary,
    DefectCreate,
    DefectOut,
    DefectUpdate,
    ExecutionCreate,
    ExecutionResultOut,
    ExecutionRunOut,
    ProjectDefectOut,
)
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_suite_history import recent_project_runs
from app.services.appium_compat import validate_target_surface
from app.services.authored_execution import (
    authored_url, native_text_visible, origin_of, prepare_authored_cases, record_ui_outcome, verified_ledger_outcome,
)
from app.services.browserstack_errors import upload_error_message
from app.services.autopilot_input_store import AutopilotInputStoreError
from app.services.jira_connection import JiraError, account_from, create_issue, jira_connection
from app.services.defect_logging import safe_target_reference, secret_safe_text
from app.services.execution_recovery import close_interrupted_executions, execution_heartbeat
from app.services.upload_repository import UploadRepositoryService

router = APIRouter(tags=["execution"])
logger = logging.getLogger(__name__)

_ACTIVE_STATES = frozenset({"analyzing", "discovering", "queued", "running", "stopping"})


async def _owned_project(db: AsyncSession, project_id: UUID, user_id: UUID) -> Project:
    project = await db.scalar(select(Project).where(Project.id == project_id, Project.owner_id == user_id))
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    return project


def _validated_target(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Execution target must be an HTTP(S) URL")
    if parsed.hostname.lower() == "localhost":
        raise ValueError("Local execution targets are disabled")
    try:
        found = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"The address {parsed.hostname} could not be found. Check the target URL.") from exc
    for item in found:
        address = ipaddress.ip_address(item[4][0])
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
            raise ValueError("Private-network execution targets are disabled")
    return value


def _int_or_zero(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _validate_autopilot_case_scope(
    cases: list[TestCase],
    *,
    target_kind: str,
    app_asset_id: UUID | None,
) -> None:
    """Prevent one execution from mixing Autopilot surfaces.

    Autopilot cases are copied into the shared Test Design library so they can
    be reused by the normal execution module.  Their bounded metadata carries
    the profile/target/build scope; validate it at the final execution gate
    instead of allowing a project-wide case query to combine InvestNation,
    Flipkart or a different mobile release into one run.
    """

    scoped = [
        case.test_data
        for case in cases
        if isinstance(case.test_data, dict) and case.test_data.get("autopilot_job_id")
    ]
    if not scoped:
        return
    surface_keys = {
        str(item.get("autopilot_surface_key") or "")
        for item in scoped
        if item.get("autopilot_surface_key")
    }
    if len(surface_keys) > 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Autopilot cases from different profiles, targets or builds cannot share one execution run.",
        )
    normalized_target = str(target_kind or "web").lower()
    mismatched_target = next(
        (
            item
            for item in scoped
            if item.get("autopilot_target_kind")
            and str(item.get("autopilot_target_kind")).lower() != normalized_target
        ),
        None,
    )
    if mismatched_target is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The selected Autopilot cases belong to a different application target.",
        )
    if app_asset_id is not None:
        expected_asset = str(app_asset_id)
        mismatched_asset = next(
            (
                item
                for item in scoped
                if item.get("autopilot_repository_asset_id")
                and str(item.get("autopilot_repository_asset_id")) != expected_asset
            ),
            None,
        )
        if mismatched_asset is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The selected Autopilot cases belong to a different APK/IPA build.",
            )


def _parse_activity_datetime(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _autopilot_dashboard_summary(
    jobs: list[AutopilotJob],
    executions: list[AutopilotExecution],
    active_jobs: int = 0,
) -> AutopilotDashboardSummary:
    """Summarize active Autopilot report tabs without double-counting Test Design.

    Autopilot keeps its own report-tab and safe-suite lineage.  The dashboard
    therefore presents these counters as a separate activity stream instead of
    copying JSON plans into the legacy TestCase/ExecutionRun tables.
    """

    waiting_statuses = {"waiting_for_input"}
    generated = suite_runs = selected = executed = passed = failed = blocked = deferred = skipped = 0
    timestamps: list[datetime] = []

    for job in jobs:
        analysis = job.analysis if isinstance(job.analysis, dict) else {}
        tests = analysis.get("tests") if isinstance(analysis.get("tests"), list) else []
        generated += len(tests)

        suite = job.suite_execution if isinstance(job.suite_execution, dict) else None
        if suite is None:
            continue
        suite_runs += 1
        suite_tests = suite.get("tests") if isinstance(suite.get("tests"), list) else []
        statuses = [str(item.get("status")) for item in suite_tests if isinstance(item, dict)]
        selected += _int_or_zero(suite.get("selected_count")) or len(suite_tests)
        executed += _int_or_zero(suite.get("executed_count")) or sum(status in {"passed", "failed"} for status in statuses)
        passed += _int_or_zero(suite.get("passed_count")) or statuses.count("passed")
        failed += _int_or_zero(suite.get("failed_count")) or statuses.count("failed")
        blocked += statuses.count("blocked")
        deferred += _int_or_zero(suite.get("deferred_count"))
        reported_skipped = _int_or_zero(suite.get("skipped_count"))
        # Older suite snapshots included blocked cases in skipped_count. Keep
        # the dashboard categories mutually exclusive when reading them.
        skipped += max(0, reported_skipped - statuses.count("blocked"))
        finished = _parse_activity_datetime(suite.get("finished_at"))
        if finished is not None:
            timestamps.append(finished)

    # Smoke executions are a separate, single-launch evidence stream. They
    # count as Autopilot activity but not as suite test cases.
    smoke_runs = len(executions)
    for execution in executions:
        finished = _parse_activity_datetime(getattr(execution, "finished_at", None))
        if finished is not None:
            timestamps.append(finished)

    return AutopilotDashboardSummary(
        report_tabs=len(jobs),
        active_jobs=active_jobs,
        waiting_for_input_jobs=sum(str(job.status or "") in waiting_statuses for job in jobs),
        generated_test_cases=generated,
        suite_runs=suite_runs,
        smoke_runs=smoke_runs,
        selected_tests=selected,
        executed_tests=executed,
        passed_tests=passed,
        failed_tests=failed,
        blocked_tests=blocked,
        deferred_tests=deferred,
        skipped_tests=skipped,
        last_run_at=max(timestamps) if timestamps else None,
    )


async def _load_autopilot_dashboard_summary(
    db: AsyncSession,
    user_id: UUID,
    project_id: UUID,
) -> AutopilotDashboardSummary:
    """Read project-owned Autopilot activity with a safe zero fallback."""

    try:
        jobs = list(
            (
                await db.scalars(
                    select(AutopilotJob).options(*job_list_options("analysis", "suite_execution")).where(
                        AutopilotJob.owner_id == user_id,
                        AutopilotJob.project_id == project_id,
                        AutopilotJob.status != "superseded",
                    )
                )
            ).all()
        )
    except Exception as exc:  # pragma: no cover - protects older/degraded deployments
        await db.rollback()
        logger.warning("Autopilot dashboard activity read skipped: %s", exc)
        return AutopilotDashboardSummary()

    executions: list[AutopilotExecution] = []
    job_ids = [job.id for job in jobs]
    if job_ids:
        try:
            executions = list(
                (
                    await db.scalars(
                        select(AutopilotExecution).where(
                            AutopilotExecution.owner_id == user_id,
                            AutopilotExecution.autopilot_job_id.in_(job_ids),
                        )
                    )
                ).all()
            )
        except Exception as exc:  # pragma: no cover - protects older/degraded deployments
            await db.rollback()
            logger.warning("Autopilot smoke activity read skipped: %s", exc)
    # A job stays "analyzed" while its run explores the app or tests it, so ask
    # for the activity that the header shows.
    now = datetime.now(timezone.utc)
    activities = [_workspace_activity(job, now) for job in jobs]
    active = sum(activity is not None and activity.state in _ACTIVE_STATES for activity in activities)
    return _autopilot_dashboard_summary(jobs, executions, active)


def _execution_dashboard_run(run: ExecutionRun) -> DashboardRun:
    total = max(run.total_tests or 0, len(run.results))
    passed, failed, blocked = run.passed_tests or 0, run.failed_tests or 0, run.blocked_tests or 0
    return DashboardRun(
        source="execution", run_id=str(run.id), name=run.name, status=getattr(run.status, "value", run.status),
        started_at=run.started_at or run.created_at, finished_at=run.completed_at,
        provider=run.provider, device_name=run.device_name,
        total=total, passed=passed, failed=failed, blocked=blocked,
        not_run=max(0, total - passed - failed - blocked),
    )


async def _load_recent_autopilot_runs(db: AsyncSession, user_id: UUID, project_id: UUID) -> list[DashboardRun]:
    try:
        runs = await recent_project_runs(db, user_id, project_id, limit=20)
        open_ids = {run.run_id: run.job_id for run in runs if run.status in _ACTIVE_SUITE_STATUSES}
        if not open_ids:
            return runs
        records = await db.scalars(
            select(AutopilotJob)
            .options(load_only(AutopilotJob.suite_run, AutopilotJob.stop_requested))
            .where(AutopilotJob.job_id.in_(open_ids.values()))
        )
        states = {state.run_id: state.status for state in map(_suite_run_state, records) if state}
    except Exception as exc:  # pragma: no cover - protects older/degraded deployments
        await db.rollback()
        logger.warning("Autopilot run history read skipped: %s", exc)
        return []
    # A run that was lost in a restart stays "running" in its history entry.
    return [
        run.model_copy(update={"status": states.get(run.run_id, "failed")}) if run.run_id in open_ids else run
        for run in runs
    ]


async def _validate_execution_target(
    db: AsyncSession,
    user: User,
    project_id: UUID,
    *,
    target_kind: str,
    provider: str,
    base_url: str | None,
    app_asset_id: UUID | None,
    device_name: str | None,
    platform_version: str | None,
    appium_url: str | None,
    appium_app: str | None,
    no_reset: bool,
    auto_grant_permissions: bool,
    settings: Settings,
    local_runner_id: UUID | None = None,
) -> dict:
    """Validate and normalize a web or mobile execution target.

    The browser never supplies provider credentials. BrowserStack secrets stay
    in Render environment variables, while custom Appium endpoints are
    validated and stored without embedded credentials.
    """
    if target_kind == "web":
        if provider != "playwright":
            raise HTTPException(status_code=400, detail="Web execution uses the Playwright provider.")
        if not base_url:
            raise HTTPException(status_code=400, detail="An HTTP(S) application target URL is required for web execution.")
        try:
            validated_url = _validated_target(base_url)
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "target_kind": "web",
            "provider": "playwright",
            "base_url": validated_url,
            "app_asset_id": None,
            "device_name": None,
            "platform_version": None,
            "appium_url": None,
            "appium_app": None,
            "target_metadata": {"target_kind": "web", "provider": "playwright"},
        }

    if target_kind not in {"android", "ios"}:
        raise HTTPException(status_code=400, detail="Target type must be web, android, or ios.")
    if provider not in {"browserstack", "appium", "local_runner"}:
        raise HTTPException(status_code=400, detail="Mobile execution uses BrowserStack, custom Appium, or a paired local runner.")
    if app_asset_id is None:
        raise HTTPException(status_code=400, detail="Select an APK or IPA from the project repository before running mobile tests.")
    asset = await UploadRepositoryService.get_owned(db, app_asset_id, user.id)
    if asset is None or asset.project_id != project_id:
        raise HTTPException(status_code=404, detail="The selected mobile app is not available in this project.")
    expected_extension = "apk" if target_kind == "android" else "ipa"
    # Older repository rows may not have had ``extension`` populated.  Keep
    # those assets reusable by deriving the type from the filename/category,
    # while still enforcing a strict APK-versus-IPA match.
    asset_extension = (asset.extension or Path(asset.filename).suffix.lstrip(".") or asset.category or "").lower()
    if asset_extension != expected_extension:
        raise HTTPException(status_code=400, detail=f"{target_kind.title()} execution requires a .{expected_extension} asset.")
    normalized_device = (device_name or "").strip()
    if not normalized_device:
        raise HTTPException(status_code=400, detail="A real-device or emulator name is required for mobile execution.")
    if provider == "browserstack" and not settings.browserstack_configured:
        raise HTTPException(
            status_code=409,
            detail="BrowserStack is not configured on the execution service. Add BROWSERSTACK_USERNAME and BROWSERSTACK_ACCESS_KEY or choose custom Appium.",
        )

    if provider == "local_runner":
        active_runners = (await db.scalars(
            select(LocalDeviceRunner).where(
                LocalDeviceRunner.owner_id == user.id,
                LocalDeviceRunner.status == "active",
            )
        )).all()
        runner_online_after = datetime.now(timezone.utc) - timedelta(seconds=75)
        capable = [
            runner for runner in active_runners
            if target_kind in (runner.capabilities or {}).get("platforms", [])
            and runner.last_seen_at is not None
            and runner.last_seen_at >= runner_online_after
            and (
                local_runner_id is None or (
                    runner.id == local_runner_id and normalized_device in (runner.capabilities or {}).get("devices", [])
                )
            )
        ]
        if not capable:
            raise HTTPException(
                status_code=409,
                detail=f"None of your laptops with this {target_kind} device is online. Connect the phone in Autopilot or Test Execution first.",
            )
        return {
            "target_kind": target_kind,
            "provider": "local_runner",
            "base_url": None,
            "app_asset_id": asset.id,
            "device_name": normalized_device,
            "platform_version": (platform_version or "").strip() or None,
            "appium_url": None,
            "appium_app": None,
            "target_metadata": {
                "target_kind": target_kind,
                "provider": "local_runner",
                "asset_filename": asset.filename,
                "asset_sha256": asset.sha256,
                "device_name": normalized_device,
                "platform_version": (platform_version or "").strip() or None,
                "no_reset": bool(no_reset),
                "auto_grant_permissions": bool(auto_grant_permissions),
                "selected_runner_id": str(local_runner_id) if local_runner_id else None,
            },
        }

    normalized_appium_url: str | None = None
    if provider == "appium":
        try:
            normalized_appium_url = AutopilotPrototypeService(settings).resolve_appium_url(
                AutopilotExecutionRequest(provider="appium", appium_url=appium_url, device_name=normalized_device)
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # A hosted Appium server cannot read a path on this Render container.
        # Require a remote app reference unless the endpoint is local to the
        # same process (local development keeps the convenient file path).
        parsed_endpoint = urlparse(normalized_appium_url)
        local_endpoint = parsed_endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
        if settings.APP_ENV != "local" and not local_endpoint and not (appium_app or "").strip():
            raise HTTPException(
                status_code=400,
                detail="Hosted custom Appium requires a reachable endpoint and a remote app reference; the Render filesystem is not visible to your device lab.",
            )
        if appium_app and (urlparse(appium_app).username or urlparse(appium_app).password):
            raise HTTPException(status_code=400, detail="Do not embed credentials in the remote app reference.")

    return {
        "target_kind": target_kind,
        "provider": provider,
        "base_url": None,
        "app_asset_id": asset.id,
        "device_name": normalized_device,
        "platform_version": (platform_version or "").strip() or None,
        "appium_url": normalized_appium_url,
        "appium_app": (appium_app or "").strip() or None,
        "target_metadata": {
            "target_kind": target_kind,
            "provider": provider,
            "asset_filename": asset.filename,
            "asset_sha256": asset.sha256,
            "device_name": normalized_device,
            "platform_version": (platform_version or "").strip() or None,
            "no_reset": bool(no_reset),
            "auto_grant_permissions": bool(auto_grant_permissions),
        },
    }


def _parse_mobile_locator(value: str) -> tuple[str, str]:
    """Parse ``strategy :: value`` while keeping plain labels accessible."""
    raw = value.strip()
    if " :: " in raw:
        strategy, locator = raw.split(" :: ", 1)
        strategy = strategy.strip().lower()
        if strategy not in {"accessibility_id", "id", "xpath"}:
            raise ValueError("Mobile locator strategy must be accessibility_id, id, or xpath.")
        if not locator.strip():
            raise ValueError("Mobile locator value cannot be empty.")
        return strategy, locator.strip()
    if not raw:
        raise ValueError("Mobile locator value cannot be empty.")
    return "accessibility_id", raw


def _compile_mobile_steps(steps: list) -> list[tuple[str, str | None, str | None]]:
    """Compile the explicit, safe mobile execution DSL.

    Generated prose is blocked instead of guessed. A Design case can become
    executable after its steps are converted to this small Appium DSL.
    """
    compiled: list[tuple[str, str | None, str | None]] = []
    for raw in steps:
        step = str(raw).strip()
        lower = step.lower()
        if lower in {"launch", "launch app", "launch application", "open app", "start app", "install and launch application"}:
            continue
        if lower in {"back", "press back", "navigate back"}:
            compiled.append(("back", None, None))
            continue
        if lower.startswith("tap ") or lower.startswith("click "):
            prefix = "tap " if lower.startswith("tap ") else "click "
            strategy, locator = _parse_mobile_locator(step[len(prefix):])
            compiled.append(("tap", strategy, locator))
            continue
        if lower.startswith("fill ") and " :: " in step:
            parts = [part.strip() for part in step[5:].split(" :: ")]
            if len(parts) == 3 and parts[0].lower() in {"accessibility_id", "id", "xpath"}:
                locator_strategy, locator, value = parts
            elif len(parts) == 2:
                locator_strategy, locator, value = "accessibility_id", parts[0], parts[1]
            else:
                raise ValueError("Mobile fill syntax is fill <locator> :: <value> or fill <strategy> :: <locator> :: <value>.")
            if not locator or not value:
                raise ValueError("Mobile fill value cannot be empty.")
            compiled.append(("fill", locator_strategy, f"{locator} :: {value}"))
            continue
        if lower.startswith("assert-text "):
            expected = step[12:].strip()
            if not expected:
                raise ValueError("Mobile assert-text value cannot be empty.")
            compiled.append(("assert-text", None, expected))
            continue
        if lower.startswith("assert-visible "):
            strategy, locator = _parse_mobile_locator(step[15:])
            compiled.append(("assert-visible", strategy, locator))
            continue
        raise ValueError(
            f"Unsupported mobile automation step: {step!r}. Convert it to launch, tap/click, "
            "fill <strategy> :: <value>, assert-text, assert-visible, or back."
        )
    return compiled


async def _upload_mobile_app_to_browserstack(
    path: Path,
    *,
    sha256: str,
    settings: Settings,
) -> str:
    """Upload one repository asset to BrowserStack without exposing secrets."""
    if not settings.browserstack_configured:
        raise RuntimeError("BrowserStack credentials are not configured on the execution service.")
    timeout = httpx.Timeout(
        float(settings.AUTOPILOT_BROWSERSTACK_UPLOAD_TIMEOUT_SECONDS),
        connect=30.0,
    )
    custom_id = f"qtxpert-execution-{sha256[:24]}"
    async with httpx.AsyncClient(
        auth=(settings.BROWSERSTACK_USERNAME or "", settings.BROWSERSTACK_ACCESS_KEY or ""),
        timeout=timeout,
    ) as client:
        with path.open("rb") as handle:
            response = await client.post(
                settings.BROWSERSTACK_UPLOAD_URL,
                files={"file": (path.name, handle, "application/octet-stream")},
                data={"custom_id": custom_id},
            )
        if response.status_code >= 400:
            logger.warning("BrowserStack rejected execution app upload with HTTP %s", response.status_code)
            raise RuntimeError(upload_error_message(response.status_code, response.text))
        payload = response.json()
    app_url = payload.get("app_url")
    if not app_url:
        raise RuntimeError("BrowserStack app upload did not return an app_url")
    return str(app_url)


def _mobile_capabilities(
    *,
    target_kind: str,
    device_name: str,
    platform_version: str | None,
    app_reference: str,
    no_reset: bool,
    auto_grant_permissions: bool,
    browserstack_options: dict | None,
    install_timeout_ms: int,
    server_launch_timeout_ms: int,
    adb_exec_timeout_ms: int,
) -> tuple[object, dict]:
    """Build Appium options for Android, iOS, BrowserStack and local labs."""
    from appium.options.android import UiAutomator2Options

    platform_name = "iOS" if target_kind == "ios" else "Android"
    automation_name = "XCUITest" if target_kind == "ios" else "UiAutomator2"
    capabilities: dict = {
        "platformName": platform_name,
        "appium:automationName": automation_name,
        "appium:deviceName": device_name,
        "appium:app": app_reference,
        "appium:noReset": no_reset,
        "appium:newCommandTimeout": 180,
    }
    if platform_version:
        capabilities["appium:platformVersion"] = platform_version
    if target_kind == "android":
        capabilities.update(
            {
                "appium:autoGrantPermissions": auto_grant_permissions,
                "appium:androidInstallTimeout": install_timeout_ms,
                "appium:uiautomator2ServerInstallTimeout": install_timeout_ms,
                "appium:uiautomator2ServerLaunchTimeout": server_launch_timeout_ms,
                "appium:adbExecTimeout": adb_exec_timeout_ms,
                "appium:appWaitDuration": adb_exec_timeout_ms,
            }
        )
        options = UiAutomator2Options().load_capabilities(capabilities)
    else:
        from appium.options.ios import XCUITestOptions

        capabilities["appium:wdaLaunchTimeout"] = server_launch_timeout_ms
        capabilities["appium:wdaConnectionTimeout"] = adb_exec_timeout_ms
        options = XCUITestOptions().load_capabilities(capabilities)
    if browserstack_options:
        capabilities["bstack:options"] = browserstack_options
        options = options.load_capabilities(capabilities)
    return options, capabilities


def _mobile_session_metadata(driver: object) -> dict[str, str | None]:
    """Read optional app metadata without issuing vendor-specific commands.

    BrowserStack's Appium endpoint does not expose ``mobile: getCurrentPackage``
    (which is what Appium Python's ``current_package`` property invokes).  The
    property therefore turns an otherwise healthy session into a failed run.
    Capabilities are negotiated during session creation and are safe to read
    locally across BrowserStack, hosted Appium, and local Appium providers.
    """
    capabilities = getattr(driver, "capabilities", None)
    if not isinstance(capabilities, dict):
        capabilities = {}
    return {
        "current_package": (
            capabilities.get("appium:appPackage")
            or capabilities.get("appPackage")
            or capabilities.get("appPackageName")
        ),
        "current_activity": capabilities.get("appium:appActivity") or capabilities.get("appActivity"),
    }


def _execute_mobile_sync(
    appium_url: str,
    app_reference: str,
    *,
    target_kind: str,
    provider: str,
    device_name: str,
    platform_version: str | None,
    no_reset: bool,
    auto_grant_permissions: bool,
    browserstack_options: dict | None,
    cases: list[dict],
    screenshot_path: Path,
    source_path: Path,
    install_timeout_ms: int,
    server_launch_timeout_ms: int,
    adb_exec_timeout_ms: int,
) -> dict:
    """Run explicit Appium DSL cases and return serializable evidence."""
    from appium import webdriver
    from appium.webdriver.common.appiumby import AppiumBy
    from selenium.common.exceptions import NoSuchElementException
    from selenium.webdriver.support.ui import WebDriverWait

    options, _ = _mobile_capabilities(
        target_kind=target_kind,
        device_name=device_name,
        platform_version=platform_version,
        app_reference=app_reference,
        no_reset=no_reset,
        auto_grant_permissions=auto_grant_permissions,
        browserstack_options=browserstack_options,
        install_timeout_ms=install_timeout_ms,
        server_launch_timeout_ms=server_launch_timeout_ms,
        adb_exec_timeout_ms=adb_exec_timeout_ms,
    )
    driver = webdriver.Remote(appium_url, options=options)
    try:
        time.sleep(3)
        screenshot_path.parent.mkdir(parents=True, exist_ok=True)
        page_source = driver.page_source or ""
        if not any(case.get("uses_fixture") for case in cases):
            driver.get_screenshot_as_file(str(screenshot_path))
            source_path.write_text(page_source, encoding="utf-8")
        session_metadata = _mobile_session_metadata(driver)
        results: list[dict] = []
        locator_map = {
            "accessibility_id": AppiumBy.ACCESSIBILITY_ID,
            "id": AppiumBy.ID,
            "xpath": AppiumBy.XPATH,
        }
        for case in cases:
            started = time.perf_counter()
            status_value = "passed"
            error: str | None = None
            business_reference = None
            index, action = 0, "start case"
            evidence: dict = {
                "target_kind": target_kind,
                "provider": provider,
                "device_name": device_name,
                "platform_version": platform_version,
                "dsl_version": "mobile-1.0",
            }
            try:
                if case.get("ledger_identity"):
                    ready, _, _ = validate_target_surface(
                        driver, expected_package=case["ledger_identity"], page_source=driver.page_source or "",
                    )
                    if not ready:
                        raise ValueError("The allowlisted UAT app is outside the active device surface.")
                authored = case.get("authored_steps")
                compiled = [] if authored else _compile_mobile_steps(case.get("steps") or [])
                for index, step in enumerate(authored or [], 1):
                    action = step["action"]
                    if action == "back":
                        driver.back()
                        continue
                    if action == "assert_text":
                        WebDriverWait(driver, 10).until(
                            lambda session: native_text_visible(session.page_source, step["value"]),
                            "The expected mobile UI text was absent.",
                        )
                        continue
                    try:
                        element = driver.find_element(locator_map[step["strategy"]], step["locator"])
                    except NoSuchElementException:
                        if action == "capture_reference":
                            continue
                        raise
                    if action == "tap":
                        element.click()
                    elif action == "fill":
                        element.clear()
                        element.send_keys(step["value"])
                    elif action == "assert_visible" and not element.is_displayed():
                        raise AssertionError("The expected mobile control was hidden.")
                    elif action == "capture_reference":
                        business_reference = element.text if element.is_displayed() else None
                for action, strategy, value in compiled:
                    if action == "back":
                        driver.back()
                    elif action == "tap":
                        driver.find_element(locator_map[strategy or "accessibility_id"], value or "").click()
                    elif action == "fill":
                        locator, text_value = (value or "").split(" :: ", 1)
                        driver.find_element(locator_map[strategy or "accessibility_id"], locator).send_keys(text_value)
                    elif action == "assert-text":
                        if (value or "").lower() not in (driver.page_source or "").lower():
                            raise AssertionError(f"Expected mobile UI text {value!r} was not present")
                    elif action == "assert-visible":
                        driver.find_element(locator_map[strategy or "accessibility_id"], value or "")
                evidence.update(session_metadata)
            except ValueError as exc:
                status_value = "blocked"
                error = (
                    f"Authored mobile step {index} ({action}) could not run."
                    if case.get("uses_fixture") and index else str(exc)
                )
            except Exception as exc:  # Appium element/driver errors are product evidence.
                status_value = "failed"
                error = (
                    f"Authored mobile step {index} ({action}) failed with {type(exc).__name__}."
                    if case.get("uses_fixture") else str(exc)[:4000]
                )
            results.append(
                {
                    "id": str(case["id"]),
                    "status": status_value,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "error_message": error,
                    "evidence": evidence,
                    "business_reference": business_reference,
                }
            )
        return {
            "results": results,
            **session_metadata,
            "screenshot_path": str(screenshot_path) if screenshot_path.exists() else None,
            "page_source_path": str(source_path) if source_path.exists() else None,
        }
    finally:
        try:
            driver.quit()
        except Exception:
            logger.debug("Appium driver quit failed", exc_info=True)


async def _persist_execution_evidence(
    db: AsyncSession,
    run: ExecutionRun,
    settings: Settings,
    *,
    screenshot_path: Path | None,
    source_path: Path | None,
) -> dict[str, str]:
    """Persist mobile evidence as report-owned assets, hidden from Uploads."""
    persisted: dict[str, str] = {}
    for key, path, filename, content_type in (
        ("screenshot_asset_id", screenshot_path, f"execution-{run.id}-launch.png", "image/png"),
        ("page_source_asset_id", source_path, f"execution-{run.id}-page-source.xml", "application/xml"),
    ):
        if path is None or not path.is_file():
            continue
        try:
            asset = await UploadRepositoryService.create_from_path(
                db,
                path,
                run.requested_by_id,
                filename=filename,
                content_type=content_type,
                project_id=run.project_id,
                source_module="execution_report",
                category="execution_evidence",
                max_bytes=25 * 1024 * 1024,
                minimum_bytes=1,
                settings=settings,
            )
            persisted[key] = str(asset.id)
        except Exception:
            await db.rollback()
            logger.warning("Execution evidence persistence skipped for %s", path, exc_info=True)
    return persisted


async def _run_mobile_execution(run_id: UUID) -> None:
    """Execute a queued Android/iOS plan through BrowserStack or Appium."""
    settings = get_settings()
    async with AsyncSessionLocal() as db:
        run = await db.scalar(
            select(ExecutionRun)
            .options(
                selectinload(ExecutionRun.results).selectinload(ExecutionResult.test_case),
                selectinload(ExecutionRun.results).selectinload(ExecutionResult.execution_plan_case),
                selectinload(ExecutionRun.results).selectinload(ExecutionResult.defects),
                selectinload(ExecutionRun.execution_plan),
            )
            .where(ExecutionRun.id == run_id)
            .with_for_update(of=ExecutionRun)
        )
        if run is None or run.status != ExecutionStatus.QUEUED:
            return
        if run.provider == "local_runner":
            # Local execution is leased by the outbound runner API. Never let
            # the hosted process try to resolve a laptop-only Appium address.
            return
        run.status = ExecutionStatus.RUNNING
        run.started_at = datetime.now(timezone.utc)
        if run.execution_plan is not None:
            run.execution_plan.status = "running"
        await db.commit()
        workdir = Path(tempfile.mkdtemp(prefix="qtxpert-execution-"))
        screenshot_path = workdir / "launch.png"
        source_path = workdir / "page-source.xml"
        try:
            if run.app_asset_id is None:
                raise RuntimeError("The mobile execution has no APK/IPA asset reference.")
            app_path = workdir / ("application.ipa" if run.target_kind == "ios" else "application.apk")
            asset = await UploadRepositoryService.materialize(
                db,
                run.app_asset_id,
                run.requested_by_id,
                app_path,
                settings=settings,
            )
            app_reference = run.appium_app or str(app_path)
            browserstack_options = None
            appium_url = run.appium_url
            if run.provider == "browserstack":
                app_reference = await _upload_mobile_app_to_browserstack(
                    app_path,
                    sha256=asset.sha256,
                    settings=settings,
                )
                appium_url = settings.BROWSERSTACK_HUB_URL
                browserstack_options = {
                    "userName": settings.BROWSERSTACK_USERNAME,
                    "accessKey": settings.BROWSERSTACK_ACCESS_KEY,
                    "projectName": settings.BROWSERSTACK_PROJECT_NAME,
                    "buildName": f"QTXpert {run.target_kind.title()} execution",
                    "sessionName": run.name[:100],
                    "debug": True,
                    "networkLogs": True,
                }
            if not appium_url:
                raise RuntimeError("No Appium endpoint is available for this execution.")
            prepared = await prepare_authored_cases(
                db, settings, run, [result for result in run.results if result.status == ResultStatus.PENDING],
            )
            if any(case["uses_fixture"] for case in prepared.values()) and browserstack_options:
                # BrowserStack command/network recordings can include fixture values.
                browserstack_options.update({"debug": False, "networkLogs": False, "appiumLogs": False, "video": False})
            cases = [
                {
                    "id": str(result.id),
                    "steps": (
                        (result.execution_spec or {}).get("legacy_steps")
                        if result.execution_spec is not None
                        else (result.execution_plan_case or result.test_case).steps
                    ),
                    "ledger_identity": (result.execution_spec or {}).get("ledger_identity"),
                    **prepared.get(result.id, {}),
                }
                for result in in_plan_order(run.results)
                if result.status == ResultStatus.PENDING
            ]
            driver_result = await asyncio.wait_for(
                asyncio.to_thread(
                    _execute_mobile_sync,
                    appium_url,
                    app_reference,
                    target_kind=run.target_kind,
                    provider=run.provider,
                    device_name=run.device_name or "Configured device",
                    platform_version=run.platform_version,
                    no_reset=bool((run.target_metadata or {}).get("no_reset", False)),
                    auto_grant_permissions=bool((run.target_metadata or {}).get("auto_grant_permissions", True)),
                    browserstack_options=browserstack_options,
                    cases=cases,
                    screenshot_path=screenshot_path,
                    source_path=source_path,
                    install_timeout_ms=settings.AUTOPILOT_APPIUM_INSTALL_TIMEOUT_SECONDS * 1000,
                    server_launch_timeout_ms=settings.AUTOPILOT_APPIUM_SERVER_LAUNCH_TIMEOUT_SECONDS * 1000,
                    adb_exec_timeout_ms=settings.AUTOPILOT_APPIUM_ADB_EXEC_TIMEOUT_SECONDS * 1000,
                ),
                timeout=settings.AUTOPILOT_SMOKE_TIMEOUT_SECONDS,
            ) if cases else {}
            evidence_ids = await _persist_execution_evidence(
                db,
                run,
                settings,
                screenshot_path=screenshot_path,
                source_path=source_path,
            )
            result_map = {item["id"]: item for item in driver_result.get("results", [])}
            for result in run.results:
                update = result_map.get(str(result.id))
                if update is None:
                    continue
                result.status = ResultStatus(update["status"])
                result.duration_ms = update.get("duration_ms")
                result.error_message = update.get("error_message")
                result.evidence = {
                    **(update.get("evidence") or {}),
                    **evidence_ids,
                    "current_package": driver_result.get("current_package"),
                    "current_activity": driver_result.get("current_activity"),
                    # Keep the report auditable without copying credentials;
                    # the plan stores only non-secret setup references.
                    "input_references": dict((run.target_metadata or {}).get("input_references") or {}),
                }
                record_ui_outcome(result, update.get("business_reference"))
            run.target_metadata = {
                **(run.target_metadata or {}),
                "asset_filename": asset.filename,
                "asset_sha256": asset.sha256,
                "screenshot_asset_id": evidence_ids.get("screenshot_asset_id"),
                "page_source_asset_id": evidence_ids.get("page_source_asset_id"),
            }
            run.passed_tests = sum(item.status == ResultStatus.PASSED for item in run.results)
            run.failed_tests = sum(item.status == ResultStatus.FAILED for item in run.results)
            run.blocked_tests = sum(item.status == ResultStatus.BLOCKED for item in run.results)
            run.status = ExecutionStatus.COMPLETED
        except Exception as exc:
            run.status = ExecutionStatus.FAILED
            message = f"Mobile execution worker unavailable: {str(exc)[:2000]}"
            for result in run.results:
                if result.status == ResultStatus.PENDING:
                    result.status = ResultStatus.BLOCKED
                    result.error_message = message
                    result.evidence = {
                        "target_kind": run.target_kind,
                        "provider": run.provider,
                        "device_name": run.device_name,
                    }
            run.blocked_tests = sum(item.status == ResultStatus.BLOCKED for item in run.results)
            logger.warning("Mobile execution %s failed: %s", run_id, exc, exc_info=True)
        finally:
            run.completed_at = datetime.now(timezone.utc)
            if run.execution_plan is not None:
                run.execution_plan.status = "completed" if run.status == ExecutionStatus.COMPLETED else "failed"
            await db.commit()
            if run.status == ExecutionStatus.COMPLETED:
                logger.info(
                    "Mobile execution completed run_id=%s passed=%s failed=%s blocked=%s",
                    run_id,
                    run.passed_tests,
                    run.failed_tests,
                    run.blocked_tests,
                )
            try:
                import shutil

                shutil.rmtree(workdir, ignore_errors=True)
            except Exception:
                logger.debug("Mobile execution temporary directory cleanup failed", exc_info=True)


def _compile_steps(steps: list, base_url: str) -> list[tuple[str, str, str | None]]:
    """Compile the deliberately small M4 DSL. Unknown prose is blocked, never guessed."""
    compiled: list[tuple[str, str, str | None]] = [("navigate", base_url, None)]
    for raw in steps:
        step = str(raw).strip()
        lower = step.lower()
        if lower.startswith("navigate "):
            compiled.append(("navigate", urljoin(base_url, step[9:].strip()), None))
        elif lower.startswith("click "):
            compiled.append(("click", step[6:].strip(), None))
        elif lower.startswith("fill ") and " :: " in step:
            locator, value = step[5:].split(" :: ", 1)
            compiled.append(("fill", locator.strip(), value))
        elif lower.startswith("assert-text "):
            compiled.append(("assert-text", step[12:].strip(), None))
        elif lower.startswith("assert-url "):
            compiled.append(("assert-url", step[11:].strip(), None))
        else:
            raise ValueError(
                f"Unsupported automation step: {step!r}. Convert it to navigate, click, "
                "fill <locator> :: <value>, assert-text, or assert-url."
            )
    return compiled


def _visible_text(page: Any, text: str, *, exact: bool) -> Any:
    """Find shown text, even if the page also holds a hidden or repeated copy."""
    return page.get_by_text(text, exact=exact).locator("visible=true").first


async def _enter_value(locator: Any, value: str) -> None:
    """Type into a field, or choose the option when the control is a list."""
    if await locator.evaluate("element => element.tagName", timeout=10_000) == "SELECT":
        await locator.select_option(value, timeout=10_000)
    else:
        await locator.fill(value, timeout=10_000)


def _web_step_failure(steps: list[dict], number: int, exc: Exception) -> str:
    """Explain a failed step without repeating the value that was typed."""
    if not number:
        return f"The target page could not be opened ({type(exc).__name__})."
    step = steps[number - 1]
    action = step["action"]
    prefix = f"Step {number} of {len(steps)}: "
    if action == "assert_text":
        return f"{prefix}the text {step['value']!r} was not shown on the page."
    if action == "navigate":
        return f"{prefix}{step['value']} could not be opened ({type(exc).__name__})."
    if action == "back":
        return f"{prefix}the browser could not go back ({type(exc).__name__})."
    doing = {
        "tap": "could not be clicked", "fill": "could not be filled in", "assert_visible": "was not shown on the page",
    }.get(action, "could not be read")
    return f"{prefix}the control {step['locator']} {doing} ({type(exc).__name__})."


async def _capture_web_result(
    run: ExecutionRun, result: ExecutionResult, page: Any, private_values: list[str],
) -> None:
    """Attach the final page to the result. A missing picture never changes the outcome."""
    try:
        shown = (await page.locator("body").inner_text(timeout=5_000)).casefold()
        if any(value.casefold() in shown for value in private_values):
            result.evidence = {**(result.evidence or {}), "screenshot_skipped": "The page showed a saved credential."}
            return
        # Typed values stay out of the picture, like in Autopilot evidence.
        image = await page.screenshot(
            timeout=10_000, mask=[page.locator("input:not([type=submit]):not([type=button]), textarea")], mask_color="#9e9e9e",
        )
        # A separate session, so a storage error cannot undo the test result.
        async with AsyncSessionLocal() as db:
            asset = await UploadRepositoryService.create_from_bytes(
                db, image, run.requested_by_id, filename=f"execution-{result.id}.png", content_type="image/png",
                project_id=run.project_id, source_module="execution_report", category="execution_evidence",
                max_bytes=25 * 1024 * 1024, settings=get_settings(),
            )
        result.evidence = {**(result.evidence or {}), "screenshot_asset_id": str(asset.id)}
    except Exception:  # noqa: BLE001
        logger.warning("Web evidence was not saved for result %s", result.id, exc_info=True)


async def _run_execution(run_id: UUID) -> None:
    async with execution_heartbeat(run_id):
        await _run_execution_worker(run_id)


async def _run_execution_worker(run_id: UUID) -> None:
    # Keep the existing Playwright path fast and isolated while dispatching
    # mobile plans to the Appium/BrowserStack adapter.
    async with AsyncSessionLocal() as probe:
        target_kind = await probe.scalar(select(ExecutionRun.target_kind).where(ExecutionRun.id == run_id))
    if target_kind and target_kind != "web":
        await _run_mobile_execution(run_id)
        return
    async with AsyncSessionLocal() as db:
        run = await db.scalar(
            select(ExecutionRun)
            .options(
                selectinload(ExecutionRun.results).selectinload(ExecutionResult.test_case),
                selectinload(ExecutionRun.results).selectinload(ExecutionResult.execution_plan_case),
                selectinload(ExecutionRun.results).selectinload(ExecutionResult.defects),
                selectinload(ExecutionRun.execution_plan),
            )
            .where(ExecutionRun.id == run_id)
            .with_for_update(of=ExecutionRun)
        )
        if run is None or run.status != ExecutionStatus.QUEUED:
            return
        run.status = ExecutionStatus.RUNNING
        run.started_at = datetime.now(timezone.utc)
        if run.execution_plan is not None:
            run.execution_plan.status = "running"
        await db.commit()
        try:
            from playwright.async_api import async_playwright
            prepared = await prepare_authored_cases(
                db, get_settings(), run, [result for result in run.results if result.status == ResultStatus.PENDING],
            )
            async with async_playwright() as manager:
                browser_type = getattr(manager, run.browser)
                browser = await browser_type.launch(headless=True)
                context = await browser.new_context(ignore_https_errors=False)
                for result in in_plan_order(run.results):
                    if result.status != ResultStatus.PENDING:
                        continue
                    started = time.perf_counter()
                    authored = prepared.get(result.id, {}).get("authored_steps")
                    base_url = run.base_url or ""
                    try:
                        source_steps = (result.execution_spec or {}).get("legacy_steps")
                        if source_steps is None:
                            source_steps = (result.execution_plan_case or result.test_case).steps
                        steps = [] if authored else _compile_steps(source_steps or [], base_url)
                    except ValueError as exc:
                        result.status = ResultStatus.BLOCKED
                        result.error_message = str(exc)
                        result.duration_ms = 0
                        continue
                    case_context = await browser.new_context(ignore_https_errors=False) if authored else context
                    page = await case_context.new_page()
                    current_action = "open target"
                    step_number = 0
                    reference = None
                    try:
                        if authored:
                            async def scoped_navigation(route):
                                request = route.request
                                if request.is_navigation_request() and origin_of(request.url) != origin_of(base_url):
                                    await route.abort()
                                else:
                                    await route.continue_()

                            await page.route("**/*", scoped_navigation)
                            if authored[0]["action"] != "navigate":
                                await page.goto(base_url, wait_until="domcontentloaded", timeout=30_000)
                            for step_number, step in enumerate(authored, 1):
                                current_action = step["action"]
                                if current_action == "navigate":
                                    await page.goto(authored_url(base_url, step["value"]), wait_until="domcontentloaded", timeout=30_000)
                                elif current_action == "back":
                                    await page.go_back(wait_until="domcontentloaded", timeout=30_000)
                                elif current_action == "assert_text":
                                    await _visible_text(page, step["value"], exact=True).wait_for(state="visible", timeout=10_000)
                                else:
                                    locator = page.locator(step["locator"])
                                    if current_action == "tap":
                                        await locator.click(timeout=10_000)
                                    elif current_action == "fill":
                                        if origin_of(page.url) != origin_of(base_url):
                                            raise ValueError("The target moved outside the Test Data origin.")
                                        await _enter_value(locator, step["value"])
                                    elif current_action == "assert_visible":
                                        await locator.wait_for(state="visible", timeout=10_000)
                                    elif current_action == "capture_reference":
                                        reference = await locator.inner_text(timeout=10_000)
                        for action, target, value in steps:
                            if action == "navigate":
                                await page.goto(target, wait_until="domcontentloaded", timeout=30_000)
                            elif action == "click":
                                await page.locator(target).click(timeout=10_000)
                            elif action == "fill":
                                await _enter_value(page.locator(target), value or "")
                            elif action == "assert-text":
                                await _visible_text(page, target, exact=False).wait_for(state="visible", timeout=10_000)
                            elif action == "assert-url" and target not in page.url:
                                raise AssertionError(f"Expected URL to contain {target!r}, got {page.url!r}")
                        result.status = ResultStatus.PASSED
                        result.evidence = {
                            "final_url": safe_target_reference(page.url) if authored else page.url,
                            "dsl_version": "authored-1.0" if authored else "1.0",
                            "input_references": dict((run.target_metadata or {}).get("input_references") or {}),
                        }
                        if not authored:
                            result.evidence = {**result.evidence, "title": await page.title()}
                        record_ui_outcome(result, reference)
                    except Exception as exc:
                        result.status = ResultStatus.FAILED
                        result.error_message = (
                            _web_step_failure(authored, step_number, exc)
                            if authored else str(exc)[:4000]
                        )
                        result.evidence = {
                            "final_url": safe_target_reference(page.url) if authored else page.url,
                            "dsl_version": "authored-1.0" if authored else "1.0",
                            "input_references": dict((run.target_metadata or {}).get("input_references") or {}),
                        }
                    finally:
                        result.duration_ms = int((time.perf_counter() - started) * 1000)
                        await _capture_web_result(
                            run, result, page, prepared.get(result.id, {}).get("private_values") or [],
                        )
                        await page.close()
                        if authored:
                            await case_context.close()
                        # Save each result as it finishes, so the screen can show
                        # progress and an interruption keeps what already ran.
                        await db.commit()
                await browser.close()
            run.passed_tests = sum(x.status == ResultStatus.PASSED for x in run.results)
            run.failed_tests = sum(x.status == ResultStatus.FAILED for x in run.results)
            run.blocked_tests = sum(x.status == ResultStatus.BLOCKED for x in run.results)
            run.status = ExecutionStatus.COMPLETED
        except Exception as exc:
            run.status = ExecutionStatus.FAILED
            for result in run.results:
                if result.status == ResultStatus.PENDING:
                    result.status = ResultStatus.BLOCKED
                    result.error_message = f"Execution worker unavailable: {str(exc)[:1000]}"
            run.blocked_tests = sum(x.status == ResultStatus.BLOCKED for x in run.results)
        finally:
            run.completed_at = datetime.now(timezone.utc)
            if run.execution_plan is not None:
                run.execution_plan.status = "completed" if run.status == ExecutionStatus.COMPLETED else "failed"
            await db.commit()


@router.post("/execution-results/{result_id}/ledger-evidence", response_model=ExecutionResultOut)
async def import_ledger_evidence(
    result_id: UUID,
    payload: SignedLedgerEvidence,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    run = await db.scalar(
        select(ExecutionRun).join(Project, Project.id == ExecutionRun.project_id)
        .join(ExecutionResult, ExecutionResult.execution_run_id == ExecutionRun.id)
        .where(ExecutionResult.id == result_id, Project.owner_id == user.id)
        .with_for_update(of=ExecutionRun)
    )
    if run is None:
        raise HTTPException(status_code=404, detail="Execution result not found")
    result = next(item for item in run.results if item.id == result_id)
    evidence = dict(result.evidence or {})
    if run.status != ExecutionStatus.COMPLETED or evidence.get("business_verification") not in {
        "awaiting_ledger", "verified", "mismatch",
    }:
        raise HTTPException(status_code=409, detail="This result is waiting for a successful UI assertion and captured reference.")
    try:
        matches, ledger = verified_ledger_outcome(settings=settings, run=run, result=result, evidence=payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if evidence.get("business_verification") != "awaiting_ledger":
        if (evidence.get("ledger") or {}).get("digest") == ledger["digest"]:
            return result
        raise HTTPException(status_code=409, detail="Ledger evidence is already recorded for this result.")
    result.status = ResultStatus.PASSED if matches else ResultStatus.FAILED
    result.error_message = None if matches else "The signed ledger state differs from the expected business outcome."
    result.evidence = {
        **evidence, "ledger": ledger, "business_verification": "verified" if matches else "mismatch",
        "ledger_received_at": datetime.now(timezone.utc).isoformat(),
    }
    run.passed_tests = sum(item.status == ResultStatus.PASSED for item in run.results)
    run.failed_tests = sum(item.status == ResultStatus.FAILED for item in run.results)
    run.blocked_tests = sum(item.status == ResultStatus.BLOCKED for item in run.results)
    await db.commit()
    return result


@router.post("/executions", response_model=ExecutionRunOut, status_code=status.HTTP_201_CREATED)
async def create_execution(
    payload: ExecutionCreate,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    await _owned_project(db, payload.project_id, user.id)
    target = await _validate_execution_target(
        db,
        user,
        payload.project_id,
        target_kind=payload.target_kind,
        provider=payload.provider,
        base_url=str(payload.base_url) if payload.base_url else None,
        app_asset_id=payload.app_asset_id,
        device_name=payload.device_name,
        platform_version=payload.platform_version,
        appium_url=payload.appium_url,
        appium_app=payload.appium_app,
        no_reset=payload.no_reset,
        auto_grant_permissions=payload.auto_grant_permissions,
        settings=settings,
        local_runner_id=payload.local_runner_id,
    )
    cases = (await db.scalars(
        select(TestCase).join(GenerationRun).where(
            GenerationRun.project_id == payload.project_id,
            TestCase.id.in_(payload.test_case_ids),
            TestCase.is_automation_candidate.is_(True),
        )
    )).unique().all()
    if len(cases) != len(set(payload.test_case_ids)):
        raise HTTPException(status_code=400, detail="One or more test cases are unavailable or not automation candidates")
    _validate_autopilot_case_scope(
        list(cases),
        target_kind=target["target_kind"],
        app_asset_id=target.get("app_asset_id"),
    )
    run = ExecutionRun(
        project_id=payload.project_id,
        requested_by_id=user.id,
        name=payload.name,
        base_url=target["base_url"],
        browser=payload.browser if target["target_kind"] == "web" else target["provider"],
        target_kind=target["target_kind"],
        provider=target["provider"],
        app_asset_id=target["app_asset_id"],
        device_name=target["device_name"],
        platform_version=target["platform_version"],
        appium_url=target["appium_url"],
        appium_app=target["appium_app"],
        target_metadata=target["target_metadata"],
        total_tests=len(cases),
    )
    db.add(run)
    await db.flush()
    for case in cases:
        db.add(ExecutionResult(execution_run_id=run.id, test_case_id=case.id))
    if target["provider"] == "local_runner":
        db.add(LocalRunnerJob(execution_run_id=run.id, status="queued"))
    await db.commit()
    run = await db.scalar(select(ExecutionRun).options(
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.test_case),
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.execution_plan_case),
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.defects),
    ).where(ExecutionRun.id == run.id))
    if target["provider"] != "local_runner":
        background.add_task(_run_execution, run.id)
    return run


@router.get("/executions", response_model=list[ExecutionRunOut])
async def list_executions(project_id: UUID, db: Annotated[AsyncSession, Depends(get_db_session)], user: Annotated[User, Depends(get_current_user)], settings: Annotated[Settings, Depends(get_settings)]):
    await _owned_project(db, project_id, user.id)
    await close_interrupted_executions(db, project_id, settings.EXECUTION_STALE_AFTER_SECONDS)
    return (await db.scalars(select(ExecutionRun).options(
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.test_case),
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.execution_plan_case),
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.defects),
    ).where(ExecutionRun.project_id == project_id).order_by(ExecutionRun.created_at.desc()).limit(50))).unique().all()


@router.get("/executions/{run_id}", response_model=ExecutionRunOut)
async def get_execution(run_id: UUID, db: Annotated[AsyncSession, Depends(get_db_session)], user: Annotated[User, Depends(get_current_user)], settings: Annotated[Settings, Depends(get_settings)]):
    project_id = await db.scalar(select(ExecutionRun.project_id).join(Project).where(ExecutionRun.id == run_id, Project.owner_id == user.id))
    if project_id is None:
        raise HTTPException(status_code=404, detail="Execution run not found")
    await close_interrupted_executions(db, project_id, settings.EXECUTION_STALE_AFTER_SECONDS)
    run = await db.scalar(select(ExecutionRun).join(Project).options(
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.test_case),
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.execution_plan_case),
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.defects),
    ).where(ExecutionRun.id == run_id, Project.owner_id == user.id))
    if run is None:
        raise HTTPException(status_code=404, detail="Execution run not found")
    return run


def _project_defects(project_ids, user_id: UUID):
    """Defects of the given projects, from Test execution and from Autopilot."""
    from_runs = (
        select(ExecutionResult.id).join(ExecutionRun, ExecutionResult.execution_run_id == ExecutionRun.id)
        .where(ExecutionRun.project_id.in_(project_ids))
    )
    from_autopilot = select(AutopilotJob.id).where(
        AutopilotJob.project_id.in_(project_ids), AutopilotJob.owner_id == user_id,
    )
    return select(Defect).where(or_(
        Defect.execution_result_id.in_(from_runs), Defect.autopilot_job_id.in_(from_autopilot),
    ))


@router.get("/defects", response_model=list[ProjectDefectOut])
async def list_project_defects(
    project_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
):
    """The defects behind the Dashboard number, open ones first."""
    await _owned_project(db, project_id, user.id)
    still_open = Defect.status.in_([DefectStatus.OPEN, DefectStatus.IN_PROGRESS])
    defects = (await db.scalars(
        _project_defects([project_id], user.id).order_by(still_open.desc(), Defect.created_at.desc()).limit(200)
    )).all()
    run_ids = dict((await db.execute(select(ExecutionResult.id, ExecutionResult.execution_run_id).where(
        ExecutionResult.id.in_([defect.execution_result_id for defect in defects if defect.execution_result_id])
    ))).all())
    jobs = dict((await db.execute(select(AutopilotJob.id, AutopilotJob.job_id).where(
        AutopilotJob.id.in_([defect.autopilot_job_id for defect in defects if defect.autopilot_job_id])
    ))).all())
    return [
        ProjectDefectOut.model_validate(defect).model_copy(update={
            "execution_run_id": run_ids.get(defect.execution_result_id), "job_id": jobs.get(defect.autopilot_job_id),
        })
        for defect in defects
    ]


@router.patch("/defects/{defect_id}", response_model=DefectOut)
async def update_defect(
    defect_id: UUID,
    payload: DefectUpdate,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
):
    """Move a defect on, for example to resolved when it has been fixed."""
    owned = select(Project.id).where(Project.owner_id == user.id)
    defect = await db.scalar(_project_defects(owned, user.id).where(Defect.id == defect_id))
    if defect is None:
        raise HTTPException(status_code=404, detail="Defect not found")
    defect.status = DefectStatus(payload.status)
    await db.commit()
    await db.refresh(defect)
    return defect


@router.post("/defects/{defect_id}/jira", response_model=DefectOut)
async def send_defect_to_jira(
    defect_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Create a Jira issue for one defect, because the person asked for it."""
    # The lock makes a double click wait, and then find the issue of the first one.
    defect = await db.scalar(
        select(Defect).where(Defect.id == defect_id, Defect.logged_by_id == user.id).with_for_update()
    )
    if defect is None:
        raise HTTPException(status_code=404, detail="Defect not found")
    if defect.external_issue_key:
        return defect
    try:
        key, address = await create_issue(account_from(await jira_connection(db, user.id), settings), defect)
    except (JiraError, AutopilotInputStoreError) as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from None
    defect.integration_provider, defect.integration_status = "jira", "sent"
    defect.external_issue_key, defect.external_issue_url = key, address
    await db.commit()
    await db.refresh(defect)
    return defect


def _execution_evidence_assets(evidence: object) -> list[dict]:
    """Keep only safe, opaque evidence metadata on a defect record."""
    if not isinstance(evidence, dict):
        return []
    assets: list[dict] = []
    for kind, key in (("screenshot", "screenshot_asset_id"), ("page_source", "page_source_asset_id"), ("video", "video_asset_id")):
        value = evidence.get(key)
        if not value:
            continue
        try:
            asset_id = UUID(str(value))
        except (TypeError, ValueError):
            continue
        assets.append({
            "asset_id": str(asset_id),
            "kind": kind,
            "filename": str(evidence.get(f"{key}_filename") or f"{kind}-{asset_id}")[:255],
        })
    raw_assets = evidence.get("evidence_assets")
    if isinstance(raw_assets, list):
        for raw in raw_assets:
            if not isinstance(raw, dict) or not raw.get("asset_id"):
                continue
            try:
                asset_id = UUID(str(raw["asset_id"]))
            except (TypeError, ValueError):
                continue
            if any(item["asset_id"] == str(asset_id) for item in assets):
                continue
            kind = str(raw.get("kind") or "other")
            if kind not in {"screenshot", "page_source", "video", "other"}:
                kind = "other"
            assets.append({"asset_id": str(asset_id), "kind": kind, "filename": str(raw.get("filename") or f"evidence-{asset_id}")[:255]})
    return assets[:20]


@router.post("/execution-results/{result_id}/defects", response_model=DefectOut, status_code=status.HTTP_201_CREATED)
async def create_defect(result_id: UUID, payload: DefectCreate, db: Annotated[AsyncSession, Depends(get_db_session)], user: Annotated[User, Depends(get_current_user)]):
    result = await db.scalar(
        select(ExecutionResult)
        .join(ExecutionRun)
        .join(Project)
        .where(ExecutionResult.id == result_id, Project.owner_id == user.id)
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Execution result not found")
    if result.status != ResultStatus.FAILED:
        raise HTTPException(status_code=400, detail="Defects can only be logged from failed execution results")
    existing = await db.scalar(
        select(Defect)
        .where(Defect.execution_result_id == result.id, Defect.logged_by_id == user.id)
        .order_by(Defect.created_at.desc())
    )
    if existing is not None:
        return existing
    run = await db.scalar(select(ExecutionRun).where(ExecutionRun.id == result.execution_run_id))
    if run is None:  # pragma: no cover - protected by the result foreign key
        raise HTTPException(status_code=404, detail="Execution run not found")
    sequence = (await db.scalar(select(func.count(Defect.id)))) or 0
    defect = Defect(
        execution_result_id=result.id,
        defect_key=f"QTX-{sequence + 1:05d}",
        title=secret_safe_text(payload.title, 500) or "Observed execution failure",
        description=secret_safe_text(payload.description, 10000) or "No defect description was supplied.",
        severity=payload.severity,
        logged_by_id=user.id,
        source="execution_result",
        test_title=result.scenario,
        target_kind=run.target_kind,
        provider=run.provider,
        evidence_assets=_execution_evidence_assets(result.evidence),
        execution_snapshot={
            "source": "execution_result",
            "execution_run_id": str(run.id),
            "execution_result_id": str(result.id),
            "run_name": run.name,
            "status": result.status.value if hasattr(result.status, "value") else str(result.status),
            "duration_ms": result.duration_ms,
            "error_message": secret_safe_text(result.error_message, 1200) or None,
            "target_kind": run.target_kind,
            "provider": run.provider,
            "base_url": safe_target_reference(run.base_url),
            "device_name": run.device_name,
            "platform_version": run.platform_version,
            "created_at": run.created_at.isoformat() if run.created_at else None,
        },
        integration_provider=payload.integration_provider,
        integration_status="pending_configuration" if payload.integration_provider == "jira" else "local",
    )
    db.add(defect)
    await db.commit()
    await db.refresh(defect)
    return defect


@router.get("/dashboard", response_model=DashboardSummary)
async def dashboard(project_id: UUID, db: Annotated[AsyncSession, Depends(get_db_session)], user: Annotated[User, Depends(get_current_user)]):
    await _owned_project(db, project_id, user.id)
    requirements = await db.scalar(select(func.count(Requirement.id)).where(Requirement.project_id == project_id)) or 0
    # Earlier versions of a test set hold the same cases as the current one.
    current_cases = (GenerationRun.project_id == project_id, GenerationRun.is_superseded.is_(False))
    test_cases = await db.scalar(select(func.count(TestCase.id)).join(GenerationRun).where(*current_cases)) or 0
    automation = await db.scalar(select(func.count(TestCase.id)).join(GenerationRun).where(*current_cases, TestCase.is_automation_candidate.is_(True))) or 0
    run_count = await db.scalar(select(func.count(ExecutionRun.id)).where(ExecutionRun.project_id == project_id)) or 0
    status_rows = (await db.execute(
        select(ExecutionResult.status, func.count(ExecutionResult.id))
        .join(ExecutionRun, ExecutionResult.execution_run_id == ExecutionRun.id)
        .where(ExecutionRun.project_id == project_id)
        .group_by(ExecutionResult.status)
    )).all()
    result_counts = {
        getattr(result_status, "value", str(result_status)): int(count)
        for result_status, count in status_rows
    }
    total_execution_tests = sum(result_counts.values())
    passed = result_counts.get(ResultStatus.PASSED.value, 0)
    failed = result_counts.get(ResultStatus.FAILED.value, 0)
    blocked = result_counts.get(ResultStatus.BLOCKED.value, 0)
    skipped = result_counts.get(ResultStatus.SKIPPED.value, 0)
    pending = result_counts.get(ResultStatus.PENDING.value, 0)
    executed = passed + failed
    open_execution_defects = await db.scalar(
        select(func.count(Defect.id))
        .join(ExecutionResult)
        .join(ExecutionRun)
        .where(
            ExecutionRun.project_id == project_id,
            Defect.status.in_([DefectStatus.OPEN, DefectStatus.IN_PROGRESS]),
        )
    ) or 0
    # Autopilot suite defects do not have an ExecutionResult row. Include them
    # in the same project dashboard count without double-counting legacy rows.
    open_autopilot_defects = await db.scalar(
        select(func.count(Defect.id))
        .join(AutopilotJob, Defect.autopilot_job_id == AutopilotJob.id)
        .where(
            AutopilotJob.project_id == project_id,
            AutopilotJob.owner_id == user.id,
            Defect.status.in_([DefectStatus.OPEN, DefectStatus.IN_PROGRESS]),
        )
    ) or 0
    open_defects = int(open_execution_defects) + int(open_autopilot_defects)
    recent = (await db.scalars(select(ExecutionRun).options(
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.test_case),
        selectinload(ExecutionRun.results).selectinload(ExecutionResult.defects),
    ).where(ExecutionRun.project_id == project_id).order_by(ExecutionRun.created_at.desc()).limit(5))).unique().all()
    recent_executions = [_execution_dashboard_run(run) for run in recent]
    user_id = user.id
    autopilot = await _load_autopilot_dashboard_summary(db, user_id, project_id)
    autopilot_runs = await _load_recent_autopilot_runs(db, user_id, project_id)
    recent_activity = sorted(
        [*recent_executions, *autopilot_runs], key=lambda run: run.started_at, reverse=True,
    )
    # A run that is still exploring, or never reached a case, has no results to show.
    latest_run = next((run for run in recent_activity if run.total), None)
    # Approving Autopilot cases copies them to Test Design. Count them once.
    copied_cases = await db.scalar(
        select(func.count(TestCase.id))
        .join(AutopilotJob, AutopilotJob.shared_generation_run_id == TestCase.generation_run_id)
        .join(GenerationRun, GenerationRun.id == TestCase.generation_run_id)
        .where(
            GenerationRun.is_superseded.is_(False),
            AutopilotJob.project_id == project_id, AutopilotJob.owner_id == user_id,
            AutopilotJob.status != "superseded",
        )
    ) or 0
    # Use every result row as the denominator.  This keeps blocked, pending,
    # and skipped tests visible instead of reporting 100% when only one test
    # from a larger execution set has passed.
    pass_rate = round(passed * 100 / total_execution_tests, 1) if total_execution_tests else 0
    return DashboardSummary(
        requirements=requirements,
        test_cases=test_cases,
        execution_runs=run_count,
        pass_rate=pass_rate,
        open_defects=open_defects,
        automation_candidates=automation,
        recent_runs=recent,
        total_execution_tests=total_execution_tests,
        executed_tests=executed,
        passed_tests=passed,
        failed_tests=failed,
        blocked_tests=blocked,
        skipped_tests=skipped,
        pending_tests=pending,
        designed_cases=max(0, test_cases - copied_cases) + autopilot.generated_test_cases,
        latest_run=latest_run,
        recent_activity=recent_activity[:5],
        autopilot=autopilot,
    )

