from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from app.schemas.autopilot import AutopilotDiscoveryResult, DiscoveredControl, DiscoveredScreen, DiscoveryLocator
from app.services.appium_compat import ProviderLifecycleUnavailable
from app.services.autopilot_web import AutopilotWebService, _capture_screenshot, _redact_html


class _ScreenshotPage:
    def __init__(self, fail_full_page: bool = False, fail_viewport: bool = False):
        self.fail_full_page = fail_full_page
        self.fail_viewport = fail_viewport
        self.calls: list[dict] = []

    async def screenshot(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("full_page") and self.fail_full_page:
            raise TimeoutError("font wait timed out")
        if not kwargs.get("full_page") and self.fail_viewport:
            raise TimeoutError("viewport capture timed out")


@pytest.mark.asyncio
async def test_screenshot_falls_back_to_viewport_after_full_page_timeout(tmp_path: Path):
    page = _ScreenshotPage(fail_full_page=True)

    captured, warning = await _capture_screenshot(page, tmp_path / "launch.png")

    assert captured == str(tmp_path / "launch.png")
    assert warning and "viewport evidence captured" in warning
    assert [call["full_page"] for call in page.calls] == [True, False]


@pytest.mark.asyncio
async def test_screenshot_is_optional_when_both_capture_modes_fail(tmp_path: Path):
    page = _ScreenshotPage(fail_full_page=True, fail_viewport=True)

    captured, warning = await _capture_screenshot(page, tmp_path / "launch.png")

    assert captured is None
    assert warning and warning.startswith("Screenshot unavailable:")
    assert [call["full_page"] for call in page.calls] == [True, False]


def test_persisted_web_html_redacts_typed_values_but_keeps_structure():
    html = '<input id="user" value="qa@example.test" aria-valuetext="qa@example.test"><button>Sign in</button>'
    redacted = _redact_html(html)
    assert "qa@example.test" not in redacted
    assert 'value=""' in redacted
    assert 'aria-valuetext=""' in redacted
    assert "Sign in" in redacted


@pytest.mark.parametrize("label", ["Yes", "No", "Allow while using", "No thanks", "Cancel"])
def test_web_discovery_probes_observed_prompt_choices(label):
    control = DiscoveredControl(
        control_id=label.lower().replace(" ", "-"),
        semantic_label=label,
        class_name="button",
        clickable=True,
        enabled=True,
        risk="safe",
        locators=[DiscoveryLocator(strategy="css", value=f"#{label.lower().replace(' ', '-')}", confidence=0.95)],
    )

    assert AutopilotWebService._safe_probe_control(control) is True


def test_web_discovery_does_not_treat_a_word_containing_no_as_a_prompt_choice():
    control = DiscoveredControl(
        control_id="notification",
        semantic_label="Notification preferences",
        class_name="button",
        clickable=True,
        enabled=True,
        risk="safe",
        locators=[DiscoveryLocator(strategy="css", value="#notification", confidence=0.95)],
    )

    assert AutopilotWebService._safe_probe_control(control) is False


def test_unlabelled_web_login_fields_are_promoted_before_checkpointing():
    controls = [
        DiscoveredControl(
            control_id="field-1",
            semantic_label="field1",
            class_name="input",
            input_capable=True,
            locators=[DiscoveryLocator(strategy="css", value="#field1", confidence=0.95)],
        ),
        DiscoveredControl(
            control_id="field-2",
            semantic_label="field2",
            class_name="input",
            input_capable=True,
            locators=[DiscoveryLocator(strategy="css", value="#field2", confidence=0.95)],
        ),
        DiscoveredControl(
            control_id="continue",
            semantic_label="Continue",
            class_name="button",
            clickable=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="css", value="#continue", confidence=0.95)],
        ),
    ]

    normalized = AutopilotWebService._ensure_auth_input_semantics(controls)
    inputs = [control for control in normalized if control.input_capable]
    assert [control.semantic_label for control in inputs] == ["User ID / email", "Password"]
    assert [control.input_kind for control in inputs] == ["credential", "credential"]


def test_ambiguous_generic_submit_does_not_guess_authentication():
    controls = [
        DiscoveredControl(
            control_id="field-1",
            semantic_label="field1",
            class_name="input",
            input_capable=True,
            locators=[DiscoveryLocator(strategy="css", value="#field1", confidence=0.95)],
        ),
        DiscoveredControl(
            control_id="field-2",
            semantic_label="field2",
            class_name="input",
            input_capable=True,
            locators=[DiscoveryLocator(strategy="css", value="#field2", confidence=0.95)],
        ),
        DiscoveredControl(
            control_id="submit",
            semantic_label="Submit",
            class_name="button",
            clickable=True,
            risk="blocked",
            locators=[DiscoveryLocator(strategy="css", value="#submit", confidence=0.95)],
        ),
    ]

    normalized = AutopilotWebService._ensure_auth_input_semantics(controls)
    inputs = [control for control in normalized if control.input_capable]
    assert [control.semantic_label for control in inputs] == ["field1", "field2"]
    assert [control.input_kind for control in inputs] == [None, None]
    assert AutopilotWebService._auth_submit_control(normalized) is None


