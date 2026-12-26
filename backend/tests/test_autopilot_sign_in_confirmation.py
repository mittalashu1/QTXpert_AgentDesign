"""What the crawl does when an app asks a question after Login, or refuses it."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.schemas.autopilot import AutopilotDiscoveryRequest
from app.services.appium_compat import ProviderLifecycleUnavailable
from app.services.autopilot_discovery import AutopilotDiscoveryService
from app.services.autopilot_suite import AutopilotSuiteService

PACKAGE = "com.qtx.demo"


def _button(name, label):
    return (
        f'<node package="{PACKAGE}" class="android.widget.Button" resource-id="{PACKAGE}:id/{name}" '
        f'text="{label}" clickable="true" enabled="true" />'
    )


def _text(label):
    return f'<node package="{PACKAGE}" class="android.widget.TextView" text="{label}" enabled="true" />'


def _field(name, label):
    return (
        f'<node package="{PACKAGE}" class="android.widget.EditText" resource-id="{PACKAGE}:id/{name}" '
        f'hint="{label}" clickable="true" enabled="true" />'
    )


class Element:
    def __init__(self, driver, name):
        self.driver, self.name, self.id = driver, name, name

    def is_enabled(self):
        return True

    is_displayed = is_enabled

    def clear(self):
        self.driver.values[self.name] = ""

    def send_keys(self, value):
        self.driver.values[self.name] = str(value)

    def get_attribute(self, name):
        return self.driver.values.get(self.name, "") if name in {"text", "value"} else None

    def click(self):
        self.driver.tap(self.name)


class Driver:
    capabilities = {"appium:appPackage": PACKAGE, "appium:appActivity": f"{PACKAGE}.MainActivity"}

    def __init__(self, *, start, question, answers, guest_on_form=False, answers_again=None):
        self.start, self.state = start, start
        self.question, self.answers = question, answers
        self.guest_on_form = guest_on_form
        # What the answers lead to from the second Login on.
        self.answers_again = answers_again
        self.values, self.taps = {}, []

    @property
    def current_package(self):
        return "com.android.launcher3" if self.state == "launcher" else PACKAGE

    @property
    def current_activity(self):
        return "com.android.launcher3.Launcher" if self.state == "launcher" else f"{PACKAGE}.MainActivity"

    @property
    def page_source(self):
        screens = {
            "launcher": '<node package="com.android.launcher3" class="android.view.View" content-desc="All apps" />',
            "welcome": _button("entry", "Login") + _button("guest", "Explore as a Guest"),
            "form": (
                _field("user", "User ID") + _field("password", "Password") + _button("submit", "Login")
                + _button("forgot", "Forgot password") + (_button("guest", "Explore as a Guest") if self.guest_on_form else "")
            ),
            "question": _text(self.question) + "".join(_button(label.lower(), label) for label in self.answers),
            "home": _text("Portfolio value") + _button("profile", "Profile"),
            "profile": _text("Profile details"),
            "guest": _text("Guest home") + _button("about", "About"),
            "about": _text("About this app"),
        }
        return f"<hierarchy><node package=\"{PACKAGE}\" class=\"android.widget.FrameLayout\">{screens[self.state]}</node></hierarchy>"

    def tap(self, name):
        name = name.rsplit("/", 1)[-1]
        self.taps.append(name)
        if name == "submit":
            assert self.values.get(f"{PACKAGE}:id/user") and self.values.get(f"{PACKAGE}:id/password")
        if name == "submit" and self.answers_again and self.taps.count("submit") == 2:
            self.answers = self.answers_again
        self.state = {
            "entry": "form", "guest": "guest", "submit": "question", "forgot": "about",
            "profile": "profile", "about": "about", **{label.lower(): after for label, after in self.answers.items()},
        }.get(name, self.state)

    def find_element(self, _by, locator):
        return Element(self, locator)

    def hide_keyboard(self):
        return None

    def back(self):
        self.state = {"profile": "home", "about": "guest", "guest": self.start}.get(self.state, "launcher")

    def start_activity(self, *_args, **_kwargs):
        if self.state == "launcher":
            self.state = self.start

    def execute_script(self, _command, arguments):
        if arguments.get("elementId"):
            self.tap(arguments["elementId"])
        return None

    def get_window_size(self):
        return {"width": 400, "height": 800}

    def get_screenshot_as_file(self, path):
        Path(path).write_bytes(b"screen")
        return True

    def quit(self):
        return None


def _crawl(driver, tmp_path, monkeypatch, **request):
    from appium import webdriver

    monkeypatch.setattr("app.services.autopilot_discovery.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(webdriver, "Remote", lambda *_args, **_kwargs: driver)
    service = AutopilotDiscoveryService(
        SimpleNamespace(AUTOPILOT_DISCOVERY_SETTLE_SECONDS=1, AUTOPILOT_DISCOVERY_SETTLE_RETRIES=1),
        SimpleNamespace(_job_dir=lambda _job_id: tmp_path),
    )
    return service._run_sync(
        "job", "https://devicefarm.invalid/appium", "arn:app",
        AutopilotDiscoveryRequest(
            provider="devicefarm", device_name="Google Pixel 8", max_screens=12, max_actions=24,
            include_transaction_journeys=False, **request,
        ),
        PACKAGE, f"{PACKAGE}.MainActivity", None, 1000, 1000, 1000,
        {"__auth_approved": "1", "__username": "qa@example.test", "__password": "test-only-password"},
    )


def _labels(result):
    return {control.semantic_label for screen in result["screens"] for control in screen.controls}


def test_question_after_login_is_accepted_and_its_text_is_kept(tmp_path, monkeypatch):
    driver = Driver(
        start="welcome", question="qa@example.test is signed in on device 12345678. Continue here?",
        answers={"Proceed": "home", "Cancel": "form"},
    )

    result = _crawl(driver, tmp_path, monkeypatch)

    assert result["authenticated_surface_observed"] is True
    assert "cancel" not in driver.taps
    assert {"Profile", "Profile details"} <= _labels(result)
    prompt = result["runtime_prompts"][0]
    assert prompt.message == "[email] is signed in on device [number]. Continue here?"
    assert {choice.label: choice.outcome_status for choice in prompt.choices} == {"Proceed": "observed", "Cancel": "planned"}
    sign_in = next(edge for edge in result["transitions"] if edge.prompt_path)
    assert [step.choice_key for step in sign_in.prompt_path] == ["proceed"]


@pytest.mark.parametrize("question, answers", [
    ("Use your fingerprint to log in next time?", {"Yes": "form", "No": "home"}),
    ("Turn on alerts for this account?", {"Enable": "form", "Not now": "home"}),
])
def test_optional_offer_after_login_is_declined(tmp_path, monkeypatch, question, answers):
    driver = Driver(start="welcome", question=question, answers=answers)

    result = _crawl(driver, tmp_path, monkeypatch)

    assert result["authenticated_surface_observed"] is True
    assert not {"yes", "enable"} & set(driver.taps)


@pytest.mark.parametrize("start", ["welcome", "form"])
def test_failed_sign_in_is_sent_twice_at_most_and_guest_screens_are_still_explored(tmp_path, monkeypatch, start):
    # Back closes this app from its sign-in form, as the real one did.
    driver = Driver(
        start=start, question="Another session is active", answers={"Proceed": "form", "Cancel": "form"},
        guest_on_form=start == "form",
    )

    result = _crawl(driver, tmp_path, monkeypatch)

    assert result["authenticated_surface_observed"] is False
    assert driver.taps.count("submit") == 2
    assert "forgot" not in driver.taps
    assert {"Guest home", "About this app"} <= _labels(result)
    assert 'After Login the app asked: "Another session is active". Autopilot answered Proceed' in result["stop_reason"]
    assert "also after a second sign-in" in result["stop_reason"]
    form = next(screen for screen in result["screens"] if any(item.input_kind for item in screen.controls))
    assert form.screenshot_path.endswith("-after-question.png") and Path(form.screenshot_path).exists()
    note = next(item for item in result["warnings"] if 'After "Another session is active" was answered' in item)
    assert "Forgot password" in note and "qa@example.test" not in note
    assert not any(driver.values.values())


def test_sign_in_is_sent_again_when_agreeing_left_the_form_open(tmp_path, monkeypatch):
    driver = Driver(
        start="welcome", question="Another session is active", answers={"Proceed": "form", "Cancel": "form"},
        answers_again={"Proceed": "home", "Cancel": "form"},
    )

    result = _crawl(driver, tmp_path, monkeypatch)

    assert driver.taps.count("submit") == 2
    assert result["authenticated_surface_observed"] is True
    assert {"Profile", "Profile details"} <= _labels(result)


def test_sign_in_is_not_sent_again_after_a_declined_offer(tmp_path, monkeypatch):
    driver = Driver(start="welcome", question="Turn on alerts for this account?", answers={"Enable": "home", "Not now": "form"})

    result = _crawl(driver, tmp_path, monkeypatch)

    assert driver.taps.count("submit") == 1
    assert "second sign-in" not in result["stop_reason"]


@pytest.mark.parametrize("second_answer, submits", [("home", 2), ("form", 2)])
def test_a_case_signs_in_again_once_after_the_question(tmp_path, monkeypatch, second_answer, submits):
    crawled = Driver(start="form", question="Another session is active", answers={"Proceed": "home", "Cancel": "form"})
    found = _crawl(crawled, tmp_path, monkeypatch)
    discovery = SimpleNamespace(
        **{key: found[key] for key in ("screens", "transitions", "runtime_prompts")},
        full_uat_exploration=False, target_activity=None,
    )
    sign_in = next(edge for edge in discovery.transitions if edge.prompt_path)
    landing = next(screen for screen in discovery.screens if screen.screen_id == sign_in.to_screen_id)
    driver = Driver(
        start="form", question="Another session is active", answers={"Proceed": "form", "Cancel": "form"},
        answers_again={"Proceed": second_answer, "Cancel": "form"},
    )
    driver.values = {f"{PACKAGE}:id/user": "typed", f"{PACKAGE}:id/password": "typed"}
    driver.tap("submit")
    clock = iter(range(0, 100_000))
    monkeypatch.setattr("app.services.autopilot_suite.time.monotonic", lambda: next(clock) / 4)
    service = AutopilotSuiteService.__new__(AutopilotSuiteService)

    def settle():
        return service._settle_authenticated_tabs(
            driver, discovery, sign_in, driver.page_source, (), "android",
            {"id": "id", "accessibility_id": "accessibility id", "xpath": "xpath"}, landing=landing, package=PACKAGE,
            input_values={"__auth_approved": "1", "__username": "qa@example.test", "__password": "test-only-password"},
        )

    if second_answer == "home":
        assert settle()[1] == "proceed"
    else:
        with pytest.raises(ProviderLifecycleUnavailable):
            settle()
    assert driver.taps.count("submit") == submits


def test_a_case_without_a_way_past_the_failed_sign_in_says_so():
    failed = SimpleNamespace(
        authenticated_surface_observed=False,
        stop_reason='After Login the app asked: "Another session is active". Autopilot answered Proceed, '
        "and the app returned to its sign-in form.",
    )
    no_path = "No safe, observed navigation path leads from Welcome to Home. The case was not attempted."
    lead = AutopilotSuiteService._with_failed_sign_in

    error, dependency = lead(failed, no_path, None)

    assert error == dependency and error.startswith("The crawl could not sign in. After Login the app asked")
    assert error.endswith(no_path)
    assert lead(failed, "The phone was disconnected.", None) == ("The phone was disconnected.", None)
    assert lead(SimpleNamespace(authenticated_surface_observed=True, stop_reason=failed.stop_reason), no_path, None) == (no_path, None)
    assert lead(None, no_path, None) == (no_path, None)


class TwoStepDriver(Driver):
    """The user ID and the password are asked on separate screens."""

    @property
    def page_source(self):
        content = {
            "user_step": _field("user", "User ID") + _button("next", "Next"),
            "password_step": _field("password", "Password") + _button("submit", "Login"),
        }.get(self.state)
        if content is None:
            return super().page_source
        return f"<hierarchy><node package=\"{PACKAGE}\" class=\"android.widget.FrameLayout\">{content}</node></hierarchy>"

    def tap(self, name):
        super().tap(name)
        if self.taps[-1] == "next":
            self.state = "password_step"


@pytest.mark.parametrize("returns_to", ["user_step", "password_step"])
def test_a_two_step_sign_in_is_sent_twice_at_most(tmp_path, monkeypatch, returns_to):
    driver = TwoStepDriver(start="user_step", question="Another session is active", answers={"Proceed": returns_to, "Cancel": returns_to})

    result = _crawl(driver, tmp_path, monkeypatch)

    assert result["authenticated_surface_observed"] is False
    assert driver.taps.count("submit") == 2
    assert "also after a second sign-in" in result["stop_reason"]
