"""Bounded executor for QTX Test IR.

The suite runner never executes generated Python. It interprets a small allowlist
of QTX IR actions so autonomous execution remains reviewable and safety-bounded.
Only tests already classified as ``executable`` by the IR compiler are eligible.
"""
from __future__ import annotations

import asyncio
import base64
import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock
from typing import Any, Awaitable, Callable, Dict
from uuid import uuid4

from app.config import Settings
from app.schemas.autopilot import (
    AutopilotAnalysis,
    AutopilotDiscoveryResult,
    AutopilotSetupProfile,
    AutopilotSuiteRequest,
    AutopilotSuiteResult,
    AutopilotSuiteTestResult,
    QTXIRStep,
    QTXTestIR,
    RuntimePromptObservation,
)
from app.services.android_security import android_security_findings
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_stop import check_stop_requested, stop_requested as operator_stop_requested
from app.services.appium_compat import (
    activate_verified_target_surface,
    android_launcher_package,
    enter_observed_text,
    ProviderLifecycleUnavailable,
    expected_package_state,
    safe_app_identity,
    safe_background_application,
    safe_navigate_back,
    safe_page_source,
    safe_quit,
    validate_target_surface,
)
from app.services.local_autopilot import LocalAndroidTarget, LocalAutopilotTransport, LocalDeviceUnavailable
from app.services.autopilot_ir import AutopilotIRCompiler
from app.services.autopilot_field_probes import validation_messages
from app.services.autopilot_main_jobs import MainJobRunner, MainJobUnavailable, is_main_job
from app.services.autopilot_quick_check import ended_on_time, quick_check_order
from app.services.autopilot_instructions import SERVER_ADDRESS_PREFIX, is_primary_tab, matches_module


_LOGGER = logging.getLogger("qtxpert")
# Many banks lock an account after three wrong attempts.
_SIGN_IN_ATTEMPTS = 2
_SAVE_CASES_EVERY_SECONDS = 20


# The phone shows a page that the saved map cannot place, or cannot leave.
_LOST_ON_THE_MAP = (
    "No safe, observed navigation path leads", "The app opened, but Autopilot could not match the current screen",
)


class SignInNotReached(ProviderLifecycleUnavailable):
    """The sign-in was sent, and the app did not open the screen that follows it."""