def test_sign_in_preserves_named_fields_outside_username_and_password():
    locator = [DiscoveryLocator(strategy="css", value="#member", confidence=0.95)]
    controls = [
        DiscoveredControl(
            control_id="member",
            semantic_label="Member number",
            class_name="input",
            input_capable=True,
            input_kind="test_data",
            locators=locator,
        ),
        DiscoveredControl(
            control_id="sign-in",
            semantic_label="Sign in",
            class_name="button",
            clickable=True,
            locators=locator,
        ),
    ]

    field = AutopilotWebService._ensure_auth_input_semantics(controls)[0]

    assert field.semantic_label == "Member number"
    assert field.input_kind == "credential"


def test_generic_continue_does_not_promote_a_single_search_field():
    controls = [
        DiscoveredControl(
            control_id="search",
            semantic_label="Search",
            class_name="input",
            input_capable=True,
            locators=[DiscoveryLocator(strategy="css", value="#search", confidence=0.95)],
        ),
        DiscoveredControl(
            control_id="continue",
            semantic_label="Continue",
            class_name="button",
            clickable=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="css", value="#continue", confidence=0.95)],
        ),
    ]

    normalized = AutopilotWebService._ensure_auth_input_semantics(controls)
    assert normalized[0].input_kind is None
    assert normalized[0].semantic_label == "Search"


def test_public_email_form_is_not_misclassified_as_authentication():
    controls = [
        DiscoveredControl(
            control_id="newsletter-email",
            semantic_label="Email",
            class_name="input",
            input_capable=True,
            input_kind="test_data",
            locators=[DiscoveryLocator(strategy="css", value="#email", confidence=0.95)],
        ),
        DiscoveredControl(
            control_id="subscribe",
            semantic_label="Subscribe",
            class_name="button",
            clickable=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="css", value="#subscribe", confidence=0.95)],
        ),
    ]

    normalized = AutopilotWebService._ensure_auth_input_semantics(controls)

    assert AutopilotWebService._auth_submit_control(normalized) is None
    assert normalized[0].input_kind == "test_data"
    assert normalized[0].semantic_label == "Email"


def test_email_and_password_with_sign_in_are_classified_as_authentication():
    controls = [
        DiscoveredControl(
            control_id="email",
            semantic_label="Email",
            class_name="input",
            input_capable=True,
            input_kind="test_data",
            locators=[DiscoveryLocator(strategy="css", value="#email", confidence=0.95)],
        ),
        DiscoveredControl(
            control_id="password",
            semantic_label="Password",
            class_name="input",
            input_capable=True,
            input_kind="credential",
            locators=[DiscoveryLocator(strategy="css", value="#password", confidence=0.95)],
        ),
        DiscoveredControl(
            control_id="sign-in",
            semantic_label="Sign in",
            class_name="button",
            clickable=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="css", value="#sign-in", confidence=0.95)],
        ),
    ]

    normalized = AutopilotWebService._ensure_auth_input_semantics(controls)
    inputs = [control for control in normalized if control.input_capable]

    assert [control.input_kind for control in inputs] == ["credential", "credential"]
    assert AutopilotWebService._auth_submit_control(normalized).semantic_label == "Sign in"


@pytest.mark.asyncio
@pytest.mark.parametrize("target_is_challenge", [True, False])
async def test_open_observed_otp_screen_without_submitting_the_challenge(target_is_challenge, monkeypatch):
    def credential(control_id, label):
        return DiscoveredControl(
            control_id=control_id, semantic_label=label, class_name="input", input_capable=True,
            input_kind="credential", locators=[DiscoveryLocator(strategy="css", value=f"#{control_id}", confidence=0.95)],
        )

    start = "https://fixture.example/sign-in"
    challenge = "https://fixture.example/challenge"
    dashboard = "https://fixture.example/dashboard"
    sign_in = DiscoveredControl(
        control_id="sign-in", semantic_label="Sign in", class_name="button", clickable=True,
        locators=[DiscoveryLocator(strategy="css", value="#sign-in", confidence=0.95)],
    )
    initial = DiscoveredScreen(screen_id="screen-login", fingerprint="login", url=start, controls=[
        credential("email", "Email"), credential("password", "Password"), sign_in,
    ])
    verification = DiscoveredScreen(screen_id="screen-otp", fingerprint="otp", url=challenge, controls=[
        credential("code", "Verification code"),
    ])
    landing = DiscoveredScreen(screen_id="screen-dashboard", fingerprint="dashboard", url=dashboard)
    discovery = AutopilotDiscoveryResult(
        job_id="website", target_kind="web", status="partial", provider="playwright", device_name="Chromium",
        started_at="2026-12-01T00:00:00Z", finished_at="2026-12-01T00:00:01Z", duration_seconds=1,
        screens=[initial, verification, landing],
    )
    page = SimpleNamespace(url=start, goto=AsyncMock(), wait_for_load_state=AsyncMock())

    async def click_sign_in(**_):
        page.url = challenge

    locators = {selector: SimpleNamespace(fill=AsyncMock(), click=AsyncMock()) for selector in (
        "#email", "#password", "#code", "#sign-in",
    )}
    locators["#sign-in"].click.side_effect = click_sign_in
    page.locator = locators.__getitem__
    web = AutopilotWebService(Settings(), SimpleNamespace())
    monkeypatch.setattr(web, "_controls", AsyncMock(
        side_effect=lambda live: initial.controls if live.url == start else verification.controls,
    ))
    inputs = {"__auth_approved": "1", "__username": "qa@example.test", "__password": "fixture-password"}
    destination = verification if target_is_challenge else landing

    if target_is_challenge:
        await web._open_observed_case_page(
            page, start, destination.url, discovery, inputs, destination_screen=destination,
        )
        assert page.url == challenge
    else:
        with pytest.raises(ProviderLifecycleUnavailable, match="required input is missing"):
            await web._open_observed_case_page(
                page, start, destination.url, discovery, inputs, destination_screen=destination,
            )

    locators["#sign-in"].click.assert_awaited_once()
    locators["#email"].fill.assert_awaited_once_with(inputs["__username"])
    locators["#password"].fill.assert_awaited_once_with(inputs["__password"])
    locators["#code"].fill.assert_not_awaited()
    page.goto.assert_not_awaited()


