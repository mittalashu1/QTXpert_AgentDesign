from pathlib import Path
from types import SimpleNamespace
import base64
from threading import Event
from unittest.mock import Mock

import pytest

from app.config import Settings
from app.services.appium_compat import ProviderLifecycleUnavailable, validate_target_surface
from app.services.autopilot_discovery import AutopilotDiscoveryService
from app.schemas.autopilot import (
    AutopilotAnalysis,
    AutopilotDiscoveryResult,
    AutopilotSuiteRequest,
    AutopilotSuiteResult,
    AutopilotSuiteTestResult,
    DiscoveredControl,
    DiscoveredScreen,
    DiscoveredTransition,
    DiscoveryLocator,
    QTXIRStep,
    QTXTestIR,
    RuntimePromptBranchRef,
    RuntimePromptChoice,
    RuntimePromptObservation,
)
from app.services.autopilot_suite import AutopilotSuiteService
from app.services.local_autopilot import LocalAutopilotTransport


@pytest.mark.asyncio
async def test_full_suite_continues_unstarted_cases_and_keeps_results(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    calls = []
    progress = []

    async def run_batch(job_id, request, *args, **kwargs):
        calls.append(request.test_ids)
        first_batch = len(calls) == 1
        completed = AutopilotSuiteTestResult(
            test_id="case-a" if first_batch else "case-b",
            title="Observed case",
            status="passed" if first_batch else "failed",
        )
        return AutopilotSuiteResult(
            job_id=job_id, status="partial" if first_batch else "failed",
            provider="appium", device_name="test device",
            started_at="2026-12-04T12:00:00Z", finished_at="2026-12-04T12:01:00Z",
            duration_seconds=60, selected_count=2 if first_batch else 1, executed_count=1,
            tests=[completed], remaining_count=int(first_batch),
            unstarted_test_ids=["case-b"] if first_batch else [],
        )

    async def save_progress(result):
        progress.append(result.executed_count)

    monkeypatch.setattr(service, "_run_batch", run_batch)
    completed = await service.run(
        "run-1", AutopilotSuiteRequest(provider="appium", run_all_eligible=True), None,
        on_batch_complete=save_progress,
    )

    assert calls == [[], ["case-b"]]
    assert progress == [1]
    assert completed.selected_count == completed.executed_count == 2
    assert completed.passed_count == completed.failed_count == 1
    assert completed.remaining_count == 0
    assert [(case.test_id, case.status) for case in completed.tests] == [
        ("case-a", "passed"), ("case-b", "failed"),
    ]


class _Element:
    def __init__(self):
        self.clicked = False
        self.cleared = False
        self.values = []
        self.text_value = ""

    def is_enabled(self):
        return True

    def is_displayed(self):
        return True

    def click(self):
        self.clicked = True

    def clear(self):
        self.cleared = True
        self.values.clear()

    def send_keys(self, value):
        self.values.append(value)

    def get_attribute(self, name):
        return self.text_value if name in {"text", "value"} else None


class _Driver:
    def __init__(self):
        self.current_package = "com.qtx.demo"
        self.current_activity = ".MainActivity"
        self.page_source = '<hierarchy><node package="com.qtx.demo" text="Help" /></hierarchy>'
        self.element = _Element()
        self.locators = []

    def find_element(self, by, value):
        self.locators.append((by, value))
        return self.element

    def get_screenshot_as_file(self, path):
        Path(path).write_bytes(b"png")
        return True

    def background_app(self, seconds):
        return None

    def activate_app(self, package):
        self.current_package = package


class _RecordingDriver(_Driver):
    def __init__(self):
        super().__init__()
        self.recording_calls = []
        self.stopped = False

    def start_recording_screen(self, **kwargs):
        self.recording_calls.append(kwargs)

    def stop_recording_screen(self):
        self.stopped = True
        return base64.b64encode(b"bounded-video").decode("ascii")


class _FlakyLookupDriver(_Driver):
    def __init__(self):
        super().__init__()
        self.lookup_attempts = 0

    def find_element(self, by, value):
        self.lookup_attempts += 1
        if self.lookup_attempts < 3:
            raise RuntimeError("hierarchy is still settling")
        return super().find_element(by, value)


class _ResettableDriver(_Driver):
    def __init__(self):
        super().__init__()
        self.page_source = '<hierarchy package="com.qtx.demo"><node text="Help" /></hierarchy>'
        self.reset_calls = 0

    def reset(self):
        self.reset_calls += 1


class _ColdRelaunchDriver(_ResettableDriver):
    def __init__(self):
        super().__init__()
        self.terminate_calls = []
        self.activate_calls = []

    def terminate_app(self, package):
        self.terminate_calls.append(package)

    def activate_app(self, package):
        self.activate_calls.append(package)
        super().activate_app(package)


class _SystemUiForegroundDriver(_Driver):
    def __init__(self, *, launch_target=True):
        super().__init__()
        self.current_package = "com.google.android.gms"
        self.page_source = '<hierarchy><node package="com.google.android.gms" text="Google Play services" /></hierarchy>'
        self.launch_target = launch_target
        self.activate_calls = []

    def activate_app(self, package):
        self.activate_calls.append(package)
        if self.launch_target:
            self.current_package = package
            self.page_source = f'<hierarchy><node package="{package}" text="Sign in" /></hierarchy>'


class _ObservedActivityDriver(_ColdRelaunchDriver):
    def __init__(self):
        super().__init__()
        self.explicit_activity_calls = []

    def start_activity(self, package, activity):
        self.explicit_activity_calls.append((package, activity))
        self.current_package = package


def _test_ir(actions):
    return QTXTestIR(
        test_id="QT-AI-100",
        title="Safe navigation",
        suite="Navigation",
        priority="medium",
        readiness="executable",
        source="ai",
        promoted_by_discovery=True,
        steps=actions,
    )


def test_suite_uses_manifest_launcher_when_discovery_has_no_activity():
    discovery = AutopilotDiscoveryResult(
        job_id="manifest-launcher-fallback",
        status="completed",
        provider="browserstack",
        started_at="2026-11-07T00:00:00+00:00",
        finished_at="2026-11-07T00:00:01+00:00",
        duration_seconds=1,
        device_name="Google Pixel 8",
        screens=[
            DiscoveredScreen(
                screen_id="screen-root",
                fingerprint="root",
                controls=[],
            )
        ],
    )

    assert AutopilotSuiteService._resolve_android_activity_hint(
        discovery,
        "com.example.investnation.MainActivity",
    ) == "com.example.investnation.MainActivity"


def test_suite_prefers_runtime_observed_activity_over_manifest_fallback():
    discovery = AutopilotDiscoveryResult(
        job_id="observed-launcher-priority",
        status="completed",
        provider="browserstack",
        started_at="2026-11-07T00:00:00+00:00",
        finished_at="2026-11-07T00:00:01+00:00",
        duration_seconds=1,
        device_name="Google Pixel 8",
        target_activity="com.fhc.investnation.LoginActivity",
    )

    assert AutopilotSuiteService._resolve_android_activity_hint(
        discovery,
        "com.example.investnation.MainActivity",
    ) == "com.fhc.investnation.LoginActivity"


def test_browserstack_uses_fresh_session_between_suite_cases():
    assert not AutopilotSuiteService._requires_fresh_browserstack_case_session(
        is_browserstack=True,
        test_index=0,
    )
    assert AutopilotSuiteService._requires_fresh_browserstack_case_session(
        is_browserstack=True,
        test_index=1,
    )
    assert not AutopilotSuiteService._requires_fresh_browserstack_case_session(
        is_browserstack=False,
        test_index=1,
    )


@pytest.mark.parametrize("first_choice_stays_open", [False, True])
def test_app_confirmation_replays_observed_startup_prompt_path(monkeypatch, tmp_path, first_choice_stays_open):
    from app.services.autopilot_discovery import AutopilotDiscoveryService

    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _SystemUiForegroundDriver()
    driver.current_package = "com.android.permissioncontroller"
    driver.page_source = (
        '<hierarchy><node package="com.android.permissioncontroller" text="Allow location" /></hierarchy>'
    )
    permission = RuntimePromptObservation(
        prompt_id="startup-location",
        kind="runtime_permission",
        choices=[
            RuntimePromptChoice(
                key="while-using",
                label="Allow while using",
                decision="allow",
                locators=[DiscoveryLocator(strategy="id", value="permission_allow", confidence=0.99)],
            ),
            RuntimePromptChoice(
                key="deny",
                label="Don’t allow",
                decision="deny",
                locators=[DiscoveryLocator(strategy="id", value="permission_deny", confidence=0.99)],
            ),
        ],
    )
    discovery = AutopilotDiscoveryResult(
        job_id="prompt-entry-bootstrap",
        status="completed",
        provider="browserstack",
        started_at="2026-11-07T00:00:00+00:00",
        finished_at="2026-11-07T00:00:01+00:00",
        duration_seconds=1,
        device_name="Google Pixel 8",
        target_ready=True,
        runtime_prompts=[permission],
        entry_prompt_path=[
            RuntimePromptBranchRef(prompt_id="startup-location", choice_key="while-using")
        ],
    )
    monkeypatch.setattr(
        AutopilotDiscoveryService,
        "_runtime_prompt_kind",
        staticmethod(lambda _driver, source, _target_kind="android": (
            "runtime_permission" if "permissioncontroller" in source else None
        )),
    )
    monkeypatch.setattr(
        AutopilotDiscoveryService,
        "_runtime_prompt_fingerprint",
        staticmethod(lambda _driver, source, _target_kind="android": (
            "startup-location" if "permissioncontroller" in source else None
        )),
    )
    executed = []

    def execute_setup(driver_arg, setup_test, _evidence_dir, package, _target_kind,
                      _input_values, _sensitive_keys, _launch_activity, _discovery):
        step = setup_test.steps[0]
        assert step.action == "prompt_choice"
        executed.append(step.value)
        if first_choice_stays_open and step.value == "while-using":
            raise AssertionError("The same permission prompt is still visible.")
        driver_arg.current_package = package
        driver_arg.page_source = f'<hierarchy package="{package}"><node text="Home" /></hierarchy>'
        return {"actions": [{"action": "prompt_choice", "choice_key": step.value}]}

    monkeypatch.setattr(service, "_execute_test", execute_setup)
    checkpoint = _test_ir([
        QTXIRStep(action="tap", description="Choose Proceed", target="Verify session"),
    ]).model_copy(update={
        "test_id": "QT-RUNTIME-CHECKPOINT-PROCEED",
        "bucket": "functional_positive",
    })

    evidence = service._replay_observed_entry_prompt_path(
        driver,
        checkpoint,
        discovery,
        "com.qtx.demo",
        "android",
        tmp_path / "confirmation",
    )

    expected_first_attempt = {
        "prompt_kind": "runtime_permission",
        "choice": "while-using",
        "decision": "allow",
        "status": "did_not_advance" if first_choice_stays_open else "passed",
    }
    assert evidence[0] == expected_first_attempt
    if first_choice_stays_open:
        assert executed == ["while-using", "deny"]
        assert evidence[1:] == [{
            "prompt_kind": "runtime_permission",
            "choice": "deny",
            "decision": "deny",
            "status": "passed",
        }]
    else:
        assert executed == ["while-using"]
        assert len(evidence) == 1
    assert driver.current_package == "com.qtx.demo"


def test_static_manifest_security_case_runs_without_device_ui():
    service = AutopilotSuiteService(Settings(), prototype=object())
    analysis = AutopilotAnalysis(
        job_id="manifest-security",
        filename="investnation.apk",
        sha256="b" * 64,
        target_kind="android",
        package_name="com.example.investnation",
        target_sdk="34",
        permissions=["android.permission.INTERNET"],
        debuggable=False,
        manifest_metadata_complete=True,
        manifest_components=[
            {
                "kind": "activity",
                "name": "com.example.investnation.MainActivity",
                "exported": False,
                "permission": None,
                "has_intent_filter": True,
            }
        ],
    )
    test = _test_ir([
        QTXIRStep(action="static_assertion", description="Inspect Android application metadata"),
        QTXIRStep(action="static_assertion", description="Inventory permissions and exported components"),
        QTXIRStep(action="static_assertion", description="Flag high-risk configuration for review"),
    ]).model_copy(update={"test_id": "QT-AUTO-SEC-001", "bucket": "security"})

    assert service._supported(test)
    result = service._execute_static_test(test, analysis)

    assert result.status == "passed"
    assert result.evidence["source"] == "bounded_android_manifest"
    assert result.evidence["assertions"][-1]["status"] == "passed"


def test_static_manifest_security_case_flags_risky_configuration():
    service = AutopilotSuiteService(Settings(), prototype=object())
    analysis = AutopilotAnalysis(
        job_id="manifest-risk",
        filename="investnation.apk",
        sha256="c" * 64,
        target_kind="android",
        package_name="com.example.investnation",
        target_sdk="34",
        permissions=["android.permission.ACCESS_FINE_LOCATION"],
        debuggable=True,
        manifest_metadata_complete=True,
        manifest_components=[
            {
                "kind": "activity",
                "name": "com.example.investnation.MainActivity",
                "exported": True,
                "permission": None,
                "has_intent_filter": True,
            }
        ],
    )
    test = _test_ir([
        QTXIRStep(action="static_assertion", description="Inspect Android application metadata"),
        QTXIRStep(action="static_assertion", description="Inventory permissions and exported components"),
        QTXIRStep(action="static_assertion", description="Flag high-risk configuration for review"),
    ]).model_copy(update={"test_id": "QT-AUTO-SEC-001", "bucket": "security"})

    result = service._execute_static_test(test, analysis)

    assert result.status == "failed"
    assert "debuggable" in result.evidence["findings"][0]
    assert any("Exported activity" in item for item in result.evidence["findings"])
    assert any("ACCESS_FINE_LOCATION" in item for item in result.evidence["findings"])


def test_static_manifest_security_case_blocks_when_manifest_is_incomplete():
    service = AutopilotSuiteService(Settings(), prototype=object())
    analysis = AutopilotAnalysis(
        job_id="manifest-missing",
        filename="investnation.apk",
        sha256="d" * 64,
        target_kind="android",
        package_name="com.example.investnation",
        manifest_metadata_complete=False,
    )
    test = _test_ir([
        QTXIRStep(action="static_assertion", description="Inspect Android application metadata"),
    ]).model_copy(update={"test_id": "QT-AUTO-SEC-001", "bucket": "security"})

    result = service._execute_static_test(test, analysis)

    assert result.status == "blocked"
    assert result.dependency


def test_prompt_only_filter_keeps_native_choices_and_app_confirmation_branches():
    prompt_case = _test_ir([
        QTXIRStep(
            action="prompt_choice",
            description="Choose Allow",
            target="runtime_permission",
            value="allow",
            locator_strategy="id",
            locator_value="permission_allow",
            locator_confidence=0.97,
        )
    ]).model_copy(update={
        "test_id": "QT-PROMPT-ALLOW",
        "runtime_prompt_id": "camera-permission",
        "runtime_prompt_choice": "allow",
    })
    ordinary_case = _test_ir([
        QTXIRStep(action="tap", description="Open Help", target="Help", locator_strategy="id", locator_value="help", locator_confidence=0.97)
    ]).model_copy(update={"test_id": "QT-NAV-HELP"})
    malformed_case = _test_ir([
        QTXIRStep(
            action="prompt_choice",
            description="Choose Allow",
            target="runtime_permission",
            value="allow",
            locator_strategy="id",
            locator_value="permission_allow",
            locator_confidence=0.97,
        )
    ]).model_copy(update={"test_id": "QT-PROMPT-UNOBSERVED"})
    proceed_case = _test_ir([
        QTXIRStep(
            action="tap",
            description="Choose Proceed on the observed confirmation",
            target="Verify this session",
            locator_strategy="id",
            locator_value="proceed",
            locator_confidence=0.97,
        )
    ]).model_copy(update={"test_id": "QT-RUNTIME-CHECKPOINT-PROCEED", "bucket": "functional_positive"})
    cancel_case = _test_ir([
        QTXIRStep(
            action="tap",
            description="Choose Cancel on the observed confirmation",
            target="Verify this session",
            locator_strategy="id",
            locator_value="cancel",
            locator_confidence=0.97,
        )
    ]).model_copy(update={"test_id": "QT-RUNTIME-CHECKPOINT-CANCEL", "bucket": "functional_negative"})
    approval_gated_confirmation = cancel_case.model_copy(update={
        "test_id": "QT-RUNTIME-CHECKPOINT-APPROVAL-GATED",
        "readiness": "approval_required",
    })

    cases = [prompt_case, ordinary_case, malformed_case, proceed_case, cancel_case, approval_gated_confirmation]
    selected = AutopilotSuiteService._prompt_only_cases(cases)

    assert [test.test_id for test in selected] == [
        "QT-PROMPT-ALLOW",
        "QT-RUNTIME-CHECKPOINT-PROCEED",
        "QT-RUNTIME-CHECKPOINT-CANCEL",
    ]

    selected_for_prompt_run = AutopilotSuiteService._select_tests(
        cases,
        AutopilotSuiteRequest(buckets=["permissions"], prompt_only=True),
    )
    assert [test.test_id for test in selected_for_prompt_run] == [
        "QT-PROMPT-ALLOW",
        "QT-RUNTIME-CHECKPOINT-PROCEED",
        "QT-RUNTIME-CHECKPOINT-CANCEL",
    ]


def test_observed_prompt_branch_is_linked_and_added_for_the_next_wave():
    parent = RuntimePromptObservation(
        prompt_id="permission-root",
        kind="runtime_permission",
        choices=[
            RuntimePromptChoice(
                key="allow",
                label="Allow while using",
                decision="allow",
                locators=[DiscoveryLocator(strategy="id", value="allow", confidence=0.99)],
            )
        ],
    )
    discovery = AutopilotDiscoveryResult(
        job_id="prompt-branches",
        status="completed",
        provider="appium",
        started_at="2026-11-07T00:00:00+00:00",
        finished_at="2026-11-07T00:00:01+00:00",
        duration_seconds=1,
        device_name="Android Emulator",
        target_ready=True,
        runtime_prompts=[parent],
    )
    child = RuntimePromptObservation(
        prompt_id="location-followup",
        kind="location_settings",
        source_prompt_id="permission-root",
        source_choice_key="allow",
        choices=[
            RuntimePromptChoice(
                key="yes",
                label="Turn on",
                decision="allow",
                locators=[DiscoveryLocator(strategy="id", value="yes", confidence=0.99)],
            ),
            RuntimePromptChoice(
                key="no",
                label="No thanks",
                decision="deny",
                locators=[DiscoveryLocator(strategy="id", value="no", confidence=0.99)],
            ),
        ],
    )
    result = AutopilotSuiteTestResult(
        test_id="QT-PROMPT-ALLOW",
        title="Allow runtime permission",
        status="passed",
        evidence={
            "actions": [{
                "action": "prompt_choice",
                "prompt_id": "permission-root",
                "choice_key": "allow",
                "resulting_prompt_id": "location-followup",
            }]
        },
        observed_runtime_prompts=[child],
    )

    merged, changed = AutopilotSuiteService._merge_prompt_branch_observations(
        discovery,
        [result],
    )

    assert changed is True
    parent_choice = merged.runtime_prompts[0].choices[0]
    assert parent_choice.outcome_status == "observed"
    assert parent_choice.resulting_prompt_id == "location-followup"
    followup = next(item for item in merged.runtime_prompts if item.prompt_id == "location-followup")
    assert {choice.decision for choice in followup.choices} == {"allow", "deny"}


@pytest.mark.asyncio
async def test_timed_out_suite_keeps_completed_cases(tmp_path, monkeypatch):
    apk = tmp_path / "demo.apk"
    apk.write_bytes(b"synthetic test APK")
    first = _test_ir([QTXIRStep(action="inspect_ui", description="Inspect the first screen")])
    second = first.model_copy(update={"test_id": "unreached-case"})

    async def load_job(_job_id):
        return {"apk_path": str(apk), "target_kind": "android"}

    async def load_analysis(_job_id):
        return SimpleNamespace(package_name="com.qtx.demo", main_activity=".MainActivity")

    async def stop_remote_session(*_args):
        return None

    prototype = SimpleNamespace(
        load_job=load_job,
        load_analysis=load_analysis,
        resolve_appium_url=lambda _request: "http://127.0.0.1:4723",
        _stop_device_farm_session=stop_remote_session,
    )
    service = AutopilotSuiteService(Settings(), prototype)
    monkeypatch.setattr(
        "app.services.autopilot_suite.AutopilotIRCompiler.compile_bundle",
        lambda *_args, **_kwargs: SimpleNamespace(tests=[first, second]),
    )
    events = []

    def run_partial(*_args, on_case_complete, stop_requested, **_kwargs):
        events.append(stop_requested)
        on_case_complete(AutopilotSuiteTestResult(
            test_id=first.test_id, title=first.title, status="passed", evidence={"observed": True},
        ))

    async def simulate_timeout(worker, *, timeout):
        await worker
        raise TimeoutError()

    monkeypatch.setattr(service, "_run_sync", run_partial)
    monkeypatch.setattr("app.services.autopilot_suite.asyncio.wait_for", simulate_timeout)

    result = await service.run("timed-suite", AutopilotSuiteRequest(provider="appium"), None)

    assert result.status == "partial"
    assert result.executed_count == result.passed_count == result.remaining_count == 1
    assert [(item.test_id, item.status) for item in result.tests] == [
        (first.test_id, "passed"), (second.test_id, "blocked"),
    ]
    assert result.tests[0].evidence == {"observed": True}
    assert "time limit" in result.tests[1].error
    assert events[0].is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("progress", [True, False])
async def test_a_slow_case_ends_its_phone_session_and_not_the_run(tmp_path, monkeypatch, progress):
    apk = tmp_path / "demo.apk"
    apk.write_bytes(b"synthetic test APK")
    first = _test_ir([QTXIRStep(action="inspect_ui", description="Inspect the first screen")])
    cases = [first.model_copy(update={"test_id": f"case-{number}"}) for number in range(4)]

    async def value(result):
        return result

    async def close():
        return None

    prototype = SimpleNamespace(
        load_job=lambda _id: value({"apk_path": str(apk), "target_kind": "android"}),
        load_analysis=lambda _id: value(SimpleNamespace(package_name="com.qtx.demo", main_activity=".MainActivity")),
        _stop_device_farm_session=lambda *_args: value(None),
        _looks_like_connector_problem=lambda _exc: False,
    )
    service = AutopilotSuiteService(Settings(), prototype)
    monkeypatch.setattr(
        "app.services.autopilot_suite.AutopilotIRCompiler.compile_bundle",
        lambda *_args, **_kwargs: SimpleNamespace(tests=cases),
    )
    monkeypatch.setattr(
        "app.services.autopilot_suite.LocalAutopilotTransport.open",
        lambda *_args: value(SimpleNamespace(close=close, interruption=None)),
    )
    sessions = []

    def run(*args, on_case_complete, started_cases, **_kwargs):
        ids = [test.test_id for test in args[4]]
        sessions.append(ids)
        if len(sessions) == 1:
            # The first case passes, the second never comes back.
            for test_id in ids[:2] if progress else ids[:1]:
                started_cases.append(test_id)
            if progress:
                on_case_complete(AutopilotSuiteTestResult(test_id=ids[0], title="First", status="passed", evidence={}))
            raise TimeoutError()
        return [AutopilotSuiteTestResult(test_id=test_id, title=test_id, status="passed", evidence={}) for test_id in ids]

    monkeypatch.setattr(service, "_run_sync", run)

    result = await service.run(
        "slow", AutopilotSuiteRequest(provider="local_runner", run_all_eligible=True), None, local_target=object(),
    )

    statuses = {item.test_id: item.status for item in result.tests}
    if progress:
        assert sessions == [["case-0", "case-1", "case-2", "case-3"], ["case-2", "case-3"]]
        assert statuses == {"case-0": "passed", "case-1": "blocked", "case-2": "passed", "case-3": "passed"}
        assert result.remaining_count == 0
    else:
        # A phone that finishes nothing is not asked again and again.
        assert len(sessions) == 1 and set(statuses.values()) == {"blocked"}


@pytest.mark.asyncio
async def test_finished_cases_are_saved_while_the_phone_session_goes_on(tmp_path, monkeypatch):
    apk = tmp_path / "demo.apk"
    apk.write_bytes(b"synthetic test APK")
    first = _test_ir([QTXIRStep(action="inspect_ui", description="Inspect the first screen")])
    cases = [first.model_copy(update={"test_id": f"case-{number}"}) for number in range(2)]

    async def value(result):
        return result

    async def close():
        return None

    prototype = SimpleNamespace(
        load_job=lambda _id: value({"apk_path": str(apk), "target_kind": "android"}),
        load_analysis=lambda _id: value(SimpleNamespace(package_name="com.qtx.demo", main_activity=".MainActivity")),
        _stop_device_farm_session=lambda *_args: value(None),
    )
    service = AutopilotSuiteService(Settings(), prototype)
    monkeypatch.setattr("app.services.autopilot_suite._SAVE_CASES_EVERY_SECONDS", 0.01)
    monkeypatch.setattr(
        "app.services.autopilot_suite.AutopilotIRCompiler.compile_bundle",
        lambda *_args, **_kwargs: SimpleNamespace(tests=cases),
    )
    monkeypatch.setattr(
        "app.services.autopilot_suite.LocalAutopilotTransport.open",
        lambda *_args: value(SimpleNamespace(close=close, interruption=None)),
    )
    first_is_saved = Event()
    saves = []

    async def save(result):
        saves.append((result.executed_count, result.passed_count, result.remaining_count))
        first_is_saved.set()
        return result.model_copy(update={"tests": [
            item.model_copy(update={"evidence": {"saved": True}}) for item in result.tests
        ]})

    def run(*_args, on_case_complete, **_kwargs):
        done = []
        for number in range(2):
            done.append(AutopilotSuiteTestResult(test_id=f"case-{number}", title="Case", status="passed", evidence={}))
            on_case_complete(done[-1])
            assert first_is_saved.wait(5), "The first case was not saved before the second one ended"
        return done

    monkeypatch.setattr(service, "_run_sync", run)

    result = await service.run(
        "saved", AutopilotSuiteRequest(provider="local_runner", run_all_eligible=True), None,
        local_target=object(), on_batch_complete=save,
    )

    assert saves[0] == (1, 1, 1)
    assert result.passed_count == result.executed_count == 2
    assert result.tests[0].evidence == {"saved": True}, "Evidence must not be put in storage twice"


def test_suite_runner_supports_only_explicit_ir_allowlist():
    service = AutopilotSuiteService(Settings(), prototype=object())
    safe = _test_ir([
        QTXIRStep(action="tap", description="Open Help", target="Help", locator_strategy="id", locator_value="com.qtx:id/help", locator_confidence=0.97),
        QTXIRStep(action="assert_visible", description="Verify Help", target="Help", locator_strategy="id", locator_value="com.qtx:id/help", locator_confidence=0.97),
    ])
    unsupported = _test_ir([QTXIRStep(action="network_condition", description="Disable network")])

    assert service._supported(safe) is True
    assert service._supported(unsupported) is False


def test_suite_interpreter_executes_resolved_tap_assert_and_evidence(tmp_path):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    test = _test_ir([
        QTXIRStep(action="tap", description="Open Help", target="Help", locator_strategy="id", locator_value="com.qtx:id/help", locator_confidence=0.97),
        QTXIRStep(action="assert_visible", description="Verify Help", target="Help", locator_strategy="id", locator_value="com.qtx:id/help", locator_confidence=0.97),
        QTXIRStep(action="capture_evidence", description="Capture evidence"),
    ])

    evidence = service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert driver.element.clicked is True
    assert len(driver.locators) == 2
    assert evidence["package"] == "com.qtx.demo"
    assert any(path.suffix == ".png" for path in tmp_path.iterdir())
    assert any(path.suffix == ".xml" for path in tmp_path.iterdir())


def test_suite_interpreter_retries_a_settling_hierarchy(tmp_path):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _FlakyLookupDriver()
    test = _test_ir([
        QTXIRStep(action="tap", description="Open Help", target="Help", locator_strategy="id", locator_value="com.qtx:id/help", locator_confidence=0.97),
    ])

    evidence = service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert evidence["package"] == "com.qtx.demo"
    assert driver.lookup_attempts == 3
    assert driver.element.clicked is True


def test_validation_requires_feedback_beyond_the_invalid_input_value(tmp_path):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    entered_value = '<node class="android.widget.EditText" text="invalid@example.test" />'
    test = _test_ir([QTXIRStep(action="assert_validation_feedback", description="Check email feedback", target="Email")])

    driver.page_source = f"<hierarchy>{entered_value}</hierarchy>"
    with pytest.raises(AssertionError, match="No validation feedback"):
        service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    driver.page_source = f'<hierarchy>{entered_value}<node text="Invalid email address" /></hierarchy>'
    result = service._execute_test(driver, test, tmp_path, "com.qtx.demo")
    assert result["actions"][0]["action"] == "assert_validation_feedback"


def test_sign_in_wait_ignores_rejection_already_visible_before_retry(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    old_error = '<hierarchy><node class="android.widget.TextView" text="Incorrect password" /></hierarchy>'
    driver = _Driver()
    driver.page_source = (
        '<hierarchy><node class="android.view.View" content-desc="Home Tab 1 of 4" '
        'selected="true" clickable="true" /></hierarchy>'
    )
    transition = DiscoveredTransition(
        from_screen_id="login", to_screen_id="home", control_id="login", control_label="Login",
    )
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    settled, choice = service._settle_authenticated_tabs(
        driver, None, transition, old_error, ("home tab 1 of 4",), "android", {},
        prior_feedback="credential_rejected",
    )

    assert settled == driver.page_source
    assert choice is None


def test_sign_in_wait_verifies_the_landing_when_no_tab_is_marked_selected(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    loading = '<hierarchy><node class="android.widget.TextView" text="Loading" /></hierarchy>'
    driver.page_source = '<hierarchy><node class="android.view.View" content-desc="Send Money" /></hierarchy>'
    landing = DiscoveredScreen(screen_id="home", fingerprint="home")
    transition = DiscoveredTransition(
        from_screen_id="login", to_screen_id=landing.screen_id, control_id="login", control_label="Login",
    )
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    checked_sources = []

    def identify_screen(_driver, _discovery, _package, *, page_source):
        checked_sources.append(page_source)
        return landing if page_source == driver.page_source else None

    monkeypatch.setattr(service, "_identify_discovered_screen", identify_screen)

    settled, choice = service._settle_authenticated_tabs(
        driver, None, transition, loading, (), "android", {}, landing=landing,
    )

    assert checked_sources == [loading, driver.page_source]
    assert settled == driver.page_source
    assert choice is None


def test_suite_interpreter_tries_only_observed_locator_fallbacks(tmp_path, monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())

    class FallbackDriver(_Driver):
        def find_element(self, by, value):
            self.locators.append((by, value))
            if value == "missing-resource-id":
                raise RuntimeError("NoSuchElementException")
            return self.element

    driver = FallbackDriver()
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    test = _test_ir([
        QTXIRStep(
            action="tap",
            description="Open Login",
            target="Login",
            locator_strategy="id",
            locator_value="missing-resource-id",
            locator_confidence=0.97,
            locator_fallbacks=[
                DiscoveryLocator(strategy="accessibility_id", value="Login", confidence=0.96),
            ],
        ),
    ])

    service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert driver.element.clicked is True
    assert [value for _, value in driver.locators] == ["missing-resource-id"] * 8 + ["Login"]


def test_suite_uses_native_back_when_observed_back_locator_is_unavailable(tmp_path, monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    native_back_calls = []

    def native_back(_driver, *, target_kind):
        native_back_calls.append(target_kind)
        return "android_mobile_press_key"

    monkeypatch.setattr("app.services.autopilot_suite.safe_navigate_back", native_back)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    original_find = service._find_semantic_element

    def unavailable_back(_driver, step, locator_map):
        if step.target == "Back":
            raise RuntimeError("NoSuchElementException")
        return original_find(_driver, step, locator_map)

    monkeypatch.setattr(service, "_find_semantic_element", unavailable_back)
    test = _test_ir([
        QTXIRStep(
            action="tap",
            description="Tap Back",
            target="Back",
            locator_strategy="accessibility_id",
            locator_value="Back",
            locator_confidence=0.95,
        ),
    ])

    evidence = service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert native_back_calls == ["android"]
    assert evidence["actions"][0]["mechanism"] == "android_mobile_press_key"


def test_suite_uses_native_back_when_only_observed_locator_has_back_label(tmp_path, monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    native_back_calls = []

    def native_back(_driver, *, target_kind):
        native_back_calls.append(target_kind)
        return "android_mobile_press_key"

    monkeypatch.setattr("app.services.autopilot_suite.safe_navigate_back", native_back)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    def unavailable_back(_driver, _step, _locator_map):
        raise RuntimeError("NoSuchElementException")

    monkeypatch.setattr(service, "_find_semantic_element", unavailable_back)
    test = _test_ir([
        QTXIRStep(
            action="tap",
            description="Exercise the observed control",
            target="Authentication",
            locator_strategy="accessibility_id",
            locator_value="Back",
            locator_confidence=0.95,
        ),
    ])

    evidence = service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert native_back_calls == ["android"]
    assert evidence["actions"][0]["mechanism"] == "android_mobile_press_key"


def test_suite_uses_native_back_when_observed_back_control_stales_before_click(tmp_path, monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    native_back_calls = []

    class StaleBackElement(_Element):
        def click(self):
            raise RuntimeError("StaleElementReferenceException")

    driver = _Driver()
    driver.element = StaleBackElement()

    def native_back(_driver, *, target_kind):
        native_back_calls.append(target_kind)
        return "android_mobile_press_key"

    monkeypatch.setattr("app.services.autopilot_suite.safe_navigate_back", native_back)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    test = _test_ir([
        QTXIRStep(
            action="tap",
            description="Tap Back",
            target="Back",
            locator_strategy="accessibility_id",
            locator_value="Back",
            locator_confidence=0.95,
        ),
    ])

    evidence = service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert native_back_calls == ["android"]
    assert evidence["actions"][0]["mechanism"] == "android_mobile_press_key"


def test_suite_interpreter_blocks_when_tap_leaves_uploaded_app(tmp_path, monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())

    class LeavingElement(_Element):
        def __init__(self, driver):
            super().__init__()
            self.driver = driver

        def click(self):
            super().click()
            self.driver.page_source = (
                '<hierarchy><node package="com.google.android.apps.nexuslauncher" '
                'text="Search apps, web and more" /></hierarchy>'
            )

    class LeavingDriver(_Driver):
        def __init__(self):
            super().__init__()
            self.element = LeavingElement(self)

    driver = LeavingDriver()
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    test = _test_ir([
        QTXIRStep(
            action="tap",
            description="Open Login",
            target="Login",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/login",
            locator_confidence=0.97,
        ),
    ])

    with pytest.raises(RuntimeError, match="left the uploaded app"):
        service._execute_test(driver, test, tmp_path, "com.qtx.demo")


def test_suite_reset_to_application_prefers_provider_reset():
    driver = _ResettableDriver()

    AutopilotSuiteService._reset_to_application(driver, "com.qtx.demo")

    assert driver.reset_calls == 1


def test_suite_reset_to_application_cold_relaunches_after_provider_reset():
    driver = _ColdRelaunchDriver()

    AutopilotSuiteService._reset_to_application(driver, "com.qtx.demo")

    assert driver.reset_calls == 1
    assert driver.terminate_calls == ["com.qtx.demo"]
    assert driver.activate_calls == ["com.qtx.demo"]


def test_suite_reset_waits_for_delayed_app_foreground_after_lifecycle_restart(monkeypatch):
    now = [0.0]
    package = "com.qtx.demo"

    class _DelayedForegroundDriver(_SystemUiForegroundDriver):
        def __init__(self):
            super().__init__(launch_target=False)
            self.terminate_calls = []

        def terminate_app(self, target_package):
            self.terminate_calls.append(target_package)
            self.current_package = "com.google.android.gms"
            self.page_source = '<hierarchy><node package="com.google.android.gms" text="Google Play services" /></hierarchy>'

    driver = _DelayedForegroundDriver()

    def advance(seconds):
        now[0] += seconds
        if now[0] >= 3.0:
            driver.current_package = package
            driver.page_source = f'<hierarchy><node package="{package}" text="Sign in" /></hierarchy>'

    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", advance)
    monkeypatch.setattr("app.services.autopilot_suite.time.monotonic", lambda: now[0])

    AutopilotSuiteService._reset_to_application(driver, package)

    ready, reason, _ = validate_target_surface(driver, expected_package=package)
    assert ready is True, reason
    assert driver.terminate_calls == [package]
    assert driver.activate_calls == [package, package]
    assert now[0] >= 3.0


def test_suite_reactivates_uploaded_app_when_new_session_starts_in_system_ui(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _SystemUiForegroundDriver()
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    ready, reason, identity = service._activate_verified_target(
        driver,
        "com.qtx.demo",
        timeout_seconds=0,
    )

    assert ready is True, reason
    assert driver.activate_calls == ["com.qtx.demo"]
    assert identity["package"] == "com.qtx.demo"


def test_suite_keeps_wrong_foreground_blocked_after_activation_retry(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _SystemUiForegroundDriver(launch_target=False)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    ready, reason, _ = service._activate_verified_target(
        driver,
        "com.qtx.demo",
        timeout_seconds=0,
    )

    assert ready is False
    assert "com.google.android.gms" in reason
    assert "com.qtx.demo" in reason
    assert driver.activate_calls == ["com.qtx.demo"]


def test_suite_retries_package_after_ineffective_activity_start(monkeypatch):
    class _AcknowledgesActivityWithoutForeground(_SystemUiForegroundDriver):
        def __init__(self):
            super().__init__()
            self.activity_calls = []

        def start_activity(self, package, activity):
            self.activity_calls.append((package, activity))
            # Provider acknowledges the command but leaves Google Play services visible.

    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _AcknowledgesActivityWithoutForeground()
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    ready, reason, identity = service._activate_verified_target(
        driver,
        "com.qtx.demo",
        activity_hint="com.qtx.demo.MainActivity",
        timeout_seconds=0,
        poll_interval=0,
    )

    assert ready is True, reason
    assert driver.activity_calls == [("com.qtx.demo", "com.qtx.demo.MainActivity")]
    assert driver.activate_calls == ["com.qtx.demo"]
    assert identity["package"] == "com.qtx.demo"


def test_suite_reset_relaunches_the_observed_activity_without_package_launcher_resolution(monkeypatch):
    driver = _ObservedActivityDriver()
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    AutopilotSuiteService._reset_to_application(
        driver,
        "com.qtx.demo",
        "com.qtx.demo.MainActivity",
    )

    assert driver.explicit_activity_calls == [("com.qtx.demo", "com.qtx.demo.MainActivity")]
    assert driver.reset_calls == 0
    assert driver.activate_calls == []
    assert driver.terminate_calls == ["com.qtx.demo"]


def test_suite_interpreter_rejects_non_allowlisted_ir_action(tmp_path):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    test = _test_ir([QTXIRStep(action="intent", description="Do an arbitrary business action")])

    with pytest.raises(RuntimeError, match="not permitted"):
        service._execute_test(driver, test, tmp_path, "com.qtx.demo")


def test_suite_interpreter_fills_input_and_suppresses_sensitive_evidence(tmp_path):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    test = _test_ir([
        QTXIRStep(
            action="fill",
            description="Enter password",
            target="Password",
            input_key="runtime_password",
            locator_strategy="id",
            locator_value="com.qtx:id/password",
            locator_confidence=0.97,
        ),
        QTXIRStep(action="capture_evidence", description="Capture evidence"),
    ])

    evidence = service._execute_test(
        driver,
        test,
        tmp_path,
        "com.qtx.demo",
        input_values={"runtime_password": "do-not-log"},
        sensitive_input_keys={"runtime_password"},
    )

    assert driver.element.cleared is True
    assert driver.element.values == ["do-not-log"]
    assert evidence["sensitive_input_evidence_suppressed"] is True
    assert not any(path.suffix in {".png", ".xml"} for path in tmp_path.iterdir())
    assert "do-not-log" not in str(evidence)


def test_suite_resolves_an_encrypted_sign_in_field_with_its_observed_editable_control(tmp_path, monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    form = next(screen for screen in discovery.screens if screen.screen_id == "screen-auth")
    credential = next(control for control in form.controls if control.semantic_label == "Password")
    key = AutopilotDiscoveryService.runtime_input_key(form.screen_id, credential.control_id, "credential")
    driver = _Driver()
    resolved = []

    def resolve(discovered_driver, control, _by):
        assert discovered_driver is driver
        resolved.append(control)
        return driver.element

    monkeypatch.setattr(AutopilotDiscoveryService, "_find_discovered_element", staticmethod(resolve))
    test = _test_ir([QTXIRStep(
        action="fill", description="Enter saved password", target="Password",
        input_key=key, screen_id=form.screen_id, locator_strategy="accessibility_id",
        locator_value="Password",
    )])
    evidence = service._execute_test(
        driver, test, tmp_path, "com.qtx.demo", discovery=discovery,
        input_values={key: "fixture-only-value"}, sensitive_input_keys={key},
    )

    assert resolved == [credential]
    assert driver.element.values == ["fixture-only-value"]
    assert evidence["sensitive_input_evidence_suppressed"] is True


def test_suite_interpreter_redacts_native_hierarchy_values(tmp_path):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    driver.page_source = (
        '<hierarchy><node class="android.widget.EditText" text="qa@example.test" '
        'value="qa@example.test" password="not-a-secret" /></hierarchy>'
    )
    test = _test_ir([QTXIRStep(action="capture_evidence", description="Capture evidence")])

    service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    xml = next(path for path in tmp_path.iterdir() if path.suffix == ".xml").read_text(encoding="utf-8")
    assert "qa@example.test" not in xml
    assert "not-a-secret" not in xml


def test_functional_video_recording_is_bounded_and_optional(tmp_path):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _RecordingDriver()
    test = _test_ir([QTXIRStep(action="inspect_ui", description="Inspect the current screen")])

    assert service._is_video_case(test) is True
    started, status = service._start_video_recording(driver)
    assert started is True
    assert status == "recording"
    assert driver.recording_calls[0]["time_limit"] == Settings().AUTOPILOT_VIDEO_MAX_SECONDS * 1000

    path, status = service._stop_video_recording(driver, tmp_path / "journey.mp4", suppress=False)
    assert path == tmp_path / "journey.mp4"
    assert status == "captured"
    assert path.read_bytes() == b"bounded-video"
    assert driver.stopped is True


def test_sensitive_functional_video_is_discarded(tmp_path):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _RecordingDriver()
    path, status = service._stop_video_recording(driver, tmp_path / "journey.mp4", suppress=True)

    assert path is None
    assert status == "suppressed_sensitive_input"
    assert not (tmp_path / "journey.mp4").exists()



def _observed_screen(screen_id, controls):
    return DiscoveredScreen(
        screen_id=screen_id,
        fingerprint=f"fingerprint-{screen_id}",
        package_name="com.qtx.demo",
        activity_name=".MainActivity",
        page_label=screen_id,
        controls=controls,
    )


def _navigation_discovery():
    entry = DiscoveredControl(
        control_id="start-entry",
        semantic_label="Get started",
        class_name="android.widget.Button",
        text="Get started",
        resource_id="com.qtx.demo:id/get_started",
        clickable=True,
        enabled=True,
        risk="safe",
        locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/get_started", confidence=0.98)],
    )
    user_id = DiscoveredControl(
        control_id="user-id",
        semantic_label="User ID",
        class_name="android.widget.EditText",
        text="",
        resource_id="com.qtx.demo:id/user_id",
        input_capable=True,
        input_kind="credential",
        clickable=True,
        enabled=True,
        risk="safe",
        locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/user_id", confidence=0.98)],
    )
    password = DiscoveredControl(
        control_id="password",
        semantic_label="Password",
        class_name="android.widget.EditText",
        resource_id="com.qtx.demo:id/password",
        input_capable=True,
        input_kind="credential",
        clickable=True,
        enabled=True,
        risk="safe",
        locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/password", confidence=0.98)],
    )
    submit = DiscoveredControl(
        control_id="login-submit",
        semantic_label="Login",
        class_name="android.widget.Button",
        text="Login",
        resource_id="com.qtx.demo:id/login",
        clickable=True,
        enabled=True,
        risk="safe",
        locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/login", confidence=0.98)],
    )
    root = _observed_screen("screen-root", [entry])
    auth = _observed_screen("screen-auth", [user_id, password, submit])
    return AutopilotDiscoveryResult(
        job_id="test-job",
        status="partial",
        provider="browserstack",
        started_at="2026-09-19T00:00:00Z",
        finished_at="2026-09-19T00:00:01Z",
        duration_seconds=1,
        device_name="test device",
        stop_reason="Authentication screen observed.",
        screens=[root, auth],
        transitions=[
            DiscoveredTransition(
                from_screen_id=root.screen_id,
                to_screen_id=auth.screen_id,
                control_id=entry.control_id,
                control_label=entry.semantic_label,
                action="tap",
            )
        ],
    )


class _RouteDriver(_Driver):
    def __init__(self):
        super().__init__()
        self.root_source = (
            '<hierarchy><node package="com.qtx.demo" class="android.widget.Button" '
            'resource-id="com.qtx.demo:id/get_started" text="Get started" clickable="true" /></hierarchy>'
        )
        self.auth_source = (
            '<hierarchy><node package="com.qtx.demo" class="android.widget.EditText" '
            'resource-id="com.qtx.demo:id/user_id" hint="User ID" />'
            '<node package="com.qtx.demo" class="android.widget.EditText" '
            'resource-id="com.qtx.demo:id/password" hint="Password" />'
            '<node package="com.qtx.demo" class="android.widget.Button" '
            'resource-id="com.qtx.demo:id/login" text="Login" clickable="true" /></hierarchy>'
        )
        self.page_source = self.root_source
        self.navigation_clicks = 0
        self.auth_submit_clicks = 0
        self.back_calls = 0
        self.credential_values = {}

    def find_element(self, by, value):
        self.locators.append((by, value))
        if value == "com.qtx.demo:id/get_started" and self.page_source == self.root_source:
            driver = self

            class EntryElement(_Element):
                def click(inner_self):
                    super(EntryElement, inner_self).click()
                    driver.navigation_clicks += 1
                    driver.page_source = driver.auth_source

            return EntryElement()
        if value == "com.qtx.demo:id/user_id" and self.page_source == self.auth_source:
            element = _Element()
            element.text_value = self.credential_values.get(value, "")
            return element
        if value == "com.qtx.demo:id/password" and self.page_source == self.auth_source:
            element = _Element()
            element.text_value = self.credential_values.get(value, "")
            return element
        if value == "com.qtx.demo:id/login" and self.page_source == self.auth_source:
            driver = self

            class SubmitElement(_Element):
                def click(inner_self):
                    super(SubmitElement, inner_self).click()
                    driver.auth_submit_clicks += 1

            return SubmitElement()
        raise RuntimeError("NoSuchElementException")

    def back(self):
        self.back_calls += 1
        if self.page_source != self.auth_source:
            raise RuntimeError("No safe back route")
        self.page_source = self.root_source


def test_suite_replays_only_observed_safe_route_to_case_screen(tmp_path):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    driver = _RouteDriver()
    test = _test_ir([
        QTXIRStep(
            action="assert_visible",
            description="Verify the User ID field on the observed sign-in screen",
            target="User ID",
            screen_id="screen-auth",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/user_id",
            locator_confidence=0.98,
        )
    ])

    navigation = service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert navigation == [{
        "from_screen": "screen-root",
        "to_screen": "screen-auth",
        "control": "Get started",
    }]
    assert driver.navigation_clicks == 1
    assert driver.auth_submit_clicks == 0
    assert driver.page_source == driver.auth_source


@pytest.mark.parametrize("foreground, reopens", [
    ("com.android.launcher3", True),
    ("com.google.android.permissioncontroller", False),
    ("com.qtx.demo", False),
])
def test_local_case_recovers_from_android_home_only(monkeypatch, foreground, reopens):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    observed = f'<hierarchy><node package="{foreground}" /></hierarchy>'
    restored = '<hierarchy><node package="com.qtx.demo" text="Home" /></hierarchy>'
    driver.page_source = observed

    def activate(*_args, **_kwargs):
        driver.page_source = restored

    activator = Mock(side_effect=activate)
    monkeypatch.setattr(service, "_activate_application", activator)

    result = service._recover_local_app_foreground(driver, "com.qtx.demo", ".MainActivity", observed)

    if reopens:
        assert result == restored
        activator.assert_called_once_with(
            driver, "com.qtx.demo", ".MainActivity", force_launch=True, preserve_known_system_prompt=True,
        )
    else:
        assert result == observed
        activator.assert_not_called()


@pytest.mark.parametrize(("foreground", "second_attempt_succeeds", "expect_retry"), [
    ("com.android.launcher3", True, True),
    ("com.android.launcher3", False, True),
    ("com.qtx.demo", False, False),
])
def test_local_navigation_setup_retries_once_after_android_home(
    monkeypatch, foreground, second_attempt_succeeds, expect_retry,
):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    driver.page_source = f'<hierarchy><node package="{foreground}" /></hierarchy>'
    case = _test_ir([])
    recovered = (case, [{"from_screen": "entry", "to_screen": "accounts", "control": "Accounts"}])
    blocked = ProviderLifecycleUnavailable("The observed path to Accounts became unavailable.")
    prepare = Mock(side_effect=[blocked, recovered if second_attempt_succeeds else blocked])
    reopen = Mock()
    monkeypatch.setattr(service, "_recover_local_app_foreground", reopen)
    retry_evidence = {}

    def prepare_case():
        return service._prepare_local_case_with_retry(
            driver, "com.qtx.demo", ".MainActivity", prepare, retry_evidence, None,
        )

    if second_attempt_succeeds:
        assert prepare_case() == recovered
    else:
        with pytest.raises(ProviderLifecycleUnavailable, match="observed path to Accounts"):
            prepare_case()

    assert prepare.call_count == (2 if expect_retry else 1)
    assert reopen.call_count == int(expect_retry)
    assert retry_evidence == ({"setup_retry_reason": "android_home"} if expect_retry else {})


@pytest.mark.parametrize(("reason", "restarts"), [
    ("No safe, observed navigation path leads from Global Remittance to Home.", True),
    ("The app opened, but Autopilot could not match the current screen to the saved discovery map.", True),
    ("The uploaded app is not in the foreground.", False),
])
def test_a_page_without_a_way_back_restarts_the_app_once(monkeypatch, reason, restarts):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    driver.page_source = '<hierarchy><node package="com.qtx.demo" /></hierarchy>'
    ready = (_test_ir([]), [])
    prepare = Mock(side_effect=[ProviderLifecycleUnavailable(reason), ready])
    start = Mock()
    monkeypatch.setattr(service, "_activate_application", start)

    def prepared():
        return service._prepare_local_case_with_retry(driver, "com.qtx.demo", ".MainActivity", prepare, {}, None)

    if restarts:
        assert prepared() == ready
    else:
        with pytest.raises(ProviderLifecycleUnavailable):
            prepared()
    assert start.call_count == int(restarts)


_LOST = "No safe, observed navigation path leads from Budget Book to Accounts. The case was not attempted."


def _lost_case(monkeypatch, outcomes, foreground="com.qtx.demo"):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    driver.page_source = f'<hierarchy><node package="{foreground}" /></hierarchy>'
    clear = Mock()
    monkeypatch.setattr(service, "_activate_application", Mock())
    monkeypatch.setattr(service, "_reset_prompt_case_state", clear)
    evidence = {}

    def run(first_run_only):
        return service._prepare_local_case_with_retry(
            driver, "com.qtx.demo", ".MainActivity", Mock(side_effect=outcomes), evidence, None,
            first_run_only=first_run_only,
        )

    return run, clear, evidence


@pytest.mark.parametrize(("foreground", "first"), [
    ("com.qtx.demo", _LOST),
    ("com.android.launcher3", "Stopped while returning to the observed public screen."),
])
def test_a_welcome_page_is_reached_again_after_an_earlier_case_finished_the_setup(monkeypatch, foreground, first):
    ready = (_test_ir([]), [])
    run, clear, evidence = _lost_case(
        monkeypatch, [ProviderLifecycleUnavailable(first), ProviderLifecycleUnavailable(_LOST), ready], foreground,
    )
    assert run(True) == ready
    assert clear.call_count == 1
    assert evidence == {"setup_retry_reason": "app_data_cleared"}


@pytest.mark.parametrize(("first_run_only", "second"), [
    (False, _LOST),
    (True, "The uploaded app is not in the foreground."),
])
def test_app_data_is_kept_when_a_first_start_would_not_help(monkeypatch, first_run_only, second):
    run, clear, _ = _lost_case(monkeypatch, [ProviderLifecycleUnavailable(_LOST), ProviderLifecycleUnavailable(second)])
    with pytest.raises(ProviderLifecycleUnavailable):
        run(first_run_only)
    clear.assert_not_called()


def _faq_page(screen_id, *labels, name="FAQs"):
    return _observed_screen(screen_id, [
        DiscoveredControl(
            control_id=f"{screen_id}-{index}", semantic_label=label, content_description=label,
            class_name="android.view.View", clickable=True, enabled=True, risk="safe",
            locators=[DiscoveryLocator(strategy="accessibility_id", value=label, confidence=0.95)],
        ) for index, label in enumerate(labels)
    ]).model_copy(update={"page_label": name, "package_name": "com.qtx.demo"})


def _faq_source(*labels):
    nodes = "".join(
        f'<node package="com.qtx.demo" class="android.view.View" content-desc="{label}" clickable="true" '
        f'enabled="true" bounds="[0,{index * 90}][700,{index * 90 + 80}]" />' for index, label in enumerate(labels)
    )
    return f"<hierarchy>{nodes}</hierarchy>"


def test_the_open_page_wins_over_one_that_shares_a_few_words():
    service = AutopilotSuiteService(Settings(), prototype=object())
    toolbar = ["Search", "Create a new note", "More options", "text note view", "notes scrollview"]
    notes = _faq_page("screen-001", *toolbar, "Insert text here", name="Notes")
    search = _faq_page("screen-002", *toolbar, "Insert text here", "search query", "Previous", "Next", "Close", name="Search")
    settings = _faq_page("screen-005", "Back", "Settings", "Text", "Font size", "Language", "Look", name="Settings")
    discovery = _navigation_discovery().model_copy(update={"screens": [notes, search, settings], "transitions": []})
    driver = _Driver()
    for labels, expected in (
        # A note was typed, so the page no longer shows its hint.
        ([*toolbar, "Milk and bread"], "screen-001"),
        ([*toolbar, "Milk and bread", "search query", "Previous", "Next", "Close"], "screen-002"),
        (["Back", "Settings", "Text", "Font size", "Sprache"], "screen-005"),
    ):
        driver.page_source = _faq_source(*labels)
        assert service._identify_discovered_screen(driver, discovery, "com.qtx.demo").screen_id == expected


def test_a_page_that_was_saved_twice_is_still_recognised(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    questions = ["What is a credit card?", "How do I pay?", "Who can apply?", "Where is my card?"]
    first = _faq_page("screen-010", *questions, "Answer about cards")
    second = _faq_page("screen-012", *questions, "Answer about payments")
    other = _faq_page("screen-020", "Pay a bill", "Top up", name="Payments")
    discovery = _navigation_discovery().model_copy(update={"screens": [first, second, other], "transitions": []})
    driver = _Driver()
    # The page is scrolled, and none of the answers is open.
    driver.page_source = _faq_source(*questions[1:])
    found = service._identify_discovered_screen(driver, discovery, "com.qtx.demo")
    assert found is not None and found.page_label == "FAQs"

    monkeypatch.setattr(service, "_step_locator_available", lambda *_args: True)
    for screen in (first, second):
        case = _test_ir([QTXIRStep(
            action="assert_visible", description="Verify", target="How do I pay?", screen_id=screen.screen_id,
            locator_strategy="accessibility_id", locator_value="How do I pay?", locator_confidence=0.95,
        )])
        assert service._prepare_test_screen(driver, case, discovery, "com.qtx.demo") == []


def test_pages_with_one_name_and_other_content_are_not_copies():
    left = _faq_page("screen-001", "Red shoe", "Price 10", "Add red shoe", name="Details")
    right = _faq_page("screen-002", "Blue hat", "Price 20", "Add blue hat", name="Details")

    assert not AutopilotSuiteService._saved_twice(left, right)


@pytest.mark.parametrize("credential", [True, False])
def test_a_page_that_the_map_cannot_place_is_kept_as_evidence(tmp_path, credential):
    driver = _Driver()
    driver.page_source = _faq_source("Something new") if not credential else (
        '<hierarchy><node package="com.qtx.demo" class="android.widget.EditText" text="" content-desc="Password" '
        'password="true" enabled="true" clickable="true" bounds="[0,0][700,80]" /></hierarchy>'
    )
    driver.get_screenshot_as_file = lambda path: bool(open(path, "wb").write(b"png"))

    status = AutopilotSuiteService._keep_unplaced_page(driver, tmp_path, {})

    assert status == ("suppressed_sensitive_input" if credential else None)
    assert sorted(item.name for item in tmp_path.iterdir()) == ([] if credential else ["failure.png", "failure.xml"])


def test_repair_live_route_does_not_back_out_after_an_unchanged_tap(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    start, target = discovery.screens
    driver = _RouteDriver()
    click = Mock()
    back = Mock()
    monkeypatch.setattr(service, "_route_control_element", lambda *_args: SimpleNamespace(click=click))
    monkeypatch.setattr(service, "_identify_discovered_screen", lambda *_args: start)
    monkeypatch.setattr("app.services.autopilot_suite.safe_navigate_back", back)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda *_args: None)

    assert service._repair_live_route(driver, discovery, start, target, "com.qtx.demo", {}, "android") is None
    click.assert_called_once()
    back.assert_not_called()


def test_suite_resumes_from_observed_screen_when_login_skips_loading(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    start, auth = discovery.screens
    start.controls[0].semantic_label = "Login"
    loading = _observed_screen("screen-loading", [
        DiscoveredControl(control_id="loading", semantic_label="ImageView", class_name="android.widget.ImageView"),
    ])
    discovery.screens.append(loading)
    discovery.transitions[0].to_screen_id = loading.screen_id
    discovery.transitions[0].control_label = "Login"
    discovery.transitions.append(DiscoveredTransition(
        from_screen_id=loading.screen_id, to_screen_id=auth.screen_id,
        action="scroll", control_id="observed-scroll", control_label="Scroll down",
    ))
    driver = _RouteDriver()
    monkeypatch.setattr(service, "_identify_discovered_screen", lambda *_args: auth if driver.navigation_clicks else start)
    test = _test_ir([
        QTXIRStep(
            action="assert_visible", description="Verify User ID", target="User ID", screen_id=auth.screen_id,
            locator_strategy="id", locator_value="com.qtx.demo:id/user_id", locator_confidence=0.98,
        ),
    ])

    navigation = service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert navigation == [{"from_screen": start.screen_id, "to_screen": auth.screen_id, "control": "Login"}]
    assert driver.navigation_clicks == 1


def test_suite_waits_briefly_for_sparse_launch_screen_to_settle(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    discovery.screens[0].controls = [DiscoveredControl(
        control_id="splash",
        semantic_label="Loading",
        class_name="android.widget.TextView",
        enabled=True,
        risk="safe",
    )]
    driver = _RouteDriver()
    observations = [discovery.screens[0], discovery.screens[0], discovery.screens[1]]

    def identify(_driver, _discovery, _package):
        result = observations.pop(0) if observations else discovery.screens[1]
        if result.screen_id == "screen-auth":
            driver.page_source = driver.auth_source
        return result

    monkeypatch.setattr(service, "_identify_discovered_screen", identify)
    test = _test_ir([
        QTXIRStep(
            action="assert_visible",
            description="Verify the User ID field on the observed sign-in screen",
            target="User ID",
            screen_id="screen-auth",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/user_id",
            locator_confidence=0.98,
        )
    ])

    navigation = service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert navigation == []
    assert driver.navigation_clicks == 0
    assert driver.page_source == driver.auth_source

def test_suite_relaunches_once_when_sparse_launch_screen_does_not_settle(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    discovery.screens[0].controls = [
        DiscoveredControl(
            control_id="splash-root",
            semantic_label="View",
            class_name="android.view.View",
            enabled=True,
            risk="review",
        )
    ]
    driver = _RouteDriver()
    activation_calls = []

    service._claim_transient_launch_settle_attempt = lambda *_args: False

    def reactivate(driver, package, activity, **_kwargs):
        activation_calls.append((package, activity))
        driver.page_source = driver.auth_source

    service._activate_application = reactivate
    service._identify_discovered_screen = lambda _driver, _discovery, _package: (
        discovery.screens[1]
        if driver.page_source == driver.auth_source
        else discovery.screens[0]
    )
    test = _test_ir([
        QTXIRStep(
            action="assert_visible",
            description="Verify the User ID field on the observed sign-in screen",
            target="User ID",
            screen_id="screen-auth",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/user_id",
            locator_confidence=0.98,
        )
    ])

    navigation = service._prepare_test_screen(
        driver,
        test,
        discovery,
        "com.qtx.demo",
        transient_launch_settle_attempted={"screen-root"},
        transient_launch_recovery_attempted=set(),
    )

    assert navigation == []
    assert activation_calls == [("com.qtx.demo", None)]
    assert driver.page_source == driver.auth_source


def test_suite_selection_runs_prompt_chains_before_crawling_app_screens():
    from types import SimpleNamespace

    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = SimpleNamespace(
        runtime_prompts=[
            SimpleNamespace(
                prompt_id="permission-prompt",
                kind="runtime_permission",
                choices=[
                    SimpleNamespace(key="allow", decision="allow"),
                    SimpleNamespace(key="deny", decision="deny"),
                ],
            ),
            SimpleNamespace(
                prompt_id="location-settings-prompt",
                kind="location_settings",
                choices=[
                    SimpleNamespace(key="turn-on", decision="allow"),
                    SimpleNamespace(key="no-thanks", decision="deny"),
                ],
            ),
        ]
    )

    def candidate(test_id, prompt_id, prompt_choice, depth):
        return SimpleNamespace(
            test_id=test_id,
            readiness="executable",
            runtime_prompt_id=prompt_id,
            runtime_prompt_choice=prompt_choice,
            steps=[SimpleNamespace(action="prompt_choice") for _ in range(depth)],
        )

    root_deny = candidate("root-deny", "permission-prompt", "deny", 1)
    root_allow = candidate("root-allow", "permission-prompt", "allow", 1)
    followup_deny = candidate("followup-deny", "location-settings-prompt", "no-thanks", 2)
    followup_allow = candidate("followup-allow", "location-settings-prompt", "turn-on", 2)
    smoke_case = SimpleNamespace(
        test_id="smoke",
        readiness="executable",
        runtime_prompt_id=None,
        runtime_prompt_choice=None,
        steps=[SimpleNamespace(action="inspect_ui")],
    )

    ordered = sorted(
        [root_deny, followup_deny, smoke_case, followup_allow, root_allow],
        key=lambda test: service._selection_priority(test, discovery),
    )

    assert [test.test_id for test in ordered] == [
        "root-allow",
        "root-deny",
        "followup-deny",
        "followup-allow",
        "smoke",
    ]


def test_device_farm_prompt_reset_requires_confirmed_uninstall():
    class Driver:
        def __init__(self):
            self.installed = True

        def remove_app(self, _package):
            self.installed = True
            return self

        def is_app_installed(self, _package):
            return self.installed

    class DeviceFarm:
        def __init__(self):
            self.installs = []

        def install_app_in_session(self, *args):
            self.installs.append(args)

    class Session:
        arn = "arn:remote-session"
        app_arn = "arn:uploaded-app"

    device_farm = DeviceFarm()
    with pytest.raises(ProviderLifecycleUnavailable, match="still reports the app installed"):
        AutopilotSuiteService._reset_device_farm_prompt_state(
            Driver(),
            "com.qtx.demo",
            device_farm,
            Session(),
        )
    assert device_farm.installs == []


def test_device_farm_prompt_reset_keeps_appium_session_open_and_verifies_reinstall():
    events = []

    class Driver:
        installed = True

        def remove_app(self, _package):
            events.append("uninstall")
            self.installed = False

        def is_app_installed(self, _package):
            events.append("verify_installed")
            return self.installed

    driver = Driver()

    class DeviceFarm:
        def install_app_in_session(self, *_args):
            events.append("install")
            driver.installed = True

    class Session:
        arn = "arn:remote-session"
        app_arn = "arn:uploaded-app"

    AutopilotSuiteService._reset_device_farm_prompt_state(
        driver,
        "com.qtx.demo",
        DeviceFarm(),
        Session(),
    )

    assert events == ["uninstall", "verify_installed", "install", "verify_installed"]
    assert driver.installed is True


def test_suite_retraces_one_observed_safe_edge_from_empty_sign_in_form():
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    discovery.screens[0].page_label = "Authentication"
    discovery.screens[1].page_label = "Authentication"
    driver = _RouteDriver()
    driver.page_source = driver.auth_source
    test = _test_ir([
        QTXIRStep(
            action="assert_visible",
            description="Verify Get started on the observed public entry screen",
            target="Get started",
            screen_id="screen-root",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/get_started",
            locator_confidence=0.98,
        )
    ])

    navigation = service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert navigation == [{
        "from_screen": "screen-auth",
        "to_screen": "screen-root",
        "control": "Back to observed screen (webdriver_back)",
    }]
    assert driver.back_calls == 1
    assert driver.auth_submit_clicks == 0
    assert driver.page_source == driver.root_source


def test_suite_will_not_backtrack_from_a_populated_credential_form():
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    driver = _RouteDriver()
    driver.page_source = driver.auth_source
    driver.credential_values["com.qtx.demo:id/user_id"] = "qa@example.test"
    test = _test_ir([
        QTXIRStep(
            action="assert_visible",
            description="Verify Get started on the observed public entry screen",
            target="Get started",
            screen_id="screen-root",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/get_started",
            locator_confidence=0.98,
        )
    ])

    with pytest.raises(ProviderLifecycleUnavailable, match="No safe, observed navigation path"):
        service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert driver.back_calls == 0
    assert driver.auth_submit_clicks == 0


def test_suite_reopens_the_uploaded_app_when_back_leaves_a_public_route(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    driver = _RouteDriver()
    driver.page_source = driver.auth_source
    activations = []

    def leave_app():
        driver.back_calls += 1
        driver.page_source = '<hierarchy><node package="com.other.app" /></hierarchy>'

    def activate(package):
        activations.append(package)
        driver.page_source = driver.root_source

    monkeypatch.setattr(driver, "back", leave_app)
    monkeypatch.setattr(driver, "activate_app", activate, raising=False)
    test = _test_ir([QTXIRStep(
        action="assert_visible", description="Verify Get started", target="Get started",
        screen_id="screen-root", locator_strategy="id",
        locator_value="com.qtx.demo:id/get_started", locator_confidence=0.98,
    )])

    navigation = service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert activations == ["com.qtx.demo"]
    assert driver.back_calls == 1
    assert driver.auth_submit_clicks == 0
    assert navigation == [{
        "from_screen": "screen-auth",
        "to_screen": "screen-root",
        "control": "Reopened the uploaded app after Back",
    }]


@pytest.mark.parametrize("recorded_back", [True, False])
def test_suite_restores_verified_android_home_from_a_nested_screen(monkeypatch, recorded_back):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    home = discovery.screens[0]
    home.controls.append(DiscoveredControl(
        control_id="home-tab", semantic_label="Home Tab 1 of 4", selected=True, clickable=True, risk="safe",
    ))
    preview = _observed_screen("screen-send", [DiscoveredControl(
        control_id="recipient-search", semantic_label="Search recipients", input_capable=True, input_kind="test_data",
    )])
    back_edge = DiscoveredTransition(
        from_screen_id=preview.screen_id, to_screen_id=home.screen_id,
        action="back", control_id="__back__", control_label="Back", duplicate_state=True,
    )
    discovery = discovery.model_copy(update={
        "provider": "local_runner", "screens": [home, preview],
        "transitions": [back_edge] if recorded_back else [],
    })
    driver = _RouteDriver()
    driver.page_source = '<hierarchy><node package="com.qtx.demo" text="Send money" /></hierarchy>'

    def back_to_home():
        driver.back_calls += 1
        driver.page_source = driver.root_source

    monkeypatch.setattr(driver, "back", back_to_home)
    monkeypatch.setattr(service, "_identify_discovered_screen",
                        lambda *_args: home if driver.page_source == driver.root_source else preview)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    test = _test_ir([QTXIRStep(
        action="assert_visible", description="Verify Get started", target="Get started",
        screen_id=home.screen_id, locator_strategy="id", locator_value="com.qtx.demo:id/get_started",
        locator_confidence=0.98,
    )])

    navigation = service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert driver.back_calls == 1
    assert driver.auth_submit_clicks == 0
    assert navigation[0]["from_screen"] == preview.screen_id
    assert navigation[0]["to_screen"] == home.screen_id
    assert navigation[0]["control"].startswith("Back")


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("during_navigation", [True, False])
def test_suite_recovers_an_observed_session_timeout_before_a_saved_tab_case(monkeypatch, approved, during_navigation):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery().model_copy(update={"provider": "local_runner"})
    home = discovery.screens[0]
    home.controls.append(DiscoveredControl(
        control_id="home-tab", semantic_label="Home Tab 1 of 4", selected=True, clickable=True, risk="safe",
    ))
    driver = _RouteDriver()
    timeout_source = (
        '<hierarchy><node package="com.qtx.demo" class="android.widget.TextView" text="Session Timeout" />'
        '<node package="com.qtx.demo" class="android.widget.Button" text="Login" clickable="true" /></hierarchy>'
    )
    driver.page_source = timeout_source
    entries = []
    if during_navigation:
        home_tab = DiscoveredControl(
            control_id="home-link", semantic_label="Home Tab 1 of 4", clickable=True, risk="safe",
            locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/home", confidence=0.98)],
        )
        cards = _observed_screen("screen-cards", [home_tab, DiscoveredControl(
            control_id="cards-tab", semantic_label="Cards Tab 3 of 4", selected=True, clickable=True, risk="safe",
        )])
        discovery.screens.append(cards)
        discovery.transitions.append(DiscoveredTransition(
            from_screen_id=cards.screen_id, to_screen_id=home.screen_id, control_id=home_tab.control_id,
            control_label=home_tab.semantic_label,
        ))
        cards_source = '<hierarchy><node package="com.qtx.demo" text="Cards" /></hierarchy>'
        driver.page_source = cards_source
        monkeypatch.setattr(service, "_identify_discovered_screen", lambda *_args: {
            cards_source: cards, driver.root_source: home,
        }.get(driver.page_source))
        monkeypatch.setattr(service, "_route_control_element", lambda *_args: SimpleNamespace(
            click=lambda: setattr(driver, "page_source", timeout_source),
        ))

    def find_login(_driver, control, _by):
        assert control.semantic_label == "Login"

        def open_login():
            entries.append(control.semantic_label)
            driver.page_source = driver.root_source

        return SimpleNamespace(click=open_login)

    monkeypatch.setattr(AutopilotDiscoveryService, "_find_discovered_element", staticmethod(find_login))
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    test = _test_ir([QTXIRStep(
        action="assert_visible", description="Verify the saved Home control", target="Get started",
        screen_id=home.screen_id, locator_strategy="id", locator_value="com.qtx.demo:id/get_started",
        locator_confidence=0.98,
    )])
    if not approved:
        with pytest.raises(ProviderLifecycleUnavailable, match="Approved saved sign-in inputs"):
            service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")
        assert not entries
        return

    navigation = service._prepare_test_screen(
        driver, test, discovery, "com.qtx.demo", input_values={"__auth_approved": "1"},
    )

    assert entries == ["Login"]
    assert navigation[0]["control"] == "Opened Login after session timeout"
    assert navigation[0]["to_screen"] == home.screen_id


@pytest.mark.parametrize("selected", [True, False])
def test_tab_selection_reports_session_expiry_instead_of_a_false_assertion_failure(tmp_path, monkeypatch, selected):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _RouteDriver()
    driver.page_source = (
        '<hierarchy><node package="com.qtx.demo" class="android.widget.TextView" text="Session Timeout" />'
        '<node package="com.qtx.demo" class="android.widget.Button" text="Login" clickable="true" /></hierarchy>'
    )
    monkeypatch.setattr(AutopilotDiscoveryService, "_wait_for_tab_selection", lambda *_args: selected)
    test = _test_ir([QTXIRStep(
        action="assert_visible", description="Verify selected Home tab", assertion="selected", target="Home Tab 1 of 4",
    )])

    result = service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert result["session_timed_out"] is True


def test_tab_selection_reports_an_observed_service_error(tmp_path, monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _RouteDriver()
    driver.page_source = (
        '<hierarchy><node package="com.qtx.demo" text="An unexpected technical error has occurred" /></hierarchy>'
    )
    monkeypatch.setattr(AutopilotDiscoveryService, "_wait_for_tab_selection", lambda *_args: False)
    test = _test_ir([QTXIRStep(
        action="assert_visible", description="Verify selected Cards tab", assertion="selected", target="Cards Tab 3 of 4",
    )])

    with pytest.raises(AssertionError, match="The app reported a network or service error while opening Cards"):
        service._execute_test(driver, test, tmp_path, "com.qtx.demo")


def test_suite_restarts_app_once_when_observed_service_error_blocks_a_case(monkeypatch):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    driver = _RouteDriver()
    driver.page_source = (
        '<hierarchy><node package="com.qtx.demo" text="An unexpected technical error has occurred" /></hierarchy>'
    )
    error = DiscoveredScreen(screen_id="screen-error", fingerprint="error", page_label="Service error")
    identified = service._identify_discovered_screen
    restarted = []

    def identify(active_driver, saved_discovery, package):
        if "technical error" in active_driver.page_source:
            return error
        return identified(active_driver, saved_discovery, package)

    def restart(active_driver, package, _activity, *, use_provider_reset):
        restarted.append((package, use_provider_reset))
        active_driver.page_source = active_driver.root_source

    monkeypatch.setattr(service, "_identify_discovered_screen", identify)
    monkeypatch.setattr(service, "_reset_to_application", restart)
    test = _test_ir([QTXIRStep(
        action="assert_visible", description="Verify Get started", target="Get started",
        screen_id="screen-root", locator_strategy="id", locator_value="com.qtx.demo:id/get_started",
        locator_confidence=0.98,
    )])

    navigation = service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert restarted == [("com.qtx.demo", False)]
    assert navigation == [{
        "from_screen": "screen-error",
        "to_screen": "screen-root",
        "control": "Restarted the uploaded app after its service error",
    }]


def test_suite_starts_on_the_verified_credential_form_when_login_entry_is_setup():
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    driver = _RouteDriver()
    driver.page_source = driver.auth_source
    entry = [
        QTXIRStep(action="launch_app", description="Open app", screen_id="screen-root"),
        QTXIRStep(action="tap", description="Open login", target="Login", screen_id="screen-root",
                  expected_resulting_screen_id="screen-auth"),
    ]
    fill = QTXIRStep(action="fill", description="Enter approved credentials", target="User ID",
                     screen_id="screen-auth", input_key="credential_reference")
    assertion = QTXIRStep(action="assert_visible", description="Check the home page", target="Home", screen_id="screen-home")
    authenticated = _test_ir([*entry, fill, assertion])
    verify_entry = _test_ir([*entry, assertion, assertion])

    resumed = service._resume_at_visible_sign_in_form(driver, authenticated, discovery, "com.qtx.demo", "android")
    untouched = service._resume_at_visible_sign_in_form(driver, verify_entry, discovery, "com.qtx.demo", "android")

    assert resumed.steps == [fill, assertion]
    assert authenticated.steps == [*entry, fill, assertion]
    assert untouched is verify_entry
    assert driver.back_calls == 0


def test_missing_route_with_same_label_is_repaired_from_observed_safe_control():
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery().model_copy(update={"transitions": []})
    discovery.screens[0].page_label = "Authentication"
    discovery.screens[1].page_label = "Authentication"
    driver = _RouteDriver()
    test = _test_ir([
        QTXIRStep(
            action="assert_visible",
            description="Verify User ID",
            target="User ID",
            screen_id="screen-auth",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/user_id",
            locator_confidence=0.98,
        )
    ])

    navigation = service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert navigation == [{
        "from_screen": "screen-root",
        "to_screen": "screen-auth",
        "control": "Get started",
    }]
    assert driver.navigation_clicks == 1


@pytest.mark.parametrize("reason", [
    "Sign-in returned to the same screen; credentials may be invalid.",
    "The observed sign-in form stayed unchanged after bounded submission, with no recognized validation message.",
    "The app reported a network or service error after sign-in; no further sign-in was attempted.",
])
def test_suite_does_not_repeat_unsuccessful_sign_in(reason):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery().model_copy(
        update={"stop_reason": reason}
    )
    test = _test_ir([
        QTXIRStep(
            action="tap",
            description="Tap Login",
            target="Login",
            screen_id="screen-auth",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/login",
            locator_confidence=0.98,
        )
    ])

    assert service._would_repeat_failed_auth_submission(test, discovery) is True


@pytest.mark.parametrize(("stop_reason", "blocks_earlier_stage"), [
    ("The observed sign-in form stayed unchanged after bounded submission.", False),
    ("The UAT account is locked.", True),
])
def test_sign_in_replay_keeps_observed_earlier_steps_separate_from_failed_submit(
    stop_reason, blocks_earlier_stage,
):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    sign_in = discovery.screens[1]
    submit = sign_in.controls[-1]
    password_reentry = _observed_screen("screen-password-reentry", sign_in.controls[1:])
    discovery = discovery.model_copy(update={
        "stop_reason": stop_reason,
        "screens": [*discovery.screens, password_reentry],
        "transitions": [
            *discovery.transitions,
            DiscoveredTransition(
                from_screen_id=sign_in.screen_id,
                to_screen_id=password_reentry.screen_id,
                control_id=submit.control_id,
                control_label=submit.semantic_label,
            ),
        ],
    })
    earlier_submit = QTXIRStep(
        action="tap", description="Continue to the password re-entry screen", target=submit.semantic_label,
        screen_id=sign_in.screen_id, expected_resulting_screen_id=password_reentry.screen_id,
        locator_strategy="id", locator_value=submit.resource_id,
    )
    final_submit = earlier_submit.model_copy(update={
        "screen_id": password_reentry.screen_id,
        "expected_resulting_screen_id": None,
    })
    assert service._would_repeat_failed_auth_submission(
        _test_ir([earlier_submit]), discovery,
    ) is blocks_earlier_stage
    assert service._would_repeat_failed_auth_submission(
        _test_ir([earlier_submit, final_submit]), discovery,
    ) is True


def test_suite_safe_route_will_not_submit_authentication_controls():
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    auth = discovery.screens[1]
    landing = _observed_screen("screen-home", [
        DiscoveredControl(
            control_id="home",
            semantic_label="Home",
            class_name="android.widget.Button",
            text="Home",
            resource_id="com.qtx.demo:id/home",
            clickable=True,
            enabled=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/home", confidence=0.98)],
        )
    ])
    discovery = discovery.model_copy(
        update={
            "screens": [*discovery.screens, landing],
            "transitions": [
                *discovery.transitions,
                DiscoveredTransition(
                    from_screen_id=auth.screen_id,
                    to_screen_id=landing.screen_id,
                    control_id="login-submit",
                    control_label="Login",
                    action="tap",
                ),
            ],
        }
    )

    assert service._safe_discovery_path(discovery, auth.screen_id, landing.screen_id) is None


@pytest.mark.parametrize("initially_disabled", [False, True])
def test_suite_can_include_observed_authentication_edge_only_when_approved(initially_disabled):
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    auth = discovery.screens[1]
    auth.controls[-1].enabled = not initially_disabled
    landing = _observed_screen("screen-home", [
        DiscoveredControl(
            control_id="home",
            semantic_label="Home",
            class_name="android.widget.Button",
            text="Home",
            resource_id="com.qtx.demo:id/home",
            clickable=True,
            enabled=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/home", confidence=0.98)],
        )
    ])
    auth_transition = DiscoveredTransition(
        from_screen_id=auth.screen_id,
        to_screen_id=landing.screen_id,
        control_id="login-submit",
        control_label="Login",
        action="tap",
    )
    discovery = discovery.model_copy(update={
        "screens": [*discovery.screens, landing],
        "transitions": [*discovery.transitions, auth_transition],
    })

    assert service._safe_discovery_path(discovery, auth.screen_id, landing.screen_id) is None
    assert service._safe_discovery_path(
        discovery,
        auth.screen_id,
        landing.screen_id,
        allow_authentication=True,
    ) == [(auth_transition, auth.controls[-1])]


def test_suite_reuses_observed_transaction_entry_when_full_uat_is_enabled():
    add_money = DiscoveredControl(
        control_id="add-money",
        semantic_label="Add Money",
        clickable=True,
        risk="review",
        locators=[DiscoveryLocator(strategy="accessibility_id", value="Add Money", confidence=0.99)],
    )
    home = _observed_screen("home", [add_money])
    payment = _observed_screen("add-money", [])
    transition = DiscoveredTransition(
        from_screen_id=home.screen_id,
        to_screen_id=payment.screen_id,
        control_id=add_money.control_id,
        control_label=add_money.semantic_label,
        action="tap",
        duplicate_state=True,
    )
    discovery = _navigation_discovery().model_copy(
        update={"screens": [home, payment], "transitions": [transition]},
    )

    assert AutopilotSuiteService._safe_discovery_path(discovery, home.screen_id, payment.screen_id) is None
    assert AutopilotSuiteService._safe_discovery_path(
        discovery, home.screen_id, payment.screen_id, allow_transaction_entries=True,
    ) == [(transition, add_money)]


def test_suite_replays_approved_sign_in_once_to_reach_observed_post_login_screen(monkeypatch):
    from app.services.autopilot_discovery import AutopilotDiscoveryService

    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    auth = discovery.screens[1]
    landing = _observed_screen("screen-home", [
        DiscoveredControl(
            control_id="home",
            semantic_label="Home",
            class_name="android.widget.Button",
            text="Home",
            resource_id="com.qtx.demo:id/home",
            clickable=True,
            enabled=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/home", confidence=0.98)],
        )
    ])
    discovery = discovery.model_copy(update={
        "screens": [*discovery.screens, landing],
        "transitions": [
            *discovery.transitions,
            DiscoveredTransition(
                from_screen_id=auth.screen_id,
                to_screen_id=landing.screen_id,
                control_id="login-submit",
                control_label="Login",
                action="tap",
            ),
        ],
    })

    class AuthenticatedRouteDriver(_RouteDriver):
        def __init__(self):
            super().__init__()
            self.home_source = (
                '<hierarchy><node package="com.qtx.demo" class="android.widget.Button" '
                'resource-id="com.qtx.demo:id/home" text="Home" clickable="true" /></hierarchy>'
            )

        def find_element(self, by, value):
            if value == "com.qtx.demo:id/login" and self.page_source == self.auth_source:
                driver = self

                class AuthSubmitElement(_Element):
                    def click(inner_self):
                        super(AuthSubmitElement, inner_self).click()
                        driver.auth_submit_clicks += 1
                        driver.page_source = driver.home_source

                return AuthSubmitElement()
            if value == "com.qtx.demo:id/home" and self.page_source == self.home_source:
                return _Element()
            return super().find_element(by, value)

    driver = AuthenticatedRouteDriver()

    def identify(_driver, _discovery, _package):
        if driver.page_source == driver.root_source:
            return discovery.screens[0]
        if driver.page_source == driver.auth_source:
            return auth
        if driver.page_source == driver.home_source:
            return landing
        return None

    monkeypatch.setattr(service, "_identify_discovered_screen", identify)
    monkeypatch.setattr(
        AutopilotDiscoveryService,
        "_refresh_auth_submit",
        lambda *_args: auth.controls[-1],
    )
    test = _test_ir([
        QTXIRStep(
            action="assert_visible",
            description="Verify Home on the observed authenticated screen",
            target="Home",
            screen_id="screen-home",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/home",
            locator_confidence=0.98,
        )
    ])

    navigation = service._prepare_test_screen(
        driver,
        test,
        discovery,
        "com.qtx.demo",
        input_values={
            "__auth_approved": "1",
            "__username": "qa@example.test",
            "__password": "test-only-password",
        },
    )

    assert [item["control"] for item in navigation] == ["Get started", "Login"]
    assert navigation[-1]["authentication_replayed"] == "true"
    assert driver.navigation_clicks == 1
    assert driver.auth_submit_clicks == 1
    assert driver.page_source == driver.home_source
    assert "qa@example.test" not in repr(navigation)
    assert "test-only-password" not in repr(navigation)


def test_suite_auth_replay_uses_sanitized_rejection_feedback():
    from app.services.autopilot_discovery import AutopilotDiscoveryService

    page_source = (
        '<hierarchy><node class="android.widget.EditText" resource-id="password" />'
        '<node class="android.widget.TextView" text="Incorrect password" /></hierarchy>'
    )

    code = AutopilotDiscoveryService._auth_feedback_code(page_source)

    assert code == "credential_rejected"
    assert AutopilotDiscoveryService._auth_feedback_reason(code) == (
        "The app rejected the saved UAT sign-in details; no further sign-in was attempted."
    )


def test_suite_treats_volatile_duplicate_surface_as_same_replay_page():
    service = AutopilotSuiteService(Settings(), prototype=object())
    first = _observed_screen("screen-001", [
        DiscoveredControl(
            control_id="promo-one",
            semantic_label="100",
            class_name="android.widget.TextView",
            resource_id="com.qtx.demo:id/promo",
            enabled=True,
            locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/promo", confidence=0.99)],
        ),
    ])
    second = first.model_copy(
        update={
            "screen_id": "screen-002",
            "fingerprint": "different-provider-fingerprint",
            "controls": [first.controls[0].model_copy(update={"semantic_label": "11"})],
        }
    )

    assert service._screens_equivalent(first, second) is True







def test_suite_does_not_force_restart_before_first_verified_case(tmp_path, monkeypatch):
    import appium
    from app.schemas.autopilot import AutopilotSuiteRequest

    driver = _ColdRelaunchDriver()
    driver.quit = lambda: None
    monkeypatch.setattr(appium.webdriver, "Remote", lambda *args, **kwargs: driver)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    service = AutopilotSuiteService(Settings(), prototype=Prototype())
    request = AutopilotSuiteRequest(
        target_kind="android",
        provider="devicefarm",
        device_name="Google Pixel 8",
        max_tests=1,
    )
    test = _test_ir([
        QTXIRStep(action="inspect_ui", description="Inspect the verified target screen"),
    ]).model_copy(update={"bucket": "installation"})

    results = service._run_sync(
        "job-123",
        "https://devicefarm.invalid/appium",
        "arn:uploaded-app",
        request,
        [test],
        "com.qtx.demo",
        None,
        None,
        1000,
        1000,
        1000,
    )

    assert results[0].status == "passed"
    assert driver.reset_calls == 0
    assert driver.terminate_calls == []


@pytest.mark.parametrize("expiry", [None, "between_cases", "during_case"])
def test_android_suite_shares_only_the_verified_sign_in(tmp_path, monkeypatch, expiry):
    from appium import webdriver
    from app.services.autopilot_discovery import AutopilotDiscoveryService

    driver = _Driver()
    home_source = (
        '<hierarchy><node package="com.qtx.demo" class="android.widget.Button" '
        'content-desc="Home Tab 1 of 4" selected="true" clickable="true" /></hierarchy>'
    )
    timeout_source = (
        '<hierarchy><node package="com.qtx.demo" class="android.view.View" text="Session Timeout" />'
        '<node package="com.qtx.demo" class="android.view.View" text="Login" clickable="true" /></hierarchy>'
    )
    landing = _observed_screen("screen-home", AutopilotDiscoveryService.parse_controls(home_source))
    discovery = _navigation_discovery().model_copy(update={
        "screens": [landing], "target_identity": "com.qtx.demo",
    })
    settings = Settings(
        AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED=True,
        AUTOPILOT_FULL_UAT_TARGET_ALLOWLIST="android:com.qtx.demo",
    )
    prototype = type("Prototype", (), {"_job_dir": lambda _self, _id: tmp_path})()
    service = AutopilotSuiteService(settings, prototype)
    monkeypatch.setattr(webdriver, "Remote", lambda *_args, **_kwargs: driver)
    monkeypatch.setattr(service, "_activate_verified_target", lambda *_args, **_kwargs: (True, "ready", {}))
    monkeypatch.setattr(service, "_prepare_test_screen", lambda *_args, **_kwargs: [])
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    resets = []
    monkeypatch.setattr(service, "_reset_to_application", lambda *_args, **_kwargs: resets.append("reset"))
    history = []

    def execute(_driver, test, *_args, reused_sign_in=False, **_kwargs):
        history.append((test.test_id, reused_sign_in, [step.action for step in test.steps]))
        if test.test_id == "navigation-1" and expiry:
            driver.page_source = timeout_source
            return {"session_timed_out": expiry == "during_case"}
        driver.page_source = home_source
        return {"signed_in_screen_id": "screen-home"} if not reused_sign_in else {}

    monkeypatch.setattr(service, "_execute_test", execute)
    prefix = QTXIRStep(action="launch_app", description="Cold sign-in setup")
    check = QTXIRStep(
        action="assert_visible", description="Verify Home tab", screen_id=landing.screen_id,
        locator_strategy="accessibility_id", locator_value="Home Tab 1 of 4",
    )
    seed = _test_ir([prefix, check]).model_copy(update={"test_id": "sign-in"})
    first = seed.model_copy(update={"test_id": "navigation-1", "sign_in_setup_count": 1})
    second = first.model_copy(update={"test_id": "navigation-2"})
    independent = seed.model_copy(update={"test_id": "independent"})
    results = service._run_sync(
        "test-job", "http://localhost:4723", "demo.apk",
        AutopilotSuiteRequest(provider="appium", execution_mode="full_uat", confirm_isolated_uat=True),
        [seed, first, independent, second], "com.qtx.demo", None, 1000, 1000, 1000,
        discovery=discovery,
    )

    assert [item.test_id for item in results] == ["sign-in", "navigation-1", "independent", "navigation-2"]
    assert history == [
        ("sign-in", False, ["launch_app", "assert_visible"]),
        ("navigation-1", True, ["assert_visible"]),
        ("navigation-2", not expiry, ["launch_app", "assert_visible"] if expiry else ["assert_visible"]),
        ("independent", False, ["launch_app", "assert_visible"]),
    ]
    assert len(resets) == 1 + bool(expiry)
    assert results[1].status == ("blocked" if expiry == "during_case" else "passed")
    assert results[1].evidence["authenticated_session_reused"] is True
    assert results[-1].evidence.get("sign_in_recovered_after_timeout", False) == bool(expiry)


def test_reused_case_stops_after_observing_an_expired_session(tmp_path):
    driver = _Driver()
    driver.page_source = (
        '<hierarchy><node package="com.qtx.demo" class="android.view.View" text="Session Timeout" />'
        '<node package="com.qtx.demo" class="android.view.View" text="Login" clickable="true" /></hierarchy>'
    )
    test = _test_ir([QTXIRStep(
        action="tap", description="Tap an observed feature", target="Cards Tab 3 of 4",
        locator_strategy="accessibility_id", locator_value="Cards Tab 3 of 4",
    )])
    service = AutopilotSuiteService(Settings(), prototype=object())

    evidence = service._execute_test(driver, test, tmp_path, "com.qtx.demo", reused_sign_in=True)

    assert evidence["session_timed_out"] is True
    assert evidence["actions"] == []
    assert driver.locators == []


class _GuestReturnDriver(_RouteDriver):
    def back(self):
        self.back_calls += 1
        if self.page_source != self.root_source:
            raise RuntimeError("No safe observed guest-page back route")
        self.page_source = self.auth_source


def _guest_to_auth_discovery():
    discovery = _navigation_discovery()
    discovery.screens[0].page_label = "Guest home"
    discovery.screens[1].page_label = "Authentication"
    discovery.screens[1].controls.append(
        DiscoveredControl(
            control_id="guest-entry",
            semantic_label="Explore as a Guest",
            class_name="android.widget.Button",
            text="Explore as a Guest",
            resource_id="com.qtx.demo:id/explore_guest",
            clickable=True,
            enabled=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="id", value="com.qtx.demo:id/explore_guest", confidence=0.98)],
        )
    )
    discovery.transitions = [
        DiscoveredTransition(
            from_screen_id="screen-auth",
            to_screen_id="screen-root",
            control_id="guest-entry",
            control_label="Explore as a Guest",
            action="tap",
        )
    ]
    return discovery


def test_suite_returns_from_guest_screen_to_observed_empty_authentication_form():
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _guest_to_auth_discovery()
    driver = _GuestReturnDriver()
    test = _test_ir([
        QTXIRStep(
            action="assert_visible",
            description="Verify the User ID field on the observed authentication screen",
            target="User ID",
            screen_id="screen-auth",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/user_id",
            locator_confidence=0.98,
        )
    ])
    service._repair_live_route = lambda *_args: None

    navigation = service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert navigation == [{
        "from_screen": "screen-root",
        "to_screen": "screen-auth",
        "control": "Back to observed screen (webdriver_back)",
    }]
    assert driver.back_calls == 1
    assert driver.auth_submit_clicks == 0
    assert driver.page_source == driver.auth_source


def test_suite_will_not_use_reverse_guest_route_when_authentication_fields_are_populated():
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _guest_to_auth_discovery()
    driver = _GuestReturnDriver()
    driver.credential_values["com.qtx.demo:id/user_id"] = "user@example.test"
    test = _test_ir([
        QTXIRStep(
            action="assert_visible",
            description="Verify the User ID field on the observed authentication screen",
            target="User ID",
            screen_id="screen-auth",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/user_id",
            locator_confidence=0.98,
        )
    ])
    service._repair_live_route = lambda *_args: None

    with pytest.raises(ProviderLifecycleUnavailable, match="credential fields already contain values"):
        service._prepare_test_screen(driver, test, discovery, "com.qtx.demo")

    assert driver.back_calls == 1
    assert driver.auth_submit_clicks == 0


def test_suite_prompt_choice_accepts_a_new_observed_system_prompt(tmp_path):
    class PromptFollowupDriver(_Driver):
        def __init__(self):
            super().__init__()
            self.current_activity = (
                "com.android.permissioncontroller.permission.ui.GrantPermissionsActivity"
            )
            self.page_source = (
                '<hierarchy><node package="com.android.permissioncontroller" '
                'class="android.widget.FrameLayout">'
                '<node package="com.android.permissioncontroller" text="Location permission" '
                'class="android.widget.TextView" />'
                '<node package="com.android.permissioncontroller" text="Don\'t allow" '
                'resource-id="com.android.permissioncontroller:id/deny_button" '
                'class="android.widget.Button" clickable="true" enabled="true" />'
                '</node></hierarchy>'
            )

        def find_element(self, by, value):
            self.locators.append((by, value))
            driver = self

            class PromptChoice(_Element):
                def click(inner_self):
                    super(PromptChoice, inner_self).click()
                    driver.current_activity = (
                        "com.google.android.location.settings.LocationSettingsCheckerActivity"
                    )
                    driver.page_source = (
                        '<hierarchy><node package="com.google.android.gms" '
                        'text="Location settings checker activity" '
                        'class="android.widget.FrameLayout">'
                        '<node package="com.google.android.gms" text="No thanks" '
                        'resource-id="com.google.android.gms:id/negative_button" '
                        'class="android.widget.Button" clickable="true" enabled="true" />'
                        '</node></hierarchy>'
                    )

            return PromptChoice()

    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = PromptFollowupDriver()
    test = _test_ir([
        QTXIRStep(
            action="prompt_choice",
            description="Choose Don’t allow on the observed location permission prompt",
            target="runtime_permission",
            value="dont-allow",
            assertion="deny",
            locator_strategy="id",
            locator_value="com.android.permissioncontroller:id/deny_button",
            locator_confidence=0.98,
        ),
        QTXIRStep(action="inspect_ui", description="Inspect the next checkpoint"),
        QTXIRStep(action="capture_evidence", description="Capture the resulting checkpoint"),
    ])

    evidence = service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert evidence["actions"][0]["resulting_prompt_kind"] == "location_settings"
    assert evidence["actions"][0]["resulting_prompt_id"]
    assert evidence["actions"][0]["mechanism"] == "observed_prompt_choice:deny"
    strict_test = test.model_copy(update={
        "steps": [
            test.steps[0].model_copy(update={"expected_resulting_prompt_id": "unexpected-prompt"}),
            *test.steps[1:],
        ]
    })
    branch_evidence = service._execute_test(
        PromptFollowupDriver(),
        strict_test,
        tmp_path,
        "com.qtx.demo",
    )
    assert branch_evidence["actions"][0]["resulting_prompt_id"]
    assert branch_evidence["observed_runtime_prompts"][0].kind == "location_settings"
    assert branch_evidence["observed_runtime_prompts"][0].source_prompt_id
    assert branch_evidence["observed_runtime_prompts"][0].source_choice_key == "dont-allow"


def test_prompt_branch_continues_from_its_trigger_tap_to_the_yes_no_choice(tmp_path):
    class TriggerThenPermissionDriver(_Driver):
        def __init__(self):
            super().__init__()
            self.current_activity = ".MainActivity"

        def find_element(self, by, value):
            self.locators.append((by, value))
            driver = self

            class Trigger(_Element):
                def click(inner_self):
                    super(Trigger, inner_self).click()
                    driver.current_activity = (
                        "com.android.permissioncontroller.permission.ui.GrantPermissionsActivity"
                    )
                    driver.page_source = (
                        '<hierarchy><node package="com.android.permissioncontroller" '
                        'class="android.widget.FrameLayout">'
                        '<node package="com.android.permissioncontroller" text="Location permission" '
                        'class="android.widget.TextView" />'
                        '<node package="com.android.permissioncontroller" text="Allow while using the app" '
                        'resource-id="com.android.permissioncontroller:id/permission_allow_foreground_only_button" '
                        'class="android.widget.Button" clickable="true" enabled="true" />'
                        '<node package="com.android.permissioncontroller" text="Don\'t allow" '
                        'resource-id="com.android.permissioncontroller:id/deny_button" '
                        'class="android.widget.Button" clickable="true" enabled="true" />'
                        '</node></hierarchy>'
                    )

            class AllowChoice(_Element):
                def click(inner_self):
                    super(AllowChoice, inner_self).click()
                    driver.current_activity = ".MainActivity"
                    driver.page_source = '<hierarchy><node package="com.qtx.demo" text="Home" /></hierarchy>'

            return Trigger() if value == "request-location" else AllowChoice()

    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = TriggerThenPermissionDriver()
    test = _test_ir([
        QTXIRStep(
            action="tap",
            description="Tap the observed control that opens the location permission prompt",
            target="Request location",
            screen_id="screen-root",
            locator_strategy="id",
            locator_value="request-location",
            locator_confidence=0.99,
        ),
        QTXIRStep(
            action="prompt_choice",
            description="Choose Allow while using the app",
            target="runtime_permission",
            value="allow-while-using-the-app",
            assertion="allow",
            locator_strategy="id",
            locator_value="com.android.permissioncontroller:id/permission_allow_foreground_only_button",
            locator_confidence=0.99,
        ),
        QTXIRStep(action="inspect_ui", description="Inspect the app after the permission choice"),
        QTXIRStep(action="capture_evidence", description="Capture the resulting app state"),
    ])

    evidence = service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert len(evidence["actions"]) == 4
    assert evidence["actions"][0]["mechanism"] == "observed_runtime_prompt_trigger"
    assert evidence["actions"][1]["action"] == "prompt_choice"
    assert evidence["actions"][1]["choice_key"] == "allow-while-using-the-app"
    assert driver.locators == [
        ("id", "request-location"),
        ("id", "com.android.permissioncontroller:id/permission_allow_foreground_only_button"),
    ]


def test_suite_prompt_choice_records_location_settings_as_a_valid_branch_outcome(tmp_path):
    class LocationSettingsDriver(_Driver):
        def __init__(self):
            super().__init__()
            self.current_activity = (
                "com.google.android.location.settings.LocationSettingsCheckerActivity"
            )
            self.page_source = (
                '<hierarchy><node package="com.google.android.gms" '
                'text="Location settings checker activity" class="android.widget.FrameLayout">'
                '<node package="com.google.android.gms" text="Turn on" '
                'resource-id="com.google.android.gms:id/positive_button" '
                'class="android.widget.Button" clickable="true" enabled="true" />'
                '<node package="com.google.android.gms" text="No thanks" '
                'resource-id="com.google.android.gms:id/negative_button" '
                'class="android.widget.Button" clickable="true" enabled="true" />'
                '</node></hierarchy>'
            )

        def find_element(self, by, value):
            self.locators.append((by, value))
            driver = self

            class LocationChoice(_Element):
                def click(inner_self):
                    super(LocationChoice, inner_self).click()
                    driver.current_activity = "com.android.settings.Settings$LocationSettingsActivity"
                    driver.page_source = (
                        '<hierarchy><node package="com.android.settings" '
                        'class="android.widget.FrameLayout">'
                        '<node package="com.android.settings" text="Location" '
                        'class="android.widget.TextView" />'
                        '<node package="com.android.settings" text="Use location" '
                        'class="android.widget.Switch" checked="true" />'
                        '</node></hierarchy>'
                    )

            return LocationChoice()

    service = AutopilotSuiteService(Settings(), prototype=object())
    test = _test_ir([
        QTXIRStep(
            action="prompt_choice",
            description="Choose Turn on on the observed location settings prompt",
            target="location_settings",
            value="turn-on",
            assertion="allow",
            locator_strategy="id",
            locator_value="com.google.android.gms:id/positive_button",
            locator_confidence=0.99,
        ),
        QTXIRStep(action="inspect_ui", description="Inspect Android Location settings"),
        QTXIRStep(action="capture_evidence", description="Capture the resulting system settings screen"),
    ])

    evidence = service._execute_test(
        LocationSettingsDriver(),
        test,
        tmp_path,
        "com.qtx.demo",
        target_kind="android",
    )

    action = evidence["actions"][0]
    assert action["mechanism"] == "observed_external_surface"
    assert action["resulting_surface"]["kind"] == "system_settings"
    assert action["resulting_surface"]["label"] == "Android Location settings"


def test_observed_external_prompt_surface_updates_choice_outcome():
    prompt = RuntimePromptObservation(
        prompt_id="location-settings",
        kind="location_settings",
        choices=[RuntimePromptChoice(
            key="turn-on",
            label="Turn on",
            decision="allow",
            locators=[DiscoveryLocator(strategy="id", value="on", confidence=0.99)],
        )],
    )
    discovery = AutopilotDiscoveryResult(
        job_id="external-prompt-outcome",
        status="completed",
        provider="appium",
        started_at="2026-11-07T00:00:00+00:00",
        finished_at="2026-11-07T00:00:01+00:00",
        duration_seconds=1,
        device_name="Android Emulator",
        runtime_prompts=[prompt],
    )
    result = AutopilotSuiteTestResult(
        test_id="QT-PROMPT-ALLOW",
        title="Allow location settings",
        status="passed",
        evidence={"actions": [{
            "action": "prompt_choice",
            "prompt_id": "location-settings",
            "choice_key": "turn-on",
            "resulting_surface": {
                "kind": "system_settings",
                "label": "Android Location settings",
            },
        }]},
        observed_runtime_prompts=[prompt.model_copy(deep=True)],
    )

    merged, changed = AutopilotSuiteService._merge_prompt_branch_observations(
        discovery,
        [result],
    )

    assert changed is True
    choice = merged.runtime_prompts[0].choices[0]
    assert choice.outcome_status == "observed"
    assert choice.resulting_surface_kind == "system_settings"
    assert choice.resulting_surface_label == "Android Location settings"


@pytest.mark.parametrize(
    "provider, disconnect, delayed_prompt, denial_last, setup_fails",
    [("devicefarm", False, False, False, False), ("local_runner", False, False, False, False),
     ("local_runner", True, False, False, False), ("local_runner", False, True, False, False),
     ("local_runner", False, False, True, False), ("local_runner", False, False, True, True)],
)
def test_suite_routes_matching_startup_prompt_case_before_app_cases(
    tmp_path, monkeypatch, provider, disconnect, delayed_prompt, denial_last, setup_fails,
):
    from appium import webdriver

    class StartupPromptDriver(_Driver):
        def __init__(self):
            super().__init__()
            self.show_prompt()

        def show_prompt(self):
            self.prompt_active = True
            self.current_activity = (
                "com.android.permissioncontroller.permission.ui.GrantPermissionsActivity"
            )
            self.page_source = (
                '<hierarchy><node package="com.android.permissioncontroller" '
                'text="Allow while using the app" />'
                '<node package="com.android.permissioncontroller" text="Don\'t allow" />'
                '</hierarchy>'
            )

    driver = StartupPromptDriver()

    def create_driver(*_args, options, **_kwargs):
        if provider == "local_runner":
            capabilities = options.to_capabilities()
            assert capabilities["appium:noReset"] is False
            assert capabilities.get("appium:fullReset", False) is False
        return driver

    monkeypatch.setattr(webdriver, "Remote", create_driver)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    service = AutopilotSuiteService(Settings(), prototype=Prototype())

    def activate(_driver, package, *, preserve_known_system_prompt, **_kwargs):
        if delayed_prompt:
            assert preserve_known_system_prompt
            driver.show_prompt()
        return True, "ready", {"package": package}

    service._activate_verified_target = activate
    def reset(_driver, _package, _activity, *, preserve_known_system_prompt, **_kwargs):
        if provider == "local_runner":
            assert preserve_known_system_prompt
            driver.show_prompt()

    service._reset_to_application = reset
    if provider == "local_runner":
        service._reset_prompt_case_state = lambda *_args, **_kwargs: driver.show_prompt()
        service._activate_application = lambda *_args, **_kwargs: None
    execution_order = []
    endpoint = "https://devicefarm.invalid/appium"
    paused = Event()
    if disconnect:
        endpoint = object.__new__(LocalAutopilotTransport)
        endpoint.interruption = None
        endpoint.connection = object

    def execute(_driver, test, *_args, **_kwargs):
        execution_order.append(test.test_id)
        if disconnect:
            endpoint.interruption = "The device response could not be verified."
            return {}
        if setup_fails and test.test_id.startswith("QT-SETUP-ENTRY-PROMPT-"):
            raise AssertionError("The permission dialog did not close")
        if denial_last and test.test_id == "startup-prompt":
            raise AssertionError("The denial did not return to the app")
        if test.steps[0].action == "prompt_choice":
            driver.prompt_active = False
            driver.current_activity = ".MainActivity"
            driver.page_source = (
                '<hierarchy><node package="com.qtx.demo" text="Welcome" /></hierarchy>'
            )
        return {}

    service._execute_test = execute
    smoke_test = _test_ir([
        QTXIRStep(action="launch_app", description="Launch the uploaded app."),
        QTXIRStep(action="inspect_ui", description="Inspect its current screen."),
    ]).model_copy(update={"test_id": "cold-launch"})
    prompt_test = _test_ir([
        QTXIRStep(
            action="prompt_choice",
            description="Choose an observed runtime permission option.",
            target="runtime_permission",
            value="deny",
            locator_strategy="id",
            locator_value="com.android.permissioncontroller:id/deny_button",
            locator_confidence=0.98,
        ),
    ]).model_copy(update={"test_id": "startup-prompt"})

    scheduled_tests = [smoke_test, prompt_test]
    discovery = None
    if provider == "local_runner":
        sibling_prompt = prompt_test.model_copy(update={"test_id": "sibling-prompt"})
        scheduled_tests = [prompt_test, sibling_prompt, smoke_test]
        prompt_id = AutopilotDiscoveryService._runtime_prompt_fingerprint(driver, driver.page_source)
        if denial_last:
            prompt_test = prompt_test.model_copy(update={
                "runtime_prompt_id": prompt_id,
                "runtime_prompt_choice": "deny",
            })
            scheduled_tests = [prompt_test, smoke_test]
        discovery = AutopilotDiscoveryResult(
            job_id="job-startup-prompt", status="completed", provider=provider,
            started_at="2026-11-07T00:00:00+00:00", finished_at="2026-11-07T00:00:01+00:00",
            duration_seconds=1, device_name="USB phone", target_ready=True,
            runtime_prompts=[
                RuntimePromptObservation(
                    prompt_id=prompt_id, kind="runtime_permission",
                    choices=[RuntimePromptChoice(
                        key="allow", label="Allow while using the app", decision="allow",
                        locators=[DiscoveryLocator(strategy="id", value="permission_allow", confidence=0.99)],
                    )],
                ),
            ],
            entry_prompt_path=[RuntimePromptBranchRef(prompt_id=prompt_id, choice_key="allow")],
        )
    if delayed_prompt:
        driver.prompt_active = False
        driver.current_activity = ".MainActivity"
        driver.page_source = '<hierarchy><node package="com.qtx.demo" text="Welcome" /></hierarchy>'

    results = service._run_sync(
        "job-startup-prompt",
        endpoint,
        "arn:uploaded-app",
        AutopilotSuiteRequest(
            target_kind="android",
            provider=provider,
            device_name="Google Pixel 8",
            max_tests=2,
        ),
        scheduled_tests,
        "com.qtx.demo",
        None,
        1000,
        1000,
        1000,
        discovery=discovery,
        paused_between_cases=paused,
    )

    if disconnect:
        assert execution_order == ["startup-prompt"]
        assert paused.is_set()
        assert [(result.test_id, result.status, result.error) for result in results] == [
            ("startup-prompt", "blocked", endpoint.interruption),
        ]
        return
    if denial_last:
        assert execution_order == (["QT-SETUP-ENTRY-PROMPT-1", "startup-prompt"] if setup_fails else
                                   ["QT-SETUP-ENTRY-PROMPT-1", "cold-launch", "startup-prompt"])
        assert [(result.test_id, result.status) for result in results] == [
            ("startup-prompt", "failed"), ("cold-launch", "blocked" if setup_fails else "passed"),
        ]
        if setup_fails:
            assert "startup permission choice did not restore the app" in results[1].error
        return
    expected = ["startup-prompt"]
    if provider == "local_runner":
        expected.append("QT-SETUP-ENTRY-PROMPT-1")
        assert results[-1].evidence["setup_prompt_choices"][0]["choice"] == "allow"
    expected.append("cold-launch")
    if provider == "local_runner":
        expected.append("sibling-prompt")
    assert execution_order == expected
    assert [result.test_id for result in results] == [test.test_id for test in scheduled_tests]
    assert all(result.status == "passed" for result in results)


def test_paired_suite_reuses_verified_app_state_without_native_prompt_cases(tmp_path, monkeypatch):
    from appium import webdriver

    driver = _Driver()

    def create_driver(*_args, options, **_kwargs):
        assert options.to_capabilities()["appium:noReset"] is True
        return driver

    monkeypatch.setattr(webdriver, "Remote", create_driver)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    service = AutopilotSuiteService(Settings(), prototype=SimpleNamespace(_job_dir=lambda _job_id: tmp_path))
    service._execute_test = lambda *_args, **_kwargs: {}
    request = AutopilotSuiteRequest(
        target_kind="android", provider="local_runner", device_name="USB phone", auto_grant_permissions=False,
    )
    discovery = AutopilotDiscoveryResult(
        job_id="job-reuse-usb", status="completed", provider=request.provider,
        started_at="2026-11-07T00:00:00+00:00", finished_at="2026-11-07T00:00:01+00:00",
        duration_seconds=1, device_name=request.device_name, target_ready=True,
    )
    test = _test_ir([QTXIRStep(action="inspect_ui", description="Inspect the verified app.")])

    results = service._run_sync(
        "job-reuse-usb", "http://127.0.0.1:4723", "", request, [test],
        "com.qtx.demo", None, 1000, 1000, 1000, discovery=discovery,
    )

    assert [result.status for result in results] == ["passed"]


@pytest.mark.parametrize("observed", [True, False])
def test_paired_suite_resumes_only_an_observed_permission_prompt(tmp_path, monkeypatch, observed):
    from appium import webdriver

    driver = _Driver()
    controller = "com.google.android.permissioncontroller"
    driver.current_package = controller
    driver.current_activity = "com.android.permissioncontroller.permission.ui.GrantPermissionsActivity"
    driver.page_source = (
        f'<hierarchy><node package="{controller}" text="Allow Demo to send you notifications?" />'
        f'<node package="{controller}" text="Allow" resource-id="{controller}:id/permission_allow_button" />'
        f'<node package="{controller}" text="Don\'t allow" /></hierarchy>'
    )
    prompt_id = AutopilotDiscoveryService._runtime_prompt_fingerprint(driver, driver.page_source)
    assert prompt_id
    discovery = AutopilotDiscoveryResult(
        job_id="notification-recovery", status="completed", provider="local_runner",
        started_at="2026-12-18T10:00:00Z", finished_at="2026-12-18T10:00:01Z",
        duration_seconds=1, device_name="USB phone", target_ready=True,
        runtime_prompts=[RuntimePromptObservation(
            prompt_id=prompt_id if observed else "different-permission",
            kind="runtime_permission",
            choices=[RuntimePromptChoice(
                key="allow", label="Allow", decision="allow", outcome_status="observed",
                locators=[DiscoveryLocator(
                    strategy="id", value=f"{controller}:id/permission_allow_button", confidence=0.99,
                )],
            )],
        )],
    )
    monkeypatch.setattr(webdriver, "Remote", lambda *_args, **_kwargs: driver)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    service = AutopilotSuiteService(Settings(), prototype=SimpleNamespace(_job_dir=lambda _job_id: tmp_path))
    executed = []

    def execute(_driver, test, *_args, **_kwargs):
        executed.append(test.test_id)
        if test.runtime_prompt_id:
            assert test.runtime_prompt_id == prompt_id
            driver.current_package = "com.qtx.demo"
            driver.current_activity = ".MainActivity"
            driver.page_source = '<hierarchy><node package="com.qtx.demo" text="Welcome" /></hierarchy>'
        return {}

    service._execute_test = execute
    test = _test_ir([QTXIRStep(action="inspect_ui", description="Inspect the verified app.")])
    results = service._run_sync(
        discovery.job_id, "http://127.0.0.1:4723", "",
        AutopilotSuiteRequest(provider="local_runner", device_name=discovery.device_name),
        [test], "com.qtx.demo", None, 1000, 1000, 1000, discovery=discovery,
    )

    if observed:
        assert executed == ["QT-SETUP-ENTRY-PROMPT-1", test.test_id]
        assert results[0].status == "passed"
        assert results[0].evidence["setup_prompt_choices"][0]["choice"] == "allow"
    else:
        assert executed == []
        assert results[0].status == "blocked"


def test_local_prompt_reset_can_verify_launch_when_bulk_revoke_fails():
    package = "com.qtx.demo"
    commands = []

    def execute_script(command, _arguments):
        commands.append(command)
        if command == "mobile: changePermissions":
            raise RuntimeError("The device rejected bulk permission revocation")

    driver = SimpleNamespace(
        terminate_app=Mock(side_effect=RuntimeError("Appium reported the placeholder PID 0")),
        execute_script=execute_script,
    )

    AutopilotSuiteService._reset_prompt_case_state(
        driver, package, "android", allow_launch_after_revoke_failure=True,
    )

    driver.terminate_app.assert_not_called()
    assert commands == ["mobile: clearApp", "mobile: changePermissions"]


def test_suite_device_farm_reinstalls_app_to_rearm_prompt_cases(tmp_path, monkeypatch):
    import appium
    from app.schemas.autopilot import AutopilotSuiteRequest

    class PromptDriver(_ColdRelaunchDriver):
        def __init__(self):
            super().__init__()
            self.current_package = "com.qtx.demo"
            self.page_source = '<hierarchy><node package="com.qtx.demo" text="Welcome" /></hierarchy>'
            self.prompt_active = True
            self.quit_calls = 0
            self.removed_packages = []
            self.app_installed = True
            self.install_checks = []

        def remove_app(self, package):
            self.removed_packages.append(package)
            self.app_installed = False
            return self

        def is_app_installed(self, package):
            self.install_checks.append(package)
            return self.app_installed

        def execute_script(self, command, arguments):
            raise AssertionError("Device Farm permission replay must not use unsupported mobile extensions")

        def quit(self):
            self.quit_calls += 1

    driver = PromptDriver()
    calls = []

    def remote(url, options, **_kwargs):
        calls.append((url, options.to_capabilities()))
        return driver

    monkeypatch.setattr(appium.webdriver, "Remote", remote)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "app.services.autopilot_discovery.AutopilotDiscoveryService._runtime_prompt_kind",
        lambda current_driver, _source, _target: "runtime_permission" if current_driver.prompt_active else None,
    )

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    class DeviceFarm:
        def __init__(self):
            self.installs = []

        def install_app_in_session(self, session_arn, app_arn):
            self.installs.append((session_arn, app_arn))
            driver.app_installed = True

    class Session:
        arn = "arn:remote-session"
        app_arn = "arn:uploaded-app"

    device_farm = DeviceFarm()
    service = AutopilotSuiteService(Settings(), prototype=Prototype())
    service._activate_verified_target = lambda current_driver, package, **_kwargs: (
        True,
        "ready",
        {"package": package},
    )
    service._execute_test = lambda *_args, **_kwargs: {}
    request = AutopilotSuiteRequest(
        target_kind="android",
        provider="devicefarm",
        device_name="Google Pixel 8",
        max_tests=2,
    )
    prompt_tests = [
        _test_ir([
            QTXIRStep(
                action="prompt_choice",
                description="Choose an observed permission prompt option",
                target="runtime_permission",
                locator_strategy="id",
                locator_value="com.android.permissioncontroller:id/deny_button",
                locator_confidence=0.98,
            )
        ]).model_copy(update={"test_id": f"prompt-{index}", "bucket": "installation"})
        for index in range(2)
    ]

    results = service._run_sync(
        "job-prompts",
        "https://devicefarm.invalid/appium",
        "arn:uploaded-app",
        request,
        prompt_tests,
        "com.qtx.demo",
        None,
        None,
        1000,
        1000,
        1000,
        device_farm_service=device_farm,
        device_farm_session=Session(),
    )

    assert [result.status for result in results] == ["passed", "passed"]
    assert len(calls) == 1
    assert all("appium:fastReset" not in capabilities for _, capabilities in calls)
    assert all("appium:fullReset" not in capabilities for _, capabilities in calls)
    assert driver.quit_calls == 1
    assert driver.removed_packages == ["com.qtx.demo"]
    assert driver.install_checks == ["com.qtx.demo", "com.qtx.demo"]
    assert device_farm.installs == [("arn:remote-session", "arn:uploaded-app")]




def test_suite_short_circuits_screen_cases_after_target_foreground_failure(tmp_path, monkeypatch):
    import appium
    from app.schemas.autopilot import AutopilotSuiteRequest

    driver = _SystemUiForegroundDriver(launch_target=False)
    driver.quit = lambda: None
    monkeypatch.setattr(appium.webdriver, "Remote", lambda *args, **kwargs: driver)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    recovery_checks = []

    def recovery_verification(*_args, **_kwargs):
        recovery_checks.append(True)
        return False, "Runtime session reached only Android system UI; the uploaded application was not launched.", {}

    monkeypatch.setattr(
        AutopilotSuiteService,
        "_activate_verified_target",
        staticmethod(recovery_verification),
    )

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    service = AutopilotSuiteService(Settings(), prototype=Prototype())
    service._activate_verified_target = lambda _driver, package, **_kwargs: (
        True,
        "ready",
        {"package": package},
    )
    request = AutopilotSuiteRequest(
        target_kind="android",
        provider="devicefarm",
        device_name="Google Pixel 8",
        max_tests=3,
    )
    screen_tests = [
        _test_ir([
            QTXIRStep(
                action="inspect_ui",
                description="Inspect the observed app screen",
                screen_id="screen-root",
            ),
        ]).model_copy(update={"test_id": f"screen-{index}", "bucket": "installation"})
        for index in range(3)
    ]

    results = service._run_sync(
        "job-screen-failure",
        "https://devicefarm.invalid/appium",
        "arn:uploaded-app",
        request,
        screen_tests,
        "com.qtx.demo",
        None,
        None,
        1000,
        1000,
        1000,
    )

    assert [result.status for result in results] == ["blocked", "blocked", "blocked"]
    assert recovery_checks == [True]
    assert all(result.error for result in results)


def test_suite_does_not_retry_failed_device_farm_prompt_reset(tmp_path, monkeypatch):
    import appium
    from app.schemas.autopilot import AutopilotSuiteRequest

    class PromptDriver(_ColdRelaunchDriver):
        def __init__(self):
            super().__init__()
            self.prompt_active = False
            self.removed_packages = []
            self.app_installed = True
            self.install_checks = []
            self.quit_calls = 0

        def remove_app(self, package):
            self.removed_packages.append(package)
            self.app_installed = False
            return self

        def is_app_installed(self, package):
            self.install_checks.append(package)
            return self.app_installed

        def quit(self):
            self.quit_calls += 1

    driver = PromptDriver()
    remote_calls = []
    monkeypatch.setattr(
        appium.webdriver,
        "Remote",
        lambda url, options, **_kwargs: remote_calls.append((url, options.to_capabilities())) or driver,
    )
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "app.services.autopilot_discovery.AutopilotDiscoveryService._runtime_prompt_kind",
        lambda current, _source, _target: "runtime_permission" if current.prompt_active else None,
    )

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    class DeviceFarm:
        def __init__(self):
            self.installs = []

        def install_app_in_session(self, session_arn, app_arn):
            self.installs.append((session_arn, app_arn))
            raise RuntimeError("provider reset unavailable")

    class Session:
        arn = "arn:remote-session"
        app_arn = "arn:uploaded-app"

    device_farm = DeviceFarm()
    service = AutopilotSuiteService(Settings(), prototype=Prototype())
    service._activate_verified_target = lambda current, package, **_kwargs: (
        True,
        "ready",
        {"package": package},
    )
    request = AutopilotSuiteRequest(
        target_kind="android",
        provider="devicefarm",
        device_name="Google Pixel 8",
        max_tests=3,
    )
    prompt_tests = [
        _test_ir([
            QTXIRStep(
                action="prompt_choice",
                description="Replay an observed permission branch",
                target="runtime_permission",
                value="dont-allow",
                locator_strategy="id",
                locator_value="com.android.permissioncontroller:id/deny_button",
                locator_confidence=0.98,
            ),
        ]).model_copy(update={"test_id": f"prompt-failure-{index}", "bucket": "installation"})
        for index in range(3)
    ]

    results = service._run_sync(
        "job-prompt-failure",
        "https://devicefarm.invalid/appium",
        "arn:uploaded-app",
        request,
        prompt_tests,
        "com.qtx.demo",
        None,
        None,
        1000,
        1000,
        1000,
        device_farm_service=device_farm,
        device_farm_session=Session(),
    )

    assert [result.status for result in results] == ["blocked", "blocked", "blocked"]
    assert len(remote_calls) == 1
    assert device_farm.installs == [("arn:remote-session", "arn:uploaded-app")]
    assert driver.removed_packages == ["com.qtx.demo"]
    assert driver.install_checks == ["com.qtx.demo"]
    assert driver.quit_calls == 1


def test_browserstack_prompt_and_confirmation_branches_use_fresh_sessions(tmp_path, monkeypatch):
    import appium
    from app.schemas.autopilot import AutopilotSuiteRequest

    class PromptDriver(_Driver):
        def __init__(self, session_number):
            super().__init__()
            self.session_number = session_number
            self.prompt_active = session_number <= 3
            self.current_activity = (
                "com.android.permissioncontroller.permission.ui.GrantPermissionsActivity"
                if self.prompt_active else "com.qtx.demo.MainActivity"
            )
            if self.prompt_active:
                self.page_source = (
                    '<hierarchy><node package="com.android.permissioncontroller">'
                    '<node text="Location permission" />'
                    '<node text="Allow" class="android.widget.Button" clickable="true" />'
                    '</node></hierarchy>'
                )
            else:
                choice = "Proceed" if session_number == 4 else "Cancel"
                self.page_source = (
                    '<hierarchy><node package="com.qtx.demo">'
                    '<node text="Verify this session" />'
                    f'<node text="{choice}" class="android.widget.Button" clickable="true" />'
                    '</node></hierarchy>'
                )
            self.choice_calls = []
            self.terminate_calls = []
            self.quit_calls = 0

        def find_element(self, by, value):
            self.locators.append((by, value))
            self.choice_calls.append(value)
            driver = self

            class Choice(_Element):
                def click(self):
                    super().click()
                    driver.prompt_active = False
                    driver.current_activity = "com.qtx.demo.MainActivity"
                    driver.page_source = '<hierarchy><node package="com.qtx.demo" text="Home" /></hierarchy>'

            return Choice()

        def terminate_app(self, package):
            self.terminate_calls.append(package)
            raise RuntimeError("UnknownMethodException")

        def quit(self):
            self.quit_calls += 1

    drivers = []
    capabilities = []

    def remote(_url, options, **_kwargs):
        capabilities.append(options.to_capabilities())
        attempt = len(capabilities)
        if attempt == 2:
            raise RuntimeError("UnknownMethodException while starting remote session")
        driver = PromptDriver(attempt)
        drivers.append(driver)
        return driver

    monkeypatch.setattr(appium.webdriver, "Remote", remote)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "app.services.autopilot_discovery.AutopilotDiscoveryService._runtime_prompt_kind",
        lambda current, _source, _target: "runtime_permission" if current.prompt_active else None,
    )

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    service = AutopilotSuiteService(Settings(), prototype=Prototype())
    service._activate_verified_target = lambda current, package, **_kwargs: (
        True,
        "ready",
        {"package": package},
    )
    request = AutopilotSuiteRequest(
        target_kind="android",
        provider="browserstack",
        device_name="Google Pixel 8",
        platform_version="14.0",
        max_tests=5,
        prompt_only=True,
    )
    prompt_tests = [
        _test_ir([
            QTXIRStep(
                action="prompt_choice",
                description=f"Choose {choice} on the observed permission prompt",
                target="runtime_permission",
                value=choice,
                locator_strategy="accessibility_id",
                locator_value=choice,
                locator_confidence=0.99,
            ),
        ]).model_copy(update={
            "test_id": f"browserstack-prompt-{index}",
            "title": f"BrowserStack prompt choice {choice}",
            "bucket": "permissions",
        })
        for index, choice in enumerate(("While using the app", "Only this time", "Don’t allow"), start=1)
    ]
    prompt_tests.extend([
        _test_ir([
            QTXIRStep(
                action="tap",
                description="Choose Proceed on the observed app confirmation",
                target="Proceed",
                locator_strategy="accessibility_id",
                locator_value="Proceed",
                locator_confidence=0.99,
            ),
        ]).model_copy(update={
            "test_id": "QT-RUNTIME-CHECKPOINT-PROCEED",
            "title": "Proceed confirmation branch",
            "bucket": "functional_positive",
        }),
        _test_ir([
            QTXIRStep(
                action="tap",
                description="Choose Cancel on the observed app confirmation",
                target="Cancel",
                locator_strategy="accessibility_id",
                locator_value="Cancel",
                locator_confidence=0.99,
            ),
        ]).model_copy(update={
            "test_id": "QT-RUNTIME-CHECKPOINT-CANCEL",
            "title": "Cancel confirmation branch",
            "bucket": "functional_negative",
        }),
    ])

    results = service._run_sync(
        "job-browserstack-prompt-sessions",
        "https://hub-cloud.browserstack.com/wd/hub",
        "bs://uploaded-app",
        request,
        prompt_tests,
        "com.qtx.demo",
        {"deviceName": "Google Pixel 8", "osVersion": "14"},
        None,
        1000,
        1000,
        1000,
    )

    assert [result.status for result in results] == ["passed", "blocked", "passed", "passed", "passed"]
    assert len(capabilities) == 5
    assert all(capability["appium:noReset"] is False for capability in capabilities)
    assert all(capability["appium:fullReset"] is True for capability in capabilities)
    assert [driver.choice_calls for driver in drivers] == [
        ["While using the app"],
        ["Don’t allow"],
        ["Proceed"],
        ["Cancel"],
    ]
    assert all(not driver.terminate_calls for driver in drivers)
    assert all(driver.quit_calls == 1 for driver in drivers)


def test_identify_discovered_screen_uses_unique_observed_token_for_sparse_hierarchy():
    service = AutopilotSuiteService(Settings(), prototype=object())
    discovery = _navigation_discovery()
    driver = _RouteDriver()
    driver.page_source = (
        '<hierarchy><node package="com.qtx.demo" '
        'content-desc="Get started" /></hierarchy>'
    )

    screen = service._identify_discovered_screen(driver, discovery, "com.qtx.demo")

    assert screen is not None
    assert screen.screen_id == "screen-root"


@pytest.mark.parametrize("needs_gesture", [False, True])
def test_suite_prompt_choice_uses_observed_locator_fallback(tmp_path, monkeypatch, needs_gesture):
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr("app.services.autopilot_suite.time.monotonic", lambda: elapsed)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", advance)

    class PromptFallbackDriver(_Driver):
        def __init__(self):
            super().__init__()
            self.current_activity = (
                "com.android.permissioncontroller.permission.ui.GrantPermissionsActivity"
            )
            self.page_source = (
                '<hierarchy><node package="com.android.permissioncontroller" '
                'class="android.widget.FrameLayout">'
                '<node package="com.android.permissioncontroller" text="Location permission" '
                'class="android.widget.TextView" />'
                '<node package="com.android.permissioncontroller" text="Don\'t allow" '
                'resource-id="com.android.permissioncontroller:id/deny_button" '
                'class="android.widget.Button" clickable="true" enabled="true" />'
                '</node></hierarchy>'
            )
            self.fallback_element = self._choice_element()
            self.permission_gestures = []

        def dismiss_permission(self):
            self.current_activity = ".MainActivity"
            self.current_package = "com.qtx.demo"
            self.page_source = '<hierarchy><node package="com.qtx.demo" text="Home" /></hierarchy>'

        def execute_script(self, script, args=None):
            assert script == "mobile: clickGesture"
            self.permission_gestures.append(args)
            self.dismiss_permission()

        def _choice_element(self):
            driver = self

            class PromptChoice(_Element):
                id = "observed-deny"

                def click(inner_self):
                    super(PromptChoice, inner_self).click()
                    if not needs_gesture:
                        driver.dismiss_permission()

            return PromptChoice()

        def find_element(self, by, value):
            self.locators.append((by, value))
            if value == "missing-primary-locator":
                raise RuntimeError("NoSuchElementException")
            if value == "Don\'t allow":
                return self.fallback_element
            raise RuntimeError("NoSuchElementException")

    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = PromptFallbackDriver()
    test = _test_ir([
        QTXIRStep(
            action="prompt_choice",
            description="Choose Don’t allow using its observed fallback locator",
            target="runtime_permission",
            value="dont-allow",
            assertion="deny",
            locator_strategy="id",
            locator_value="missing-primary-locator",
            locator_confidence=0.98,
            locator_fallbacks=[
                DiscoveryLocator(
                    strategy="accessibility_id",
                    value="Don\'t allow",
                    confidence=0.97,
                ),
            ],
        ),
        QTXIRStep(action="inspect_ui", description="Inspect the resulting app screen"),
        QTXIRStep(action="capture_evidence", description="Capture the resulting app screen"),
    ])

    evidence = service._execute_test(driver, test, tmp_path, "com.qtx.demo")

    assert [value for _, value in driver.locators] == [
        "missing-primary-locator",
        "Don\'t allow",
    ]
    assert driver.fallback_element.clicked is True
    assert evidence["actions"][0]["mechanism"] == "observed_prompt_choice:deny"
    assert driver.permission_gestures == ([{"elementId": "observed-deny"}] if needs_gesture else [])

def test_suite_confirmation_assertion_passes_only_when_observed_screen_changes(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)

    class ChangingDriver(_Driver):
        def __init__(self):
            super().__init__()
            self.page_source = (
                '<hierarchy><node package="com.qtx.demo" class="android.widget.Button" '
                'text="Proceed" resource-id="com.qtx.demo:id/proceed" clickable="true" /></hierarchy>'
            )

        def find_element(self, by, value):
            self.locators.append((by, value))
            driver = self

            class TransitionElement(_Element):
                def click(inner_self):
                    super(TransitionElement, inner_self).click()
                    driver.page_source = (
                        '<hierarchy><node package="com.qtx.demo" class="android.widget.Button" '
                        'text="Home" resource-id="com.qtx.demo:id/home" clickable="true" /></hierarchy>'
                    )

            return TransitionElement()

    service = AutopilotSuiteService(Settings(), prototype=object())
    test = _test_ir([
        QTXIRStep(
            action="tap",
            description="Tap Proceed",
            target="Proceed",
            screen_id="confirmation",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/proceed",
            locator_confidence=0.99,
        ),
        QTXIRStep(
            action="assert_screen_changed",
            description="Verify the application leaves or changes the observed confirmation state",
            screen_id="confirmation",
        ),
    ])

    assert service._supported(test)
    evidence = service._execute_test(
        ChangingDriver(), test, tmp_path, "com.qtx.demo", discovery=None,
    )
    assert evidence["actions"][1]["mechanism"] == "observed_screen_changed"


def test_suite_confirmation_assertion_fails_when_screen_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    driver.page_source = (
        '<hierarchy><node package="com.qtx.demo" class="android.widget.Button" '
        'text="Proceed" resource-id="com.qtx.demo:id/proceed" clickable="true" /></hierarchy>'
    )
    test = _test_ir([
        QTXIRStep(
            action="tap",
            description="Tap Proceed",
            target="Proceed",
            screen_id="confirmation",
            locator_strategy="id",
            locator_value="com.qtx.demo:id/proceed",
            locator_confidence=0.99,
        ),
        QTXIRStep(
            action="assert_screen_changed",
            description="Verify the application leaves or changes the observed confirmation state",
            screen_id="confirmation",
        ),
    ])

    with pytest.raises(AssertionError, match="did not change the observed application state"):
        service._execute_test(driver, test, tmp_path, "com.qtx.demo", discovery=None)



def test_sparse_launch_recovery_attempts_are_limited_per_test_and_screen():
    settle_attempted = set()
    recovery_attempted = set()

    assert AutopilotSuiteService._claim_transient_launch_settle_attempt(
        "case-001", "screen-001", settle_attempted
    ) is True
    assert AutopilotSuiteService._claim_transient_launch_settle_attempt(
        "case-001", "screen-001", settle_attempted
    ) is False
    assert AutopilotSuiteService._claim_transient_launch_settle_attempt(
        "case-001", "screen-002", settle_attempted
    ) is True
    assert AutopilotSuiteService._claim_transient_launch_settle_attempt(
        "case-002", "screen-001", settle_attempted
    ) is True

    assert AutopilotSuiteService._claim_transient_launch_recovery_attempt(
        "case-001", "screen-001", recovery_attempted
    ) is True
    assert AutopilotSuiteService._claim_transient_launch_recovery_attempt(
        "case-001", "screen-001", recovery_attempted
    ) is False
    assert AutopilotSuiteService._claim_transient_launch_recovery_attempt(
        "case-002", "screen-001", recovery_attempted
    ) is True


def test_generic_startup_screen_failure_stays_local_to_its_case():
    generic_startup = (
        "The app remained on a generic startup screen after a verified relaunch. "
        "No guessed control was tapped and no screen case was attempted."
    )
    android_system_ui = (
        "Runtime session reached only Android system UI; the uploaded application was not launched."
    )

    assert not AutopilotSuiteService._is_target_foreground_failure(generic_startup)
    assert AutopilotSuiteService._is_target_foreground_failure(android_system_ui)


def test_device_farm_prompt_reset_preserves_sanitized_provider_reason():
    class Driver:
        def remove_app(self, _package):
            return None

        def is_app_installed(self, _package):
            return False

    class DeviceFarm:
        def install_app_in_session(self, *_args):
            error = RuntimeError("private provider response")
            error.safe_reason = (
                "AWS Device Farm could not reinstall the selected app upload "
                "(aws_error_code=AccessDeniedException http_status=403)."
            )
            raise error

    class Session:
        arn = "arn:remote-session"
        app_arn = "arn:uploaded-app"

    with pytest.raises(ProviderLifecycleUnavailable, match="aws_error_code=AccessDeniedException") as captured:
        AutopilotSuiteService._reset_device_farm_prompt_state(
            Driver(),
            "com.qtx.demo",
            DeviceFarm(),
            Session(),
        )
    assert "private provider response" not in str(captured.value)


def test_keeping_app_data_leaves_out_only_the_cases_that_clear_it():
    def prompt(target):
        return _test_ir([QTXIRStep(
            action="prompt_choice", description="Choose Allow", target=target, value="allow",
            locator_strategy="id", locator_value="allow", locator_confidence=0.97,
        )]).model_copy(update={"test_id": target})

    ordinary = _test_ir([QTXIRStep(
        action="tap", description="Open Help", target="Help",
        locator_strategy="id", locator_value="help", locator_confidence=0.97,
    )]).model_copy(update={"test_id": "help"})
    cases = [prompt("runtime_permission"), prompt("app_confirmation"), ordinary]

    def ready(**settings):
        request = AutopilotSuiteRequest(provider="local_runner", device_name="phone", **settings)
        return {case.test_id: case.readiness for case in AutopilotSuiteService._select_tests(cases, request)}

    assert set(ready().values()) == {"executable"}
    kept = ready(no_reset=True)
    assert kept.pop("runtime_permission") != "executable"
    assert set(kept.values()) == {"executable"}


@pytest.mark.parametrize("shows_password", [False, True])
def test_a_run_stops_signing_in_after_two_failures(tmp_path, monkeypatch, shows_password):
    from appium import webdriver
    from app.services import autopilot_suite

    driver = _Driver()
    driver.page_source = f'<hierarchy><node package="com.qtx.demo" text="{"Pw-12345" if shows_password else "Login"}" /></hierarchy>'
    driver.get_screenshot_as_file = lambda path: bool(Path(path).write_bytes(b"screen"))
    prototype = type("Prototype", (), {"_job_dir": lambda _self, _id: tmp_path})()
    service = AutopilotSuiteService(Settings(), prototype)
    monkeypatch.setattr(webdriver, "Remote", lambda *_args, **_kwargs: driver)
    monkeypatch.setattr(service, "_activate_verified_target", lambda *_args, **_kwargs: (True, "ready", {}))
    monkeypatch.setattr(service, "_prepare_test_screen", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(service, "_reset_to_application", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda _seconds: None)
    submitted = []

    def execute(_driver, test, *_args, **_kwargs):
        submitted.append(test.test_id)
        if test.test_id == "works":
            return {"signed_in_screen_id": "home"}
        raise autopilot_suite.SignInNotReached("Login did not reach the observed signed-in screen within 30 seconds.")

    monkeypatch.setattr(service, "_execute_test", execute)
    case = _test_ir([QTXIRStep(action="launch_app", description="Launch")])
    tests = [case.model_copy(update={"test_id": key}) for key in ("first", "works", "second", "third", "never")]

    results = service._run_sync(
        "test-job", "http://localhost:4723", "demo.apk", AutopilotSuiteRequest(provider="appium"),
        tests, "com.qtx.demo", None, 1000, 1000, 1000, {"password": "Pw-12345"},
    )

    assert submitted == ["first", "works", "second", "third"]
    assert "2 times in a row" in results[-1].error and "not locked" in results[-1].error
    assert "2 times" not in results[2].error
    status = results[-1].evidence.get("screenshot_status")
    assert status == ("suppressed_sensitive_input" if shows_password else None)


@pytest.mark.parametrize(("source", "seen"), [
    ('<node text="Welcome back" /><node text="Incorrect password" />', "still shows its sign-in form. Its message: incorrect password"),
    ('<node class="android.widget.ImageView" content-desc="Cards Cards" selected="true" clickable="true" enabled="true" />', "another tab selected: cards cards"),
    ('<node text="Something new" />', "not in the map"),
])
def test_a_failed_sign_in_says_what_the_app_shows(monkeypatch, source, seen):
    service = AutopilotSuiteService(Settings(), prototype=object())
    form = _observed_screen("form", [])
    monkeypatch.setattr(service, "_identify_discovered_screen", lambda *_args, page_source, **_kwargs: (
        form if "Welcome back" in page_source else None
    ))

    message = service._after_sign_in(_Driver(), _navigation_discovery(), "form", "com.qtx.demo", f"<hierarchy>{source}</hierarchy>")

    assert seen in message


@pytest.mark.parametrize(("page", "kept"), [
    ('<node class="android.view.View" text="Accounts" />', True),
    ('<node class="android.view.View" text="Signed in as QA&amp;Lead" />', False),
    ('<node class="android.widget.EditText" hint="Password" password="true" clickable="true" enabled="true" '
     'resource-id="com.qtx.demo:id/password" />', False),
])
def test_a_signed_in_case_keeps_proof_that_shows_no_typed_value(tmp_path, page, kept):
    service = AutopilotSuiteService(Settings(), prototype=object())
    driver = _Driver()
    driver.page_source = f"<hierarchy>{page}</hierarchy>"

    evidence = service._execute_test(
        driver, _test_ir([QTXIRStep(action="capture_evidence", description="Capture evidence")]), tmp_path, "com.qtx.demo",
        input_values={"__auth_approved": "1", "user": "qa&lead", "password": "Pw-12345"}, sensitive_context=True,
    )

    assert evidence["sensitive_input_evidence_suppressed"] is not kept
    assert any(path.suffix == ".png" for path in tmp_path.iterdir()) is kept
