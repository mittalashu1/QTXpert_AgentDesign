"""A quick check runs what matters most and ends on time."""
import time

import pytest

from app.api.routes import autopilot as routes
from app.config import Settings
from app.schemas.autopilot import AutopilotDiscoveryResult, AutopilotSuiteRequest, AutopilotSuiteResult, AutopilotSuiteTestResult, QTXIRStep, QTXTestIR
from app.services.autopilot_labels import page_family
from app.services.autopilot_quick_check import quick_check_order
from app.services.autopilot_suite import AutopilotSuiteService


def _case(test_id, **values):
    return QTXTestIR(**{
        "test_id": test_id, "title": test_id, "suite": "s", "priority": "high", "readiness": "executable",
        "steps": [], "source": "deterministic", "readiness_reason": "", **values,
    })


def _prompt(test_id, decision):
    return _case(test_id, runtime_prompt_id="p", steps=[QTXIRStep(action="prompt_choice", description="x", assertion=decision)])


def test_the_main_jobs_and_what_opens_the_way_to_them_come_first():
    cases = [
        _case("a11y", bucket="accessibility", priority="medium"), _case("waiting", readiness="discovery_required", priority="critical"),
        _prompt("deny", "deny"), _case("page"), _case("QT-RUNTIME-JOB-CREATE-1"), _prompt("allow", "allow"),
        _case("QT-AUTO-SMOKE-001", priority="critical"),
    ]

    ordered = [test.test_id for test in sorted(cases, key=quick_check_order)]

    assert ordered == ["allow", "QT-RUNTIME-JOB-CREATE-1", "QT-AUTO-SMOKE-001", "page", "a11y", "deny", "waiting"]


def _result(tests, unstarted=(), **values):
    return AutopilotSuiteResult(**{
        "job_id": "j", "status": "partial", "provider": "appium", "started_at": "2027-01-01T00:00:00+00:00",
        "finished_at": "2027-01-01T00:10:00+00:00", "duration_seconds": 1, "device_name": "Phone",
        "selected_count": len(tests) + len(unstarted), "executed_count": len(tests), "remaining_count": len(unstarted),
        "tests": [AutopilotSuiteTestResult(test_id=key, title=key, status=status) for key, status in tests.items()],
        "passed_count": sum(status == "passed" for status in tests.values()),
        "failed_count": sum(status == "failed" for status in tests.values()),
        "unstarted_test_ids": list(unstarted), **values,
    })


@pytest.mark.parametrize(("outcomes", "status"), [
    ({"a": "passed", "b": "passed"}, "passed"), ({"a": "passed", "b": "failed"}, "partial"), ({"a": "failed"}, "failed"),
])
@pytest.mark.asyncio
async def test_a_quick_check_ends_on_time_and_says_what_is_left(monkeypatch, outcomes, status):
    service = AutopilotSuiteService(Settings(), prototype=object())
    batches = []

    async def batch(*args, **options):
        batches.append(options["run_deadline"])
        return _result(outcomes, ["later-1", "later-2"])

    monkeypatch.setattr(service, "_run_batch", batch)
    request = AutopilotSuiteRequest(provider="appium", device_name="Phone", run_all_eligible=True, time_limit_minutes=10)

    result = await service.run("j", request, None, run_deadline=time.perf_counter() - 1)

    assert len(batches) == 1
    assert (result.status, result.left_for_full_run, result.remaining_count) == (status, 2, 0)
    assert result.selected_count == len(outcomes) and result.time_limit_minutes == 10


def test_the_time_left_to_explore_starts_as_a_limit_and_becomes_an_estimate(monkeypatch):
    now = time.monotonic()
    monkeypatch.setitem(routes._SUITE_EXPLORING, "run", (now, 0, 0))
    left, is_limit = routes._explore_seconds_left("run")
    assert is_limit and 3590 <= left <= 3600

    routes._SUITE_EXPLORING["run"] = (now - 100, 20, 30)
    left, is_limit = routes._explore_seconds_left("run")
    assert not is_limit and 148 <= left <= 155
    assert routes._explore_seconds_left("another") == (None, False)


def _map(screens, **values):
    return AutopilotDiscoveryResult(**{
        "job_id": "j", "status": "completed", "provider": "appium", "started_at": "2027-01-01T00:00:00+00:00",
        "finished_at": "2027-01-01T00:10:00+00:00", "duration_seconds": 1, "device_name": "Phone", "screen_count": screens,
        "target_ready": True, "interactive_surface_ready": True,
        "screens": [{"screen_id": f"s{index}", "fingerprint": "a" * 64} for index in range(screens)], **values,
    })


@pytest.mark.parametrize(("latest", "kept"), [(5, 13), (12, 13), (14, 14)])
def test_a_short_exploration_does_not_replace_a_fuller_map(latest, kept):
    assert routes._merge_discovery_snapshot(_map(13), _map(latest, can_continue=True)).screen_count == kept


@pytest.mark.parametrize(("address", "family"), [
    ("https://shop.test/catalogue/olio_984/index.html", "shop.test/catalogue/#"),
    ("https://shop.test/product/17/", "shop.test/product/#"),
    ("https://shop.test/catalogue/page-3.html", "shop.test/catalogue/#"),
    ("https://shop.test/prod.html?idp_=4", "shop.test/prod.html?idp_"),
    ("https://shop.test/about", None), ("https://shop.test/", None), ("https://shop.test/h1", None),
    ("https://shop.test/search?q=lamp", None),
])
def test_pages_from_one_template_share_a_family(address, family):
    assert page_family(address) == family
