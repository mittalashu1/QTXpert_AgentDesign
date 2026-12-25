"""A proposed step is kept only if it was explored and the case asked for it."""
from types import SimpleNamespace

import pytest

from app.services.automation_drafting import checked_draft, observed_app


def control(label, locator, **extra):
    return {
        "semantic_label": label, "risk": "safe",
        "locators": [{"strategy": "css", "value": locator, "confidence": extra.pop("confidence", 0.95)}], **extra,
    }


APP = observed_app({"screens": [
    {"url": "https://app.test/orders", "title": "Orders", "controls": [
        control("Orders", "h1"), control("Name", "#name", input_capable=True),
        control("Save", "#save", clickable=True), control("Delete", "#delete", clickable=True, risk="blocked"),
        control("Edit", "button:has-text('Edit')", clickable=True),
        control("Edit", "button:has-text('Edit')", clickable=True),
        control("Menu", "div", clickable=True, confidence=0.55),
    ]},
    {"url": "https://elsewhere.test/", "controls": [control("Partner", "#partner", clickable=True)]},
]}, "web", "https://app.test")
CASE = SimpleNamespace(
    scenario="Rename an order", objective="", preconditions=None, expected_result="The page shows 'Order saved'", steps=["Save"],
)
DONE = {"action": "assert_text", "value": "Order saved"}


def tap(locator):
    return {"action": "tap", "locator": locator, "strategy": "css"}


def draft(*steps, **extra):
    return checked_draft(CASE, {"automation": {"target_kind": "web", "steps": list(steps)}, **extra}, APP, "web")


def test_only_unambiguous_controls_of_the_target_are_offered():
    assert [item["locator"] for page in APP.pages for item in page["controls"]] == ["h1", "#name", "#save", "#delete"]
    assert APP.paths == {"/", "/orders"}


def test_explored_steps_are_accepted_with_their_inputs():
    result = draft(
        {"action": "navigate", "value": "/orders"},
        {"action": "fill", "locator": "#name", "strategy": "css", "input_key": "name"}, tap("#save"), DONE,
        inputs=[{"key": "name", "kind": "data", "value": "Blue"}],
    )
    assert result.reason is None
    assert result.inputs == {"name": ("data", "Blue")}


@pytest.mark.parametrize("steps, reason", [
    ([tap("#invented"), DONE], "not found"),
    ([tap("#partner"), DONE], "not found"),
    ([{"action": "navigate", "value": "/admin"}, DONE], "'/admin'"),
    ([{"action": "fill", "locator": "#save", "strategy": "css", "input_key": "name"}, DONE], "not an input field"),
    ([tap("#delete"), DONE], "does not mention"),
    ([tap("#save"), {"action": "assert_text", "value": "Success"}], "not in this case"),
    ([tap("#save")], "unsupported format"),
])
def test_steps_outside_the_evidence_are_refused(steps, reason):
    result = draft(*steps)
    assert result.automation is None
    assert reason in result.reason


def test_a_password_written_by_the_model_is_dropped():
    result = draft(
        {"action": "fill", "locator": "#name", "strategy": "css", "input_key": "password"}, DONE,
        inputs=[{"key": "password", "kind": "password", "value": "guess"}],
    )
    assert result.inputs == {"password": ("password", None)}