class AutopilotSuiteService:
    """Execute a bounded set of deterministic, safe QTX IR cases."""

    SUPPORTED_ACTIONS = {
        "launch_app",
        "background_app",
        "restore_app",
        "scroll",
        "capture_evidence",
        "inspect_ui",
        "static_assertion",
        "prompt_choice",
        "wait_for_state",
        "tap",
        "click",
        "fill",
        "clear",
        "select",
        "press",
        "reset",
        "assert_visible",
        "assert_text",
        "assert_business_text",
        "assert_screen_changed",
        "assert_validation_feedback",
        "assert_value",
        "assert_hidden",
        "check_layout",
        "check_pages",
        "check_links",
        "check_missing_page",
        "main_job",
        "assert_main_job",
    }
    # Record only user-journey coverage.  Installation, discovery, security
    # and performance checks keep their lighter screenshot/XML evidence.
    VIDEO_BUCKETS = frozenset({
        "functional",
        "functional_positive",
        "functional_negative",
        "uat",
    })

    @staticmethod
    def _resolve_android_activity_hint(
        discovery: AutopilotDiscoveryResult | None,
        manifest_activity: str | None,
    ) -> str | None:
        """Prefer runtime-observed entry points, then the APK manifest launcher.

        A previous discovery can stop at Android system UI before it records an
        activity. BrowserStack may not implement ``activate_app``; passing the
        manifest activity at session creation lets Appium launch the app without
        relying on that optional package-reactivation command.
        """
        if discovery is not None:
            target_activity = str(discovery.target_activity or "").strip()
            if target_activity:
                return target_activity
            for screen in discovery.screens:
                activity_name = str(screen.activity_name or "").strip()
                if activity_name:
                    return activity_name
        fallback = str(manifest_activity or "").strip()
        return fallback or None

    @staticmethod
    def _requires_fresh_browserstack_case_session(
        *,
        is_browserstack: bool,
        test_index: int,
    ) -> bool:
        """BrowserStack app activation/reset commands are not reliable between cases."""
        return bool(is_browserstack and test_index > 0)

    def __init__(self, settings: Settings, prototype: AutopilotPrototypeService):
        self.settings = settings
        self.prototype = prototype

    def _verified_uat_enabled(
        self,
        request: AutopilotSuiteRequest,
        discovery: AutopilotDiscoveryResult | None,
        package: str | None,
    ) -> bool:
        return (
            not request.prompt_only
            and request.include_transaction_submissions is not False
            and (
                (request.execution_mode == "functional" and request.run_all_eligible)
                or (request.execution_mode == "full_uat" and request.confirm_isolated_uat)
            )
            and discovery is not None
            and discovery.target_ready is not False
            and self.settings.full_uat_target_is_allowed(request.target_kind, discovery.target_identity, package)
        )

    async def run(
        self,
        job_id: str,
        request: AutopilotSuiteRequest,
        discovery: AutopilotDiscoveryResult | None,
        setup: AutopilotSetupProfile | None = None,
        input_values: Dict[str, str] | None = None,
        sensitive_input_keys: set[str] | None = None,
        *,
        local_target: LocalAndroidTarget | None = None,
        on_batch_complete: Callable[[AutopilotSuiteResult], Awaitable[AutopilotSuiteResult | None]] | None = None,
        on_case_progress: Callable[[int], None] | None = None,
        run_deadline: float | None = None,
    ) -> AutopilotSuiteResult:
        """Finish the selected regression in bounded device sessions."""
        started = time.perf_counter()
        batch_request = request
        combined = None
        previous_pending: set[str] | None = None
        while True:
            if combined is None:
                check_stop_requested()
            already_checked = combined.executed_count if combined else 0

            def case_progress(batch_checked: int) -> None:
                if on_case_progress is not None:
                    on_case_progress(already_checked + batch_checked)

            async def cases_complete(part: AutopilotSuiteResult) -> AutopilotSuiteResult | None:
                part = part.model_copy(update={"execution_mode": request.execution_mode})
                return await on_batch_complete(part if combined is None else self._merge_batches(combined, part))

            result = await self._run_batch(
                job_id, batch_request, discovery, setup, input_values, sensitive_input_keys,
                local_target=local_target,
                **({"on_cases_complete": cases_complete} if on_batch_complete is not None else {}),
                **({"on_case_progress": case_progress} if on_case_progress is not None else {}),
                **({"run_deadline": run_deadline} if run_deadline is not None else {}),
            )
            result = result.model_copy(update={"execution_mode": request.execution_mode})
            combined = result if combined is None else self._merge_batches(combined, result)
            pending = set(result.unstarted_test_ids)
            if run_deadline is not None and pending and time.perf_counter() >= run_deadline and not (
                operator_stop_requested() or result.sign_in_required
            ):
                return ended_on_time(combined, len(pending), request.time_limit_minutes).model_copy(update={
                    "duration_seconds": round(time.perf_counter() - started, 2),
                })
            if operator_stop_requested() or result.sign_in_required or not pending or (
                previous_pending is not None and not pending < previous_pending
            ):
                return combined.model_copy(update={
                    "duration_seconds": round(time.perf_counter() - started, 2),
                })
            if on_batch_complete is not None:
                saved = await on_batch_complete(combined)
                if saved is not None:
                    combined = saved
            previous_pending = pending
            batch_request = request.model_copy(update={"test_ids": result.unstarted_test_ids})

    @staticmethod
    def _merge_batches(
        first: AutopilotSuiteResult, latest: AutopilotSuiteResult,
    ) -> AutopilotSuiteResult:
        by_id = {item.test_id: item for item in first.tests}
        by_id.update((item.test_id, item) for item in latest.tests)
        tests = list(by_id.values())
        passed = sum(item.status == "passed" for item in tests)
        failed = sum(item.status == "failed" for item in tests)
        blocked = sum(item.status in {"blocked", "skipped"} for item in tests)
        unfinished = bool(blocked or latest.remaining_count)
        if passed and (failed or unfinished):
            overall = "partial"
        elif unfinished:
            overall = "blocked"
        else:
            overall = "failed" if failed else "passed"
        return first.model_copy(update={
            "status": overall,
            "finished_at": latest.finished_at,
            "executed_count": first.executed_count + latest.executed_count,
            "passed_count": passed,
            "failed_count": failed,
            "skipped_count": blocked,
            "remaining_count": latest.remaining_count,
            "unstarted_test_ids": latest.unstarted_test_ids,
            "error": latest.error,
            "discovery_update": latest.discovery_update or first.discovery_update,
            "tests": tests,
        })

    async def _run_batch(
        self,
        job_id: str,
        request: AutopilotSuiteRequest,
        discovery: AutopilotDiscoveryResult | None,
        setup: AutopilotSetupProfile | None = None,
        input_values: Dict[str, str] | None = None,
        sensitive_input_keys: set[str] | None = None,
        *,
        local_target: LocalAndroidTarget | None = None,
        on_case_progress: Callable[[int], None] | None = None,
        on_cases_complete: Callable[[AutopilotSuiteResult], Awaitable[AutopilotSuiteResult | None]] | None = None,
        run_deadline: float | None = None,
    ) -> AutopilotSuiteResult:
        job = await self.prototype.load_job(job_id)
        analysis = await self.prototype.load_analysis(job_id)
        target_kind = str(job.get("target_kind") or analysis.target_kind or "android")
        if request.target_kind != target_kind:
            request = request.model_copy(update={"target_kind": target_kind})
        bundle = AutopilotIRCompiler().compile_bundle(
            analysis,
            discovery,
            setup,
            input_values=input_values,
            full_uat=self._verified_uat_enabled(request, discovery, analysis.package_name),
        )

        selected = self._select_tests(bundle.tests, request)
        selected.sort(key=lambda test: self._selection_priority(test, discovery))
        if request.time_limit_minutes:
            selected.sort(key=quick_check_order)
        selection_remaining_count = 0
        if request.prompt_only:
            # Permission and confirmation permutations must not be silently
            # cut off by the ordinary 20-case suite default. Keep a hard upper
            # bound for one remote run and report any remaining branches.
            prompt_branch_limit = 64
            selection_remaining_count = max(0, len(selected) - prompt_branch_limit)
            selected = selected[:prompt_branch_limit]
        elif not request.run_all_eligible:
            selected = selected[: request.max_tests]
        candidates = [
            test
            for test in selected
            if test.readiness == "executable" and self._supported(test)
        ]
        deferred = [test for test in selected if test not in candidates]
        deferred_results = self._deferred_results(deferred) if request.include_deferred else []

        started = datetime.now(timezone.utc)
        start_perf = time.perf_counter()
        discovery_update: AutopilotDiscoveryResult | None = None
        remaining_count = selection_remaining_count
        if not selected:
            finished = datetime.now(timezone.utc)
            return AutopilotSuiteResult(
                job_id=job_id,
                status="blocked",
                target_kind=target_kind,
                target_url=job.get("target_url"),
                provider=request.provider,
                started_at=started.isoformat(),
                finished_at=finished.isoformat(),
                duration_seconds=round(time.perf_counter() - start_perf, 2),
                device_name=request.device_name,
                error="No tests match the requested bucket or test selection.",
                bucket_counts={},
            )
        if not candidates:
            finished = datetime.now(timezone.utc)
            return AutopilotSuiteResult(
                job_id=job_id,
                status="blocked",
                target_kind=target_kind,
                target_url=job.get("target_url"),
                provider=request.provider,
                started_at=started.isoformat(),
                finished_at=finished.isoformat(),
                duration_seconds=round(time.perf_counter() - start_perf, 2),
                device_name=request.device_name,
                selected_count=len(selected),
                executed_count=0,
                deferred_count=len(deferred),
                skipped_count=len(deferred_results),
                bucket_counts=self._bucket_counts(selected),
                error="No executable cases are available. Review the dependencies of the selected cases.",
                tests=deferred_results,
                remaining_count=remaining_count,
            )

        static_candidates = [
            test
            for test in candidates
            if test.steps and all(step.action == "static_assertion" for step in test.steps)
        ]
        runtime_candidates = [test for test in candidates if test not in static_candidates]
        static_results = [self._execute_static_test(test, analysis) for test in static_candidates]
        if static_results and on_case_progress is not None:
            on_case_progress(len(static_results))
        if not runtime_candidates:
            result_map = {item.test_id: item for item in static_results}
            deferred_map = {item.test_id: item for item in deferred_results}
            ordered_results = [
                item
                for test in selected
                if (item := result_map.get(test.test_id) or deferred_map.get(test.test_id)) is not None
            ]
            passed = sum(item.status == "passed" for item in ordered_results)
            failed = sum(item.status == "failed" for item in ordered_results)
            blocked_count = sum(item.status == "blocked" for item in ordered_results)
            skipped = sum(item.status == "skipped" for item in ordered_results)
            if failed == 0 and blocked_count == 0 and skipped == 0 and passed == len(static_results):
                overall = "passed"
            elif passed > 0:
                overall = "partial"
            else:
                overall = "blocked" if blocked_count else "failed"
            finished = datetime.now(timezone.utc)
            return AutopilotSuiteResult(
                job_id=job_id,
                status=overall,
                target_kind=target_kind,
                target_url=job.get("target_url"),
                provider=request.provider,
                started_at=started.isoformat(),
                finished_at=finished.isoformat(),
                duration_seconds=round(time.perf_counter() - start_perf, 2),
                device_name=request.device_name,
                selected_count=len(selected),
                executed_count=len(static_results),
                deferred_count=len(deferred),
                passed_count=passed,
                failed_count=failed,
                skipped_count=skipped + blocked_count,
                promoted_count=sum(test.promoted_by_discovery for test in static_candidates),
                bucket_counts=self._bucket_counts(selected),
                tests=ordered_results,
            )

        apk_path = Path(job.get("apk_path") or "")
        app_reference = request.appium_app or str(apk_path)
        browserstack_options: Dict[str, Any] | None = None
        device_farm_service = None
        device_farm_session = None
        results: list[AutopilotSuiteTestResult]
        transport = None
        stop_runtime = Event()
        progress_lock = Lock()
        completed_runtime: dict[str, AutopilotSuiteTestResult] = {}
        scheduled_runtime = {test.test_id: test for test in runtime_candidates}
        paused_between_cases = Event()
        started_cases: list[str] = []

        def record_case(result: AutopilotSuiteTestResult) -> None:
            with progress_lock:
                if not stop_runtime.is_set():
                    completed_runtime[result.test_id] = result
                    if on_case_progress is not None:
                        on_case_progress(len(static_results) + len(completed_runtime))

        # A phone session can take 15 minutes. Its finished cases are saved
        # meanwhile, so that they show and survive a restart of the server.
        saved_cases: dict[str, AutopilotSuiteTestResult] = {}

        async def save_finished_cases() -> None:
            with progress_lock:
                finished_cases = list(completed_runtime.values())
            if len(finished_cases) <= len(saved_cases):
                return
            tests = [*static_results, *(saved_cases.get(item.test_id, item) for item in finished_cases), *deferred_results]
            counts = Counter(item.status for item in tests)
            saved = await on_cases_complete(AutopilotSuiteResult(
                job_id=job_id, status="partial", target_kind=target_kind, target_url=job.get("target_url"),
                provider=request.provider, started_at=started.isoformat(), finished_at=datetime.now(timezone.utc).isoformat(),
                duration_seconds=round(time.perf_counter() - start_perf, 2), device_name=request.device_name,
                selected_count=len(selected), executed_count=len(static_results) + len(finished_cases),
                deferred_count=len(deferred), passed_count=counts["passed"], failed_count=counts["failed"],
                skipped_count=counts["blocked"] + counts["skipped"], bucket_counts=self._bucket_counts(selected),
                remaining_count=max(0, len(runtime_candidates) - len(finished_cases)), tests=tests,
            ))
            if saved is not None:
                finished_ids = {item.test_id for item in finished_cases}
                saved_cases.update((item.test_id, item) for item in saved.tests if item.test_id in finished_ids)

        async def saving_finished_cases(session: Awaitable[list[AutopilotSuiteTestResult]]) -> list[AutopilotSuiteTestResult]:
            if on_cases_complete is None:
                return await session
            ended = asyncio.Event()

            async def keep_saving() -> None:
                while not ended.is_set():
                    try:
                        await asyncio.wait_for(ended.wait(), timeout=_SAVE_CASES_EVERY_SECONDS)
                    except TimeoutError:
                        try:
                            await save_finished_cases()
                        except Exception:
                            _LOGGER.warning("Finished cases could not be saved yet job_id=%s", job_id, exc_info=True)

            saver = asyncio.create_task(keep_saving())
            try:
                return await session
            finally:
                # A save that has started puts evidence in storage, so let it finish.
                ended.set()
                await saver

        try:
            if not apk_path.is_file() and not request.appium_app:
                raise RuntimeError("Uploaded APK artifact is unavailable for autonomous suite execution")
            if request.provider == "local_runner":
                if local_target is None:
                    raise LocalDeviceUnavailable("Select a paired Android runner and repository APK.")
                transport = await LocalAutopilotTransport.open(self.settings, local_target)
                appium_url = transport
                app_reference = ""
            elif request.provider == "browserstack":
                # BrowserStack owns the hub URL; do not resolve a local Appium
                # endpoint first. That was the source of the hosted suite error.
                app_reference = await self.prototype._browserstack_app_url(job_id, apk_path, analysis.sha256)
                appium_url = self.settings.BROWSERSTACK_HUB_URL
                browserstack_options = {
                    "userName": self.settings.BROWSERSTACK_USERNAME,
                    "accessKey": self.settings.BROWSERSTACK_ACCESS_KEY,
                    "projectName": self.settings.BROWSERSTACK_PROJECT_NAME,
                    "buildName": f"Autopilot Suite {analysis.app_name or analysis.package_name or job['filename']}",
                    "sessionName": f"Safe Suite {job_id[:8]}",
                    "debug": True,
                    "networkLogs": True,
                }
            elif request.provider == "devicefarm":
                device_farm_service, device_farm_session = await self.prototype._start_device_farm_session(
                    job_id,
                    request,
                    apk_path,
                    analysis.sha256,
                    session_name=f"QTXpert Suite {job_id[:8]}",
                )
                appium_url = device_farm_session.appium_url
                app_reference = device_farm_session.app_arn
            else:
                appium_url = self.prototype.resolve_appium_url(request)
            if request.prompt_only:
                current_discovery = discovery.model_copy(deep=True) if discovery is not None else None
                pending_tests = list(runtime_candidates)
                queued_ids = {item.test_id for item in pending_tests}
                executed_ids: set[str] = set()
                all_prompt_results: list[AutopilotSuiteTestResult] = []
                changed_discovery = False
                prompt_limit = 64
                while pending_tests and len(executed_ids) < prompt_limit and not operator_stop_requested():
                    wave = pending_tests[: prompt_limit - len(executed_ids)]
                    scheduled_runtime.update({test.test_id: test for test in wave})
                    unrun = pending_tests[len(wave):]
                    wave_results = await asyncio.wait_for(
                        asyncio.to_thread(
                            self._run_sync,
                            job_id,
                            appium_url,
                            app_reference,
                            request,
                            wave,
                            analysis.package_name,
                            browserstack_options,
                            self.settings.AUTOPILOT_APPIUM_INSTALL_TIMEOUT_SECONDS * 1000,
                            self.settings.AUTOPILOT_APPIUM_SERVER_LAUNCH_TIMEOUT_SECONDS * 1000,
                            self.settings.AUTOPILOT_APPIUM_ADB_EXEC_TIMEOUT_SECONDS * 1000,
                            input_values=input_values or {},
                            sensitive_input_keys=sensitive_input_keys or set(),
                            discovery=current_discovery,
                            manifest_activity_hint=analysis.main_activity,
                            device_farm_service=device_farm_service,
                            device_farm_session=device_farm_session,
                            on_case_complete=record_case,
                            stop_requested=stop_runtime,
                        ),
                        timeout=self.settings.AUTOPILOT_SUITE_TIMEOUT_SECONDS,
                    )
                    all_prompt_results.extend(wave_results)
                    wave_ids = {item.test_id for item in wave}
                    executed_ids.update(wave_ids)
                    if current_discovery is not None:
                        current_discovery, changed = self._merge_prompt_branch_observations(
                            current_discovery,
                            wave_results,
                        )
                        changed_discovery = changed_discovery or changed
                    next_tests = list(unrun)
                    if current_discovery is not None:
                        expanded_analysis = self.prototype.expand_discovered_coverage(
                            analysis,
                            current_discovery,
                        )
                        expanded_bundle = AutopilotIRCompiler().compile_bundle(
                            expanded_analysis,
                            current_discovery,
                            setup,
                            input_values=input_values,
                            full_uat=self._verified_uat_enabled(request, current_discovery, analysis.package_name),
                        )
                        discovered_cases = self._select_tests(expanded_bundle.tests, request)
                        discovered_cases = [
                            item for item in discovered_cases
                            if item.test_id not in queued_ids
                            and item.test_id not in executed_ids
                        ]
                        discovered_cases.sort(
                            key=lambda item: self._selection_priority(item, current_discovery)
                        )
                        executable_new = [
                            item for item in discovered_cases
                            if item.readiness == "executable" and self._supported(item)
                        ]
                        room = max(0, prompt_limit - len(executed_ids) - len(next_tests))
                        next_tests.extend(executable_new[:room])
                        queued_ids.update(item.test_id for item in executable_new[:room])
                        remaining_count = max(
                            remaining_count,
                            len(executable_new) - room,
                        )
                    pending_tests = next_tests
                results = all_prompt_results
                if current_discovery is not None and changed_discovery:
                    discovery_update = current_discovery
                    expanded_analysis = self.prototype.expand_discovered_coverage(
                        analysis,
                        current_discovery,
                    )
                    expanded_bundle = AutopilotIRCompiler().compile_bundle(
                        expanded_analysis,
                        current_discovery,
                        setup,
                        input_values=input_values,
                        full_uat=self._verified_uat_enabled(request, current_discovery, analysis.package_name),
                    )
                    all_cases = self._select_tests(expanded_bundle.tests, request)
                    all_cases.sort(key=lambda item: self._selection_priority(item, current_discovery))
                    selection_remaining_count = max(
                        selection_remaining_count,
                        len(all_cases) - prompt_limit,
                    )
                    selected = all_cases[:prompt_limit]
                    candidates = [
                        item for item in selected
                        if item.readiness == "executable" and self._supported(item)
                    ]
                    deferred = [item for item in selected if item not in candidates]
                    deferred_results = self._deferred_results(deferred) if request.include_deferred else []
                if pending_tests:
                    remaining_count = max(remaining_count, len(pending_tests))
                remaining_count = max(remaining_count, selection_remaining_count)
            else:
                window = self.settings.AUTOPILOT_SUITE_TIMEOUT_SECONDS
                # Leave room for the active case to finish and for Appium to
                # release the device before starting another session.
                batch_options = {}
                if request.run_all_eligible:
                    last_start = time.perf_counter() + window - min(240, window / 3)
                    batch_options = {
                        "case_start_deadline": last_start if run_deadline is None else min(last_start, run_deadline),
                        "paused_between_cases": paused_between_cases,
                        "started_cases": started_cases,
                    }
                results = await saving_finished_cases(asyncio.wait_for(
                    asyncio.to_thread(
                        self._run_sync,
                        job_id,
                        appium_url,
                        app_reference,
                        request,
                        runtime_candidates,
                        analysis.package_name,
                        browserstack_options,
                        self.settings.AUTOPILOT_APPIUM_INSTALL_TIMEOUT_SECONDS * 1000,
                        self.settings.AUTOPILOT_APPIUM_SERVER_LAUNCH_TIMEOUT_SECONDS * 1000,
                        self.settings.AUTOPILOT_APPIUM_ADB_EXEC_TIMEOUT_SECONDS * 1000,
                        input_values=input_values or {},
                        sensitive_input_keys=sensitive_input_keys or set(),
                        discovery=discovery,
                        manifest_activity_hint=analysis.main_activity,
                        device_farm_service=device_farm_service,
                        device_farm_session=device_farm_session,
                        on_case_complete=record_case,
                        stop_requested=stop_runtime,
                        **batch_options,
                    ),
                    timeout=window,
                ))
                results = [saved_cases.get(item.test_id, item) for item in results]
        except Exception as exc:
            stop_runtime.set()
            with progress_lock:
                completed_on_device = {**completed_runtime, **saved_cases}
            completed_results = static_results + list(completed_on_device.values())
            finished = datetime.now(timezone.utc)
            # A session that is connected to the provider but showing system
            # UI is a lifecycle/target failure, not a test assertion failure.
            # Keep it blocked and expose the actionable provider diagnostic to
            # the report instead of counting any platform check as a pass.
            timed_out = isinstance(exc, TimeoutError)
            blocked = (
                timed_out or isinstance(exc, (ProviderLifecycleUnavailable, LocalDeviceUnavailable))
                or self.prototype._looks_like_connector_problem(exc)
            )
            connector_error = (
                "The device suite reached its time limit. Unfinished cases are marked blocked."
                if timed_out else f"{type(exc).__name__}: {exc}"[:1200]
            )
            # A slow case ends its session, not the run: the cases that were not
            # started go to the next one. Without progress there is no next one.
            unstarted = []
            if timed_out and request.run_all_eligible and request.provider == "local_runner" and completed_on_device:
                connector_error = "This case was still running when its phone session reached the time limit."
                unstarted = [
                    key for key in scheduled_runtime if key not in completed_on_device and key not in started_cases
                ]
            selection_ids = {test.test_id for test in selected}
            selected = selected + [test for key, test in scheduled_runtime.items() if key not in selection_ids]
            if request.prompt_only and discovery is not None and completed_on_device:
                updated, changed = self._merge_prompt_branch_observations(discovery, list(completed_on_device.values()))
                if changed:
                    discovery_update = updated
            failure_results = [
                AutopilotSuiteTestResult(
                    test_id=test.test_id,
                    title=test.title,
                    status="blocked",
                    bucket=test.bucket,
                    readiness=test.readiness,
                    dependency=test.dependency,
                    error=connector_error,
                    journey=test.journey,
                    page_label=test.page_label,
                    page_url=test.page_url,
                )
                for test in scheduled_runtime.values()
                if test.test_id not in completed_on_device and test.test_id not in unstarted
            ]
            failure_map = {item.test_id: item for item in [*completed_results, *failure_results]}
            deferred_map = {item.test_id: item for item in deferred_results}
            ordered_failure_results = [
                item
                for test in selected
                if (item := failure_map.get(test.test_id) or deferred_map.get(test.test_id)) is not None
            ]
            return AutopilotSuiteResult(
                job_id=job_id,
                status="partial" if completed_results else ("blocked" if blocked else "failed"),
                target_kind=target_kind,
                target_url=job.get("target_url"),
                provider=request.provider,
                started_at=started.isoformat(),
                finished_at=finished.isoformat(),
                duration_seconds=round(time.perf_counter() - start_perf, 2),
                device_name=request.device_name,
                selected_count=len(selected),
                executed_count=len(completed_results),
                deferred_count=len(deferred),
                passed_count=sum(item.status == "passed" for item in completed_results),
                failed_count=sum(item.status == "failed" for item in completed_results),
                skipped_count=sum(item.status in {"blocked", "skipped"} for item in ordered_failure_results),
                bucket_counts=self._bucket_counts(selected),
                error=None if unstarted else connector_error,
                tests=ordered_failure_results,
                discovery_update=discovery_update,
                remaining_count=(
                    len(unstarted) if unstarted
                    else max(remaining_count, len(failure_results)) if timed_out else remaining_count
                ),
                unstarted_test_ids=unstarted,
            )
        finally:
            stop_runtime.set()
            if transport is not None:
                await transport.close()
            await self.prototype._stop_device_farm_session(device_farm_service, device_farm_session)

        results = static_results + results
        result_map = {item.test_id: item for item in results}
        sign_in_required = not request.skip_sign_in and not request.prompt_only and any(
            item.status == "blocked" and self._sign_in_blocker(item.error) for item in results
        )
        unstarted = []
        if paused_between_cases.is_set() or operator_stop_requested() or sign_in_required:
            unstarted = [test.test_id for test in runtime_candidates if test.test_id not in result_map]
            remaining_count = len(unstarted)
        deferred_map = {item.test_id: item for item in deferred_results}
        ordered_results: list[AutopilotSuiteTestResult] = []
        for test in selected:
            item = result_map.get(test.test_id) or deferred_map.get(test.test_id)
            if item is not None:
                ordered_results.append(item)
        passed = sum(item.status == "passed" for item in ordered_results)
        failed = sum(item.status == "failed" for item in ordered_results)
        blocked_count = sum(item.status == "blocked" for item in ordered_results)
        skipped = sum(item.status == "skipped" for item in ordered_results)
        if unstarted:
            overall = "partial"
        elif failed == 0 and blocked_count == 0 and skipped == 0 and passed == len(results):
            overall = "passed"
        elif passed > 0:
            overall = "partial"
        else:
            overall = "blocked" if blocked_count else "failed"

        finished = datetime.now(timezone.utc)
        return AutopilotSuiteResult(
            job_id=job_id,
            status=overall,
            target_kind=target_kind,
            target_url=job.get("target_url"),
            provider=request.provider,
            started_at=started.isoformat(),
            finished_at=finished.isoformat(),
            duration_seconds=round(time.perf_counter() - start_perf, 2),
            device_name=request.device_name,
            selected_count=len(selected),
            executed_count=len(results),
            deferred_count=len(deferred),
            passed_count=passed,
            failed_count=failed,
            skipped_count=skipped + blocked_count,
            promoted_count=sum(test.promoted_by_discovery for test in candidates),
            bucket_counts=self._bucket_counts(selected),
            error=None,
            tests=ordered_results,
            discovery_update=discovery_update,
            remaining_count=remaining_count,
            unstarted_test_ids=unstarted,
            sign_in_required=sign_in_required,
        )

    @staticmethod
    def _sign_in_blocker(error: str | None) -> bool:
        message = (error or "").casefold()
        return any(reason in message for reason in (
            "rejected the saved uat sign-in details",
            "remained on the observed sign-in screen after",
            "approved saved credentials are unavailable",
            "could not verify a signed-in screen",
            "approved saved sign-in inputs are required",
        ))

    @staticmethod
    def _with_failed_sign_in(discovery, error, dependency):
        """Lead with the crawl's failed sign-in when it left the case without a screen or a way there."""
        reason = (discovery.stop_reason or "") if discovery and discovery.authenticated_surface_observed is False else ""
        if not any(message in str(error or "").casefold() for message in (
            "no safe, observed navigation path", "is no longer available", "could not verify a signed-in screen",
        )) or not any(message in reason.casefold() for message in (
            "after login the app asked", "stayed unchanged after bounded submission",
            "still requests the same credentials", "app rejected the saved", "account is locked",
            "service error after sign-in",
        )):
            return error, dependency
        return (f"The crawl could not sign in. {reason} This case then stopped: {error}"[:1500],) * 2

    def _replay_observed_entry_prompt_path(
        self,
        driver,
        test: QTXTestIR,
        discovery: AutopilotDiscoveryResult,
        package: str | None,
        target_kind: str,
        evidence_dir: Path,
        *,
        input_values: Dict[str, str] | None = None,
        sensitive_input_keys: set[str] | None = None,
        launch_activity: str | None = None,
        require_exact_prompt: bool = False,
    ) -> list[dict[str, str]]:
        """Replay observed app-entry prompt choices to reach an app checkpoint.

        Each app confirmation case owns its BrowserStack session. When a cold
        session opens on Android/iOS startup permissions, replay only the
        already observed entry path (or a deterministic observed fallback)
        before navigating to the app confirmation being tested.
        """
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        if discovery is None:
            raise ProviderLifecycleUnavailable(
                "The observed startup prompt route is unavailable; rerun Runtime Discovery before testing this confirmation."
            )

        prompts_by_id = {item.prompt_id: item for item in discovery.runtime_prompts}
        entry_refs = list(discovery.entry_prompt_path or [])
        consumed_refs: set[tuple[str, str]] = set()
        setup_choices: list[dict[str, str]] = []
        input_values = input_values or {}
        sensitive_input_keys = sensitive_input_keys or set()

        def reference_value(reference, field: str) -> str:
            if isinstance(reference, dict):
                return str(reference.get(field) or "")
            return str(getattr(reference, field, "") or "")

        for attempt in range(6):
            source = safe_page_source(driver)
            prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                driver, source, target_kind
            )
            if not prompt_kind or prompt_kind == "app_confirmation":
                break
            prompt_id = AutopilotDiscoveryService._runtime_prompt_fingerprint(
                driver, source, target_kind
            ) or ""

            matching_ref = next(
                (
                    reference for reference in entry_refs
                    if (reference_id := reference_value(reference, "prompt_id"))
                    and (reference_key := reference_value(reference, "choice_key"))
                    and (reference_id, reference_key) not in consumed_refs
                    and reference_id == prompt_id
                ),
                None,
            )
            if matching_ref is None and not require_exact_prompt:
                matching_ref = next(
                    (
                        reference for reference in entry_refs
                        if (reference_id := reference_value(reference, "prompt_id"))
                        and (reference_key := reference_value(reference, "choice_key"))
                        and (reference_id, reference_key) not in consumed_refs
                        and (
                            (observed_prompt := prompts_by_id.get(reference_id)) is not None
                            and observed_prompt.kind == prompt_kind
                        )
                    ),
                    None,
                )

            observed_prompt = None
            selected_choice_key = ""
            if matching_ref is not None:
                reference_id = reference_value(matching_ref, "prompt_id")
                selected_choice_key = reference_value(matching_ref, "choice_key")
                observed_prompt = prompts_by_id.get(reference_id)
            if observed_prompt is None:
                observed_prompt = prompts_by_id.get(prompt_id)
            if observed_prompt is None and not require_exact_prompt:
                observed_prompt = next(
                    (item for item in discovery.runtime_prompts if item.kind == prompt_kind),
                    None,
                )
            if observed_prompt is None or observed_prompt.kind != prompt_kind:
                raise ProviderLifecycleUnavailable(
                    f"The startup {prompt_kind.replace('_', ' ')} prompt was not part of the observed discovery map. "
                    "No unobserved choice was taken."
                )

            supported_strategies = {"accessibility_id", "id", "xpath"}
            available_choices = [
                choice for choice in observed_prompt.choices
                if (observed_prompt.prompt_id, choice.key) not in consumed_refs
                and choice.outcome_status != "unavailable"
                and any(locator.strategy in supported_strategies for locator in choice.locators)
            ]
            selected_choice = next(
                (choice for choice in available_choices if choice.key == selected_choice_key),
                None,
            )
            if selected_choice is None:
                preferred_decision = (
                    "deny" if prompt_kind in {"location_settings", "other"} else "allow"
                )
                ordered_choices = sorted(
                    available_choices,
                    key=lambda choice: choice.decision != preferred_decision,
                )
                selected_choice = next(
                    (choice for choice in ordered_choices if choice.decision in {"allow", "deny"}),
                    None,
                )
            if selected_choice is None:
                raise ProviderLifecycleUnavailable(
                    f"The observed startup {prompt_kind.replace('_', ' ')} prompt has no usable recorded choice. "
                    "No guessed control was tapped."
                )

            locators = [
                locator for locator in selected_choice.locators
                if locator.strategy in supported_strategies
            ]
            locators.sort(key=lambda locator: -locator.confidence)
            step = QTXIRStep(
                action="prompt_choice",
                description=f"Replay the observed startup {prompt_kind.replace('_', ' ')} choice",
                target=prompt_kind,
                value=selected_choice.key,
                locator_strategy=locators[0].strategy,
                locator_value=locators[0].value,
                locator_confidence=locators[0].confidence,
                locator_fallbacks=locators[1:],
                observation_ref=observed_prompt.observation_ref,
                assertion=selected_choice.decision,
                expected_resulting_prompt_id=None if require_exact_prompt else selected_choice.resulting_prompt_id,
                expected_resulting_screen_id=None if require_exact_prompt else selected_choice.resulting_screen_id,
            )
            setup_test = test.model_copy(update={
                "test_id": f"QT-SETUP-ENTRY-PROMPT-{attempt + 1}",
                "title": "Replay an observed startup prompt choice",
                "steps": [step],
                "assertions": [],
                "runtime_prompt_id": observed_prompt.prompt_id,
                "runtime_prompt_choice": selected_choice.key,
            })
            setup_case_dir = evidence_dir / "entry-prompt-setup" / f"{attempt + 1:02d}"
            setup_case_dir.mkdir(parents=True, exist_ok=True)
            consumed_refs.add((observed_prompt.prompt_id, selected_choice.key))
            choice_evidence = {
                "prompt_kind": prompt_kind,
                "choice": selected_choice.key,
                "decision": selected_choice.decision,
            }
            try:
                self._execute_test(
                    driver,
                    setup_test,
                    setup_case_dir,
                    package,
                    target_kind,
                    input_values,
                    sensitive_input_keys,
                    launch_activity,
                    discovery,
                )
            except AssertionError as exc:
                if prompt_kind == "runtime_permission" and prompt_id and len(available_choices) > 1:
                    live_source = safe_page_source(driver)
                    if AutopilotDiscoveryService._runtime_prompt_fingerprint(driver, live_source, target_kind) == prompt_id:
                        # Keep the attempted option in the evidence and try a
                        # different observed choice on this exact prompt.
                        setup_choices.append({**choice_evidence, "status": "did_not_advance"})
                        continue
                raise ProviderLifecycleUnavailable(
                    "The recorded startup permission choice did not restore the app."
                ) from exc
            setup_choices.append({**choice_evidence, "status": "passed"})

        final_source = safe_page_source(driver)
        final_prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
            driver, final_source, target_kind
        )
        if final_prompt_kind and final_prompt_kind != "app_confirmation":
            raise ProviderLifecycleUnavailable(
                f"The observed startup path still stops at a {final_prompt_kind.replace('_', ' ')} prompt "
                "after six bounded setup choices; the app confirmation was not attempted."
            )
        target_ready, target_reason, _ = validate_target_surface(
            driver,
            expected_package=package,
            page_source=final_source,
        )
        if not target_ready:
            raise ProviderLifecycleUnavailable(
                "The observed startup prompt path did not return to the uploaded app before the case: "
                f"{target_reason}"
            )
        return setup_choices

    @staticmethod
    def _prompt_only_cases(tests: list[QTXTestIR]) -> list[QTXTestIR]:
        """Keep observed native prompt choices and executable app confirmations."""
        return [
            test
            for test in tests
            if (
                test.runtime_prompt_id
                and any(step.action == "prompt_choice" for step in test.steps)
            ) or (
                test.test_id.startswith("QT-RUNTIME-CHECKPOINT-")
                and test.readiness == "executable"
            )
        ]

    @staticmethod
    def _native_prompt_case_choice(test: QTXTestIR) -> QTXIRStep | None:
        if test.runtime_prompt_id:
            choice = next((
                step for step in reversed(test.steps)
                if step.action == "prompt_choice" and step.value == test.runtime_prompt_choice
            ), None)
        elif test.bucket == "permissions" or all(step.action in {"launch_app", "prompt_choice"} for step in test.steps):
            choice = next((step for step in reversed(test.steps) if step.action == "prompt_choice"), None)
        else:
            return None
        return choice if choice is not None and choice.target != "app_confirmation" else None

    @staticmethod
    def _keeping_app_data(test: QTXTestIR, request: AutopilotSuiteRequest) -> QTXTestIR:
        """A phone's permission prompt returns only after the app's data is cleared, which the person can rule out."""
        if request.no_reset and test.readiness == "executable" and is_main_job(test.test_id):
            reason = "Not run, because this case adds and removes items in the app and \"Keep app data\" is on."
            return test.model_copy(update={"readiness": "approval_required", "readiness_reason": reason, "dependency": reason})
        if (
            not request.no_reset or request.provider != "local_runner" or test.readiness != "executable"
            or all(step.action != "prompt_choice" or step.target == "app_confirmation" for step in test.steps)
        ):
            return test
        reason = "Not run, because this case clears the app's data and \"Keep app data\" is on."
        return test.model_copy(update={"readiness": "approval_required", "readiness_reason": reason, "dependency": reason})

    @classmethod
    def _select_tests(
        cls,
        tests: list[QTXTestIR],
        request: AutopilotSuiteRequest,
    ) -> list[QTXTestIR]:
        requested_ids = set(request.test_ids)
        requested_buckets = set(request.buckets)
        case_pool = cls._prompt_only_cases(tests) if request.prompt_only else tests
        return [
            cls._keeping_app_data(test, request)
            for test in case_pool
            if (not requested_ids or test.test_id in requested_ids)
            # A prompt-only run spans runtime_permissions and functional
            # confirmation buckets, so a caller's originating bucket must not
            # discard sibling affirmative/negative branches.
            and (request.prompt_only or not requested_buckets or test.bucket in requested_buckets)
            and (
                not request.coverage_modules
                or matches_module(request.coverage_modules, test.journey, test.page_label)
            )
        ]

    @staticmethod
    def _merge_prompt_branch_observations(
        discovery: AutopilotDiscoveryResult,
        results: list[AutopilotSuiteTestResult],
    ) -> tuple[AutopilotDiscoveryResult, bool]:
        """Merge outcomes and newly reached prompts into the branch graph."""
        prompts = {item.prompt_id: item.model_copy(deep=True) for item in discovery.runtime_prompts}
        changed = False

        def update_choice(prompt_id: str, choice_key: str, **updates: Any) -> None:
            nonlocal changed
            prompt = prompts.get(prompt_id)
            if prompt is None:
                return
            updated_choices = []
            for choice in prompt.choices:
                if choice.key == choice_key:
                    values = {key: value for key, value in updates.items() if value is not None}
                    if values and any(getattr(choice, key) != value for key, value in values.items()):
                        choice = choice.model_copy(update=values)
                        changed = True
                updated_choices.append(choice)
            prompt.choices = updated_choices

        for result in results:
            for action in (result.evidence or {}).get("actions", []):
                if action.get("action") != "prompt_choice":
                    continue
                prompt_id = action.get("prompt_id")
                choice_key = action.get("choice_key")
                if not prompt_id or not choice_key:
                    continue
                update_choice(
                    str(prompt_id),
                    str(choice_key),
                    outcome_status="observed",
                    resulting_prompt_id=action.get("resulting_prompt_id"),
                    resulting_screen_id=action.get("resulting_screen_id"),
                )
                resulting_surface = action.get("resulting_surface")
                if isinstance(resulting_surface, dict):
                    update_choice(
                        str(prompt_id),
                        str(choice_key),
                        outcome_status="observed",
                        resulting_surface_kind=resulting_surface.get("kind"),
                        resulting_surface_label=resulting_surface.get("label"),
                    )
            for observation in result.observed_runtime_prompts:
                if observation.source_prompt_id and observation.source_choice_key:
                    update_choice(
                        observation.source_prompt_id,
                        observation.source_choice_key,
                        outcome_status="observed",
                        resulting_prompt_id=observation.prompt_id,
                    )
                existing = prompts.get(observation.prompt_id)
                if existing is None:
                    prompts[observation.prompt_id] = observation.model_copy(deep=True)
                    changed = True
                    continue
                choices = {item.key: item for item in existing.choices}
                for observed_choice in observation.choices:
                    previous_choice = choices.get(observed_choice.key)
                    if previous_choice is None:
                        choices[observed_choice.key] = observed_choice
                        continue
                    locators = list(previous_choice.locators)
                    for locator in observed_choice.locators:
                        if not any(
                            item.strategy == locator.strategy and item.value == locator.value
                            for item in locators
                        ):
                            locators.append(locator)
                    choices[observed_choice.key] = observed_choice.model_copy(update={
                        "locators": locators,
                        "outcome_status": (
                            observed_choice.outcome_status
                            if observed_choice.outcome_status != "planned"
                            else previous_choice.outcome_status
                        ),
                        "resulting_screen_id": (
                            observed_choice.resulting_screen_id or previous_choice.resulting_screen_id
                        ),
                        "resulting_prompt_id": (
                            observed_choice.resulting_prompt_id or previous_choice.resulting_prompt_id
                        ),
                        "resulting_surface_kind": (
                            observed_choice.resulting_surface_kind or previous_choice.resulting_surface_kind
                        ),
                        "resulting_surface_label": (
                            observed_choice.resulting_surface_label or previous_choice.resulting_surface_label
                        ),
                    })
                updates: dict[str, Any] = {"choices": list(choices.values())}
                for key in (
                    "source_screen_id",
                    "trigger_control_id",
                    "source_prompt_id",
                    "source_choice_key",
                ):
                    if not getattr(existing, key) and getattr(observation, key):
                        updates[key] = getattr(observation, key)
                if any(getattr(existing, key) != value for key, value in updates.items()):
                    prompts[observation.prompt_id] = existing.model_copy(update=updates)
                    changed = True

        if not changed:
            return discovery, False
        return discovery.model_copy(update={"runtime_prompts": list(prompts.values())}), True

    def _selection_priority(
        self,
        test: QTXTestIR,
        discovery: AutopilotDiscoveryResult | None,
    ) -> tuple[bool, bool, bool, int, int]:
        """Resolve observed system-prompt branches before crawling app screens, and then the app's main jobs.

        Root prompt choices run before their observed follow-up prompt paths.
        For location-settings prompts, decline before enabling: the latter changes
        device-wide Location state, which app reinstall cannot reset and which
        would suppress the observed settings checkpoint for later cases.
        """
        prompt_decision = None
        prompt_kind = ""
        if test.runtime_prompt_id and discovery is not None:
            prompt = next(
                (
                    item for item in discovery.runtime_prompts
                    if item.prompt_id == test.runtime_prompt_id
                ),
                None,
            )
            prompt_kind = str(getattr(prompt, "kind", "") or "").casefold()
            choice = (
                next(
                    (
                        item for item in prompt.choices
                        if item.key == test.runtime_prompt_choice
                    ),
                    None,
                )
                if prompt
                else None
            )
            prompt_decision = choice.decision if choice else None
        if prompt_kind == "location_settings":
            decision_priority = (
                0 if prompt_decision == "deny"
                else 2 if prompt_decision == "allow"
                else 1
            )
        else:
            decision_priority = (
                0 if prompt_decision == "allow"
                else 2 if prompt_decision == "deny"
                else 1
            )
        prompt_depth = sum(
            1 for step in test.steps if getattr(step, "action", None) == "prompt_choice"
        )
        return (
            not (test.readiness == "executable" and self._supported(test)),
            test.runtime_prompt_id is None,
            not is_main_job(test.test_id),
            prompt_depth,
            decision_priority,
        )

    @staticmethod
    def _bucket_counts(tests: list[QTXTestIR]) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for test in tests:
            counts[test.bucket] = counts.get(test.bucket, 0) + 1
        return counts

    @staticmethod
    def _deferred_results(tests: list[QTXTestIR]) -> list[AutopilotSuiteTestResult]:
        return [
            AutopilotSuiteTestResult(
                test_id=test.test_id,
                title=test.title,
                status="blocked",
                bucket=test.bucket,
                readiness=test.readiness,
                dependency=test.dependency or test.readiness_reason,
                error=test.readiness_reason or "This case is pending setup or safe deterministic locators.",
                journey=test.journey,
                page_label=test.page_label,
                page_url=test.page_url,
            )
            for test in tests
        ]

    def _supported(self, test: QTXTestIR) -> bool:
        if not test.steps:
            return False
        if any(step.action == "static_assertion" for step in test.steps):
            return all(step.action == "static_assertion" for step in test.steps)
        return all(step.action in self.SUPPORTED_ACTIONS for step in test.steps)

    @staticmethod
    def _execute_static_test(
        test: QTXTestIR,
        analysis: AutopilotAnalysis,
    ) -> AutopilotSuiteTestResult:
        """Evaluate APK manifest checks without opening a device session."""
        started = time.perf_counter()
        metadata = {
            "source": "bounded_android_manifest",
            "manifest_metadata_complete": bool(analysis.manifest_metadata_complete),
            "package_name": analysis.package_name,
            "target_sdk": analysis.target_sdk,
            "debuggable": analysis.debuggable,
            "permissions": sorted(set(analysis.permissions or [])),
            "components": list(analysis.manifest_components or []),
            "security_settings": analysis.security_settings,
        }
        if analysis.target_kind != "android":
            status = "blocked"
            reason = "Static mobile manifest checks currently require Android APK metadata."
            findings: list[str] = []
        elif not metadata["manifest_metadata_complete"] or not analysis.package_name:
            status = "blocked"
            reason = "A complete Android manifest was not available; rerun analysis after uploading the APK."
            findings = []
        elif analysis.debuggable is None:
            status = "blocked"
            reason = "The manifest was read, but the application debug flag could not be determined."
            findings = []
        else:
            findings = []
            if analysis.debuggable:
                findings.append("android:debuggable is true")
            if test.test_id != "QT-AUTO-SEC-DEBUG":
                findings.extend(android_security_findings(analysis.security_settings))
                for component in metadata["components"]:
                    if component.get("name") == analysis.main_activity:
                        continue  # The home screen must be able to open the app.
                    exported = component.get("exported")
                    exported = exported is True or str(exported).casefold() == "true"
                    if exported and not component.get("permission"):
                        findings.append(
                            f"Exported {component.get('kind', 'component')} "
                            f"{component.get('name', '(unnamed)')} has no manifest permission"
                        )
                high_risk_permissions = {
                    "android.permission.ACCESS_COARSE_LOCATION",
                    "android.permission.ACCESS_FINE_LOCATION",
                    "android.permission.CAMERA",
                    "android.permission.RECORD_AUDIO",
                    "android.permission.READ_CONTACTS",
                    "android.permission.WRITE_CONTACTS",
                    "android.permission.READ_CALL_LOG",
                    "android.permission.WRITE_CALL_LOG",
                    "android.permission.READ_PHONE_STATE",
                    "android.permission.CALL_PHONE",
                    "android.permission.READ_SMS",
                    "android.permission.RECEIVE_SMS",
                    "android.permission.SEND_SMS",
                    "android.permission.READ_EXTERNAL_STORAGE",
                    "android.permission.WRITE_EXTERNAL_STORAGE",
                    "android.permission.MANAGE_EXTERNAL_STORAGE",
                }
                findings.extend(
                    f"High-risk permission requires review: {permission}"
                    for permission in metadata["permissions"]
                    if permission in high_risk_permissions
                )
            status = "failed" if findings else "passed"
            reason = (
                "Manifest findings require review; they are configuration flags, not proof of an exploitable issue."
                if findings
                else None
            )

        outcomes = []
        for index, step in enumerate(test.steps):
            step_status = status
            if status in {"passed", "failed"} and test.test_id != "QT-AUTO-SEC-DEBUG":
                step_status = "failed" if findings and index == len(test.steps) - 1 else "passed"
            outcomes.append(
                {
                    "action": step.action,
                    "description": step.description,
                    "status": step_status,
                    "finding_count": len(findings) if step_status == "failed" else 0,
                }
            )
        return AutopilotSuiteTestResult(
            test_id=test.test_id,
            title=test.title,
            status=status,
            bucket=test.bucket,
            readiness=test.readiness,
            dependency=reason if status == "blocked" else test.dependency,
            duration_seconds=round(time.perf_counter() - started, 4),
            error=reason,
            evidence={**metadata, "assertions": outcomes, "findings": findings},
            journey=test.journey,
            page_label=test.page_label,
            page_url=test.page_url,
        )

    @classmethod
    def _is_video_case(cls, test: QTXTestIR) -> bool:
        """Return whether a case belongs to the functional journey evidence scope."""

        return test.bucket in cls.VIDEO_BUCKETS

    @staticmethod
    def _test_touches_sensitive_input(
        test: QTXTestIR,
        input_values: Dict[str, str],
        sensitive_input_keys: set[str],
    ) -> bool:
        """Conservatively identify a case that could render a secret on screen."""

        return any(
            step.action == "fill"
            and step.input_key in sensitive_input_keys
            and step.input_key in input_values
            for step in test.steps
        )

    def _start_video_recording(self, driver) -> tuple[bool, str]:
        """Start Appium screen recording without making it a test failure.

        Appium and hosted device providers expose slightly different method
        signatures. Try the bounded form first, then progressively simpler
        calls. An unsupported recording endpoint is reported as metadata only;
        the functional test itself continues to run.
        """

        starter = getattr(driver, "start_recording_screen", None)
        if not callable(starter):
            return False, "unsupported"
        bounded = {
            "time_limit": self.settings.AUTOPILOT_VIDEO_MAX_SECONDS * 1000,
            "video_size": f"{self.settings.AUTOPILOT_VIDEO_WIDTH}x{self.settings.AUTOPILOT_VIDEO_HEIGHT}",
            "bit_rate": self.settings.AUTOPILOT_VIDEO_BIT_RATE,
            "video_fps": self.settings.AUTOPILOT_VIDEO_FPS,
        }
        for kwargs in (bounded, {"time_limit": bounded["time_limit"]}, {}):
            try:
                starter(**kwargs)
                return True, "recording"
            except TypeError:
                continue
            except Exception:
                # A provider may reject one optional capability while still
                # accepting a simpler form. Never echo the provider message,
                # which can contain command arguments.
                continue
        return False, "unsupported"

    def _stop_video_recording(
        self,
        driver,
        path: Path,
        *,
        suppress: bool,
    ) -> tuple[Path | None, str]:
        """Stop and materialize a bounded Appium recording, if available."""

        stopper = getattr(driver, "stop_recording_screen", None)
        if not callable(stopper):
            return None, "unsupported"
        try:
            payload = stopper()
        except Exception:
            return None, "stop_failed"
        if suppress:
            return None, "suppressed_sensitive_input"
        if not payload:
            return None, "empty"
        if isinstance(payload, bytes):
            # The Appium client normally returns an ASCII base64 string, but a
            # few custom endpoints return decoded bytes.  Decode only when the
            # byte payload is valid base64; otherwise preserve the bytes as-is.
            raw = payload
            try:
                encoded = b"".join(payload.split()).decode("ascii")
                decoded = base64.b64decode(encoded.encode("ascii"), validate=True)
                if decoded:
                    raw = decoded
            except Exception:
                pass
        else:
            try:
                encoded = str(payload).strip()
                if "," in encoded and encoded.lower().startswith("data:"):
                    encoded = encoded.split(",", 1)[1]
                raw = base64.b64decode(encoded.encode("ascii"), validate=False)
            except Exception:
                raw = b""
        if not raw:
            return None, "invalid"
        if len(raw) > self.settings.AUTOPILOT_VIDEO_MAX_BYTES:
            return None, "too_large"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        except OSError:
            return None, "write_failed"
        return path, "captured"

    def _run_sync(
        self,
        job_id: str,
        appium_url: str | LocalAutopilotTransport,
        app_reference: str,
        request: AutopilotSuiteRequest,
        tests: list[QTXTestIR],
        package_hint: str | None,
        browserstack_options: Dict[str, Any] | None,
        install_timeout_ms: int,
        server_launch_timeout_ms: int,
        adb_exec_timeout_ms: int,
        input_values: Dict[str, str] | None = None,
        sensitive_input_keys: set[str] | None = None,
        discovery: AutopilotDiscoveryResult | None = None,
        manifest_activity_hint: str | None = None,
        device_farm_service: Any = None,
        device_farm_session: Any = None,
        on_case_complete: Callable[[AutopilotSuiteTestResult], None] | None = None,
        stop_requested: Event | None = None,
        case_start_deadline: float | None = None,
        paused_between_cases: Event | None = None,
        started_cases: list[str] | None = None,
    ) -> list[AutopilotSuiteTestResult]:
        from appium import webdriver
        from appium.webdriver.client_config import AppiumClientConfig
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        input_values = input_values or {}
        sensitive_input_keys = sensitive_input_keys or set()

        is_ios = request.target_kind == "ios"
        is_device_farm = request.provider == "devicefarm"
        is_browserstack = request.provider == "browserstack"
        is_local_android = request.provider == "local_runner" and not is_ios
        local_entry_prompt_ids = (
            {ref.prompt_id for ref in (discovery.entry_prompt_path or [])}
            if is_local_android and discovery is not None else set()
        )
        # A permission variant can reopen a recorded prompt later, even when
        # the original discovery reached the app with permissions granted.
        local_replayable_prompt_ids = local_entry_prompt_ids | (
            {prompt.prompt_id for prompt in discovery.runtime_prompts
             if prompt.kind in {"runtime_permission", "location_settings"}}
            if is_local_android and discovery is not None else set()
        )
        local_native_cases = {
            test.test_id: choice for test in tests
            if is_local_android and (choice := self._native_prompt_case_choice(test)) is not None
        }
        recorded_entry_choices = (
            {ref.prompt_id: ref.choice_key for ref in discovery.entry_prompt_path}
            if local_entry_prompt_ids else {}
        )
        run_app_cases_first = bool(recorded_entry_choices) and not request.prompt_only and any(
            test.test_id not in local_native_cases for test in tests
        )
        has_prompt_cases = request.prompt_only or any(
            any(step.action == "prompt_choice" for step in test.steps)
            for test in tests
        )
        has_native_prompt_cases = any(
            step.action == "prompt_choice" and step.target != "app_confirmation"
            for test in tests for step in test.steps
        )
        reuse_discovered_android_state = (
            is_local_android and not has_native_prompt_cases and not request.auto_grant_permissions
            and discovery is not None and discovery.target_ready is True
            and discovery.provider == request.provider and discovery.device_name == request.device_name
            and discovery.local_runner_id == request.local_runner_id
        )
        keep_app_state = request.no_reset or reuse_discovered_android_state
        preserves_app_confirmation_data = keep_app_state and not has_native_prompt_cases
        reset_for_prompts = has_prompt_cases and not preserves_app_confirmation_data
        has_app_confirmation_cases = any(
            test.test_id.startswith("QT-RUNTIME-CHECKPOINT-")
            for test in tests
        )
        capabilities: Dict[str, Any] = {
            "platformName": "iOS" if is_ios else "Android",
            "appium:automationName": "XCUITest" if is_ios else "UiAutomator2",
            "appium:deviceName": request.device_name,
            "appium:noReset": keep_app_state and not reset_for_prompts,
            "appium:newCommandTimeout": 240,
        }
        if (
            not is_ios and request.provider == "appium" and request.no_reset and not reset_for_prompts
            and self._verified_uat_enabled(request, discovery, package_hint)
        ):
            # Reopen the verified app from its startup flow while retaining
            # application data on the paired Android phone.
            capabilities["appium:forceAppLaunch"] = True
        # AWS installs the APK when opening its remote-access session. Its
        # upload ARN is not a valid appium:app URL; retain the installed app.
        if not is_device_farm:
            capabilities["appium:app"] = app_reference
        if package_hint:
            capabilities["appium:appPackage"] = package_hint
        # Some APKs expose more than one launcher activity. Runtime Discovery
        # has already verified the actual foreground activity, so reuse that
        # observed entry point instead of making ADB resolve an ambiguous
        # MAIN/LAUNCHER intent for every test case.
        activity_hint = None
        if not is_ios:
            activity_hint = self._resolve_android_activity_hint(
                discovery,
                manifest_activity_hint,
            )
            if activity_hint:
                capabilities["appium:appActivity"] = activity_hint
        if is_ios:
            capabilities.update(
                {
                    "appium:wdaLaunchTimeout": server_launch_timeout_ms,
                    "appium:wdaConnectionTimeout": adb_exec_timeout_ms,
                    "appium:useNewWDA": False,
                }
            )
        elif is_device_farm:
            capabilities["appium:autoGrantPermissions"] = False if has_prompt_cases else request.auto_grant_permissions
        else:
            capabilities.update(
                {
                    "appium:autoGrantPermissions": False if has_prompt_cases else request.auto_grant_permissions,
                    "appium:androidInstallTimeout": install_timeout_ms,
                    "appium:uiautomator2ServerInstallTimeout": install_timeout_ms,
                    "appium:uiautomator2ServerLaunchTimeout": server_launch_timeout_ms,
                    "appium:adbExecTimeout": adb_exec_timeout_ms,
                    "appium:appWaitDuration": adb_exec_timeout_ms,
                }
            )
        if reset_for_prompts and not is_device_farm and not is_local_android:
            # Paired Android resets the app's prompt state in-session. A full
            # reset would also uninstall the APK when the driver closes.
            # Hosted providers use their own fresh-session or reinstall paths.
            capabilities["appium:fullReset"] = True
        if request.platform_version and not is_device_farm:
            capabilities["appium:platformVersion"] = request.platform_version
        if browserstack_options:
            capabilities["bstack:options"] = browserstack_options

        evidence_root = self.prototype._job_dir(job_id) / "evidence" / "suite" / uuid4().hex
        evidence_root.mkdir(parents=True, exist_ok=True)
        def create_driver():
            if is_ios:
                from appium.options.ios import XCUITestOptions

                options = XCUITestOptions().load_capabilities(capabilities)
            else:
                from appium.options.android import UiAutomator2Options

                options = UiAutomator2Options().load_capabilities(capabilities)
            local_connection = appium_url.connection() if isinstance(appium_url, LocalAutopilotTransport) else None
            client_config = AppiumClientConfig(remote_server_addr=appium_url) if local_connection is None else None
            # newCommandTimeout is server-side idle protection; this also bounds
            # each client HTTP call when a remote-access session becomes stale.
            if client_config is not None:
                client_config.timeout = max(30, min(180, int(adb_exec_timeout_ms / 1000)))
            started = time.monotonic()
            try:
                created_driver = webdriver.Remote(
                    local_connection or appium_url,
                    options=options,
                    client_config=client_config,
                )
            except Exception as exc:
                _LOGGER.warning(
                    "autopilot_stage=appium_session_create outcome=error elapsed_ms=%s error_type=%s",
                    max(0, round((time.monotonic() - started) * 1000)),
                    type(exc).__name__[:80],
                )
                raise
            _LOGGER.info(
                "autopilot_stage=appium_session_create outcome=success elapsed_ms=%s",
                max(0, round((time.monotonic() - started) * 1000)),
            )
            return created_driver

        driver = create_driver()
        results: list[AutopilotSuiteTestResult] = []

        def startup_case_index(prompt_kind: str | None) -> int | None:
            if not prompt_kind:
                return None
            for index, test in enumerate(tests):
                if run_app_cases_first:
                    choice = local_native_cases.get(test.test_id)
                    if choice is None or choice.target != prompt_kind:
                        continue
                    prompt_id = test.runtime_prompt_id or (choice.observation_ref or "").removeprefix("runtime-prompt:")
                    if prompt_id and recorded_entry_choices.get(prompt_id) != choice.value:
                        continue
                if any(step.action == "prompt_choice" and step.target == prompt_kind for step in test.steps):
                    return index
            return None

        try:
            time.sleep(2)
            initial_source = safe_page_source(driver)
            initial_prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                driver, initial_source, request.target_kind
            )
            initial_prompt_test_index = startup_case_index(initial_prompt_kind)
            foreground_started = time.monotonic()
            try:
                target_ready, target_reason, target_identity = self._activate_verified_target(
                    driver,
                    package_hint,
                    activity_hint=activity_hint,
                    timeout_seconds=15.0,
                    poll_interval=0.5,
                    page_source=initial_source,
                    # A prompt-only app confirmation can start on an observed
                    # native entry prompt. Preserve that known prompt so its
                    # observed entry path can be replayed before the app case.
                    preserve_known_system_prompt=(
                        initial_prompt_test_index is not None
                        or has_app_confirmation_cases or bool(local_replayable_prompt_ids)
                        or (is_local_android and has_native_prompt_cases)
                    ),
                )
            except Exception as exc:
                _LOGGER.warning(
                    "autopilot_stage=verified_app_foreground outcome=error elapsed_ms=%s error_type=%s",
                    max(0, round((time.monotonic() - foreground_started) * 1000)),
                    type(exc).__name__[:80],
                )
                raise
            _LOGGER.info(
                "autopilot_stage=verified_app_foreground outcome=%s elapsed_ms=%s",
                "ready" if target_ready else "not_ready",
                max(0, round((time.monotonic() - foreground_started) * 1000)),
            )
            if not target_ready:
                raise ProviderLifecycleUnavailable(target_reason)

            if is_local_android and has_native_prompt_cases and initial_prompt_test_index is None:
                initial_prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                    driver, safe_page_source(driver), request.target_kind,
                )
                initial_prompt_test_index = startup_case_index(initial_prompt_kind)

            execution_tests = list(tests)
            startup_prompt_test = None
            if initial_prompt_test_index is not None:
                startup_prompt_test = execution_tests.pop(initial_prompt_test_index)
            if is_local_android and reset_for_prompts and not request.prompt_only:
                # Native prompt variants can clear or restart the test app.
                # Use the live startup route for ordinary cases before those resets.
                execution_tests.sort(key=lambda case: case.test_id in local_native_cases)
            if startup_prompt_test is not None:
                execution_tests.insert(0, startup_prompt_test)
                _LOGGER.info(
                    "autopilot_stage=startup_prompt_case outcome=routed "
                    "prompt_kind=%s test_id=%s planned_index=%s",
                    initial_prompt_kind,
                    startup_prompt_test.test_id,
                    initial_prompt_test_index,
                )

            # The package hint is safe to use for lifecycle calls only after
            # the actual foreground surface has been checked against it.
            identity = safe_app_identity(
                driver,
                page_source=safe_page_source(driver),
                package_hint=package_hint,
            )
            package = str(package_hint or target_identity.get("package") or identity["package"] or "").strip() or None
            full_uat_run = self._verified_uat_enabled(request, discovery, package)
            share_sign_in = bool(
                (
                    full_uat_run or request.execution_mode == "functional" and request.run_all_eligible
                    and discovery and discovery.authenticated_surface_observed
                )
                and package and not is_ios
                and request.provider in {"appium", "local_runner"} and not request.prompt_only
            )
            preserve_paired_state = (
                request.provider == "local_runner" and keep_app_state
                and not request.auto_grant_permissions and not full_uat_run
            )
            if share_sign_in:
                first_shared = next((i for i, item in enumerate(execution_tests) if item.sign_in_setup_count), None)
                if first_shared is not None:
                    tail = execution_tests[first_shared:]
                    execution_tests[first_shared:] = sorted(tail, key=lambda item: not item.sign_in_setup_count)
                if discovery.authenticated_surface_observed:
                    execution_tests = self._group_screen_checks(execution_tests)
            session_verified = False
            session_timed_out = False
            failed_sign_ins = 0
            prompt_case_count = 0
            transient_launch_settle_attempted: set[str] = set()
            transient_launch_recovery_attempted: set[str] = set()
            device_farm_prompt_reset_failure: str | None = None
            target_foreground_failure: str | None = None

            for test_index, test in enumerate(execution_tests):
                if operator_stop_requested() or (stop_requested is not None and stop_requested.is_set()):
                    break
                if paused_between_cases is not None and case_start_deadline is not None:
                    if results and time.perf_counter() >= case_start_deadline:
                        paused_between_cases.set()
                        break
                if started_cases is not None:
                    started_cases.append(test.test_id)
                test_started = time.perf_counter()
                evidence_dir = evidence_root / self._safe_name(test.test_id)
                evidence_dir.mkdir(parents=True, exist_ok=True)
                evidence: Dict[str, Any] = {}
                # The first case of a session, so that a run can count its phone sessions.
                setup_retry_evidence: dict[str, Any] = {"phone_session_started": True} if test_index == 0 else {}
                case_actions: list[dict[str, Any]] = []
                setup_prompt_choices: list[dict[str, str]] = []
                video_requested = self._is_video_case(test)
                video_started = False
                video_status: str | None = None
                reused_sign_in = False
                application_reset = False
                fresh_browserstack_session = False
                session_navigation: list[dict[str, str]] | None = None
                sensitive_touched = self._test_touches_sensitive_input(
                    test,
                    input_values,
                    sensitive_input_keys,
                )
                _LOGGER.info(
                    "autopilot_case_start test_id=%s execution_index=%s",
                    test.test_id,
                    test_index,
                )
                try:
                    has_prompt_step = any(step.action == "prompt_choice" for step in test.steps)
                    has_discovery_screen = any(step.screen_id for step in test.steps)
                    fresh_browserstack_session = self._requires_fresh_browserstack_case_session(
                        is_browserstack=is_browserstack,
                        test_index=test_index,
                    )
                    if fresh_browserstack_session:
                        # BrowserStack may reject activate_app/force-stop after a
                        # case changes the foreground surface. Start each case in
                        # a fresh session so resets cannot strand later cases in
                        # Android system UI. This also isolates sibling prompt paths.
                        safe_quit(driver)
                        driver = None
                        try:
                            driver = create_driver()
                        except Exception as exc:
                            raise ProviderLifecycleUnavailable(
                                "BrowserStack could not start a fresh app session for this prompt choice "
                                f"({type(exc).__name__})."
                            ) from None
                        time.sleep(2)
                        fresh_source = safe_page_source(driver)
                        fresh_ready, fresh_reason, _ = self._activate_verified_target(
                            driver,
                            package_hint,
                            activity_hint=activity_hint,
                            timeout_seconds=15.0,
                            poll_interval=0.5,
                            page_source=fresh_source,
                            preserve_known_system_prompt=(
                                has_prompt_step
                                or test.test_id.startswith("QT-RUNTIME-CHECKPOINT-")
                                or discovery is not None
                            ),
                        )
                        if not fresh_ready:
                            raise ProviderLifecycleUnavailable(
                                "BrowserStack started a fresh session but did not restore the observed app "
                                f"or prompt surface ({fresh_reason[:500]})."
                            )
                        _LOGGER.info(
                            "autopilot_stage=prompt_fresh_session outcome=ready test_id=%s",
                            test.test_id,
                        )
                    # The newly created session was just launched and its target foreground verified above.
                    # Do not immediately force-stop that known-good first surface; hosted providers may
                    # switch to Android system UI when restarting the attached app.
                    if driver is None:
                        raise ProviderLifecycleUnavailable(
                            target_foreground_failure
                            or device_farm_prompt_reset_failure
                            or "The Appium session is unavailable; remaining cases cannot be executed."
                        )
                    if has_prompt_step and device_farm_prompt_reset_failure:
                        raise ProviderLifecycleUnavailable(device_farm_prompt_reset_failure)
                    if (
                        has_discovery_screen
                        and not has_prompt_step
                        and target_foreground_failure
                    ):
                        raise ProviderLifecycleUnavailable(target_foreground_failure)

                    if (
                        test.test_id.startswith("QT-RUNTIME-CHECKPOINT-")
                        and discovery is not None
                    ):
                        startup_source = safe_page_source(driver)
                        startup_prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                            driver, startup_source, request.target_kind
                        )
                        if startup_prompt_kind and startup_prompt_kind != "app_confirmation":
                            setup_prompt_choices = self._replay_observed_entry_prompt_path(
                                driver,
                                test,
                                discovery,
                                package,
                                request.target_kind,
                                evidence_dir,
                                input_values=input_values,
                                sensitive_input_keys=sensitive_input_keys,
                                launch_activity=activity_hint,
                            )
                    elif (
                        fresh_browserstack_session
                        and not has_prompt_step
                        and discovery is not None
                    ):
                        # A fullReset session can reopen on Android's startup
                        # permission UI. Replay only the recorded entry path for
                        # ordinary screen cases, then verify the app is visible.
                        startup_source = safe_page_source(driver)
                        startup_prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                            driver, startup_source, request.target_kind
                        )
                        if startup_prompt_kind and startup_prompt_kind != "app_confirmation":
                            setup_prompt_choices = self._replay_observed_entry_prompt_path(
                                driver,
                                test,
                                discovery,
                                package,
                                request.target_kind,
                                evidence_dir,
                                input_values=input_values,
                                sensitive_input_keys=sensitive_input_keys,
                                launch_activity=activity_hint,
                            )

                    expected_prompt_kind = next(
                        (step.target for step in test.steps if step.action == "prompt_choice"),
                        None,
                    )
                    case_entry_source = safe_page_source(driver)
                    current_prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(driver, case_entry_source, request.target_kind)
                    grouped_entry = (
                        self._session_group_entry(test)
                        if share_sign_in and discovery.authenticated_surface_observed else None
                    )
                    can_reuse = (session_verified and test.sign_in_setup_count) or grouped_entry is not None
                    if share_sign_in and can_reuse and not current_prompt_kind:
                        session_timed_out = session_timed_out or AutopilotDiscoveryService._is_session_timeout_controls(
                            AutopilotDiscoveryService.parse_controls(case_entry_source)
                        )
                        if not session_timed_out:
                            session_navigation = self._restore_signed_in_entry(driver, test, discovery, package)
                            reused_sign_in = session_navigation is not None
                            sensitive_touched = sensitive_touched or reused_sign_in
                    # Only this case's outcome can carry the session forward.
                    session_verified = False
                    if has_prompt_step and reset_for_prompts and (
                        prompt_case_count > 0 or current_prompt_kind != expected_prompt_kind
                    ) and not is_browserstack:
                        application_reset = True
                        if is_device_farm:
                            # Keep the current Appium session alive. Remote-access
                            # endpoints may not accept a second Appium session after
                            # the first one has been quit.
                            try:
                                self._reset_device_farm_prompt_state(
                                    driver,
                                    package,
                                    device_farm_service,
                                    device_farm_session,
                                )
                            except ProviderLifecycleUnavailable as exc:
                                device_farm_prompt_reset_failure = str(exc)[:1200]
                                raise
                            reset_started = time.monotonic()
                            try:
                                reset_source = safe_page_source(driver)
                                reset_ready, reset_reason, _ = self._activate_verified_target(
                                    driver,
                                    package,
                                    activity_hint=activity_hint,
                                    timeout_seconds=15.0,
                                    poll_interval=0.5,
                                    page_source=reset_source,
                                    preserve_known_system_prompt=True,
                                )
                            except Exception as exc:
                                reset_reason = (
                                    "AWS Device Farm could not launch the uploaded app after reinstalling it "
                                    f"to reset its permission state ({type(exc).__name__})."
                                )
                                reset_ready = False
                            if not reset_ready:
                                device_farm_prompt_reset_failure = reset_reason[:1200]
                                raise ProviderLifecycleUnavailable(reset_reason)
                            _LOGGER.info(
                                "autopilot_stage=prompt_reset outcome=ready elapsed_ms=%s",
                                max(0, round((time.monotonic() - reset_started) * 1000)),
                            )
                        else:
                            self._reset_prompt_case_state(
                                driver, package, request.target_kind,
                                allow_launch_after_revoke_failure=is_local_android,
                            )
                            self._activate_application(
                                driver,
                                package,
                                activity_hint,
                                force_launch=True,
                                preserve_known_system_prompt=True,
                            )
                    elif (
                        test_index > 0 and not fresh_browserstack_session and not reused_sign_in
                        and (has_prompt_step or not preserve_paired_state)
                    ):
                        self._reset_to_application(
                            driver,
                            package,
                            activity_hint,
                            preserve_known_system_prompt=has_prompt_step or bool(local_replayable_prompt_ids),
                            use_provider_reset=(
                                not is_device_farm
                                and not (has_prompt_step and preserves_app_confirmation_data)
                                and not (is_local_android and has_discovery_screen and not has_prompt_step)
                            ),
                        )
                        application_reset = True
                    if has_prompt_step:
                        prompt_case_count += 1
                    case_source = safe_page_source(driver)
                    if is_local_android and package and test_index > 0 and not has_prompt_step:
                        case_source = self._recover_local_app_foreground(driver, package, activity_hint, case_source)
                    if local_replayable_prompt_ids and not has_prompt_step:
                        entry_prompt_id = AutopilotDiscoveryService._runtime_prompt_fingerprint(
                            driver, case_source, request.target_kind,
                        )
                        if entry_prompt_id in local_replayable_prompt_ids:
                            setup_prompt_choices.extend(self._replay_observed_entry_prompt_path(
                                driver, test, discovery, package, request.target_kind, evidence_dir,
                                input_values=input_values,
                                sensitive_input_keys=sensitive_input_keys,
                                launch_activity=activity_hint,
                                require_exact_prompt=True,
                            ))
                            case_source = safe_page_source(driver)
                    if video_requested and reused_sign_in:
                        video_status = "suppressed_sensitive_input"
                    elif video_requested:
                        # Prompt state reset finishes before recording starts, so this case's
                        # video begins on the reinstalled app.
                        video_started, video_status = self._start_video_recording(driver)
                    if expected_prompt_kind and AutopilotDiscoveryService._runtime_prompt_kind(
                        driver, case_source, request.target_kind
                    ) == expected_prompt_kind:
                        case_target_ready, case_target_reason = True, "The observed system prompt is active for its recorded branch."
                    else:
                        case_target_ready, case_target_reason, _ = validate_target_surface(
                            driver,
                            expected_package=package,
                            page_source=case_source,
                        )
                    if not case_target_ready:
                        raise ProviderLifecycleUnavailable(case_target_reason)
                    if self._would_repeat_failed_auth_submission(test, discovery):
                        raise ProviderLifecycleUnavailable(
                            "Runtime Discovery submitted the saved sign-in details and could not verify a signed-in screen. "
                            "This case needs a working UAT sign-in."
                        )
                    if reused_sign_in:
                        setup_navigation = session_navigation or []
                        case_to_execute = test.model_copy(update={
                            "steps": test.steps[self._screen_setup_count(test):],
                            "sign_in_setup_count": 0,
                        })
                    else:
                        def prepare_navigation() -> tuple[QTXTestIR, list[dict[str, str]]]:
                            prepared_case = self._resume_at_visible_sign_in_form(
                                driver, test, discovery, package, request.target_kind,
                            )
                            navigation = self._prepare_test_screen(
                                driver,
                                prepared_case,
                                discovery,
                                package,
                                request.target_kind,
                                transient_launch_settle_attempted=transient_launch_settle_attempted,
                                transient_launch_recovery_attempted=transient_launch_recovery_attempted,
                                input_values=input_values,
                                allow_transaction_entries=full_uat_run,
                            )
                            return prepared_case, navigation

                        if is_local_android and package and not has_prompt_step:
                            case_to_execute, setup_navigation = self._prepare_local_case_with_retry(
                                driver, package, activity_hint, prepare_navigation, setup_retry_evidence, stop_requested,
                                first_run_only=not keep_app_state and self._starts_from_first_screen(test, discovery),
                            )
                        else:
                            case_to_execute, setup_navigation = prepare_navigation()
                    evidence = self._execute_test(
                        driver,
                        case_to_execute,
                        evidence_dir,
                        package,
                        request.target_kind,
                        input_values=input_values,
                        sensitive_input_keys=sensitive_input_keys,
                        launch_activity=activity_hint,
                        discovery=discovery,
                        sensitive_context=reused_sign_in or any(
                            item.get("authentication_replayed") == "true"
                            for item in setup_navigation
                        ),
                        allow_recorded_confirmations=full_uat_run,
                        reused_sign_in=reused_sign_in,
                        action_trace=case_actions,
                    )
                    if setup_prompt_choices:
                        evidence["setup_prompt_choices"] = setup_prompt_choices
                    if not reused_sign_in and case_to_execute is not test:
                        evidence["sign_in_form_already_visible"] = True
                    if setup_navigation:
                        evidence["setup_navigation"] = setup_navigation
                    unfinished = int(evidence.get("unfinished_assertions") or 0)
                    if evidence.get("session_timed_out"):
                        session_timed_out = True
                        error = "The app session expired during this case. The remaining steps were not executed."
                    elif unfinished:
                        error = "An unhandled prompt interrupted the case before its remaining assertions."
                    else:
                        error = None
                    status = "blocked" if error else "passed"
                    dependency = error if evidence.get("session_timed_out") else test.dependency
                    sign_in_verified = evidence.get("signed_in_screen_id") or any(
                        hop.get("authentication_replayed") == "true" for hop in setup_navigation
                    )
                    if sign_in_verified:
                        failed_sign_ins = 0
                    if share_sign_in and sign_in_verified:
                        if session_timed_out and not evidence.get("session_timed_out"):
                            evidence["sign_in_recovered_after_timeout"] = True
                            session_timed_out = False
                    session_verified = bool(
                        share_sign_in and status == "passed" and (reused_sign_in or sign_in_verified)
                    )
                except (ProviderLifecycleUnavailable, LocalDeviceUnavailable) as exc:
                    session_verified = False
                    blocked_reason = str(exc)[:1200]
                    if isinstance(exc, SignInNotReached):
                        failed_sign_ins += 1
                        if failed_sign_ins >= _SIGN_IN_ATTEMPTS:
                            blocked_reason = (
                                f"Autopilot signed in {failed_sign_ins} times in a row and could not verify a signed-in screen. "
                                f"It stopped, so that the account is not locked. {blocked_reason}"
                            )[:1200]
                    if isinstance(exc, LocalDeviceUnavailable) or (
                        has_discovery_screen
                        and not has_prompt_step
                        and self._is_target_foreground_failure(blocked_reason)
                    ):
                        target_foreground_failure = blocked_reason
                    evidence = (
                        {"target_package": package, "target_surface_verified": False}
                        if driver is None
                        else safe_app_identity(
                            driver,
                            page_source=safe_page_source(driver),
                            package_hint=package,
                        )
                    )
                    # Keep the evidence location internal; the API route
                    # replaces it with repository asset IDs before returning
                    # the durable result.
                    evidence["evidence_dir"] = str(evidence_dir)
                    if isinstance(exc, SignInNotReached) and driver is not None:
                        screenshot_status = self._keep_sign_in_screenshot(driver, evidence_dir, input_values)
                        if screenshot_status:
                            evidence["screenshot_status"] = screenshot_status
                    elif driver is not None and blocked_reason.startswith(_LOST_ON_THE_MAP):
                        screenshot_status = self._keep_unplaced_page(driver, evidence_dir, input_values)
                        if screenshot_status:
                            evidence["screenshot_status"] = screenshot_status
                    status = "blocked"
                    error = blocked_reason
                    dependency = blocked_reason
                except Exception as exc:
                    # Keep an authenticated assertion failure recoverable. The
                    # next case must still verify its own observed entry.
                    session_verified = reused_sign_in and isinstance(exc, AssertionError)
                    evidence = (
                        {"target_package": package, "target_surface_verified": False}
                        if driver is None
                        else safe_app_identity(
                            driver,
                            page_source=safe_page_source(driver),
                            package_hint=package,
                        )
                    )
                    evidence["evidence_dir"] = str(evidence_dir)
                    status = "failed"
                    error = f"{type(exc).__name__}: {exc}"[:1200]
                    dependency = test.dependency
                    # A password/OTP may be rendered in the native hierarchy
                    # while a failure screenshot is captured. Suppress that
                    # artifact whenever this test touched a sensitive input.
                    if sensitive_touched:
                        evidence["screenshot_status"] = "suppressed_sensitive_input"
                    elif driver is None:
                        evidence["screenshot_status"] = "capture_unavailable"
                    else:
                        try:
                            if not driver.get_screenshot_as_file(str(evidence_dir / "failure.png")):
                                evidence["screenshot_status"] = "capture_unavailable"
                        except Exception:
                            evidence["screenshot_status"] = "capture_unavailable"
                finally:
                    evidence.update(setup_retry_evidence)
                    if case_actions:
                        evidence.setdefault("actions", case_actions)
                    if reused_sign_in:
                        evidence["authenticated_session_reused"] = True
                    if application_reset or fresh_browserstack_session:
                        evidence["application_reset"] = True
                    if video_requested:
                        if video_started:
                            video_path, stopped_status = self._stop_video_recording(
                                driver,
                                evidence_dir / "functional-journey.mp4",
                                suppress=sensitive_touched,
                            )
                            video_status = stopped_status
                            if video_path is not None:
                                evidence["video_path"] = str(video_path)
                        if video_status and video_status != "captured":
                            evidence["video_status"] = video_status
                        elif video_status == "captured":
                            evidence["video_status"] = "captured"
                local_interruption = (
                    appium_url.interruption if isinstance(appium_url, LocalAutopilotTransport) else None
                )
                if local_interruption:
                    status = "blocked"
                    error = dependency = local_interruption
                ends_run = status == "blocked" and self._sign_in_blocker(error)
                if status == "blocked" and not local_interruption:
                    error, dependency = self._with_failed_sign_in(discovery, error, dependency)
                result = AutopilotSuiteTestResult(
                    test_id=test.test_id,
                    title=test.title,
                    status=status,
                    bucket=test.bucket,
                    readiness=test.readiness,
                    dependency=dependency,
                    duration_seconds=round(time.perf_counter() - test_started, 2),
                    error=error,
                    evidence=evidence,
                    observed_runtime_prompts=evidence.pop("observed_runtime_prompts", []),
                    journey=test.journey,
                    page_label=test.page_label,
                    page_url=test.page_url,
                )
                results.append(result)
                if on_case_complete is not None:
                    on_case_complete(result)
                _LOGGER.info(
                    "autopilot_case_result test_id=%s status=%s duration_ms=%s",
                    test.test_id,
                    status,
                    max(0, round((time.perf_counter() - test_started) * 1000)),
                )
                if not request.skip_sign_in and not request.prompt_only and ends_run:
                    break
                if local_interruption and paused_between_cases is not None:
                    # The interrupted action might have run. Keep its case
                    # blocked and let the next session run only untouched cases.
                    paused_between_cases.set()
                    break
            results_by_test_id = {result.test_id: result for result in results}
            return [
                results_by_test_id[test.test_id]
                for test in tests
                if test.test_id in results_by_test_id
            ]
        finally:
            safe_quit(driver)

    @staticmethod
    def _activate_verified_target(
        driver,
        package: str | None,
        *,
        activity_hint: str | None = None,
        timeout_seconds: float = 15.0,
        poll_interval: float = 0.5,
        page_source: str | None = None,
        preserve_known_system_prompt: bool = False,
    ) -> tuple[bool, str, Dict[str, Any]]:
        """Open the selected app and verify its actual foreground surface."""
        return activate_verified_target_surface(
            driver,
            package,
            expected_activity=activity_hint,
            timeout_seconds=timeout_seconds,
            poll_interval=poll_interval,
            page_source=page_source,
            preserve_known_system_prompt=preserve_known_system_prompt,
        )

    @staticmethod
    def _activate_application(
        driver,
        package: str,
        activity: str | None = None,
        *,
        force_launch: bool = False,
        timeout_seconds: float = 15.0,
        preserve_known_system_prompt: bool = False,
    ) -> None:
        ready, reason, _ = activate_verified_target_surface(
            driver,
            package,
            expected_activity=activity,
            timeout_seconds=timeout_seconds,
            poll_interval=0.5,
            page_source=safe_page_source(driver),
            force_launch=force_launch,
            preserve_known_system_prompt=preserve_known_system_prompt,
        )
        if not ready:
            raise ProviderLifecycleUnavailable(reason)

    def _recover_local_app_foreground(
        self, driver, package: str, activity: str | None, page_source: str,
    ) -> str:
        if not android_launcher_package(page_source):
            return page_source
        self._activate_application(
            driver, package, activity, force_launch=True, preserve_known_system_prompt=True,
        )
        _LOGGER.info("autopilot_stage=reopen_from_android_launcher outcome=ready")
        return safe_page_source(driver)

    @classmethod
    def _starts_from_first_screen(cls, test: QTXTestIR, discovery: AutopilotDiscoveryResult | None) -> bool:
        """Whether a first start of the app leads to the case's page without signing in."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        if discovery is None or discovery.authenticated_surface_observed:
            return False  # Clearing the data would end a sign-in that other cases share.
        first = AutopilotDiscoveryService.select_entry_screen(discovery.screens)
        target = next((step.screen_id for step in test.steps if step.screen_id), None)
        return bool(
            first is not None and target
            and cls._safe_discovery_path(discovery, first.screen_id, target) is not None
        )

    def _prepare_local_case_with_retry(
        self, driver, package: str, activity: str | None,
        prepare: Callable[[], tuple[QTXTestIR, list[dict[str, str]]]],
        retry_evidence: dict[str, Any], stop_requested: Event | None,
        first_run_only: bool = False,
    ) -> tuple[QTXTestIR, list[dict[str, str]]]:
        """Retry navigation setup if Android Home or a finished first run is in the way.

        With ``first_run_only``, the page is on the saved route from the first screen
        and the run started without app data, so clearing it again is allowed.
        """
        def prepare_again() -> tuple[QTXTestIR, list[dict[str, str]]]:
            try:
                return prepare()
            except ProviderLifecycleUnavailable as again:
                # An earlier case finished the welcome pages, and the app no
                # longer shows them. Only a first start brings them back.
                if (
                    not first_run_only or not str(again).startswith(_LOST_ON_THE_MAP)
                    or operator_stop_requested() or (stop_requested is not None and stop_requested.is_set())
                ):
                    raise
                retry_evidence["setup_retry_reason"] = "app_data_cleared"
                self._reset_prompt_case_state(driver, package, "android", allow_launch_after_revoke_failure=True)
                self._activate_application(
                    driver, package, activity, force_launch=True, preserve_known_system_prompt=True,
                )
                return prepare()

        try:
            return prepare()
        except ProviderLifecycleUnavailable as exc:
            if (
                self._sign_in_blocker(str(exc)) or operator_stop_requested()
                or (stop_requested is not None and stop_requested.is_set())
            ):
                raise
            source = safe_page_source(driver)
            if not android_launcher_package(source):
                if not str(exc).startswith(_LOST_ON_THE_MAP):
                    raise
                # The case before, or the crawl, can leave a message or a page
                # open that has no recorded way back. Start the app afresh once.
                retry_evidence["setup_retry_reason"] = "app_restarted"
                self._activate_application(
                    driver, package, activity, force_launch=True, preserve_known_system_prompt=True,
                )
                return prepare_again()
            # No test action has been dispatched. Restarting setup here does
            # not replay a transaction or consume a second case outcome.
            retry_evidence["setup_retry_reason"] = "android_home"
            self._recover_local_app_foreground(driver, package, activity, source)
            return prepare_again()

    @staticmethod
    def _reset_device_farm_prompt_state(
        driver,
        package: str | None,
        device_farm_service: Any,
        device_farm_session: Any,
    ) -> None:
        """Uninstall, close Appium, then reinstall the exact upload to reset grants."""
        if not package:
            raise ProviderLifecycleUnavailable(
                "The uploaded Android app package is unavailable for permission-prompt replay."
            )
        if device_farm_session is None or device_farm_service is None:
            raise ProviderLifecycleUnavailable(
                "The active AWS Device Farm session is unavailable for permission-prompt replay."
            )
        remover = getattr(driver, "remove_app", None)
        if not callable(remover):
            raise ProviderLifecycleUnavailable(
                "The AWS Device Farm Appium endpoint cannot uninstall the app to reset its permission prompt."
            )
        try:
            # Appium Python Client returns the WebDriver object from
            # remove_app(); it does not return UiAutomator2's boolean result.
            remover(package)
        except Exception as exc:
            raise ProviderLifecycleUnavailable(
                "AWS Device Farm could not uninstall the app to reset its permission prompt."
            ) from exc
        installed_check = getattr(driver, "is_app_installed", None)
        if not callable(installed_check):
            raise ProviderLifecycleUnavailable(
                "AWS Device Farm cannot verify that the app was uninstalled; its permission state was not reset."
            )
        try:
            still_installed = installed_check(package)
        except Exception as exc:
            raise ProviderLifecycleUnavailable(
                "AWS Device Farm could not verify whether the app was uninstalled."
            ) from exc
        if still_installed is not False:
            raise ProviderLifecycleUnavailable(
                "AWS Device Farm still reports the app installed; its permission state was not reset."
            )
        installer = getattr(device_farm_service, "install_app_in_session", None)
        if not callable(installer):
            raise ProviderLifecycleUnavailable(
                "The AWS Device Farm adapter cannot reinstall the selected app upload in this session."
            )
        # Keep Appium connected while Device Farm installs the selected APK.
        # The active driver is also used below to verify that installation finished.
        try:
            installer(device_farm_session.arn, device_farm_session.app_arn)
        except Exception as exc:
            safe_reason = getattr(exc, "safe_reason", None)
            if not isinstance(safe_reason, str) or not safe_reason.strip():
                safe_reason = (
                    "AWS Device Farm could not reinstall the selected app upload after resetting its permission state."
                )
            raise ProviderLifecycleUnavailable(safe_reason) from None
        verify_started = time.monotonic()
        for attempt in range(60):
            try:
                installed = installed_check(package) is True
            except Exception:
                installed = False
            if installed:
                _LOGGER.info(
                    "autopilot_stage=prompt_reinstall_verify outcome=success poll_count=%s elapsed_ms=%s",
                    attempt + 1,
                    max(0, round((time.monotonic() - verify_started) * 1000)),
                )
                return
            if attempt < 59:
                time.sleep(0.5)
        _LOGGER.warning(
            "autopilot_stage=prompt_reinstall_verify outcome=timeout poll_count=60"
        )
        raise ProviderLifecycleUnavailable(
            "AWS Device Farm accepted the app reinstall request, but Appium did not confirm "
            "that the uploaded app was installed."
        )

    @staticmethod
    def _reset_prompt_case_state(
        driver, package: str | None, target_kind: str, *, allow_launch_after_revoke_failure: bool = False,
    ) -> None:
        """Re-arm native prompt state before replaying another prompt branch.

        Permission dialogs are stateful: dismissing/granting one branch usually
        prevents the next case in the same Appium session from seeing the same
        prompt. Reset only the AUT's state, never device-wide Location settings.
        """
        if not package:
            raise ProviderLifecycleUnavailable(
                "The application identity is unavailable, so its prompt state cannot be reset safely."
            )
        execute_script = getattr(driver, "execute_script", None)
        if not callable(execute_script):
            raise ProviderLifecycleUnavailable(
                "The provider cannot reset native prompt state in this session; run this branch on a resettable device."
            )
        if str(target_kind or "").casefold() == "ios":
            # XCUITest exposes permission reset by service for Simulator and
            # supported real-device versions. Try the known permission services
            # because the app's prompt type is intentionally not inferred from
            # a guessed control or a user-entered value.
            services = (
                "location", "camera", "photos", "microphone", "contacts",
                "calendar", "reminders", "bluetooth", "motion", "health",
                "homekit", "medialibrary", "siri", "speech",
            )
            reset_count = 0
            for service in services:
                try:
                    execute_script("mobile: resetPermission", {"service": service})
                    reset_count += 1
                except Exception:
                    continue
            if not reset_count:
                raise ProviderLifecycleUnavailable(
                    "The iOS provider could not reset app permission state. Use a simulator or a device provider that supports XCUITest mobile: resetPermission."
                )
            return

        # Android's package-manager clear stops the selected application as
        # part of the reset. A separate Appium terminate call can falsely fail
        # on devices that report PID 0 after the real app process exits.
        try:
            execute_script("mobile: clearApp", {"appId": package})
        except Exception as exc:
            raise ProviderLifecycleUnavailable(
                f"The provider could not clear app data to replay this Android prompt ({type(exc).__name__})."
            ) from exc
        try:
            AutopilotSuiteService._revoke_android_prompt_permissions(driver, package, app_stopped=True)
        except ProviderLifecycleUnavailable as exc:
            if not allow_launch_after_revoke_failure or isinstance(exc.__cause__, LocalDeviceUnavailable):
                raise
            # Some Android builds refuse bulk revocation even after clearApp.
            # Relaunch and require the observed prompt to be present before
            # running its choice. A successful clear alone proves no outcome.
            _LOGGER.info("Autopilot will verify the permission prompt after clearing local app data.")

    @staticmethod
    def _revoke_android_prompt_permissions(
        driver, package: str, *, app_stopped: bool = False
    ) -> None:
        """Revoke only the AUT's runtime grants before replaying Android prompts."""
        execute_script = getattr(driver, "execute_script", None)
        if not callable(execute_script):
            raise ProviderLifecycleUnavailable(
                "The Android provider cannot revoke runtime permissions for this app; use a resettable Appium device."
            )
        if not app_stopped:
            terminator = getattr(driver, "terminate_app", None)
            if not callable(terminator):
                raise ProviderLifecycleUnavailable(
                    "The Android provider cannot stop the app before resetting its permission prompt."
                )
            try:
                terminator(package)
            except Exception as exc:
                raise ProviderLifecycleUnavailable(
                    f"The provider could not stop the app before resetting Android permissions ({type(exc).__name__})."
                ) from exc
        try:
            execute_script(
                "mobile: changePermissions",
                {
                    "permissions": "all",
                    "action": "revoke",
                    "target": "pm",
                    "appPackage": package,
                },
            )
        except Exception as exc:
            raise ProviderLifecycleUnavailable(
                "The Android provider could not revoke this app's runtime permissions "
                "with mobile: changePermissions; use a provider that supports the UiAutomator2 permission API."
            ) from exc

    @staticmethod
    def _reset_to_application(
        driver,
        package: str | None,
        activity: str | None = None,
        preserve_known_system_prompt: bool = False,
        use_provider_reset: bool = True,
    ) -> None:
        if not package:
            return
        activity = str(activity or "").strip() or None
        explicit_starter = getattr(driver, "start_activity", None)
        if activity and callable(explicit_starter):
            # Reopen the observed Android entry activity, then verify that the
            # app actually reached the foreground before replaying a case.
            terminator = getattr(driver, "terminate_app", None)
            if callable(terminator):
                try:
                    terminator(package)
                except Exception:
                    # The verified launch below is still the authoritative check.
                    pass
            time.sleep(0.5)
            AutopilotSuiteService._activate_application(
                driver,
                package,
                activity,
                force_launch=True,
                preserve_known_system_prompt=preserve_known_system_prompt,
            )
            return

        # Provider reset is useful when available, but it is not proof that the
        # selected app is foreground. Hosted Android devices can briefly expose
        # Play Services or the launcher while a cold start is still settling.
        resetter = getattr(driver, "reset", None)
        if use_provider_reset and callable(resetter):
            try:
                resetter()
                time.sleep(1.8)
            except Exception:
                # Some providers do not expose a session reset endpoint.
                pass

        terminator = getattr(driver, "terminate_app", None)
        activator = getattr(driver, "activate_app", None)
        if callable(terminator) and callable(activator):
            try:
                terminator(package)
                time.sleep(0.5)
                activator(package)
                time.sleep(2.0)
            except Exception:
                # Continue to the bounded verified-launch fallback below.
                pass

        ready, reason, _ = AutopilotSuiteService._activate_verified_target(
            driver,
            package,
            activity_hint=activity,
            timeout_seconds=15.0,
            poll_interval=0.5,
            preserve_known_system_prompt=preserve_known_system_prompt,
        )
        if not ready:
            raise ProviderLifecycleUnavailable(reason)

    @staticmethod
    def _auth_submit_label(value: str | None) -> bool:
        normalized = re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()
        return normalized in {
            "login",
            "log in",
            "sign in",
            "sign in to account",
            "continue to account",
            "continue",
            "next",
            "unlock",
            "authenticate",
            "submit",
        }

    @classmethod
    def _is_observed_password_follow_up(
        cls, discovery: AutopilotDiscoveryResult, screen: DiscoveredScreen,
    ) -> bool:
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        incoming_submissions = [
            edge
            for edge in discovery.transitions
            if edge.to_screen_id == screen.screen_id and edge.action == "tap"
            and edge.from_screen_id != screen.screen_id and cls._auth_submit_label(edge.control_label)
        ]
        if not incoming_submissions:
            return False
        screens = {item.screen_id: item for item in discovery.screens}
        for edge in incoming_submissions:
            previous = screens.get(edge.from_screen_id)
            if previous is None:
                continue
            submit = AutopilotDiscoveryService._auth_submit_control(previous.controls, include_disabled=True)
            if submit is None or submit.control_id != edge.control_id:
                continue
            credential_kinds = {
                AutopilotDiscoveryService._credential_hint(control)
                for control in AutopilotDiscoveryService._credential_controls(previous)
            }
            if credential_kinds == {"password"} and AutopilotDiscoveryService._is_distinct_password_step(previous, screen):
                return True
        return False

    @classmethod
    def _would_repeat_failed_auth_submission(
        cls,
        test: QTXTestIR,
        discovery: AutopilotDiscoveryResult | None,
    ) -> bool:
        if discovery is None or discovery.authenticated_surface_observed:
            return False
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        reason = (discovery.stop_reason or "").casefold()
        response_stayed_on_form = any(message in reason for message in (
            "sign-in returned to the same screen",
            "sign-in form stayed unchanged after bounded submission",
            "the app returned to its sign-in form",
        ))
        explicit_failure = any(message in reason for message in (
            "app rejected the saved uat sign-in details",
            "uat account is locked",
            "app reported a network or service error after sign-in",
        ))
        if not response_stayed_on_form and not explicit_failure:
            return False
        screens = {screen.screen_id: screen for screen in discovery.screens}
        observed_sign_in_steps: set[tuple[str, str, str]] = set()
        if response_stayed_on_form and not explicit_failure:
            # Cases may stop on an earlier sign-in screen that discovery
            # reached. Only the exact recorded transition is replayable.
            form_screens = {
                screen.screen_id for screen in discovery.screens
                if (fields := AutopilotDiscoveryService._credential_controls(screen))
                and all(AutopilotDiscoveryService._credential_hint(field) != "otp" for field in fields)
            }
            observed_sign_in_steps = {
                (edge.from_screen_id, edge.control_id, edge.to_screen_id) for edge in discovery.transitions
                if edge.action == "tap" and edge.to_screen_id != edge.from_screen_id
                and edge.from_screen_id in form_screens and edge.to_screen_id in form_screens
            }
        for step in test.steps:
            if step.action not in {"tap", "click"} or not step.screen_id:
                continue
            screen = screens.get(step.screen_id)
            if screen is None:
                continue
            credentials_present = any(
                control.input_capable
                and control.input_kind == "credential"
                and control.enabled
                for control in screen.controls
            )
            if not credentials_present:
                continue
            controls = [
                item for item in screen.controls
                if cls._auth_submit_label(item.semantic_label) and (
                    any(
                        locator.strategy == step.locator_strategy and locator.value == step.locator_value
                        for locator in item.locators
                    )
                    or (
                        step.target
                        and cls._normalize_screen_text(item.semantic_label)
                        == cls._normalize_screen_text(step.target)
                    )
                )
            ]
            if controls and not any(
                (screen.screen_id, control.control_id, step.expected_resulting_screen_id) in observed_sign_in_steps
                for control in controls
            ):
                return True
        return False

    @staticmethod
    def _normalize_screen_text(value: str | None) -> str:
        return re.sub(r"\s+", " ", str(value or "").casefold().replace("_", " ").replace("-", " ")).strip()

    @classmethod
    def _screen_tokens(cls, screen) -> set[str]:
        generic = {
            "button", "view", "control", "image", "imageview", "textview", "edittext",
            "field", "input", "container", "scrollview", "linearlayout", "framelayout",
        }
        tokens: set[str] = set()
        for control in screen.controls:
            for value in (
                control.semantic_label,
                control.text,
                control.content_description,
                control.resource_id,
            ):
                token = cls._normalize_screen_text(value)
                if len(token) < 3 or token in generic:
                    continue
                tokens.add(token)
                if "/" in token:
                    suffix = token.rsplit("/", 1)[-1]
                    if len(suffix) >= 3 and suffix not in generic:
                        tokens.add(suffix)
        return tokens

    @classmethod
    def _saved_twice(cls, left, right) -> bool:
        """Whether the crawl saved one page twice, for example with another question open."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        name = cls._normalize_screen_text(left.page_label)
        if not name or name != cls._normalize_screen_text(right.page_label):
            return False
        if (left.package_name or "", left.activity_name or "") != (right.package_name or "", right.activity_name or ""):
            return False
        if AutopilotDiscoveryService._active_tab_labels(left.controls) != AutopilotDiscoveryService._active_tab_labels(right.controls):
            return False
        if sorted(item.input_kind for item in left.controls if item.input_kind) != sorted(
            item.input_kind for item in right.controls if item.input_kind
        ):
            return False
        left_tokens, right_tokens = cls._screen_tokens(left), cls._screen_tokens(right)
        smaller = min(len(left_tokens), len(right_tokens))
        return bool(smaller) and len(left_tokens & right_tokens) / smaller >= 0.5

    @classmethod
    def _screens_equivalent(cls, left, right) -> bool:
        """Return whether two provider states are the same replay surface.

        BrowserStack/Appium can expose the same mobile page twice with a
        different fingerprint when dynamic copy or a carousel value changes.
        A case generated for the first copy must still be executable when the
        fresh session opens on the second copy.  Keep package/activity and
        credential shape strict, then compare normalised control signatures.
        """
        if left is None or right is None:
            return False
        if (left.package_name or "") != (right.package_name or ""):
            return False
        if (left.activity_name or "") != (right.activity_name or ""):
            return False
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        if AutopilotDiscoveryService._active_tab_labels(left.controls) != AutopilotDiscoveryService._active_tab_labels(right.controls):
            return False

        def signature(control):
            label = re.sub(r"\d+", "<n>", cls._normalize_screen_text(control.semantic_label))
            resource = re.sub(r"\d+", "<n>", cls._normalize_screen_text(control.resource_id))
            return (control.class_name or "", resource, label, control.input_kind or "")

        left_items = {signature(item) for item in left.controls if item.enabled}
        right_items = {signature(item) for item in right.controls if item.enabled}
        if not left_items or not right_items:
            return False
        left_inputs = sorted(item[3] for item in left_items if item[3])
        right_inputs = sorted(item[3] for item in right_items if item[3])
        if left_inputs != right_inputs:
            return False
        return len(left_items & right_items) / len(left_items | right_items) >= 0.78

    @classmethod
    def _identify_discovered_screen(
        cls,
        driver,
        discovery: AutopilotDiscoveryResult,
        package: str | None,
        *,
        page_source: str | None = None,
    ):
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        source = safe_page_source(driver) if page_source is None else page_source
        identity = safe_app_identity(driver, page_source=source, package_hint=package)
        try:
            controls = AutopilotDiscoveryService.parse_controls(source or "")
            fingerprint = AutopilotDiscoveryService.fingerprint(
                identity.get("package"),
                identity.get("activity"),
                controls,
            )
            exact = next(
                (screen for screen in discovery.screens if screen.fingerprint == fingerprint),
                None,
            )
            if exact is not None:
                return exact
        except Exception:
            pass

        haystack = cls._normalize_screen_text(source)
        current_package = cls._normalize_screen_text(identity.get("package") or package)
        eligible_screens = [
            screen
            for screen in discovery.screens
            if not (
                current_package
                and screen.package_name
                and cls._normalize_screen_text(screen.package_name) != current_package
            )
        ]
        screen_tokens = {screen.screen_id: cls._screen_tokens(screen) for screen in eligible_screens}
        token_owners: dict[str, set[str]] = {}
        for screen_id, tokens in screen_tokens.items():
            for token in tokens:
                token_owners.setdefault(token, set()).add(screen_id)
        # Two saved copies of one page do not compete with each other.
        copies = {
            screen.screen_id: {screen.screen_id} | {
                other.screen_id for other in eligible_screens
                if other is not screen and cls._saved_twice(screen, other)
            }
            for screen in eligible_screens
        }

        ranked: list[tuple[int, float, int, object]] = []
        for screen in eligible_screens:
            tokens = screen_tokens[screen.screen_id]
            if not tokens:
                continue
            matches = sum(token in haystack for token in tokens)
            unique_matches = sum(
                token in haystack and token_owners[token] <= copies[screen.screen_id]
                for token in tokens
            )
            ranked.append((unique_matches, matches / len(tokens), matches, screen))
        ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        if not ranked:
            return None

        # "Text" on the settings page is also part of the note field's name. A page
        # that is there almost completely outweighs a few words of another one.
        fullest = max(ranked, key=lambda item: (item[1], item[2]))
        if fullest[2] >= 3 and fullest[1] - ranked[0][1] >= 0.4:
            ranked.sort(key=lambda item: (item[1], item[2]), reverse=True)
        unique_matches, score, matches, best = ranked[0]
        ranked = [ranked[0], *(item for item in ranked[1:] if item[3].screen_id not in copies[best.screen_id])]
        runner_up_unique_matches = ranked[1][0] if len(ranked) > 1 else 0
        package_matches = bool(
            current_package
            and best.package_name
            and cls._normalize_screen_text(best.package_name) == current_package
        )
        # A single distinctive, observed app control can identify a sparse
        # hosted hierarchy. Require an exact app-package match and a token
        # unique to this screen so generic/loading surfaces remain unknown.
        if unique_matches >= 1 and package_matches and unique_matches > runner_up_unique_matches:
            return best

        runner_up_score = ranked[1][1] if len(ranked) > 1 else 0.0
        if matches >= 2 and score >= 0.40 and score - runner_up_score >= 0.10:
            return best
        return None

    @classmethod
    def _safe_discovery_path(
        cls,
        discovery: AutopilotDiscoveryResult,
        start_screen_id: str,
        target_screen_id: str,
        *,
        allow_authentication: bool = False,
        allow_transaction_entries: bool = False,
    ):
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        if start_screen_id == target_screen_id:
            return []
        screens = {screen.screen_id: screen for screen in discovery.screens}
        if start_screen_id not in screens or target_screen_id not in screens:
            return None
        queue: list[tuple[str, list[tuple[object, object]]]] = [(start_screen_id, [])]
        visited = {start_screen_id}
        while queue:
            source_id, path = queue.pop(0)
            source = screens[source_id]
            credential_screen = bool(AutopilotDiscoveryService._credential_controls(source))
            auth_submit = (
                AutopilotDiscoveryService._auth_submit_control(
                    source.controls, include_disabled=allow_authentication and discovery.target_kind == "android",
                )
                if credential_screen
                else None
            )
            for transition in discovery.transitions:
                if (
                    transition.from_screen_id != source_id
                    or transition.to_screen_id not in screens
                    or AutopilotDiscoveryService._is_session_timeout(screens[transition.to_screen_id])
                    or transition.action not in {"tap", "scroll", "back"}
                    or transition.to_screen_id in visited
                ):
                    continue
                if transition.action in {"scroll", "back"}:
                    if credential_screen:
                        continue
                    if transition.action == "back" and (
                        discovery.target_kind != "android"
                        or transition.prompt_path
                        or AutopilotDiscoveryService._credential_controls(screens[transition.to_screen_id])
                    ):
                        continue
                    next_path = path + [(transition, None)]
                    if transition.to_screen_id == target_screen_id:
                        return next_path
                    visited.add(transition.to_screen_id)
                    queue.append((transition.to_screen_id, next_path))
                    continue
                control = next(
                    (item for item in source.controls if item.control_id == transition.control_id),
                    None,
                )
                is_authentication_submit = bool(
                    credential_screen
                    and auth_submit is not None
                    and control is not None
                    and control.control_id == auth_submit.control_id
                )
                is_transaction_entry = bool(
                    allow_transaction_entries
                    and control is not None
                    and control.risk == "review"
                    and (
                        AutopilotDiscoveryService._is_transaction_navigation_entry(control.semantic_label)
                        or (
                            discovery.full_uat_exploration
                            and AutopilotDiscoveryService._is_named_uat_navigation_control(control)
                        )
                    )
                )
                if (
                    control is None
                    # Replaying this recorded credential form fills its fields
                    # and revalidates the live submit before it can be tapped.
                    or not control.enabled and not is_authentication_submit
                    or control.input_capable
                    or (control.risk != "safe" and not is_transaction_entry)
                    or credential_screen
                    and not (allow_authentication and is_authentication_submit)
                    or not credential_screen
                    and not control.clickable
                    and not AutopilotDiscoveryService._is_auth_entry_control(control.semantic_label)
                ):
                    continue
                next_path = path + [(transition, control)]
                if transition.to_screen_id == target_screen_id:
                    return next_path
                visited.add(transition.to_screen_id)
                queue.append((transition.to_screen_id, next_path))
        return None

    @staticmethod
    def _step_locator_available(driver, step: QTXIRStep, locator_map: Dict[str, str]) -> bool:
        candidates = []
        if step.locator_strategy and step.locator_value and step.locator_strategy in locator_map:
            candidates.append((step.locator_strategy, step.locator_value))
        candidates.extend(
            (item.strategy, item.value)
            for item in step.locator_fallbacks
            if item.strategy in locator_map
            and (item.strategy, item.value) not in candidates
        )
        for strategy, value in candidates:
            try:
                element = driver.find_element(locator_map[strategy], value)
                if not hasattr(element, "is_displayed") or element.is_displayed():
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _route_control_element(driver, control, locator_map: Dict[str, str]):
        priority = {"id": 0, "accessibility_id": 1, "xpath": 2, "css": 3}
        candidates = sorted(
            (
                item for item in control.locators
                if item.strategy in locator_map and item.confidence >= 0.70
            ),
            key=lambda item: (-item.confidence, priority.get(item.strategy, 10), item.value),
        )
        for locator in candidates:
            try:
                element = driver.find_element(locator_map[locator.strategy], locator.value)
                if hasattr(element, "is_enabled") and not element.is_enabled():
                    continue
                if hasattr(element, "is_displayed") and not element.is_displayed():
                    continue
                return element
            except Exception:
                continue
        return None

    def _replay_transition_confirmation(self, driver, discovery, transition, source, target_kind, locator_map):
        """Apply a confirmation already observed on this exact UAT transition."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        if not transition.prompt_path:
            return None
        origin = next((screen for screen in discovery.screens if screen.screen_id == transition.from_screen_id), None)
        signs_in = origin is not None and bool(AutopilotDiscoveryService._credential_controls(origin))
        if not discovery.full_uat_exploration and not signs_in:
            return None
        live = AutopilotDiscoveryService._runtime_prompt_observation(
            driver, source, Path("."), target_kind, persist_evidence=False,
        )
        if live is None or live.kind != "app_confirmation":
            return None
        for reference in transition.prompt_path:
            recorded = next((prompt for prompt in discovery.runtime_prompts if prompt.prompt_id == reference.prompt_id), None)
            if recorded is None or recorded.kind != live.kind:
                continue
            live_options = {(choice.key, choice.decision) for choice in live.choices}
            recorded_options = {(choice.key, choice.decision) for choice in recorded.choices}
            if live.prompt_id != recorded.prompt_id and live_options != recorded_options:
                continue
            choice = next((choice for choice in live.choices if choice.key == reference.choice_key), None)
            if choice is None:
                continue
            element = self._route_control_element(driver, choice, locator_map)
            if element is None:
                return None
            element.click()
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                frame = safe_page_source(driver)
                if AutopilotDiscoveryService._runtime_prompt_fingerprint(driver, frame, target_kind) != live.prompt_id:
                    return choice.key
                time.sleep(0.25)
            raise ProviderLifecycleUnavailable("The recorded confirmation choice did not dismiss the UAT prompt.")
        return None

    @staticmethod
    def _fill_observed_sign_in(driver, discovery, screen, control, input_values, package, target_kind):
        """Enter the approved credentials and return the enabled sign-in control, not yet tapped."""
        from appium.webdriver.common.appiumby import AppiumBy

        from app.services.autopilot_discovery import AutopilotDiscoveryService

        checkpoint_reason = AutopilotDiscoveryService._authentication_checkpoint_reason(
            screen,
            input_values,
        )
        if checkpoint_reason:
            raise ProviderLifecycleUnavailable(checkpoint_reason)
        for credential in AutopilotDiscoveryService._credential_controls(screen):
            value = AutopilotDiscoveryService._credential_value(
                screen.screen_id,
                credential,
                input_values,
            )
            if value is None:
                raise ProviderLifecycleUnavailable(
                    f"The saved {AutopilotDiscoveryService._credential_hint(credential)} input is unavailable "
                    "for the observed sign-in form."
                )
            field = AutopilotDiscoveryService._find_discovered_element(
                driver,
                credential,
                AppiumBy,
            )
            credential_hint = AutopilotDiscoveryService._credential_hint(credential)
            enter_observed_text(
                driver,
                field,
                value,
                target_kind="ios" if str(target_kind).casefold() == "ios" else "android",
                verify_text=credential_hint == "username",
                prefer_element_entry=credential_hint in {"password", "otp"},
            )
        refreshed_submit = AutopilotDiscoveryService._refresh_auth_submit(
            driver,
            screen.model_copy(deep=True),
            package,
            discovery.target_activity,
        )
        if (
            refreshed_submit is None
            or refreshed_submit.semantic_label != control.semantic_label
            or not refreshed_submit.enabled
        ):
            raise ProviderLifecycleUnavailable(
                "The observed sign-in action did not become enabled after entering the approved credentials. "
                "The sign-in was not submitted."
            )
        return refreshed_submit

    def _sign_in_again_after_question(self, driver, discovery, transition, input_values, package, target_kind) -> bool:
        """Send the sign-in a second time when agreeing to the app's question left its form open."""
        from appium.webdriver.common.appiumby import AppiumBy

        from app.services.autopilot_discovery import AutopilotDiscoveryService

        question = AutopilotDiscoveryService._asked_question(discovery.runtime_prompts, transition.prompt_path)
        origin = next((screen for screen in discovery.screens if screen.screen_id == transition.from_screen_id), None)
        control = AutopilotDiscoveryService._auth_submit_control(origin.controls, include_disabled=True) if origin else None
        if (
            question is None or control is None or str(input_values.get("__auth_approved") or "") != "1"
            or not AutopilotDiscoveryService._agreed(question, transition.prompt_path)
            or any(
                AutopilotDiscoveryService._credential_hint(item) == "otp"
                for item in AutopilotDiscoveryService._credential_controls(origin)
            )
        ):
            return False
        submit = self._fill_observed_sign_in(driver, discovery, origin, control, input_values, package, target_kind)
        AutopilotDiscoveryService._submit_observed_auth(
            driver, submit, AutopilotDiscoveryService._find_discovered_element(driver, submit, AppiumBy), target_kind,
            password_follow_up=self._is_observed_password_follow_up(discovery, origin),
        )
        return True

    def _settle_authenticated_tabs(
        self, driver, discovery, transition, source, expected_tabs, target_kind, locator_map, *,
        prior_feedback=None, landing=None, package=None, input_values=None,
    ):
        """Wait for the observed signed-in screen after a login submission."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        deadline = time.monotonic() + 30.0
        choice_key = None
        form_polls, signed_in_again = 0, False
        while time.monotonic() < deadline:
            live_tabs = AutopilotDiscoveryService._active_tab_labels(AutopilotDiscoveryService.parse_controls(source))
            prompt = AutopilotDiscoveryService._runtime_prompt_kind(driver, source, target_kind)
            if not prompt:
                if expected_tabs and live_tabs == expected_tabs:
                    return source, choice_key
                if not expected_tabs and landing is not None:
                    reached = self._identify_discovered_screen(driver, discovery, package, page_source=source)
                    if reached is not None and reached.screen_id == landing.screen_id:
                        return source, choice_key
            if choice_key is None and transition.prompt_path:
                choice_key = self._replay_transition_confirmation(
                    driver, discovery, transition, source, target_kind, locator_map,
                )
            feedback = AutopilotDiscoveryService._auth_feedback_code(source)
            if feedback and feedback != prior_feedback:
                raise ProviderLifecycleUnavailable(AutopilotDiscoveryService._auth_feedback_reason(feedback))
            if choice_key and not signed_in_again and not prompt:
                reached = self._identify_discovered_screen(driver, discovery, package, page_source=source)
                form_polls = form_polls + 1 if reached and reached.screen_id == transition.from_screen_id else 0
                if form_polls >= 6:
                    signed_in_again = True
                    if self._sign_in_again_after_question(
                        driver, discovery, transition, input_values or {}, package, target_kind,
                    ):
                        choice_key = None
                        deadline = time.monotonic() + 30.0
            time.sleep(0.5)
            source = safe_page_source(driver)
        raise SignInNotReached(
            "Login did not reach the observed signed-in screen within 30 seconds. "
            + self._after_sign_in(driver, discovery, transition.from_screen_id, package, source)
        )

    def _after_sign_in(self, driver, discovery, form_id: str, package: str | None, source: str) -> str:
        """Say what the app shows after a sign-in that led nowhere, without its private text."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        controls = AutopilotDiscoveryService.parse_controls(source)
        tabs = AutopilotDiscoveryService._active_tab_labels(controls)
        messages = sorted(self._validation_messages(source))
        reached = self._identify_discovered_screen(driver, discovery, package, page_source=source) if discovery else None
        if AutopilotDiscoveryService._is_session_timeout_controls(controls):
            seen = "The app says that the session has expired."
        elif tabs:
            seen = f"The app opened with another tab selected: {', '.join(tabs)}."
        elif reached is not None and reached.screen_id == form_id:
            seen = "The app still shows its sign-in form."
        elif reached is not None:
            seen = f"The app shows {self._screen_reference(reached)}."
        else:
            seen = "The app shows a screen that is not in the map."
        return f"{seen} Its message: {messages[0][:200]}" if messages else seen

    @staticmethod
    def _shows_typed_value(source: str, input_values: Dict[str, str]) -> bool:
        shown = html.unescape(source).casefold()
        return any(
            key != "__auth_approved" and not key.startswith(SERVER_ADDRESS_PREFIX)
            and len(str(value)) >= 3 and str(value).casefold() in shown
            for key, value in input_values.items()
        )

    @staticmethod
    def _keep_sign_in_screenshot(driver, evidence_dir: Path, input_values: Dict[str, str]) -> str | None:
        """Keep a picture of a failed sign-in, unless a typed value is readable on the screen."""
        try:
            if AutopilotSuiteService._shows_typed_value(safe_page_source(driver), input_values):
                return "suppressed_sensitive_input"
            if driver.get_screenshot_as_file(str(evidence_dir / "failure.png")):
                return None
        except Exception:
            pass
        return "capture_unavailable"

    @classmethod
    def _keep_unplaced_page(cls, driver, evidence_dir: Path, input_values: Dict[str, str]) -> str | None:
        """Keep the page that the saved map could not place, unless it shows sign-in data."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        try:
            source = safe_page_source(driver)
            if any(control.input_kind == "credential" for control in AutopilotDiscoveryService.parse_controls(source)):
                return "suppressed_sensitive_input"
            status = cls._keep_sign_in_screenshot(driver, evidence_dir, input_values)
            if status is None:
                (evidence_dir / "failure.xml").write_text(
                    AutopilotDiscoveryService._redact_page_source(source), encoding="utf-8",
                )
            return status
        except Exception:
            return "capture_unavailable"

    @staticmethod
    def _screen_setup_count(test: QTXTestIR) -> int:
        """Skip a recorded route only once the case's own screen is reverified."""
        prefix = test.sign_in_setup_count
        # An acceptance case walks the whole way from the first signed-in page.
        if not test.observed_start_screen_id or test.bucket == "uat":
            return prefix
        for index, step in enumerate(test.steps[prefix:], start=prefix):
            if step.screen_id == test.observed_start_screen_id and step.action != "launch_app":
                return index
            if step.action not in {"launch_app", "tap", "click", "scroll", "wait_for_state"}:
                break
            if not step.safe_for_autopilot:
                break
        return prefix

    @classmethod
    def _session_group_entry(cls, test: QTXTestIR) -> QTXIRStep | None:
        """Locate the starting screen for a compatible in-session check."""
        if test.bucket in {"installation", "permissions", "security", "resilience", "compatibility", "integration", "sit"}:
            return None
        steps = test.steps[test.sign_in_setup_count:]
        isolated_actions = {"prompt_choice", "reset", "reset_state", "background_app", "restore_app", "fill", "clear", "select"}
        if any(
            step.action in isolated_actions or not step.safe_for_autopilot
            or (step.action in {"tap", "click", "press"} and bool(re.search(
                r"^(?:sign[ -]?(?:in|out)|log[ -]?(?:in|out)|delete|submit|confirm|save|pay now|send now)\b",
                step.target or "", re.I,
            )))
            for step in steps
        ):
            return None
        return next((step for step in test.steps[cls._screen_setup_count(test):] if step.screen_id), None)

    @classmethod
    def _group_screen_checks(cls, tests: list[QTXTestIR]) -> list[QTXTestIR]:
        """Keep isolation boundaries and run adjacent compatible cases by entry screen."""
        grouped: list[QTXTestIR] = []
        by_screen: dict[str, list[QTXTestIR]] = {}
        for test in tests:
            entry = cls._session_group_entry(test)
            if entry is not None:
                by_screen.setdefault(entry.screen_id, []).append(test)
                continue
            for checks in by_screen.values():
                grouped.extend(checks)
            by_screen.clear()
            grouped.append(test)
        for checks in by_screen.values():
            grouped.extend(checks)
        return grouped

    @classmethod
    def _recorded_hop(cls, discovery, current, entry, visited: set[str]):
        """Return the first step of the shortest recorded way from one signed-in page to another."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        screens = {
            screen.screen_id: screen for screen in discovery.screens
            if not cls._screen_has_credential_fields(screen) and not AutopilotDiscoveryService._is_session_timeout(screen)
        }
        ways: dict[str, list[tuple[Any, str]]] = {}
        for edge in discovery.transitions:
            source, target = screens.get(edge.from_screen_id), screens.get(edge.to_screen_id)
            if source is None or target is None or source is target or edge.prompt_path:
                continue
            if edge.action == "back":
                ways.setdefault(source.screen_id, []).append((None, target.screen_id))
            elif edge.action == "tap":
                control = next((item for item in source.controls if item.control_id == edge.control_id), None)
                if control is not None and AutopilotDiscoveryService._can_reopen_observed_control(
                    control, include_transaction_journeys=True,
                ):
                    ways.setdefault(source.screen_id, []).append((control, target.screen_id))
                # Android's Back returns from a page to the one that opened it.
                if not any(is_primary_tab(item.semantic_label) for item in target.controls):
                    ways.setdefault(target.screen_id, []).append((None, source.screen_id))
        queue = deque([(current.screen_id, None)])
        seen = {current.screen_id, *visited}
        while queue:
            screen_id, first = queue.popleft()
            for control, target_id in ways.get(screen_id, []):
                if target_id in seen:
                    continue
                hop = first or (control, target_id)
                if target_id == entry.screen_id:
                    return hop
                seen.add(target_id)
                queue.append((target_id, hop))
        return None

    def _restore_signed_in_entry(
        self, driver, test: QTXTestIR, discovery: AutopilotDiscoveryResult, package: str,
    ) -> list[dict[str, str]] | None:
        """Re-anchor a case at the observed post-login screen before omitting its setup."""
        from appium.webdriver.common.appiumby import AppiumBy
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        steps = test.steps[self._screen_setup_count(test):]
        if not steps or self._session_group_entry(test) is None:
            return None
        screens = {screen.screen_id: screen for screen in discovery.screens}
        entry_step = next(step for step in steps if step.screen_id)
        entry = screens.get(entry_step.screen_id)
        if entry is None or self._screen_has_credential_fields(entry):
            return None
        expected_tabs = AutopilotDiscoveryService._active_tab_labels(entry.controls) if entry else ()
        locator_map = {"accessibility_id": AppiumBy.ACCESSIBILITY_ID, "id": AppiumBy.ID, "xpath": AppiumBy.XPATH}
        tab_label = expected_tabs[0] if len(expected_tabs) == 1 else ""
        navigation: list[dict[str, str]] = []
        visited: set[str] = set()

        for _ in range(5):
            source = safe_page_source(driver)
            ready, _, _ = validate_target_surface(driver, expected_package=package, page_source=source)
            if not ready or AutopilotDiscoveryService._runtime_prompt_kind(driver, source, "android"):
                return None
            controls = AutopilotDiscoveryService.parse_controls(source)
            if AutopilotDiscoveryService._is_session_timeout_controls(controls):
                return None
            live_tabs = AutopilotDiscoveryService._active_tab_labels(controls)
            if len(expected_tabs) == 1 and live_tabs == expected_tabs and test.sign_in_setup_count and entry_step.locator_value:
                if self._step_locator_available(driver, entry_step, locator_map):
                    return navigation
            current = self._identify_discovered_screen(driver, discovery, package)
            if current is not None and (
                current.screen_id == entry.screen_id or self._screens_equivalent(current, entry)
            ):
                return navigation if (
                    not entry_step.locator_value or self._step_locator_available(driver, entry_step, locator_map)
                ) else None
            if len(expected_tabs) != 1:
                # Some apps do not report which tab is selected. Walk back the way
                # that the crawl recorded, one verified page at a time.
                hop = self._recorded_hop(discovery, current, entry, visited) if current is not None else None
                if hop is None:
                    return None
                visited.add(current.screen_id)
                control, target_id = hop
                try:
                    if control is None:
                        safe_navigate_back(driver, target_kind="android")
                    else:
                        live = [item for item in controls if item.enabled and item.clickable and item.risk == "safe"
                                and item.semantic_label == control.semantic_label]
                        if len(live) != 1:
                            return None
                        AutopilotDiscoveryService._find_discovered_element(driver, live[0], AppiumBy).click()
                except Exception:
                    return None
                time.sleep(1.2)
                navigation.append({
                    "from_screen": current.screen_id, "to_screen": target_id,
                    "control": control.semantic_label if control else "Back",
                })
                continue

            # Use the same observed tab control on a sibling tab. Subpages
            # without that control may return along a recorded Back edge.
            matching_tabs = [
                control for control in controls
                if live_tabs and control.enabled and control.clickable and control.risk == "safe"
                and AutopilotDiscoveryService._normalize(control.semantic_label) == tab_label
            ]
            if len(matching_tabs) == 1:
                try:
                    element = AutopilotDiscoveryService._find_discovered_element(driver, matching_tabs[0], AppiumBy)
                    if not element.is_displayed() or not element.is_enabled():
                        return None
                    element.click()
                except Exception:
                    return None
                if not AutopilotDiscoveryService._wait_for_tab_selection(driver, tab_label):
                    return None
                navigation.append({"to_screen": entry.screen_id, "control": matching_tabs[0].semantic_label})
                continue

            if current is None or current.screen_id in visited or self._screen_has_credential_fields(current):
                return None
            back_targets = {
                edge.to_screen_id for edge in discovery.transitions
                if edge.action == "back" and edge.from_screen_id == current.screen_id
                and edge.to_screen_id != current.screen_id and edge.to_screen_id in screens
                and not edge.prompt_path and not AutopilotDiscoveryService._is_session_timeout(screens[edge.to_screen_id])
            }
            if not back_targets:
                return None
            visited.add(current.screen_id)
            try:
                safe_navigate_back(driver, target_kind="android")
            except ProviderLifecycleUnavailable:
                return None
            time.sleep(0.6)
            reached = self._identify_discovered_screen(driver, discovery, package)
            if reached is None or reached.screen_id not in back_targets:
                return None
            navigation.append({"from_screen": current.screen_id, "to_screen": reached.screen_id, "control": "Back"})

        return None

    def _repair_live_route(
        self,
        driver,
        discovery: AutopilotDiscoveryResult,
        current,
        target,
        package: str | None,
        locator_map: Dict[str, str],
        target_kind: str,
    ) -> list[dict[str, str]] | None:
        """Recover a missing safe edge by replaying observed controls live.

        A provider restart can leave a valid screen list but omit one edge
        from the persisted graph (the common case is a landing ``Login`` CTA
        followed by the real credential form).  Do not invent a transition in
        storage.  Instead, make one bounded, reversible DFS over controls that
        Runtime Discovery already marked safe, and return the route only when
        the live target fingerprint confirms each hop.
        """

        if current is None or target is None:
            return None
        if current.screen_id == target.screen_id:
            return []
        max_depth = 5
        visited_edges: set[tuple[str, str]] = set()

        def restore_parent(parent_screen_id: str) -> object | None:
            try:
                safe_navigate_back(driver, target_kind=target_kind)
                time.sleep(0.6)
                if package:
                    ready, reason, _ = validate_target_surface(
                        driver,
                        expected_package=package,
                        page_source=safe_page_source(driver),
                    )
                    if not ready:
                        return None
                recovered = self._identify_discovered_screen(driver, discovery, package)
                if recovered is not None and recovered.screen_id == parent_screen_id:
                    return recovered
            except Exception:
                return None
            return None

        def walk(screen, depth: int) -> list[dict[str, str]] | None:
            if screen.screen_id == target.screen_id:
                return []
            if depth >= max_depth:
                return None
            credential_screen = self._screen_has_credential_fields(screen)
            for control in screen.controls:
                if (
                    not control.enabled
                    or not control.clickable
                    or control.input_capable
                    or control.risk != "safe"
                    or (credential_screen and self._auth_submit_label(control.semantic_label))
                    or (screen.screen_id, control.control_id) in visited_edges
                ):
                    continue
                visited_edges.add((screen.screen_id, control.control_id))
                element = self._route_control_element(driver, control, locator_map)
                if element is None:
                    continue
                try:
                    element.click()
                    time.sleep(0.6)
                    if package:
                        ready, reason, _ = validate_target_surface(
                            driver,
                            expected_package=package,
                            page_source=safe_page_source(driver),
                        )
                        if not ready:
                            restore_parent(screen.screen_id)
                            continue
                    reached = self._identify_discovered_screen(driver, discovery, package)
                    if reached is None:
                        if restore_parent(screen.screen_id) is None:
                            return None
                        continue
                    if reached.screen_id == screen.screen_id:
                        # A tap that left the current page in place does not
                        # require Back, which could exit at the Android root.
                        continue
                    edge = {
                        "from_screen": screen.screen_id,
                        "to_screen": reached.screen_id,
                        "control": control.semantic_label,
                    }
                    if reached.screen_id == target.screen_id:
                        return [edge]
                    nested = walk(reached, depth + 1)
                    if nested is not None:
                        return [edge, *nested]
                    if restore_parent(screen.screen_id) is None:
                        return None
                except Exception:
                    restore_parent(screen.screen_id)
            return None

        return walk(current, 0)

    def _resume_at_visible_sign_in_form(
        self, driver, test: QTXTestIR, discovery: AutopilotDiscoveryResult | None,
        package: str | None, target_kind: str,
    ) -> QTXTestIR:
        """Omit a recorded entry tap when Android already displays its credential form."""
        if target_kind != "android" or not discovery or test.runtime_prompt_id or len(test.steps) < 4:
            return test
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        launch, enter, fill = test.steps[:3]
        if (
            launch.action != "launch_app" or enter.action != "tap"
            or fill.action != "fill" or not fill.input_key or fill.value is not None
            or not AutopilotDiscoveryService._is_auth_entry_control(enter.target or "")
            or not enter.expected_resulting_screen_id or enter.expected_resulting_screen_id != fill.screen_id
            or enter.screen_id == fill.screen_id
        ):
            return test
        current = self._identify_discovered_screen(driver, discovery, package)
        if (
            not current or current.screen_id != fill.screen_id
            or not any(control.semantic_label == fill.target for control in AutopilotDiscoveryService._credential_controls(current))
        ):
            return test
        return test.model_copy(update={
            "steps": test.steps[2:],
            "sign_in_setup_count": max(0, test.sign_in_setup_count - 2),
        })

    def _prepare_test_screen(
        self,
        driver,
        test: QTXTestIR,
        discovery: AutopilotDiscoveryResult | None,
        package: str | None,
        target_kind: str = "android",
        transient_launch_settle_attempted: set[str] | None = None,
        transient_launch_recovery_attempted: set[str] | None = None,
        input_values: Dict[str, str] | None = None,
        *,
        allow_transaction_entries: bool = False,
        allow_recovery: bool = True,
    ) -> list[dict[str, str]]:
        if not discovery or not discovery.screens:
            return []
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        expected_prompt_kind = next(
            (step.target for step in test.steps if step.action == "prompt_choice"),
            None,
        )
        if expected_prompt_kind and AutopilotDiscoveryService._runtime_prompt_kind(
            driver,
            safe_page_source(driver),
            target_kind,
        ) == expected_prompt_kind:
            # Prompt branch IR includes its own screen route. Do not make the
            # discovery-screen guard reject a valid native/app dialog before
            # that explicit route can choose the checkpoint.
            return []
        entry_step = next(
            (
                step for step in test.steps
                if step.screen_id and step.locator_strategy and step.locator_value
            ),
            next((step for step in test.steps if step.screen_id), None),
        )
        if entry_step is None:
            return []
        target = next(
            (screen for screen in discovery.screens if screen.screen_id == entry_step.screen_id),
            None,
        )
        if target is None:
            raise ProviderLifecycleUnavailable(
                "This case refers to a screen that is not present in the saved discovery map. Run discovery again."
            )

        from appium.webdriver.common.appiumby import AppiumBy

        locator_map = {
            "accessibility_id": AppiumBy.ACCESSIBILITY_ID,
            "id": AppiumBy.ID,
            "xpath": AppiumBy.XPATH,
        }
        input_values = input_values or {}
        authentication_approved = str(input_values.get("__auth_approved") or "") == "1"
        can_recover_expiry = (
            package and target_kind == "android" and discovery.provider == "local_runner" and allow_recovery
            and AutopilotDiscoveryService._active_tab_labels(target.controls)
        )

        def recover_session_timeout(source: str | None = None) -> list[dict[str, str]] | None:
            if not can_recover_expiry:
                return None
            expired_screen = self._open_login_after_timeout(
                driver, discovery, package, authentication_approved, AppiumBy, page_source=source,
            )
            if expired_screen is None:
                return None
            resumed = self._prepare_test_screen(
                driver, test, discovery, package, target_kind,
                transient_launch_settle_attempted, transient_launch_recovery_attempted,
                input_values, allow_transaction_entries=allow_transaction_entries,
                allow_recovery=False,
            )
            reached = self._identify_discovered_screen(driver, discovery, package)
            return [{
                "from_screen": expired_screen,
                "to_screen": resumed[0]["from_screen"] if resumed else (reached.screen_id if reached else ""),
                "control": "Opened Login after session timeout",
            }, *resumed]

        recovered = recover_session_timeout()
        if recovered is not None:
            return recovered
        has_locator = bool(entry_step.locator_strategy and entry_step.locator_value)
        deadline = time.monotonic() + 10.0
        current = None
        while time.monotonic() < deadline:
            if has_locator and self._step_locator_available(driver, entry_step, locator_map):
                current = self._identify_discovered_screen(driver, discovery, package)
                if current is None or current.screen_id == target.screen_id:
                    return []
            current = self._identify_discovered_screen(driver, discovery, package)
            if current is not None:
                break
            time.sleep(0.5)

        if current is None:
            raise ProviderLifecycleUnavailable(
                "The app opened, but Autopilot could not match the current screen to the saved discovery map. "
                "No test action was taken."
            )
        if current.screen_id == target.screen_id:
            if has_locator and not self._step_locator_available(driver, entry_step, locator_map):
                raise ProviderLifecycleUnavailable(
                    f"The observed screen {target.page_label or target.screen_id} was restored, but its "
                    "saved control locator is no longer present. No test action was taken."
                )
            return []

        if (
            target_kind == "android" and package and allow_recovery
            and AutopilotDiscoveryService._auth_feedback_code(safe_page_source(driver)) == "service_unavailable"
        ):
            # Recover setup once after an explicit app error. Keep app data so
            # the prior signed-in state can be restored by the same package.
            self._reset_to_application(driver, package, discovery.target_activity, use_provider_reset=False)
            resumed = self._prepare_test_screen(
                driver, test, discovery, package, target_kind,
                transient_launch_settle_attempted, transient_launch_recovery_attempted,
                input_values, allow_transaction_entries=allow_transaction_entries,
                allow_recovery=False,
            )
            restarted = self._identify_discovered_screen(driver, discovery, package)
            restart_destination = restarted.screen_id if restarted else ""
            if resumed:
                restart_destination = resumed[0]["from_screen"]
            return [{
                "from_screen": current.screen_id,
                "to_screen": restart_destination,
                "control": "Restarted the uploaded app after its service error",
            }, *resumed]

        # A fresh provider session can open on a volatile copy of the same
        # launch/login surface (for example a changed carousel number).  It is
        # already the correct page for the case; forcing a graph traversal
        # from one duplicate screen ID to the other produces the misleading
        # "no safe path" block seen after a resumed checkpoint.
        if self._screens_equivalent(current, target):
            if has_locator and not self._step_locator_available(driver, entry_step, locator_map):
                raise ProviderLifecycleUnavailable(
                    f"The observed equivalent screen {self._screen_reference(current)} was restored, but its "
                    "saved control locator is not visible. No test action was taken."
                )
            return []
        if (
            has_locator and self._saved_twice(current, target)
            and self._step_locator_available(driver, entry_step, locator_map)
        ):
            return []

        # A hosted mobile session may expose a sparse launch hierarchy before
        # its observed target surface is ready. Wait briefly, then make one
        # verified app relaunch if the same generic surface persists. Never
        # click an unknown container or dismiss a native permission prompt.
        if (
            current.screen_id != target.screen_id
            and self._is_transient_launch_surface(current)
        ):
            should_settle = (
                transient_launch_settle_attempted is None
                or self._claim_transient_launch_settle_attempt(
                    test.test_id, current.screen_id, transient_launch_settle_attempted
                )
            )
            if should_settle:
                settle_deadline = time.monotonic() + 12.0
                while time.monotonic() < settle_deadline:
                    time.sleep(0.5)
                    settled = self._identify_discovered_screen(driver, discovery, package)
                    if settled is not None and (
                        settled.screen_id == target.screen_id
                        or not self._is_transient_launch_surface(settled)
                    ):
                        current = settled
                        break
            if current.screen_id == target.screen_id:
                if has_locator and not self._step_locator_available(driver, entry_step, locator_map):
                    raise ProviderLifecycleUnavailable(
                        f"The app settled on {self._screen_reference(current)}, but the case's observed control is not visible. "
                        "No test action was taken."
                    )
                return []

            if self._is_transient_launch_surface(current):
                prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                    driver, safe_page_source(driver), target_kind
                )
                should_relaunch = (
                    transient_launch_recovery_attempted is None
                    or self._claim_transient_launch_recovery_attempt(
                        test.test_id, current.screen_id, transient_launch_recovery_attempted
                    )
                )
                if package and should_relaunch and not prompt_kind:
                    self._activate_application(
                        driver,
                        package,
                        discovery.target_activity,
                        force_launch=True,
                        timeout_seconds=15.0,
                    )
                    recovery_deadline = time.monotonic() + 15.0
                    while time.monotonic() < recovery_deadline:
                        time.sleep(0.5)
                        recovered = self._identify_discovered_screen(
                            driver, discovery, package
                        )
                        if recovered is not None and (
                            recovered.screen_id == target.screen_id
                            or not self._is_transient_launch_surface(recovered)
                        ):
                            current = recovered
                            break
                if current.screen_id == target.screen_id:
                    if has_locator and not self._step_locator_available(driver, entry_step, locator_map):
                        raise ProviderLifecycleUnavailable(
                            f"The app relaunched to {self._screen_reference(current)}, but the case's observed control is not visible. "
                            "No test action was taken."
                        )
                    return []
                if self._is_transient_launch_surface(current):
                    if prompt_kind:
                        raise ProviderLifecycleUnavailable(
                            f"The observed {prompt_kind.replace('_', ' ')} prompt is active; Autopilot left it open for its generated choice cases."
                        )
                    raise ProviderLifecycleUnavailable(
                        "The app remained on a generic startup screen after a verified relaunch. "
                        "No guessed control was tapped and no screen case was attempted."
                    )

        if AutopilotDiscoveryService.supply_server_address(
            driver, current.controls, input_values, AppiumBy, target_kind,
        ):
            current = self._identify_discovered_screen(driver, discovery, package) or current
        path = self._safe_discovery_path(
            discovery,
            current.screen_id,
            target.screen_id,
            allow_authentication=authentication_approved,
            allow_transaction_entries=allow_transaction_entries,
        )
        if path is None:
            if not authentication_approved and self._safe_discovery_path(
                discovery,
                current.screen_id,
                target.screen_id,
                allow_authentication=True,
                allow_transaction_entries=allow_transaction_entries,
            ) is not None:
                raise ProviderLifecycleUnavailable(
                    "Reaching this observed screen requires the recorded sign-in flow, but approved saved credentials "
                    "are unavailable for this run. Complete the authentication checkpoint before continuing."
                )
            if (
                package and target_kind == "android" and discovery.provider == "local_runner"
                and allow_recovery and AutopilotDiscoveryService._active_tab_labels(target.controls)
                and not AutopilotDiscoveryService._active_tab_labels(current.controls)
                and not self._screen_has_credential_fields(current)
                and not any(
                    control.clickable and AutopilotDiscoveryService._is_auth_entry_control(control.semantic_label)
                    for control in current.controls
                )
            ):
                reached, mechanism = self._back_from_unlinked_screen(driver, discovery, current, package)
                if reached is not None and reached.screen_id != current.screen_id:
                    resumed = self._prepare_test_screen(
                        driver, test, discovery, package, target_kind,
                        transient_launch_settle_attempted, transient_launch_recovery_attempted,
                        input_values, allow_transaction_entries=allow_transaction_entries,
                        allow_recovery=False,
                    )
                    return [{
                        "from_screen": current.screen_id,
                        "to_screen": reached.screen_id,
                        "control": mechanism,
                    }, *resumed]
            # The saved graph is evidence, not an execution dependency. If a
            # provider dropped one safe edge, recover it from the live app
            # using only controls already observed as reversible and safe.
            live_navigation = (
                self._repair_live_route(
                    driver,
                    discovery,
                    current,
                    target,
                    package,
                    locator_map,
                    target_kind,
                )
                if current.screen_id != target.screen_id
                else None
            )
            if live_navigation is not None:
                if has_locator and not self._step_locator_available(driver, entry_step, locator_map):
                    raise ProviderLifecycleUnavailable(
                        f"Autopilot reached {target.page_label or target.screen_id}, but its observed entry control is not visible. "
                        "No test action was taken."
                    )
                return live_navigation
            # A single native Back action may reverse an observed safe tap
            # between public screens, from an empty credential form to a
            # public screen, or from a public screen to an empty credential
            # form. Never backtrack through populated credentials or an
            # authenticated screen.
            back_edge = next(
                (
                    transition
                    for transition in discovery.transitions
                    if transition.from_screen_id == target.screen_id
                    and transition.to_screen_id == current.screen_id
                    and transition.action == "tap"
                    and not transition.duplicate_state
                ),
                None,
            )
            screen_by_id = {screen.screen_id: screen for screen in discovery.screens}
            reverse_origin = screen_by_id.get(target.screen_id)
            current_has_credentials = self._screen_has_credential_fields(current)
            target_has_credentials = self._screen_has_credential_fields(target)
            can_reverse_public_route = not current_has_credentials and not target_has_credentials
            can_reverse_from_empty_current_form = (
                current_has_credentials
                and not target_has_credentials
                and self._credential_fields_are_empty(driver, current, locator_map)
            )
            can_reverse_to_auth_form = (
                target_has_credentials
                and not current_has_credentials
            )
            if (
                back_edge is not None
                and reverse_origin is not None
                and self._observed_route_control_is_safe(reverse_origin, back_edge.control_id)
                and (
                    can_reverse_public_route
                    or can_reverse_from_empty_current_form
                    or can_reverse_to_auth_form
                )
            ):
                back_method = safe_navigate_back(driver, target_kind=target_kind)
                time.sleep(0.6)
                if package:
                    target_ready, target_reason, _ = validate_target_surface(
                        driver,
                        expected_package=package,
                        page_source=safe_page_source(driver),
                    )
                    if not target_ready:
                        if target_kind == "android" and allow_recovery:
                            # A root-level Back can take Android to the preceding
                            # app. Return to the verified APK before trying the
                            # saved route once more.
                            self._activate_application(driver, package, discovery.target_activity)
                            reopened = self._identify_discovered_screen(driver, discovery, package)
                            if reopened is not None:
                                resumed = self._prepare_test_screen(
                                    driver, test, discovery, package, target_kind,
                                    transient_launch_settle_attempted, transient_launch_recovery_attempted,
                                    input_values, allow_transaction_entries=allow_transaction_entries,
                                    allow_recovery=False,
                                )
                                return [{
                                    "from_screen": current.screen_id,
                                    "to_screen": reopened.screen_id,
                                    "control": "Reopened the uploaded app after Back",
                                }, *resumed]
                        raise ProviderLifecycleUnavailable(
                            f"Stopped while returning to the observed public screen: {target_reason}"
                        )
                reached = self._identify_discovered_screen(driver, discovery, package)
                if reached is not None and reached.screen_id == target.screen_id:
                    if target_has_credentials and not self._credential_fields_are_empty(driver, target, locator_map):
                        raise ProviderLifecycleUnavailable(
                            "Stopped at the authentication screen because its credential fields already contain values. "
                            "No sign-in action was taken."
                        )
                    if has_locator and not self._step_locator_available(driver, entry_step, locator_map):
                        raise ProviderLifecycleUnavailable(
                            f"Back navigation returned to {self._screen_reference(target)}, but the case's "
                            "saved control locator is not visible. No test action was taken."
                        )
                    return [
                        {
                            "from_screen": current.screen_id,
                            "to_screen": target.screen_id,
                            "control": f"Back to observed screen ({back_method})",
                        }
                    ]
                raise ProviderLifecycleUnavailable(
                    f"Back navigation did not return from {self._screen_reference(current)} to the observed "
                    f"screen {self._screen_reference(target)}. The case was not attempted."
                )
            raise ProviderLifecycleUnavailable(
                f"No safe, observed navigation path leads from {self._screen_reference(current)} "
                f"to {self._screen_reference(target)}. The case was not attempted."
            )

        navigation: list[dict[str, str]] = []
        for transition, control in path:
            source_screen = next(
                screen for screen in discovery.screens
                if screen.screen_id == transition.from_screen_id
            )
            credential_controls = AutopilotDiscoveryService._credential_controls(source_screen)
            authentication_replayed = control is not None and bool(credential_controls)
            route_control = control
            if authentication_replayed:
                if not authentication_approved:
                    raise ProviderLifecycleUnavailable(
                        "The observed sign-in flow needs explicit credential approval before it can be replayed."
                    )
                refreshed_submit = self._fill_observed_sign_in(
                    driver, discovery, source_screen, control, input_values, package, target_kind,
                )
                route_control = refreshed_submit

            if transition.action == "back":
                route_label = f"Back ({safe_navigate_back(driver, target_kind=target_kind)})"
            elif route_control is None:
                route_label = transition.control_label
                direction = "right" if route_label.casefold() == "scroll right" else "down"
                if AutopilotDiscoveryService._scroll_forward(driver, direction=direction, controls=source_screen.controls) is None:
                    raise ProviderLifecycleUnavailable("The mobile provider cannot replay the observed scroll.")
            else:
                route_label = route_control.semantic_label
                password_follow_up = authentication_replayed and self._is_observed_password_follow_up(discovery, source_screen)
                element = (
                    AutopilotDiscoveryService._find_discovered_element(driver, route_control, AppiumBy)
                    if password_follow_up else self._route_control_element(driver, route_control, locator_map)
                )
                if element is None:
                    raise ProviderLifecycleUnavailable(
                        f"The observed navigation control {route_label} is no longer available. "
                        "The case was not attempted."
                    )
                if authentication_replayed:
                    AutopilotDiscoveryService._submit_observed_auth(
                        driver, route_control, element, target_kind, password_follow_up=password_follow_up,
                    )
                else:
                    element.click()
            target_screen = next(
                screen for screen in discovery.screens if screen.screen_id == transition.to_screen_id
            )
            may_resume_after_login = (
                allow_recovery and package and target_kind == "android"
                and target_screen.screen_id != target.screen_id
                and route_control is not None
                and AutopilotDiscoveryService._is_auth_entry_control(route_control.semantic_label)
                and (self._is_transient_launch_surface(target_screen)
                     or AutopilotDiscoveryService._looks_like_loading_screen(target_screen))
            )
            reached = None
            same_auth_screen_polls = 0
            applied_confirmation = None
            resumed_route = signed_in_again = False
            step_deadline = time.monotonic() + (60.0 if authentication_replayed else 8.0)
            while time.monotonic() < step_deadline:
                page_source = safe_page_source(driver)
                if not authentication_replayed and not allow_transaction_entries:
                    recovered = recover_session_timeout(page_source)
                    if recovered is not None:
                        return [*navigation, *recovered]
                if (
                    (allow_transaction_entries or authentication_replayed)
                    and transition.prompt_path and applied_confirmation is None
                ):
                    applied_confirmation = self._replay_transition_confirmation(
                        driver, discovery, transition, page_source, target_kind, locator_map,
                    )
                    if applied_confirmation:
                        page_source = safe_page_source(driver)
                if authentication_replayed:
                    feedback_code = AutopilotDiscoveryService._auth_feedback_code(page_source or "")
                    if feedback_code:
                        raise ProviderLifecycleUnavailable(
                            AutopilotDiscoveryService._auth_feedback_reason(feedback_code)
                        )
                if package:
                    target_ready, target_reason, _ = validate_target_surface(
                        driver,
                        expected_package=package,
                        page_source=page_source,
                    )
                    if not target_ready:
                        raise ProviderLifecycleUnavailable(
                            f"Stopped while replaying observed navigation: {target_reason}"
                        )
                reached = self._identify_discovered_screen(driver, discovery, package)
                if reached is not None and reached.screen_id == target_screen.screen_id:
                    break
                if (
                    may_resume_after_login and reached is not None and reached.screen_id != transition.from_screen_id
                    and not self._is_transient_launch_surface(reached)
                    and not AutopilotDiscoveryService._is_session_timeout(reached)
                    and (not authentication_replayed or not self._screen_has_credential_fields(reached))
                    and not AutopilotDiscoveryService._runtime_prompt_kind(driver, page_source, target_kind)
                    and self._safe_discovery_path(
                        discovery, reached.screen_id, target.screen_id,
                        allow_authentication=authentication_approved, allow_transaction_entries=allow_transaction_entries,
                    ) is not None
                ):
                    # A fresh sign-in can arrive directly at a verified screen
                    # without exposing the transient pane recorded on discovery.
                    resumed_route = True
                    break
                if authentication_replayed:
                    if reached is not None and reached.screen_id == transition.from_screen_id:
                        same_auth_screen_polls += 1
                        if applied_confirmation and not signed_in_again and same_auth_screen_polls >= 6:
                            signed_in_again = True
                            if self._sign_in_again_after_question(
                                driver, discovery, transition, input_values, package, target_kind,
                            ):
                                applied_confirmation = None
                                same_auth_screen_polls = 0
                                step_deadline = time.monotonic() + 60.0
                                continue
                        if same_auth_screen_polls >= 30:
                            raise ProviderLifecycleUnavailable(
                                "The app remained on the observed sign-in screen after "
                                f"{'one submission' if not signed_in_again else 'a second submission'}. "
                                "Check the saved test credentials or complete any additional verification; "
                                "Autopilot did not submit again."
                            )
                    else:
                        same_auth_screen_polls = 0
                time.sleep(0.5)
            if reached is None or (reached.screen_id != target_screen.screen_id and not resumed_route):
                raise ProviderLifecycleUnavailable(
                    f"Observed navigation via {route_label} did not reach "
                    f"{target_screen.page_label or target_screen.screen_id}. The case was stopped safely."
                )
            navigation_item = {
                "from_screen": transition.from_screen_id,
                "to_screen": reached.screen_id,
                "control": route_label,
            }
            if authentication_replayed:
                navigation_item["authentication_replayed"] = "true"
            if applied_confirmation:
                navigation_item["prompt_choice"] = applied_confirmation
            navigation.append(navigation_item)
            if resumed_route:
                return [*navigation, *self._prepare_test_screen(
                    driver, test, discovery, package, target_kind,
                    transient_launch_settle_attempted, transient_launch_recovery_attempted, input_values,
                    allow_transaction_entries=allow_transaction_entries, allow_recovery=False,
                )]
        if has_locator and not self._step_locator_available(driver, entry_step, locator_map):
            raise ProviderLifecycleUnavailable(
                f"Autopilot reached {target.page_label or target.screen_id}, but the case's observed "
                "entry control is not visible. No test action was taken."
            )
        return navigation

    def _back_from_unlinked_screen(self, driver, discovery, current, package: str):
        """Recover from a verified Android subpage that has no recorded parent edge."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        source = safe_page_source(driver)
        ready, _, _ = validate_target_surface(driver, expected_package=package, page_source=source)
        if not ready or AutopilotDiscoveryService._runtime_prompt_kind(driver, source, "android"):
            return None, ""
        try:
            back_method = safe_navigate_back(driver, target_kind="android")
        except ProviderLifecycleUnavailable:
            return None, ""
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            time.sleep(0.5)
            source = safe_page_source(driver)
            ready, _, _ = validate_target_surface(driver, expected_package=package, page_source=source)
            if not ready:
                self._activate_application(driver, package, discovery.target_activity)
                reached = self._identify_discovered_screen(driver, discovery, package)
                if reached is not None:
                    return reached, "Reopened the uploaded app after Back"
                break
            reached = self._identify_discovered_screen(driver, discovery, package)
            if reached is not None and reached.screen_id != current.screen_id:
                return reached, f"Back to observed screen ({back_method})"
        reached = self._identify_discovered_screen(driver, discovery, package)
        if reached is not None and reached.screen_id == current.screen_id:
            return None, ""
        raise ProviderLifecycleUnavailable("Android Back could not restore a screen from the saved app map.")

    def _open_login_after_timeout(
        self, driver, discovery, package: str, authentication_approved: bool, appium_by,
        *, page_source: str | None = None,
    ) -> str | None:
        """Open the verified app's observed login entry after an explicit session expiry."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        source = safe_page_source(driver) if page_source is None else page_source
        controls = AutopilotDiscoveryService.parse_controls(source)
        if not AutopilotDiscoveryService._is_session_timeout_controls(controls):
            return None
        ready, reason, _ = validate_target_surface(driver, expected_package=package, page_source=source)
        if not ready:
            raise ProviderLifecycleUnavailable(reason)
        if not authentication_approved:
            raise ProviderLifecycleUnavailable("The app session expired. Approved saved sign-in inputs are required to resume.")
        entries = [
            control for control in AutopilotDiscoveryService._auth_entry_buttons(controls)
            if control.locators and self._auth_submit_label(control.semantic_label)
        ]
        if len(entries) != 1:
            raise ProviderLifecycleUnavailable("The app session expired, and its Login control could not be identified.")
        expired = self._identify_discovered_screen(driver, discovery, package)
        AutopilotDiscoveryService._find_discovered_element(driver, entries[0], appium_by).click()
        time.sleep(0.8)
        return expired.screen_id if expired is not None else ""

    @staticmethod
    def _is_target_foreground_failure(reason: str) -> bool:
        """Identify a provider-level foreground failure shared by all screen cases."""
        normalized = " ".join(str(reason or "").casefold().split())
        return any(
            phrase in normalized
            for phrase in (
                "runtime session reached only android system ui",
                "target was not verified in the foreground",
                "target was not verified in foreground",
            )
        )

    @staticmethod
    def _screen_reference(screen) -> str:
        label = str(screen.page_label or screen.journey or "Observed screen").strip()
        return f"{label} [{screen.screen_id}]"

    @staticmethod
    def _claim_transient_launch_settle_attempt(
        test_id: str, screen_id: str, attempted: set[str]
    ) -> bool:
        """Claim one bounded startup wait for each test and observed screen."""
        attempt_key = f"{test_id}:{screen_id}"
        if not test_id or not screen_id or attempt_key in attempted:
            return False
        attempted.add(attempt_key)
        return True

    @staticmethod
    def _claim_transient_launch_recovery_attempt(
        test_id: str, screen_id: str, attempted: set[str]
    ) -> bool:
        """Allow one verified relaunch for each test and observed screen."""
        attempt_key = f"{test_id}:{screen_id}"
        if not test_id or not screen_id or attempt_key in attempted:
            return False
        attempted.add(attempt_key)
        return True

    @staticmethod
    def _is_transient_launch_surface(screen) -> bool:
        generic_labels = {"view", "button", "image", "text", "control"}
        meaningful_controls = [
            control
            for control in screen.controls
            if control.enabled
            and control.semantic_label
            and control.semantic_label.strip().casefold() not in generic_labels
        ]
        has_input = any(control.enabled and control.input_capable for control in screen.controls)
        has_safe_navigation = any(
            control.enabled
            and control.clickable
            and control.risk == "safe"
            and control.locators
            for control in screen.controls
        )
        return len(meaningful_controls) <= 1 and not has_input and not has_safe_navigation

    @staticmethod
    def _screen_has_credential_fields(screen) -> bool:
        return any(
            control.enabled
            and control.input_capable
            and control.input_kind == "credential"
            for control in screen.controls
        )

    @staticmethod
    def _observed_route_control_is_safe(screen, control_id: str) -> bool:
        control = next((item for item in screen.controls if item.control_id == control_id), None)
        return bool(
            control
            and control.enabled
            and control.clickable
            and not control.input_capable
            and control.risk == "safe"
        )

    @staticmethod
    def _credential_fields_are_empty(driver, screen, locator_map: Dict[str, str]) -> bool:
        credential_fields = [
            control
            for control in screen.controls
            if control.enabled and control.input_capable and control.input_kind == "credential"
        ]
        if not credential_fields:
            return False
        for control in credential_fields:
            value_locator = next(
                (
                    locator
                    for locator in control.locators
                    if locator.strategy in locator_map and locator.confidence >= 0.90
                ),
                None,
            )
            if value_locator is None:
                return False
            try:
                element = driver.find_element(
                    locator_map[value_locator.strategy],
                    value_locator.value,
                )
                value = element.get_attribute("text")
            except Exception:
                return False
            if str(value or "").strip():
                return False
        return True

    @staticmethod
    def _semantic_surface_fingerprint(driver, package: str | None) -> str | None:
        """Fingerprint only observed screen semantics; never retain field values."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        source = safe_page_source(driver)
        if not source:
            return None
        identity = safe_app_identity(driver, page_source=source, package_hint=package)
        controls = AutopilotDiscoveryService.parse_controls(source)
        if not controls and not identity.get("package") and not identity.get("activity"):
            return None
        return AutopilotDiscoveryService.fingerprint(
            identity.get("package"),
            identity.get("activity"),
            controls,
        )

    def _execute_test(
        self,
        driver,
        test: QTXTestIR,
        evidence_dir: Path,
        package: str | None,
        target_kind: str = "android",
        input_values: Dict[str, str] | None = None,
        sensitive_input_keys: set[str] | None = None,
        launch_activity: str | None = None,
        discovery: AutopilotDiscoveryResult | None = None,
        sensitive_context: bool = False,
        allow_recorded_confirmations: bool = False,
        reused_sign_in: bool = False,
        action_trace: list[dict[str, Any]] | None = None,
    ) -> Dict[str, Any]:
        from appium.webdriver.common.appiumby import AppiumBy
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        locator_map = {
            "accessibility_id": AppiumBy.ACCESSIBILITY_ID,
            "id": AppiumBy.ID,
            "xpath": AppiumBy.XPATH,
        }
        actions = action_trace if action_trace is not None else []
        observed_runtime_prompts: list[RuntimePromptObservation] = []
        input_values = input_values or {}
        sensitive_input_keys = sensitive_input_keys or set()
        credential_fields = {
            AutopilotDiscoveryService.runtime_input_key(screen.screen_id, control.control_id, "credential"): control
            for screen in (discovery.screens if discovery and target_kind == "android" else [])
            for control in AutopilotDiscoveryService._credential_controls(screen)
        }
        sensitive_input_touched = sensitive_context
        evidence_kept = False
        previous_surface_fingerprint: str | None = None
        signed_in_screen_id: str | None = None
        session_timed_out = False
        prior_validation: set[str] = set()
        job_runner: MainJobRunner | None = None

        def capture_runtime_prompt(
            source: str,
            *,
            screen_id: str | None = None,
            trigger_step: QTXIRStep | None = None,
            source_prompt_id: str | None = None,
            source_choice_key: str | None = None,
        ) -> RuntimePromptObservation | None:
            from app.services.autopilot_discovery import AutopilotDiscoveryService

            prompt = AutopilotDiscoveryService._runtime_prompt_observation(
                driver,
                source,
                evidence_dir,
                target_kind,
                persist_evidence=not sensitive_input_touched,
            )
            if prompt is None:
                return None
            trigger_control_id = None
            if trigger_step is not None and discovery is not None and screen_id:
                source_screen = next(
                    (item for item in discovery.screens if item.screen_id == screen_id),
                    None,
                )
                candidates = [
                    (trigger_step.locator_strategy, trigger_step.locator_value),
                    *[
                        (item.strategy, item.value)
                        for item in trigger_step.locator_fallbacks
                    ],
                ]
                control = next(
                    (
                        item for item in (source_screen.controls if source_screen else [])
                        if item.semantic_label == trigger_step.target
                        or any(
                            (locator.strategy, locator.value) in candidates
                            for locator in item.locators
                        )
                    ),
                    None,
                )
                trigger_control_id = control.control_id if control else None
            prompt = prompt.model_copy(update={
                "source_screen_id": screen_id,
                "trigger_control_id": trigger_control_id,
                "source_prompt_id": source_prompt_id,
                "source_choice_key": source_choice_key,
            })
            if not any(item.prompt_id == prompt.prompt_id for item in observed_runtime_prompts):
                observed_runtime_prompts.append(prompt)
            return prompt

        def prompt_choice_follows(step_index: int, prompt_kind: str) -> bool:
            """Continue when this prompt is the explicit next branch target."""
            expected_kind = next(
                (
                    candidate.target
                    for candidate in test.steps[step_index:]
                    if candidate.action == "prompt_choice"
                ),
                None,
            )
            return expected_kind == prompt_kind

        for index, step in enumerate(test.steps, start=1):
            if reused_sign_in or (signed_in_screen_id and test.sign_in_setup_count):
                live_controls = AutopilotDiscoveryService.parse_controls(safe_page_source(driver))
                if AutopilotDiscoveryService._is_session_timeout_controls(live_controls):
                    session_timed_out = True
                    break
            mechanism: str | None = None
            resulting_prompt_kind: str | None = None
            resulting_prompt_id: str | None = None
            resulting_screen_id: str | None = None
            resulting_surface: dict[str, str] | None = None
            prompt_source_id: str | None = None
            transaction_submission_attempted = False
            prompt_choice_key: str | None = None
            stop_after_observed_prompt = False
            if step.action == "launch_app":
                expected_prompt_kind = next(
                    (item.target for item in test.steps if item.action == "prompt_choice"),
                    None,
                )
                current_prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                    driver, safe_page_source(driver), target_kind
                )
                if (
                    current_prompt_kind != expected_prompt_kind
                    and package
                    and expected_package_state(driver, package) is not True
                ):
                    self._activate_application(driver, package, launch_activity)
                    time.sleep(1)
            elif step.action == "prompt_choice":
                current_source = safe_page_source(driver)
                actual_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                    driver, current_source, target_kind
                )
                if actual_kind != step.target:
                    raise AssertionError(
                        f"Expected the observed {step.target or 'system'} prompt, but it was not active."
                    )
                if not step.locator_strategy or not step.locator_value:
                    raise AssertionError("Observed prompt choice has no deterministic locator")
                initial_prompt_id = AutopilotDiscoveryService._runtime_prompt_fingerprint(
                    driver,
                    current_source,
                    target_kind,
                )
                candidates = [(step.locator_strategy, step.locator_value)]
                candidates.extend(
                    (locator.strategy, locator.value)
                    for locator in step.locator_fallbacks
                    if locator.strategy in locator_map
                    and (locator.strategy, locator.value) not in candidates
                )
                element = None
                lookup_error = None
                disabled_choice = False
                for strategy, value in candidates:
                    if strategy not in locator_map:
                        continue
                    try:
                        candidate = driver.find_element(locator_map[strategy], value)
                        if hasattr(candidate, "is_displayed") and not candidate.is_displayed():
                            continue
                        if hasattr(candidate, "is_enabled") and not candidate.is_enabled():
                            disabled_choice = True
                            continue
                        element = candidate
                        break
                    except Exception as exc:
                        lookup_error = exc
                if element is None:
                    if disabled_choice:
                        raise AssertionError("Observed prompt choice is disabled")
                    if lookup_error is not None:
                        raise lookup_error
                    raise AssertionError("Observed prompt choice has no usable observed locator")
                element.click()
                deadline = time.monotonic() + 12.0
                retry_at = time.monotonic() + 3.0
                gesture_attempted = False
                element_id = getattr(element, "id", None)
                returned_to_app = False
                same_prompt_visible = False
                while time.monotonic() < deadline:
                    current_source = safe_page_source(driver)
                    next_prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                        driver, current_source, target_kind
                    )
                    same_prompt_visible = False
                    if next_prompt_kind:
                        next_prompt_id = AutopilotDiscoveryService._runtime_prompt_fingerprint(
                            driver,
                            current_source,
                            target_kind,
                        )
                        same_prompt_visible = next_prompt_kind == actual_kind and next_prompt_id == initial_prompt_id
                        if next_prompt_kind != actual_kind or (
                            next_prompt_id and initial_prompt_id and next_prompt_id != initial_prompt_id
                        ):
                            resulting_prompt_kind = next_prompt_kind
                            resulting_prompt_id = next_prompt_id
                            returned_to_app = True
                            break
                        if (
                            target_kind == "android" and actual_kind == "runtime_permission"
                            and initial_prompt_id and same_prompt_visible and element_id
                            and not gesture_attempted and time.monotonic() >= retry_at
                        ):
                            # Retry only the same observed OS option. A normal
                            # click can be swallowed while the dialog settles.
                            gesture_attempted = True
                            try:
                                driver.execute_script("mobile: clickGesture", {"elementId": element_id})
                            except Exception as exc:
                                _LOGGER.debug("Native permission gesture unavailable (%s)", type(exc).__name__)
                    else:
                        resulting_surface = AutopilotDiscoveryService._external_prompt_surface(
                            driver,
                            current_source,
                            target_kind=target_kind,
                            expected_package=package,
                            prompt_kind=actual_kind,
                            decision=step.assertion,
                        )
                        if resulting_surface is not None:
                            returned_to_app = True
                            break
                        returned_to_app, _, _ = validate_target_surface(
                            driver,
                            expected_package=package,
                            page_source=current_source,
                        )
                        if returned_to_app:
                            break
                    time.sleep(0.25)
                if not returned_to_app:
                    if same_prompt_visible:
                        raise AssertionError(
                            "The choice was tapped and the same prompt remained visible."
                        )
                    raise AssertionError("The selected prompt choice did not reach the app or a new observed system prompt")
                prompt_source_id = initial_prompt_id
                prompt_choice_key = step.value
                if resulting_prompt_kind:
                    prompt_observation = capture_runtime_prompt(
                        current_source,
                        source_prompt_id=initial_prompt_id,
                        source_choice_key=step.value,
                    )
                    if prompt_observation is not None:
                        resulting_prompt_id = prompt_observation.prompt_id
                    stop_after_observed_prompt = True
                if not resulting_prompt_kind:
                    reached_screen = (
                        self._identify_discovered_screen(driver, discovery, package)
                        if discovery is not None
                        else None
                    )
                    resulting_screen_id = reached_screen.screen_id if reached_screen is not None else None
                mechanism = (
                    "observed_external_surface"
                    if resulting_surface is not None
                    else f"observed_prompt_choice:{step.assertion or step.value or 'selected'}"
                )
            elif step.action == "inspect_ui":
                source = driver.page_source or ""
                if not source.strip():
                    platform_label = "iOS" if target_kind == "ios" else "Android"
                    raise AssertionError(f"No readable {platform_label} UI hierarchy was returned")
            elif step.action == "background_app":
                if target_kind == "ios":
                    try:
                        driver.background_app(2)
                        mechanism = "background_app"
                    except Exception as exc:
                        raise ProviderLifecycleUnavailable(
                            "iOS background/foreground lifecycle control is unavailable on this device provider."
                        ) from exc
                else:
                    mechanism = safe_background_application(driver, 2, package=package)
                time.sleep(0.5)
            elif step.action == "restore_app":
                if not package:
                    raise AssertionError("Unable to determine application package for restore")
                self._activate_application(driver, package, launch_activity)
                time.sleep(1)
                if expected_package_state(driver, package) is not True:
                    raise AssertionError("Application did not recover to foreground")
            elif step.action == "scroll":
                direction = "right" if step.value == "right" else "down"
                controls = AutopilotDiscoveryService.parse_controls(safe_page_source(driver)) if discovery else []
                if AutopilotDiscoveryService._scroll_forward(driver, direction=direction, controls=controls) is None:
                    raise ProviderLifecycleUnavailable(
                        "The mobile provider does not expose a safe scroll gesture for this journey."
                    )
                time.sleep(0.8)
            elif step.action == "wait_for_state":
                # The bounded wait is an explicit IR action so a slow screen
                # is distinguishable from an unsupported provider command.
                time.sleep(min(120.0, max(0.0, float(step.timeout_ms or 1000) / 1000)))
            elif step.action == "assert_screen_changed":
                current_fingerprint = self._semantic_surface_fingerprint(driver, package)
                if not previous_surface_fingerprint or not current_fingerprint:
                    raise AssertionError(
                        "The observed confirmation state could not be compared from readable app screens."
                    )
                if current_fingerprint == previous_surface_fingerprint:
                    raise AssertionError(
                        "The selected confirmation option did not change the observed application state."
                    )
                mechanism = "observed_screen_changed"
            elif step.action == "assert_business_text":
                expected = " ".join(str(step.assertion or "").split())
                source = safe_page_source(driver)
                root = ET.fromstring(source)
                displayed = any(
                    " ".join(str(node.get(attribute) or "").split()) == expected
                    for node in root.iter()
                    if node.get("displayed") != "false" and node.get("visible") != "false"
                    for attribute in ("text", "content-desc", "label", "name", "value")
                )
                if not expected or not displayed:
                    raise AssertionError("The business-confirmed text was not visible.")
                mechanism = "business_confirmed_visible_text"
            elif step.action == "assert_visible" and step.assertion == "selected":
                selected = AutopilotDiscoveryService._wait_for_tab_selection(driver, step.target or "")
                live_source = safe_page_source(driver)
                live_controls = AutopilotDiscoveryService.parse_controls(live_source)
                if AutopilotDiscoveryService._is_session_timeout_controls(live_controls):
                    session_timed_out = True
                    break
                if AutopilotDiscoveryService._auth_feedback_code(live_source) == "service_unavailable":
                    raise AssertionError(f"The app reported a network or service error while opening {step.target}.")
                if not selected:
                    raise AssertionError(f"The tapped tab did not become selected: {step.target}")
                mechanism = "native_selected_state"
            elif step.action in {"tap", "click", "assert_visible", "assert_text", "clear", "select"}:
                if (
                    step.action in {"tap", "click"}
                    and index < len(test.steps)
                    and test.steps[index].action == "assert_screen_changed"
                ):
                    previous_surface_fingerprint = self._semantic_surface_fingerprint(driver, package)
                # Native Android/iOS back controls are often present in the
                # discovery hierarchy but are not addressable on the next
                # fresh Appium hierarchy (the provider may expose them only
                # through the system navigation surface).  Keep the observed
                # locator as the first choice, then use the provider's native
                # back action only for an explicitly labelled Back control.
                # This repairs a genuine functional case without inventing a
                # locator or weakening the safe-action allowlist.
                native_back = False
                try:
                    element = self._find_semantic_element(driver, step, locator_map)
                except Exception:
                    if step.action in {"tap", "click"} and self._is_back_navigation_target(step):
                        mechanism = safe_navigate_back(driver, target_kind=target_kind)
                        native_back = True
                        element = None
                    else:
                        raise
                if step.action in {"tap", "click"}:
                    prior_auth_feedback = None
                    if AutopilotDiscoveryService._is_auth_entry_control(step.target or ""):
                        prior_auth_feedback = AutopilotDiscoveryService._auth_feedback_code(safe_page_source(driver))
                    if not native_back:
                        if not element.is_enabled():
                            raise AssertionError(f"Resolved control is disabled: {step.target}")
                        try:
                            origin = None
                            auth_submit = None
                            if discovery and self._auth_submit_label(step.target):
                                origin = next(
                                    (screen for screen in discovery.screens if screen.screen_id == step.screen_id),
                                    None,
                                )
                                if origin and AutopilotDiscoveryService._credential_controls(origin):
                                    # The map holds where Login was before anything was typed. Read it again.
                                    auth_submit = AutopilotDiscoveryService._refresh_auth_submit(
                                        driver, origin.model_copy(deep=True), package, discovery.target_activity,
                                    ) or AutopilotDiscoveryService._auth_submit_control(origin.controls)
                                    if auth_submit and auth_submit.semantic_label == step.target:
                                        element = self._find_semantic_element(driver, step, locator_map)
                            if origin and auth_submit and auth_submit.semantic_label == step.target:
                                AutopilotDiscoveryService._submit_observed_auth(
                                    driver, auth_submit, element, target_kind,
                                    password_follow_up=self._is_observed_password_follow_up(discovery, origin),
                                )
                                actions.append({
                                    "action": "sign_in_submitted", "target": step.target, "screen_id": step.screen_id,
                                })
                            else:
                                element.click()
                                transaction_submission_attempted = bool(
                                    allow_recorded_confirmations and test.requires_test_data
                                    and not test.autonomous_candidate and re.fullmatch(
                                        r"(?:pay now|(?:confirm|submit) (?:payment|transfer|transaction|purchase|order))",
                                        str(step.target or "").strip(), re.I,
                                    )
                                )
                        except Exception:
                            # A control can resolve from a snapshot and still
                            # disappear before Appium dispatches the click.
                            # For an observed Back control, retry through the
                            # platform's native navigation only; never apply
                            # this fallback to arbitrary controls.
                            if self._is_back_navigation_target(step):
                                mechanism = safe_navigate_back(driver, target_kind=target_kind)
                                native_back = True
                            else:
                                raise
                    time.sleep(0.9)
                    post_action_source = safe_page_source(driver)
                    prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                        driver, post_action_source, target_kind
                    )
                    if discovery and not prompt_choice_follows(index, "app_confirmation"):
                        destination = test.steps[index].screen_id if index < len(test.steps) else None
                        transitions = [
                            item for item in discovery.transitions
                            if item.from_screen_id == step.screen_id and item.control_label == step.target
                            and item.to_screen_id == destination and item.to_screen_id != item.from_screen_id
                        ]
                        if len(transitions) == 1:
                            transition = transitions[0]
                            origin = next((screen for screen in discovery.screens if screen.screen_id == step.screen_id), None)
                            landing = next((screen for screen in discovery.screens if screen.screen_id == destination), None)
                            expected_tabs = AutopilotDiscoveryService._active_tab_labels(landing.controls) if landing else ()
                            signed_in_landing = landing and (
                                expected_tabs or AutopilotDiscoveryService._has_signed_in_account_evidence(landing)
                            )
                            if signed_in_landing and origin and AutopilotDiscoveryService._credential_controls(origin):
                                post_action_source, prompt_choice_key = self._settle_authenticated_tabs(
                                    driver, discovery, transition, post_action_source, expected_tabs, target_kind, locator_map,
                                    prior_feedback=prior_auth_feedback, landing=landing, package=package,
                                    input_values=input_values,
                                )
                                if AutopilotDiscoveryService._is_auth_entry_control(step.target or "") and any(
                                    item["action"] == "fill" and item["screen_id"] == step.screen_id
                                    for item in actions
                                ):
                                    signed_in_screen_id = destination
                            elif allow_recorded_confirmations and prompt_kind == "app_confirmation":
                                prompt_choice_key = self._replay_transition_confirmation(
                                    driver, discovery, transition, post_action_source, target_kind, locator_map,
                                )
                            if prompt_choice_key:
                                mechanism = f"observed_prompt_choice:{prompt_choice_key}"
                                post_action_source = safe_page_source(driver)
                            prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(driver, post_action_source, target_kind)
                    if prompt_kind == "app_confirmation" and is_main_job(test.test_id):
                        # The form itself has OK and Cancel. The case goes on to fill it.
                        prompt_kind = None
                    if prompt_kind:
                        prompt_observation = capture_runtime_prompt(
                            post_action_source,
                            screen_id=step.screen_id,
                            trigger_step=step,
                        )
                        if prompt_observation is not None:
                            resulting_prompt_kind = prompt_observation.kind
                            resulting_prompt_id = prompt_observation.prompt_id
                            mechanism = "observed_runtime_prompt_trigger"
                            stop_after_observed_prompt = not prompt_choice_follows(index, prompt_kind)
                    if not prompt_kind and package:
                        target_ready, target_reason, _ = validate_target_surface(
                            driver,
                            expected_package=package,
                            page_source=post_action_source,
                        )
                        if not target_ready:
                            raise ProviderLifecycleUnavailable(
                                f"Stopped after navigation left the uploaded app: {target_reason}"
                            )
                elif not element.is_displayed():
                    raise AssertionError(f"Resolved control is not visible: {step.target}")
                elif step.action == "assert_visible" and discovery and step.screen_id:
                    mapped_screen = next((screen for screen in discovery.screens if screen.screen_id == step.screen_id), None)
                    expected_tabs = AutopilotDiscoveryService._active_tab_labels(mapped_screen.controls) if mapped_screen else ()
                    if expected_tabs:
                        live_controls = AutopilotDiscoveryService.parse_controls(safe_page_source(driver))
                        live_tabs = AutopilotDiscoveryService._active_tab_labels(live_controls)
                        # An app that stopped reporting its selected tab cannot disprove the page.
                        if live_tabs and expected_tabs != live_tabs:
                            raise AssertionError(f"The expected tab was not selected: {', '.join(expected_tabs)}")
                elif step.action == "assert_text":
                    expected = str(step.assertion or step.value or step.description or "").strip()
                    actual = str(getattr(element, "text", "") or "")
                    if expected and expected.casefold() not in actual.casefold():
                        raise AssertionError(f"Expected text was not visible for {step.target or 'the control'}")
                elif step.action == "clear":
                    clearer = getattr(element, "clear", None)
                    if callable(clearer):
                        clearer()
                    else:
                        raise ProviderLifecycleUnavailable("The provider does not expose a safe clear action for this field.")
                elif step.action == "select":
                    # Native select controls vary by platform; opening the
                    # observed control is safe, while the option selection is
                    # represented by a following tap in the grounded IR.
                    element.click()
                    time.sleep(0.4)
            elif step.action == "press":
                key = step.value or step.target
                if not key:
                    raise AssertionError("Press action has no key target")
                presser = getattr(driver, "press_keycode", None)
                if callable(presser) and str(key).isdigit():
                    presser(int(key))
                else:
                    raise ProviderLifecycleUnavailable("The provider does not expose a safe press action for this key.")
            elif step.action == "reset":
                self._reset_to_application(driver, package, launch_activity)
            elif step.action in {"main_job", "assert_main_job"}:
                if job_runner is None:
                    job_runner = MainJobRunner(
                        driver, thing=step.target or "item",
                        relaunch=lambda: self._reset_to_application(
                            driver, package, launch_activity, use_provider_reset=False,
                        ),
                        enter=lambda field, text: enter_observed_text(driver, field, text, target_kind=target_kind),
                    )
                try:
                    if step.value == "name":
                        job_runner.fill(self._find_semantic_element(driver, step, locator_map))
                    elif step.value == "tidy":
                        mechanism = "sample_removed" if job_runner.tidy() else "sample_not_removed"
                    else:
                        getattr(job_runner, step.value or "expect")()
                except MainJobUnavailable as exc:
                    raise ProviderLifecycleUnavailable(str(exc)) from None
            elif step.action == "fill":
                if test.synthetic_data_strategy in {"valid_field_probe", "invalid_field_probe", "valid_upper_probe", "invalid_upper_probe"}:
                    prior_validation = self._validation_messages(safe_page_source(driver))
                input_key = step.input_key
                # Synthetic values are embedded only for non-sensitive
                # evidence-scoped probes.  Runtime fields (including the
                # User ID/password fills injected before sign-in) deliberately
                # have no ``step.value`` and must always resolve through the
                # encrypted, write-only input map, even when the surrounding
                # case is marked as an autonomous candidate.
                value = step.value if step.value is not None else input_values.get(input_key or "")
                if not input_key or value is None or not str(value).strip():
                    raise AssertionError(
                        f"Encrypted runtime input is unavailable for {step.target or 'the requested field'}"
                    )
                credential = credential_fields.get(input_key) if step.value is None else None
                if credential is not None:
                    # Match the observed editable class and disambiguate
                    # duplicate Flutter labels the same way discovery does.
                    element = AutopilotDiscoveryService._find_discovered_element(driver, credential, AppiumBy)
                else:
                    element = self._find_semantic_element(driver, step, locator_map)
                if not element.is_enabled():
                    raise AssertionError(f"Resolved input control is disabled: {step.target}")
                sensitive = input_key in sensitive_input_keys
                sensitive_input_touched = sensitive_input_touched or sensitive
                field_name = str(step.target or "").casefold()
                hint = AutopilotDiscoveryService._credential_hint(credential) if credential is not None else None
                try:
                    verified = enter_observed_text(
                        driver, element, str(value), target_kind=target_kind,
                        verify_text=sensitive and (
                            hint == "username" or any(term in field_name for term in ("email", "username", "user id"))
                        ),
                        prefer_element_entry=sensitive and (hint in {"password", "otp"} or "password" in field_name),
                    )
                    if verified is False:
                        raise AssertionError("The device did not confirm the entered value")
                    following = test.steps[index].action if index < len(test.steps) else None
                    if sensitive and credential is None or following in {"tap", "click"}:
                        # An open keyboard moves or covers the control that is tapped next.
                        try:
                            driver.hide_keyboard()
                        except Exception:
                            pass
                except Exception:
                    # Provider errors occasionally echo command arguments;
                    # never propagate a password, OTP or test value into the
                    # suite result, logs or report.
                    detail = f" for {hint}" if hint else ""
                    raise AssertionError(f"Encrypted runtime input could not be entered{detail}") from None
            elif step.action == "assert_value":
                element = self._find_semantic_element(driver, step, locator_map)
                value = step.value if step.value is not None else input_values.get(step.input_key or "")
                actual = element.get_attribute("value" if target_kind == "ios" else "text")
                if actual is None:
                    raise ProviderLifecycleUnavailable(f"The device did not expose the value state for {step.target}.")
                if actual != value or self._validation_messages(safe_page_source(driver)) - prior_validation:
                    raise AssertionError(f"{step.target} did not retain the test input in a valid state.")
                mechanism = "observed_valid_field_value"
            elif step.action == "assert_validation_feedback":
                # Validation is deliberately evidence-led.  The runner does
                # not infer a pass from the fact that a field accepted a
                # value; it must observe an explicit invalid/error/required
                # state in the returned hierarchy.  If the product gives no
                # feedback, record a failed test so the missing affordance is
                # visible to the user instead of silently blocking the case.
                source = AutopilotDiscoveryService._redact_page_source(safe_page_source(driver))
                nodes = [node for node in ET.fromstring(source).iter() if node.get("displayed") != "false"]
                explicit_invalid_state = any(node.get("aria-invalid") == "true" for node in nodes)
                feedback = self._validation_messages(source) - prior_validation
                length_enforced = False
                if step.assertion and step.assertion.startswith("maxlength:"):
                    element = self._find_semantic_element(driver, step, locator_map)
                    actual = element.get_attribute("value" if target_kind == "ios" else "text")
                    length_enforced = actual is not None and len(actual) == int(step.assertion.partition(":")[2])
                if not (explicit_invalid_state or feedback or length_enforced):
                    raise AssertionError(
                        f"No validation feedback was visible after exercising {step.target or 'the field'}"
                    )
                mechanism = "observed_length_limit" if length_enforced else "observed_validation_feedback"
            elif step.action == "capture_evidence":
                live_source = safe_page_source(driver) if sensitive_input_touched else ""
                if sensitive_input_touched and (
                    not (signed_in_screen_id or sensitive_context)
                    or any(control.input_kind == "credential" for control in AutopilotDiscoveryService.parse_controls(live_source))
                    or self._shows_typed_value(live_source, input_values)
                ):
                    # After a password/OTP has been entered, keep a picture only
                    # of a signed-in screen that shows none of the typed values.
                    pass
                else:
                    evidence_kept = True
                    screenshot = evidence_dir / f"step-{index:02d}.png"
                    source_path = evidence_dir / f"step-{index:02d}.xml"
                    driver.get_screenshot_as_file(str(screenshot))
                    # Native hierarchies may echo a typed username, token or
                    # custom-field value in ``text``/``value`` attributes.
                    # Keep the same value-redaction contract as Runtime
                    # Discovery before persisting any XML evidence.
                    from app.services.autopilot_discovery import AutopilotDiscoveryService

                    source_path.write_text(
                        AutopilotDiscoveryService._redact_page_source(driver.page_source or ""),
                        encoding="utf-8",
                    )
            else:
                raise RuntimeError(f"IR action is not permitted by the safe suite runner: {step.action}")
            if not stop_after_observed_prompt and step.action in {"select", "press"}:
                post_action_source = safe_page_source(driver)
                prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(
                    driver, post_action_source, target_kind
                )
                if prompt_kind:
                    prompt_observation = capture_runtime_prompt(
                        post_action_source,
                        screen_id=step.screen_id,
                        trigger_step=step,
                    )
                    if prompt_observation is not None:
                        resulting_prompt_kind = prompt_observation.kind
                        resulting_prompt_id = prompt_observation.prompt_id
                        mechanism = "observed_runtime_prompt_trigger"
                        stop_after_observed_prompt = not prompt_choice_follows(index, prompt_kind)
            action_evidence = {
                "action": step.action,
                "target": step.target,
                "screen_id": step.screen_id,
                "locator_confidence": step.locator_confidence,
            }
            if resulting_prompt_kind:
                action_evidence["resulting_prompt_kind"] = resulting_prompt_kind
                action_evidence["resulting_prompt_id"] = resulting_prompt_id
            if prompt_source_id:
                action_evidence["prompt_id"] = prompt_source_id
                action_evidence["choice_key"] = prompt_choice_key
            if step.action == "prompt_choice":
                action_evidence["choice_key"] = step.value
            elif prompt_choice_key:
                action_evidence["choice_key"] = prompt_choice_key
            if resulting_screen_id:
                action_evidence["resulting_screen_id"] = resulting_screen_id
            if resulting_surface is not None:
                action_evidence["resulting_surface"] = resulting_surface
            if mechanism:
                action_evidence["mechanism"] = mechanism
            if transaction_submission_attempted:
                action_evidence["transaction_submission_attempted"] = True
            actions.append(action_evidence)
            if stop_after_observed_prompt:
                break

        identity = safe_app_identity(
            driver,
            page_source=safe_page_source(driver),
            package_hint=package,
        )
        return {
            "package": identity["package"],
            "activity": identity["activity"],
            "identity_source": identity["identity_source"],
            "actions": actions,
            "unfinished_assertions": sum(
                step.action.startswith("assert_")
                for step in test.steps[sum(action["action"] != "sign_in_submitted" for action in actions):]
            ),
            "evidence_dir": str(evidence_dir),
            "sensitive_input_evidence_suppressed": sensitive_input_touched and not evidence_kept,
            "observed_runtime_prompts": observed_runtime_prompts,
            "signed_in_screen_id": signed_in_screen_id,
            "session_timed_out": session_timed_out,
        }

    @staticmethod
    def _validation_messages(source: str) -> set[str]:
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        try:
            root = ET.fromstring(AutopilotDiscoveryService._redact_page_source(source))
        except ET.ParseError:
            return set()
        return validation_messages([
            value for node in root.iter()
            if node.get("displayed") != "false" and node.get("visible") != "false"
            for attribute in ("text", "content-desc", "label")
            if (value := node.get(attribute))
        ])

    @staticmethod
    def _find_semantic_element(driver, step: QTXIRStep, locator_map: Dict[str, str]):
        if not step.locator_strategy or not step.locator_value:
            raise AssertionError(f"Missing deterministic locator for semantic target: {step.target}")
        if step.locator_strategy not in locator_map:
            raise AssertionError(f"Unsupported locator strategy: {step.locator_strategy}")
        candidates = [(step.locator_strategy, step.locator_value)]
        candidates.extend(
            (locator.strategy, locator.value)
            for locator in step.locator_fallbacks
            if locator.strategy in locator_map
            and (locator.strategy, locator.value) not in candidates
        )
        last_error: Exception | None = None
        for candidate_index, (strategy, value) in enumerate(candidates):
            # Keep the existing settling retry for the preferred selector;
            # then try only the other selectors explicitly observed during
            # discovery. No new locator is guessed at execution time.
            default_timeout_ms = 4800
            bounded_timeout_ms = min(9600, max(2400, int(step.timeout_ms or default_timeout_ms)))
            attempts = max(4, min(16, (bounded_timeout_ms + 599) // 600)) if candidate_index == 0 else 1
            for attempt in range(attempts):
                try:
                    return driver.find_element(locator_map[strategy], value)
                except Exception as exc:
                    last_error = exc
                    if attempt < attempts - 1:
                        time.sleep(0.6)
        if last_error is not None:
            raise AssertionError(
                f"No observed locator resolved for {step.action} on {step.target or 'the selected control'} "
                f"({type(last_error).__name__})."
            ) from None
        raise AssertionError(f"Unable to resolve deterministic locator for {step.target}")

    @staticmethod
    def _is_back_navigation_target(step: QTXIRStep) -> bool:
        """Return true only for a clearly observed native back target."""

        # Providers sometimes emit a generic semantic target/description and
        # keep the observed label only in the deterministic locator.  Include
        # that value (and its observed fallbacks) in the check so a missing
        # system-navigation node can still use the native back action without
        # inventing a selector.  The allow-list remains limited to explicit
        # back/close labels captured during discovery.
        observed_labels = [step.target, step.description, step.locator_value]
        observed_labels.extend(locator.value for locator in step.locator_fallbacks)
        label = re.sub(
            r"\s+",
            " ",
            " ".join(value for value in observed_labels if value).casefold(),
        ).strip()
        return bool(re.search(r"(?<![a-z0-9])(?:back|go back|navigate back|close)(?![a-z0-9])", label))

    @staticmethod
    def _safe_name(value: str) -> str:
        return "".join(ch.lower() if ch.isalnum() else "-" for ch in value).strip("-")[:100]




