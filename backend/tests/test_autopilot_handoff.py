"""Approved Autopilot cases keep the exact steps that ran on the device."""
import pytest
from pydantic import ValidationError

from app.schemas.authored_execution import AuthoredAutomation
from app.schemas.autopilot import QTXIRStep, QTXTestIR
from app.services.autopilot_handoff import prepared_steps


def _step(action, **values):
    return QTXIRStep(action=action, description=action, **values)


def _case(steps, **values):
    return QTXTestIR(**{
        "test_id": "QT-RUNTIME-PAGE-1", "title": "Budget Book", "suite": "Page-level", "priority": "high",
        "readiness": "executable", "source": "deterministic", "steps": steps, **values,
    })


_TAP = {"locator_strategy": "xpath", "locator_value": '//*[@text="Next"]'}
_JOURNEY = [
    _step("launch_app"), _step("tap", **_TAP), _step("scroll", value="down"),
    _step("assert_visible", **_TAP), _step("capture_evidence"),
]


def test_the_observed_steps_are_carried_over_in_order():
    prepared = prepared_steps(_case(_JOURNEY), "android")

    assert [step["action"] for step in prepared["steps"]] == ["tap", "scroll", "assert_visible"]
    assert prepared["steps"][0]["locator"] == _TAP["locator_value"]
    assert AuthoredAutomation.model_validate(prepared).target_kind == "android"


@pytest.mark.parametrize("case", [
    _case(_JOURNEY, readiness="discovery_required"),
    _case(_JOURNEY, requires_auth=True),
    _case([*_JOURNEY, _step("fill", input_key="amount", **_TAP)]),
    _case([_step("tap", **_TAP)]),
    _case([_step("tap"), _step("assert_visible", **_TAP)]),
    _case([_step("tap", safety_classification="review", **_TAP), _step("assert_visible", **_TAP)]),
])
def test_a_case_that_cannot_be_carried_over_exactly_gets_no_steps(case):
    assert prepared_steps(case, "android") is None


def test_a_web_case_is_not_given_mobile_steps():
    assert prepared_steps(_case(_JOURNEY), "web") is None
    with pytest.raises(ValidationError):
        AuthoredAutomation.model_validate({
            "target_kind": "web",
            "steps": [{"action": "scroll"}, {"action": "assert_text", "value": "Next"}],
        })


_LINK = {"locator_strategy": "css", "locator_value": "#pricing", "locator_confidence": 0.95, "screen_id": "home"}


def test_a_web_case_opens_its_page_and_keeps_the_observed_controls():
    case = _case([_step("launch_app", screen_id="home"), _step("click", **_LINK), _step("assert_visible", **_LINK)])
    prepared = prepared_steps(case, "web", {"home": "https://example.com/shop?page=2"})
    assert [step["action"] for step in prepared["steps"]] == ["navigate", "tap", "assert_visible"]
    assert prepared["steps"][0]["value"] == "/shop?page=2"


def test_a_web_control_known_only_by_its_tag_gets_no_steps():
    weak = {**_LINK, "locator_confidence": 0.4}
    assert prepared_steps(_case([_step("click", **weak), _step("assert_visible", **_LINK)]), "web", {"home": "https://example.com"}) is None
