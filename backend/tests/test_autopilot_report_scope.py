"""The Autopilot report describes the app that was tested, not one fixed product."""
import pytest

from app.schemas.autopilot import AutopilotAnalysis, AutopilotSuiteResult, AutopilotSuiteTestResult
from app.services.autopilot_report import build_test_audit_report


def _report(context, statuses=(("Budget Book", "passed"), ("Accounts", "failed"), ("Budget Book", "blocked"))):
    analysis = AutopilotAnalysis.model_construct(**{
        **{name: field.get_default(call_default_factory=True) for name, field in AutopilotAnalysis.model_fields.items()},
        "job_id": "job", "filename": "app.apk", "sha256": "0" * 64, "file_count": 1, "app_name": "My Expenses",
        "package_name": "org.example", "platform": "android", "target_kind": "android",
        "permissions": [], "activities": [], "services": [],
    })
    suite = AutopilotSuiteResult.model_construct(**{
        **{name: field.get_default(call_default_factory=True) for name, field in AutopilotSuiteResult.model_fields.items()},
        "status": "failed", "provider": "local_runner", "device_name": "phone",
        "tests": [
            AutopilotSuiteTestResult(test_id=str(index), title=journey, status=status, journey=journey)
            for index, (journey, status) in enumerate(statuses)
        ],
    }) if statuses else None
    return build_test_audit_report(analysis, context, suite=suite)


def test_another_app_gets_its_own_journeys_and_no_product_specific_sections():
    report = _report("Scan a receipt and see spending at scale.")

    assert [(check.title, check.status, check.summary) for check in report.functional_testing] == [
        ("Accounts", "fail", "1 failed."), ("Budget Book", "warning", "1 passed, 1 blocked."),
    ]
    assert report.application_overview.regulatory_bodies == ["Not specified"]
    text = report.model_dump_json()
    for name in ("Investnation", "UAE", "CBUAE", "SCA"):
        assert name not in text


def test_a_described_product_area_and_regulator_are_still_reported():
    report = _report("Customers join with UAE PASS. The app follows SCA rules.")

    assert "Onboarding, UAE PASS and digital KYC" in [check.title for check in report.functional_testing]
    assert "Investnation Credit Card integration" not in [check.title for check in report.functional_testing]
    assert report.application_overview.regulatory_bodies == ["SCA"]
    assert "R-AUTO-005" in [risk.risk_id for risk in report.risk_matrix]


@pytest.mark.parametrize(("context", "titles"), [
    ("", ["Core journeys"]), ("Investnation portfolio", ["Portfolio engine and risk profiling"]),
])
def test_before_a_run_only_areas_that_belong_to_the_app_are_pending(context, titles):
    report = _report(context, statuses=())

    assert [(check.title, check.status) for check in report.functional_testing] == [(title, "pending") for title in titles]