@pytest.mark.asyncio
async def test_discovery_resumes_a_sibling_after_the_link_budget(tmp_path, monkeypatch):
    from app.schemas.autopilot import AutopilotAnalysis, AutopilotDiscoveryRequest
    from app.services import autopilot_web
    from app.services.autopilot import AutopilotPrototypeService
    from app.services.autopilot_ir import AutopilotIRCompiler

    homepage = "https://fixture.example/"
    links = {name: f"{homepage}{name}" for name in ("left", "right")}

    class Page:
        url = homepage

        def on(self, *_):
            pass

        async def goto(self, url, **_):
            self.url = url
            return SimpleNamespace(status=200)

        async def content(self):
            return "<html></html>"

        async def title(self):
            return self.url

    async def observed_controls(page, *_, link_targets, **_kwargs):
        if page.url != homepage:
            page_name = page.url.removeprefix(homepage)
            return [DiscoveredControl(
                control_id=f"{page_name}-heading", semantic_label=page_name.title(), class_name="h1",
                locators=[DiscoveryLocator(strategy="css", value="h1", confidence=0.95)],
            )]
        link_targets.update(links)
        return [DiscoveredControl(
            control_id=name, semantic_label=name, class_name="a", clickable=True, risk="safe",
            locators=[DiscoveryLocator(strategy="css", value=f"a#{name}", confidence=0.93)],
        ) for name in links]

    context = SimpleNamespace(route=AsyncMock(), close=AsyncMock(), new_page=AsyncMock(side_effect=Page))
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context))

    @asynccontextmanager
    async def playwright():
        yield None, browser

    prototype = SimpleNamespace(
        load_job=AsyncMock(return_value={"target_url": homepage}),
        validate_web_url=lambda url, **_: url,
        _job_dir=lambda _: tmp_path,
    )
    crawler = autopilot_web.AutopilotWebService(Settings(), prototype)
    monkeypatch.setattr(crawler, "_playwright_context", playwright)
    monkeypatch.setattr(crawler, "_controls", observed_controls)
    monkeypatch.setattr(autopilot_web, "_capture_screenshot", AsyncMock(return_value=(None, None)))

    request = AutopilotDiscoveryRequest(provider="playwright", target_kind="web", max_screens=1, max_actions=1)
    result = await crawler.discover("website", request)
    for _ in range(3):
        if not result.can_continue:
            break
        result = await crawler.discover(
            "website",
            request.model_copy(update={"continuation_token": result.exploration_cursor}),
            previous_discovery=result,
        )

    assert {screen.url for screen in result.screens} == {homepage, *links.values()}
    assert {edge.control_id for edge in result.transitions} == set(links)
    initial = AutopilotAnalysis(job_id="website", filename="website", sha256="fixture", target_kind="web")
    expanded = AutopilotPrototypeService.expand_discovered_coverage(initial, result)
    bundle = AutopilotIRCompiler().compile_bundle(expanded, result)
    page_checks = [test for test in bundle.tests if test.page_url in links.values() and test.suite == "Page-level"]
    assert len(page_checks) == 2
    assert all(test.readiness == "executable" and not any(step.action == "tap" for step in test.steps)
               for test in page_checks)
    navigation_checks = [test for test in bundle.tests if test.bucket == "functional_positive"]
    assert len(navigation_checks) == 2
    assert all(test.readiness == "executable"
               and any(step.action == "tap" and step.expected_resulting_screen_id for step in test.steps)
               for test in navigation_checks)
