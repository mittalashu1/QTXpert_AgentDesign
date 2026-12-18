from io import BytesIO

import pytest
from openpyxl import load_workbook

from app.config import Settings
from app.schemas.autopilot import (
    AutopilotDiscoveryResult,
    AutopilotInputRequest,
    AutopilotSetupProfile,
    AutopilotSuiteRequest,
    AutopilotSuiteResult,
    AutopilotSuiteTestResult,
    DiscoveredControl,
    DiscoveredScreen,
    QTXIRStep,
    QTXTestIR,
)
from app.services.autopilot_field_probes import field_probe_value
from app.services.autopilot_discovery import AutopilotDiscoveryService
from app.services.autopilot_outcomes import with_execution_evidence
from app.services.autopilot_suite import AutopilotSuiteService
from app.services.autopilot_test_data_workbook import (
    export_workbook,
    fixture_submissions,
    import_workbook,
    pending_fixture_requests,
)


def _request(key, category, case="case-1", **kwargs):
    return AutopilotInputRequest(key=key, category=category, label=key, reason="Fixture",
                                 required_for=[case], **kwargs)


def test_test_data_workbook_round_trips_only_pending_inputs_in_scope():
    setup = AutopilotSetupProfile(job_id="job-1", input_requests=[
        _request("test_data_reference", "test_data"),
        _request("acceptance_criteria_reference", "acceptance", "case-2"),
        _request("credential_reference", "credential", sensitive=True, credential_bundle=True),
        _request("reset_hook_reference", "test_data", status="provided"),
    ])
    requests = pending_fixture_requests(setup, {"case-1"})
    assert list(requests) == ["test_data_reference"]
    content = export_workbook(setup.job_id, requests)
    book = load_workbook(BytesIO(content))
    sheet = book.active
    sheet["E3"] = "UAT-fixture-reference"
    edited = BytesIO()
    book.save(edited)
    data = edited.getvalue()
    with pytest.raises(ValueError, match="different Autopilot analysis"):
        import_workbook(data, "job-2")
    entries = import_workbook(data, setup.job_id)
    submission, = fixture_submissions(entries, requests)
    assert (submission.key, submission.value, submission.save_for_reuse) == (
        "test_data_reference", "UAT-fixture-reference", True,
    )
    with pytest.raises(ValueError, match="no longer need input"):
        fixture_submissions(entries, {})
    sheet["E3"] = "=1+1"
    edited = BytesIO()
    book.save(edited)
    with pytest.raises(ValueError, match="plain text"):
        import_workbook(edited.getvalue(), setup.job_id)


def _test(test_id, screen, journey, action="assert_visible"):
    return QTXTestIR(
        test_id=test_id, title=test_id, suite="functional", priority="high",
        readiness="executable", source="deterministic", journey=journey, observed_start_screen_id=screen,
        steps=[
            QTXIRStep(action="launch_app", description="Start", screen_id="entry"),
            QTXIRStep(action="tap", description="Navigate", screen_id="entry", target=journey),
            QTXIRStep(action=action, description="Check", screen_id=screen, target="Expected control"),
        ],
    )


def test_screen_grouping_retains_prompt_isolation_and_honors_module_selection():
    first = _test("utilities-1", "utilities", "Bill Payments")
    second = _test("profile", "profile", "Profile")
    third = _test("utilities-2", "utilities", "Bill Payments")
    prompt = _test("permission", "profile", "Profile", "prompt_choice")
    assert AutopilotSuiteService._group_screen_checks([first, second, third, prompt]) == [
        first, third, second, prompt,
    ]
    assert AutopilotSuiteService._screen_setup_count(first) == 2
    startup_prompt = prompt.model_copy(update={
        "journey": None, "bucket": "permissions", "runtime_prompt_id": "notification-permission",
    })
    cases = [first, second, startup_prompt]
    assert AutopilotSuiteService._select_tests(cases, AutopilotSuiteRequest(
        coverage_modules=["Bill Payments"],
    )) == [first]
    assert AutopilotSuiteService._select_tests(cases, AutopilotSuiteRequest()) == cases


def test_explicit_transaction_omission_takes_precedence_over_the_allowlist():
    suite = AutopilotSuiteService(Settings(
        AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED=True,
        AUTOPILOT_FULL_UAT_TARGET_ALLOWLIST="android:com.example.fixture",
    ), prototype=None)
    discovery = AutopilotDiscoveryResult(
        job_id="job", status="completed", provider="appium", started_at="", finished_at="",
        device_name="Test Device", duration_seconds=0, target_identity="com.example.fixture", target_ready=True,
    )
    eligible = AutopilotSuiteRequest(run_all_eligible=True)
    assert suite._verified_uat_enabled(eligible, discovery, "com.example.fixture")
    assert not suite._verified_uat_enabled(eligible.model_copy(update={
        "include_transaction_submissions": False,
    }), discovery, "com.example.fixture")


def test_probes_use_observed_boundaries_and_never_invent_business_identifiers():
    amount = DiscoveredControl(control_id="amount", semantic_label="Amount", input_type="number",
                               input_constraints={"min": "5", "max": "20", "step": "0.25"})
    assert field_probe_value(amount) == "5"
    assert field_probe_value(amount, invalid=True) == "4.75"
    assert field_probe_value(amount, upper=True) == "20"
    assert field_probe_value(amount, upper=True, invalid=True) == "20.25"
    name = DiscoveredControl(control_id="name", semantic_label="First name", input_constraints={"maxlength": "12"})
    assert field_probe_value(name) == "Taylor"
    assert len(field_probe_value(name, invalid=True)) == 13
    assert field_probe_value(DiscoveredControl(control_id="ref", semantic_label="Biller reference")) is None
    assert field_probe_value(DiscoveredControl(control_id="memo", semantic_label="Memo"), invalid=True) is None


def test_fixture_fields_are_requested_while_standard_fields_get_synthetic_values():
    screen = DiscoveredScreen(screen_id="utilities", fingerprint="utility-form", controls=[
        DiscoveredControl(
            control_id="bill", semantic_label="Bill Number", input_capable=True, input_kind="test_data",
        ),
        DiscoveredControl(
            control_id="city", semantic_label="City", input_capable=True, input_kind="test_data",
        ),
    ])
    bill, city = AutopilotDiscoveryService.runtime_input_requests([screen])
    assert bill.requires_seeded_value and bill.status == "pending" and not bill.reference_present
    assert not city.requires_seeded_value and city.status == "random"


def test_case_evidence_requires_submission_before_expected_confirmation():
    submit = {"action": "tap", "transaction_submission_attempted": True}
    confirm = {"action": "assert_business_text", "mechanism": "business_confirmed_visible_text"}
    report = AutopilotSuiteResult(
        job_id="job", status="partial", provider="appium", started_at="", finished_at="",
        duration_seconds=0, device_name="Test Device", tests=[
            AutopilotSuiteTestResult(test_id="one", title="One", status="passed", evidence={
                "actions": [submit, confirm], "authenticated_session_reused": True,
            }),
            AutopilotSuiteTestResult(test_id="two", title="Two", status="failed", evidence={
                "actions": [confirm, submit],
            }),
            AutopilotSuiteTestResult(test_id="three", title="Three", status="passed", evidence={
                "field_validation_observed": True,
            }),
        ],
    )
    report = with_execution_evidence(report)
    assert [test.coverage_level for test in report.tests] == ["confirmed", "submitted", "validated"]
    assert report.execution_counts["reused_sign_in_cases"] == 1
