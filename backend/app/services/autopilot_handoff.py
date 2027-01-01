"""Hand Autopilot's observed steps to Test Execution without rewriting them."""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

from pydantic import ValidationError

from app.schemas.authored_execution import AuthoredAutomation
from app.schemas.autopilot import QTXTestIR

# The runner opens the app and keeps evidence by itself.
_DONE_BY_THE_RUNNER = {"launch_app", "launch", "capture_evidence"}


# Below this, the explorer had only the element's tag name to go on.
_MIN_LOCATOR_CONFIDENCE = 0.8


def _page_path(url: str | None) -> str | None:
    parts = urlsplit(url or "")
    return urlunsplit(("", "", parts.path or "/", parts.query, parts.fragment)) if parts.scheme else None


def prepared_steps(test: QTXTestIR, target_kind: str, page_urls: dict[str, str] | None = None) -> dict | None:
    """Return the case as prepared steps, or None when any step cannot be carried over exactly.

    Cases that sign in or type a value stay out: their values belong to Autopilot's
    encrypted inputs, and Test Execution binds its own. ``page_urls`` gives the
    address of each explored page of a website.
    """
    if test.readiness != "executable" or test.requires_auth or test.sign_in_setup_count:
        return None
    steps: list[dict] = []
    if target_kind == "web":
        first_screen = next((step.screen_id for step in test.steps if step.screen_id), None)
        path = _page_path((page_urls or {}).get(first_screen or "") or test.page_url)
        if path is None:
            return None
        steps.append({"action": "navigate", "value": path})
    for step in test.steps:
        if step.action in _DONE_BY_THE_RUNNER:
            continue
        if step.safety_classification != "safe" or not step.safe_for_autopilot:
            return None
        if step.action in {"tap", "click", "assert_visible"}:
            if target_kind == "web" and (step.locator_confidence or 0) < _MIN_LOCATOR_CONFIDENCE:
                return None
            steps.append({
                "action": "assert_visible" if step.action == "assert_visible" else "tap",
                "strategy": step.locator_strategy, "locator": step.locator_value,
            })
        elif step.action == "scroll" and (step.value or "down") == "down":
            steps.append({"action": "scroll"})
        else:
            return None
    try:
        return AuthoredAutomation.model_validate(
            {"target_kind": target_kind, "steps": steps}
        ).model_dump(mode="json", exclude_none=True)
    except ValidationError:
        return None
