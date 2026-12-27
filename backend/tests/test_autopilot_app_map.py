"""An app map that survives an expired session, a smaller crawl and a run of one module."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import appium.webdriver
import pytest

from app.api.routes.autopilot import _app_map_for_run, _app_map_is_complete, _merge_discovery_snapshot
from app.config import Settings
from app.schemas.autopilot import AutopilotAnalysis, AutopilotDiscoveryRequest, AutopilotDiscoveryResult, DiscoveredTransition
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_discovery import AutopilotDiscoveryService
from app.services.autopilot_labels import observed_journey_label
from app.services.autopilot_suite import AutopilotSuiteService
from app.services.autopilot_ir import AutopilotIRCompiler

TABS = ("Home", "Accounts", "Cards", "Loans")


def _node(label, kind="Button", clickable=True, extra=""):
    return (
        f'<node package="com.qtx.demo" class="android.widget.{kind}" content-desc="{label}" '
        f'clickable="{str(clickable).lower()}" enabled="true" {extra}/>'
    )


def _source(*nodes):
    return f"<hierarchy>{''.join(nodes)}</hierarchy>"


def _tab_page(active):
    bar = [
        _node(f"{name} Tab {index} of 4", extra='selected="true" ' if name == active else "")
        for index, name in enumerate(TABS, start=1)
    ]
    return _source(_node(f"{active} overview", "TextView", False), *bar)


# FMon's own markup: its Login buttons are enabled but not reported as clickable.
POPUP = _source(
    _node("Session Timeout", "TextView", False),
    _node("Your session has timed out due to inactivity. Please log in again to continue.", "TextView", False),
    _node("Login", clickable=False),
)
FORM = _source(
    _node("Welcome back", "TextView", False),
    '<node package="com.qtx.demo" class="android.widget.EditText" resource-id="com.qtx.demo:id/password" '
    'hint="Password" password="true" clickable="true" enabled="true" />',
    _node("Login", clickable=False),
)
PAGES = {"popup": POPUP, "form": FORM, **{name.lower(): _tab_page(name) for name in TABS}}


def _crawl(*pages, routes=(), **changes):
    """Return the map of a crawl that saw these pages in this order."""
    screens = []
    for number, name in enumerate(pages, start=1):
        controls = AutopilotDiscoveryService.parse_controls(PAGES[name])
        screens.append({
            "screen_id": f"screen-{number:03d}", "fingerprint": name, "package_name": "com.qtx.demo",
            "activity_name": ".MainActivity", "page_label": name.title(), "journey": name.title(),
            "controls": [control.model_dump() for control in controls],
        })
    ids = {name: screens[index]["screen_id"] for index, name in enumerate(pages)}
    edges = []
    for source, label, target in routes:
        control = next(
            item for item in AutopilotDiscoveryService.parse_controls(PAGES[source]) if item.semantic_label.startswith(label)
        )
        edges.append(DiscoveredTransition(
            from_screen_id=ids[source], to_screen_id=ids[target], control_id=control.control_id,
            control_label=control.semantic_label,
        ))
    now = datetime.now(timezone.utc).isoformat()
    return AutopilotDiscoveryResult.model_validate({
        "job_id": "22222222-2222-2222-2222-222222222222", "status": "completed", "provider": "local_runner",
        "target_kind": "android", "device_name": "Phone", "started_at": now, "finished_at": now, "duration_seconds": 1,
        "screen_count": len(screens), "control_count": 1, "target_ready": True, "interactive_surface_ready": True,
        "authenticated_surface_observed": True, "screens": screens, "transitions": [edge.model_dump() for edge in edges],
        "discovery_modules": [], "transaction_journey_mapping_requested": True, **changes,
    })


def _full_map(**changes):
    return _crawl(
        "form", "home", "accounts", "cards", "loans",
        routes=[("form", "Login", "home"), ("home", "Accounts", "accounts"), ("home", "Cards", "cards"),
                ("home", "Loans", "loans")],
        **changes,
    )


def _run_request(*modules, **changes):
    return AutopilotDiscoveryRequest(
        provider="local_runner", target_kind="android", device_name="Phone", scope_modules=list(modules),
        include_transaction_journeys=True, **changes,
    )


@pytest.mark.parametrize("notice", [
    POPUP,
    _source(
        _node("Session Timeout&#10;Your session has timed out due to inactivity. Please log in again to continue.", "TextView", False),
        _node("Login"),
    ),
])
def test_an_expired_session_at_the_start_is_not_part_of_the_routes(tmp_path, monkeypatch, notice):
    monkeypatch.setitem(PAGES, "popup", notice)
    discovery = _crawl(
        "popup", "form", "accounts", "cards",
        routes=[("popup", "Login", "form"), ("form", "Login", "accounts"), ("accounts", "Cards", "cards")],
    )
    service = AutopilotPrototypeService(Settings(AUTOPILOT_STORAGE_PATH=str(tmp_path)))
    analysis = AutopilotAnalysis(job_id=discovery.job_id, filename="demo.apk", sha256="1" * 64, tests=[])

    values = {"__auth_approved": "1"} | {
        item.key: "Saved-Value" for item in AutopilotDiscoveryService.runtime_input_requests(discovery.screens)
    }
    bundle = AutopilotIRCompiler().compile_bundle(
        service.expand_discovered_coverage(analysis, discovery), discovery, input_values=values,
    )

    opened = next(test for test in bundle.tests if test.title == "Accounts \u2014 Open and inspect Accounts")
    assert opened.readiness == "executable"
    # The sign-in form is the start, so Login is needed once and never on the notice.
    assert [step.screen_id for step in opened.steps if step.action == "tap"] == ["screen-002"]
    assert not any(step.screen_id == "screen-001" for test in bundle.tests for step in test.steps)


def test_a_second_view_of_a_page_without_a_route_makes_no_cases(tmp_path):
    discovery = _full_map()
    twin = discovery.screens[2].model_copy(update={"screen_id": "screen-009", "fingerprint": "twin"})
    lost = discovery.screens[3].model_copy(update={"screen_id": "screen-010", "fingerprint": "lost", "controls": [
        control.model_copy(update={"selected": False}) for control in discovery.screens[3].controls
    ]})
    discovery = discovery.model_copy(update={"screens": [*discovery.screens, twin, lost]})
    service = AutopilotPrototypeService(Settings(AUTOPILOT_STORAGE_PATH=str(tmp_path)))
    analysis = AutopilotAnalysis(job_id=discovery.job_id, filename="demo.apk", sha256="1" * 64, tests=[])

    screens = {test.runtime_screen_id for test in service.expand_discovered_coverage(analysis, discovery).tests}

    assert "screen-003" in screens and "screen-009" not in screens
    # A page that has no route yet is still reported.
    assert "screen-010" in screens


def test_a_module_is_found_by_the_name_that_the_map_shows():
    # The map called this page Accounts because of its content, but it is open in the Home tab.
    page = _source(_node("Send Money"), _node("Home Home", "ImageView", extra='selected="true" '), _node("Cards Cards", "ImageView"))
    screen = _crawl("home").screens[0].model_copy(update={
        "controls": AutopilotDiscoveryService.parse_controls(page), "page_label": "Accounts", "journey": "Accounts",
    })
    marked = AutopilotDiscoveryService.mark_scope(_full_map().model_copy(update={"screens": [screen]}), ["Accounts"])

    assert marked.screens[0].in_requested_scope is True
    assert observed_journey_label(screen) == "Home"


def test_a_smaller_crawl_of_one_module_keeps_the_fuller_map():
    saved = _full_map()
    latest = _crawl(
        "form", "accounts", routes=[("form", "Login", "accounts")], status="partial", unvisited_edge_count=1,
        discovery_modules=["Accounts"], stop_reason="Discovery stopped with 1 controls beyond the routes it could reopen.",
    )

    kept = _merge_discovery_snapshot(saved, latest)

    assert kept.screen_count == 5
    assert [screen.page_label for screen in kept.screens if screen.in_requested_scope] == ["Accounts"]


def test_a_crawl_that_finds_a_new_module_or_finishes_replaces_the_map():
    saved = _crawl("form", "home", "cards")
    found = _crawl("form", "accounts", discovery_modules=["Accounts"], unvisited_edge_count=1)
    finished = _crawl("form", "home")

    assert _merge_discovery_snapshot(saved, found) is found
    assert _merge_discovery_snapshot(saved, finished) is finished


def test_a_run_of_mapped_modules_needs_no_new_crawl():
    request = _run_request("Accounts")
    saved = _app_map_for_run(_full_map(), request)

    assert _app_map_is_complete(saved, request)
    assert [screen.page_label for screen in saved.screens if screen.in_requested_scope] == ["Accounts"]


@pytest.mark.parametrize(("changes", "modules"), [
    ({"can_continue": True, "exploration_cursor": "next"}, ["Accounts"]),
    ({"discovery_modules": ["Cards"]}, ["Accounts"]),
    ({}, ["Rewards"]),
])
def test_a_run_adds_to_a_map_that_misses_something(changes, modules):
    request = _run_request(*modules)
    saved = _app_map_for_run(_full_map(**changes), request)

    assert saved is not None
    assert not _app_map_is_complete(saved, request)


@pytest.mark.parametrize("changes", [
    {"finished_at": (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()},
    {"last_attempt_status": "failed"},
    {"device_name": "Another phone"},
    {"full_uat_exploration": True},
])
def test_a_run_starts_over_when_the_saved_map_does_not_fit(changes):
    assert _app_map_for_run(_full_map(**changes), _run_request("Accounts")) is None


@pytest.mark.parametrize(("page", "expected"), [("accounts", "screen-003"), ("popup", "screen-006")])
def test_a_screen_keeps_its_id_in_the_next_crawl(tmp_path, monkeypatch, page, expected):
    class Driver:
        capabilities = {"appium:appPackage": "com.qtx.demo", "appium:appActivity": ".MainActivity"}
        current_package, current_activity = "com.qtx.demo", ".MainActivity"
        page_source = PAGES[page]

        def get_screenshot_as_file(self, path):
            Path(path).write_bytes(b"screen")
            return True

        def quit(self):
            return None

    monkeypatch.setattr(appium.webdriver, "Remote", lambda *args, **kwargs: Driver())
    monkeypatch.setattr("app.services.autopilot_discovery.time.sleep", lambda _seconds: None)
    prototype = type("Prototype", (), {"_job_dir": staticmethod(lambda _job_id: tmp_path)})()
    service = AutopilotDiscoveryService(Settings(AUTOPILOT_DISCOVERY_SETTLE_SECONDS=1), prototype)

    result = service._run_sync(
        "job", "https://hub.example.test", "app", AutopilotDiscoveryRequest(provider="devicefarm", observe_only=True),
        "com.qtx.demo", ".MainActivity", None, 1000, 1000, 1000, known_screens=_full_map().screens,
    )

    assert [screen.screen_id for screen in result["screens"]] == [expected]


@pytest.mark.parametrize("keyboard_closes", [True, False])
def test_a_case_taps_login_where_it_is_after_typing(tmp_path, monkeypatch, keyboard_closes):
    def form(login):
        return FORM.replace('content-desc="Login"', f'content-desc="Login" bounds="[0,{login - 50}][720,{login + 50}]"')

    monkeypatch.setitem(PAGES, "form", form(1498))
    discovery = _crawl("form", "accounts", routes=[("form", "Login", "accounts")], target_identity="com.qtx.demo")
    service = AutopilotPrototypeService(Settings(AUTOPILOT_STORAGE_PATH=str(tmp_path)))
    analysis = AutopilotAnalysis(job_id=discovery.job_id, filename="demo.apk", sha256="1" * 64, tests=[])
    values = {"__auth_approved": "1"} | {
        item.key: "Saved-Value" for item in AutopilotDiscoveryService.runtime_input_requests(discovery.screens)
    }
    bundle = AutopilotIRCompiler().compile_bundle(
        service.expand_discovered_coverage(analysis, discovery), discovery, input_values=values,
    )
    case = next(test for test in bundle.tests if test.title == "Accounts \u2014 Open and inspect Accounts")

    class Element:
        def __init__(self, driver, name):
            self.driver, self.name, self.text = driver, name, name

        def clear(self):
            pass

        def click(self):
            pass

        def send_keys(self, _value):
            self.driver.keyboard = True

        def is_enabled(self):
            return True

        is_displayed = is_enabled

        def get_attribute(self, _name):
            return None

    class Driver:
        capabilities = {"appium:appPackage": "com.qtx.demo", "appium:appActivity": ".MainActivity"}
        current_package, current_activity = "com.qtx.demo", ".MainActivity"
        keyboard = signed_in = False
        taps = []

        @property
        def page_source(self):
            return PAGES["accounts"] if self.signed_in else form(834 if self.keyboard else 1498)

        def find_element(self, _by, value):
            return Element(self, value)

        def find_elements(self, _by, value):
            return [Element(self, value)]

        def hide_keyboard(self):
            self.keyboard = self.keyboard and not keyboard_closes

        def execute_script(self, script, arguments=None):
            if script == "mobile: clickGesture":
                self.taps.append(arguments["y"])
                self.signed_in = arguments["y"] == (834 if self.keyboard else 1498)

        def get_screenshot_as_file(self, path):
            return bool(Path(path).write_bytes(b"screen"))

    clock = [0.0]
    monkeypatch.setattr("app.services.autopilot_suite.time.sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr("app.services.autopilot_suite.time.monotonic", lambda: clock[0])
    driver = Driver()
    driver.taps = []
    steps = [step for step in case.steps if step.action != "launch_app"]

    evidence = AutopilotSuiteService(Settings(), prototype=object())._execute_test(
        driver, case.model_copy(update={"steps": steps}), tmp_path, "com.qtx.demo",
        input_values=values, sensitive_input_keys=set(values), discovery=discovery,
    )

    assert driver.taps == [1498 if keyboard_closes else 834]
    assert evidence["signed_in_screen_id"] == "screen-002"
