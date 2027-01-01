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

    opened = next(test for test in bundle.tests if test.test_id.startswith("QT-RUNTIME-PAGE-") and test.page_label == "Accounts")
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
    case = next(test for test in bundle.tests if test.test_id.startswith("QT-RUNTIME-PAGE-") and test.page_label == "Accounts")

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


def _view(label, clickable=False, kind="View"):
    name = f"android.view.{kind}" if kind == "View" else f"android.widget.{kind}"
    return (
        f'<node package="com.qtx.demo" class="{name}" content-desc="{label}" clickable="{str(clickable).lower()}" '
        f'enabled="true" />'
    )


# The layout of a real banking app: tiles whose captions are not clickable, a card
# with a balance, the customer's name on every tab, and tabs without a selected state.
# The tap belongs to a nameless icon. Its caption is a separate node that ignores taps.
def _tile(name, column):
    left = 20 + column * 180
    icon = (
        f'<node package="com.qtx.demo" class="android.widget.ImageView" clickable="true" enabled="true" '
        f'bounds="[{left},508][{left + 130},638]" />'
    )
    return icon, _view(name).replace(" />", f' bounds="[{left + 20},654][{left + 110},686]" />')


_TILES = "<node>" + "".join(
    part for parts in zip(_tile("Send Money", 0), _tile("Utilities", 1)) for part in parts
) + "</node>"
_BAR = "".join(_view(f"{name}&#10;{name}", True, "ImageView") for name in ("Home", "Cards", "Loans"))
_HEADER = _view("", True) + _view("Hi") + _view("", True, "ImageView") + _view("Sample Customer")
BANK = {
    "home": _source(
        _HEADER, _view("PayDay Card&#10;**** 4321&#10;Available Balance&#10;AED 1,250.00", True),
        _TILES, _view("Explore our products"), _BAR,
    ),
    "cards": _source(_HEADER, _view("Recent Transactions"), _view("Download", True), _view("Freeze card", True), _BAR),
    "loans": _source(_HEADER, _view("No active loans"), _BAR),
    "payday card": _source(_view("Card details"), _view("Card limits and usage"), _view("Statement period")),
    "send money": _source(
        _view("Choose who to pay"),
        '<node package="com.qtx.demo" class="android.widget.EditText" hint="Amount" clickable="true" enabled="true" '
        'resource-id="com.qtx.demo:id/amount" />',
        _view("Continue", True, "Button"),
    ),
    "utilities": _source(_view("Choose a provider"), _view("Electricity and water providers"), _view("Mobile providers")),
}


class _BankDriver:
    capabilities = {"appium:appPackage": "com.qtx.demo", "appium:appActivity": ".MainActivity"}
    current_package, current_activity = "com.qtx.demo", ".MainActivity"

    def __init__(self):
        self.path, self.taps, self.typed = ["home"], [], []

    @property
    def page_source(self):
        return BANK[self.path[-1]]

    def find_elements(self, _by, value):
        driver = self

        class Element:
            text = value

            def click(self):
                label = next((name for name in (
                    "Home", "Cards", "Loans", "PayDay Card", "Send Money", "Utilities", "Download", "Freeze card", "Continue",
                    "Which areas have water?",
                ) if name in value), value)
                driver.taps.append(label)
                if value in {"Send Money", "Utilities"}:
                    return
                target = label.lower()
                if target in BANK:
                    driver.path = [target] if target in {"home", "cards", "loans"} else [*driver.path, target]

            def send_keys(self, text):
                driver.typed.append(text)

            def is_enabled(self):
                return True

            is_displayed = is_enabled

            def get_attribute(self, _name):
                return None

        return [Element()]

    def find_element(self, by, value):
        return self.find_elements(by, value)[0]

    def back(self):
        self.path = self.path[:-1] or ["home"]

    def execute_script(self, *_args):
        return False

    def activate_app(self, _package):
        pass

    def get_screenshot_as_file(self, path):
        Path(path).write_bytes(b"screen")
        return True

    def quit(self):
        pass


def _bank_crawl(tmp_path, monkeypatch, **options):
    driver = _BankDriver()
    monkeypatch.setattr(appium.webdriver, "Remote", lambda *args, **kwargs: driver)
    monkeypatch.setattr("app.services.autopilot_discovery.time.sleep", lambda _seconds: None)
    prototype = type("Prototype", (), {"_job_dir": staticmethod(lambda _job_id: tmp_path)})()
    service = AutopilotDiscoveryService(Settings(AUTOPILOT_DISCOVERY_SETTLE_SECONDS=1), prototype)
    result = service._run_sync(
        "job", "https://hub.example.test", "app", AutopilotDiscoveryRequest(
            provider="devicefarm", max_actions=60, max_screens=30, include_transaction_journeys=True,
        ),
        "com.qtx.demo", ".MainActivity", None, 1000, 1000, 1000, **options,
    )
    return driver, result


def _bank_cases(tmp_path, result):
    discovery = _crawl("home").model_copy(update={
        "screens": result["screens"], "transitions": result["transitions"], "screen_count": len(result["screens"]),
    })
    service = AutopilotPrototypeService(Settings(AUTOPILOT_STORAGE_PATH=str(tmp_path)))
    tests = service._build_deterministic_tests({"platform": "android", "permissions": [
        "android.permission.INTERNET", "android.permission.CAMERA",
    ]})
    analysis = AutopilotAnalysis(job_id=discovery.job_id, filename="demo.apk", sha256="1" * 64, tests=tests)
    plan = service.expand_discovered_coverage(analysis, discovery)
    return plan.tests, AutopilotIRCompiler().compile_bundle(plan, discovery).tests


def test_a_crawl_opens_the_pages_behind_the_tabs_and_changes_nothing(tmp_path, monkeypatch):
    driver, result = _bank_crawl(tmp_path, monkeypatch)

    assert {screen.page_label for screen in result["screens"]} == {
        "Home", "Cards", "Loans", "PayDay Card", "Send Money", "Utilities",
    }
    assert not {"Download", "Freeze card", "Continue"} & set(driver.taps)
    assert driver.typed == []


def test_the_answer_to_a_question_keeps_the_name_of_its_page(tmp_path, monkeypatch):
    question = "Which areas have water?"
    monkeypatch.setitem(BANK, "utilities", _source(_view("Choose a provider"), _view(question, True)))
    monkeypatch.setitem(BANK, question.lower(), _source(
        _view(question, True), _view("Open Utilities and choose a provider"), _view("Was this helpful"), _view("Related topics"),
    ))

    _, result = _bank_crawl(tmp_path, monkeypatch)

    names = [screen.page_label for screen in result["screens"]]
    assert question not in names and names.count("Utilities") == 2


def test_the_cases_of_a_deep_page_run_and_hold_no_personal_data(tmp_path, monkeypatch):
    _, result = _bank_crawl(tmp_path, monkeypatch)
    plan, cases = _bank_cases(tmp_path, result)

    for page in ("PayDay Card", "Send Money", "Utilities"):
        opened = next(test for test in cases if test.title.startswith(f"{page} opens and shows "))
        assert opened.readiness == "executable", (page, opened.readiness_reason)
    told = "\n".join([text for test in plan for text in (test.title, test.objective, *test.expected)])
    steps = " ".join(f"{step.description} {step.target} {step.locator_value}" for test in cases for step in test.steps)
    for private in ("Sample Customer", "4321", "1,250"):
        assert private not in told + steps
    assert "Home Home" not in told and "Cards Cards" not in told
    assert not any(step.target == "Continue" and step.action == "tap" for test in cases for step in test.steps)


def test_a_mapped_app_keeps_no_case_that_can_never_run(tmp_path, monkeypatch):
    _, result = _bank_crawl(tmp_path, monkeypatch)
    cases = {test.test_id: test for test in _bank_cases(tmp_path, result)[1]}

    assert not {
        "QT-AUTO-PAGE-001", "QT-AUTO-UI-NEG-001", "QT-AUTO-REG-001", "QT-AUTO-PERF-001", "QT-AUTO-COMPAT-001",
        "QT-AUTO-NET-001", "QT-AUTO-PERM-CAMERA",
    } & set(cases)
    waiting = [test.title for test in cases.values() if test.readiness != "executable"]
    assert len(waiting) < len(cases) / 10, waiting


@pytest.mark.parametrize(("nodes", "opened"), [
    # The button of a bill is not a tile.
    ([("Total due", False), ("Payments", True)], set()),
    ([("Send Money", False), ("Pay", True), ("Utilities", False)], {"Send Money", "Utilities"}),
    ([("Delete card", True), ("Log out", True), ("Share", True), ("Block card", True)], set()),
    ([("Card settings", True), ("Statements", True)], {"Card settings", "Statements"}),
    # A few rows stand for a long list, and a row of numbers says nothing.
    ([(f"What is plan {name}?", True) for name in "ABCDE"], {"What is plan A?", "What is plan B?", "What is plan C?"}),
    ([(f"Shop {name} 12 Dec AED 5", True) for name in "ABCDEF"] + [("1234 5678", True)], {"Shop A", "Shop B", "Shop C"}),
])
def test_only_tiles_and_rows_that_open_a_page_are_tapped(nodes, opened):
    controls = AutopilotDiscoveryService.parse_controls(_source(*(_view(label, tap) for label, tap in nodes)))

    assert {control.semantic_label for control in controls if control.risk == "safe" and control.clickable} == opened


def test_a_tile_is_tapped_on_its_icon_and_a_row_on_its_container():
    row = (
        '<node class="android.view.ViewGroup" clickable="true" enabled="true"><node class="android.widget.TextView" '
        'text="{0}" enabled="true" /><node class="android.widget.TextView" text="{1}" enabled="true" /></node>'
    )
    source = _source(_TILES, row.format("Card settings", "Limits and usage"), row.format("Log out", "End this session"))
    controls = {
        control.semantic_label: control for control in AutopilotDiscoveryService.parse_controls(source)
        if control.clickable and control.risk == "safe"
    }

    assert set(controls) == {"Send Money", "Utilities", "Card settings"}
    icon = '[@class="android.widget.ImageView" and @clickable="true"]'
    assert controls["Send Money"].locators[0].value == f'//*[*[@content-desc="Send Money"]]/*{icon}[1]'
    assert controls["Utilities"].locators[0].value == f'//*[*[@content-desc="Utilities"]]/*{icon}[2]'
    assert controls["Card settings"].locators[0].value == (
        '//*[@class="android.view.ViewGroup" and @clickable="true" and .//*[@text="Card settings"]]'
    )


def test_a_page_that_can_be_tapped_as_a_whole_is_not_a_row():
    page = (
        '<node class="android.view.View" clickable="true" enabled="true"><node class="android.widget.ScrollView" '
        'scrollable="true" enabled="true"><node class="android.widget.TextView" text="Card settings" enabled="true" />'
        '</node></node>'
    )

    assert not any(
        control.risk == "safe" for control in AutopilotDiscoveryService.parse_controls(_source(page))
    )


def test_a_map_whose_captions_led_nowhere_is_looked_at_again():
    saved = _crawl("home")
    captions = [
        control.model_copy(update={"risk": "safe", "clickable": True})
        for control in AutopilotDiscoveryService.parse_controls(BANK["home"])
        if control.semantic_label in {"Send Money", "Utilities"} and control.class_name.endswith("View")
        and not control.clickable
    ]
    edges = [DiscoveredTransition(
        from_screen_id="screen-001", to_screen_id="screen-001", control_id=control.control_id,
        control_label=control.semantic_label,
    ) for control in captions]
    saved = saved.model_copy(update={
        "screens": [saved.screens[0].model_copy(update={"controls": captions})], "transitions": edges,
    })

    assert len(captions) == 2 and _app_map_for_run(saved, _run_request()).can_continue


def test_a_map_from_before_goes_on_with_the_pages_it_left_out():
    saved = _crawl("home")
    before = [control.model_copy(update={"risk": "review", "clickable": control.semantic_label.startswith("Pay")})
              for control in AutopilotDiscoveryService.parse_controls(BANK["home"])
              if control.semantic_label in {"PayDay Card", "Send Money", "Utilities"} and control.risk == "safe"]
    saved = saved.model_copy(update={"screens": [saved.screens[0].model_copy(update={"controls": before})]})

    updated = _app_map_for_run(saved, _run_request())

    assert updated.can_continue and not _app_map_is_complete(updated, _run_request())
    assert all(control.risk == "safe" and control.clickable for control in updated.screens[0].controls)


def test_an_older_plan_shows_whole_sentences():
    test = AutopilotAnalysis.model_validate({
        "job_id": "22222222-2222-2222-2222-222222222222", "filename": "demo.apk", "sha256": "1" * 64,
        "tests": [{"id": "QT-AI-001", "suite": "AI", "title": "Start", "objective": "The app starts.", "expected": list("The appl")}],
    }).tests[0]

    assert test.expected == ["The app starts."]


def test_the_tabs_and_the_questions_of_an_app_are_tested_once(tmp_path, monkeypatch):
    answer = "Which areas have water? The whole country, " + "and every island that has a harbour, " * 4
    monkeypatch.setitem(BANK, "utilities", _source(
        _view("Choose a provider"), _view(answer), *(_view(f"Which areas have {name}?", True) for name in ("gas", "water", "power")),
    ))
    _, result = _bank_crawl(tmp_path, monkeypatch)
    plan, _ = _bank_cases(tmp_path, result)

    taps = [test.title for test in plan if test.id.startswith("QT-RUNTIME-FUNC-POS-")]
    for tab in ("Home", "Cards", "Loans"):
        assert sum(title.startswith(f"\u201c{tab}") for title in taps) == 1, taps
    assert sum(title.startswith("\u201cWhich areas") for title in taps) == 1
    assert all(len(test.title) < 160 for test in plan)


@pytest.mark.parametrize(("start", "target", "expected"), [
    ("PayDay Card", "Cards", ["Back", "Cards Cards"]),
    ("Cards", "Send Money", ["Home Home", "Send Money"]),
    ("Loans", "Home", ["Home Home"]),
])
def test_a_case_walks_from_page_to_page_without_a_new_sign_in(tmp_path, monkeypatch, start, target, expected):
    _, result = _bank_crawl(tmp_path, monkeypatch)
    discovery = _crawl("home").model_copy(update={"screens": result["screens"], "transitions": result["transitions"]})
    screens = {screen.page_label: screen for screen in discovery.screens}
    _, cases = _bank_cases(tmp_path, result)
    case = next(test for test in cases if test.title.startswith(f"{target} opens and shows "))
    driver = _BankDriver()
    driver.path = ["home", start.lower()] if start == "PayDay Card" else [start.lower()]
    service = AutopilotSuiteService(Settings(), prototype=object())

    navigation = service._restore_signed_in_entry(driver, case, discovery, "com.qtx.demo")

    assert navigation is not None and [hop["control"] for hop in navigation] == expected
    assert driver.path[-1] == target.lower() and navigation[-1]["to_screen"] == screens[target].screen_id


def test_a_tap_never_lands_on_the_neighbour_of_a_tile():
    tile = next(
        control for control in AutopilotDiscoveryService.parse_controls(BANK["home"])
        if control.semantic_label == "Utilities" and control.clickable
    )

    class Driver:
        def __init__(self, bounds):
            self.bounds = bounds

        def find_elements(self, _by, _value):
            bounds = self.bounds

            class Element:
                def get_attribute(self, name):
                    return bounds if name == "bounds" else None

            return [Element()]

    find = AutopilotDiscoveryService._find_discovered_element
    by = type("By", (), {"ACCESSIBILITY_ID": "a11y", "ID": "id", "XPATH": "xpath"})
    # The page may have scrolled, so only the column has to fit.
    assert find(Driver("[200,308][330,438]"), tile, by)
    with pytest.raises(LookupError):
        find(Driver("[20,508][150,638]"), tile, by)


def test_a_map_with_unsure_tiles_opens_them_again():
    saved = _crawl("home", "cards")
    tile = next(
        control for control in AutopilotDiscoveryService.parse_controls(BANK["home"])
        if control.semantic_label == "Utilities" and control.clickable
    )
    tile = tile.model_copy(update={"locators": [
        tile.locators[0].model_copy(update={"value": '//*[@content-desc="Utilities"]/preceding-sibling::*[1]'}),
    ]})
    transfers = AutopilotDiscoveryService.parse_controls(_titled("Transfers", "Bank Transfer"))
    saved = saved.model_copy(update={
        "screens": [
            saved.screens[0].model_copy(update={"controls": [tile]}),
            saved.screens[1].model_copy(update={"controls": transfers, "page_label": "Utilities"}),
        ],
        "transitions": [DiscoveredTransition(
            from_screen_id="screen-001", to_screen_id="screen-002", control_id=tile.control_id, control_label="Utilities",
        )],
    })

    updated = _app_map_for_run(saved, _run_request())

    assert updated.can_continue and not updated.transitions and not updated.screens[0].controls
    assert updated.screens[1].page_label == "Transfers"


def _titled(title, *rows):
    texts = [(title, 60), *((row, 300 + 100 * index) for index, row in enumerate(rows)), ("End of the page", 1500)]
    return _source(*(
        _view(text).replace(" />", f' bounds="[40,{top}][680,{top + 50}]" />') for text, top in texts
    ))


def test_a_page_has_its_own_title_and_an_error_message_is_closed_and_kept(tmp_path, monkeypatch):
    monkeypatch.setitem(BANK, "send money", _titled("Transfers", "Choose who to pay", "Recent people"))
    failure = "Unable to fetch the exchange rate for the selected country. Please try again later."
    monkeypatch.setitem(BANK, "utilities", _source(_view(failure), _view("Close", True, "Button")))
    find = _BankDriver.find_elements

    def find_elements(self, by, value):
        element = find(self, by, value)[0]
        if value == "Close":
            element.click = lambda: (self.taps.append("Close"), setattr(self, "path", ["home"]))
        return [element]

    monkeypatch.setattr(_BankDriver, "find_elements", find_elements)
    driver, result = _bank_crawl(tmp_path, monkeypatch)

    screens = {screen.page_label: screen for screen in result["screens"]}
    assert "Transfers" in screens and "Send Money" not in screens
    assert "Close" in driver.taps
    assert any(failure[:60] in issue for issue in screens["Utilities"].observed_issues)


def test_a_saved_page_is_named_after_the_tab_that_it_shows():
    home = _BAR.replace('content-desc="Home&#10;Home"', 'content-desc="Home&#10;Home" selected="true"')
    saved = _crawl("home")
    saved = saved.model_copy(update={"screens": [saved.screens[0].model_copy(update={
        "page_label": "Cards", "controls": AutopilotDiscoveryService.parse_controls(_source(home)),
    })]})

    assert _app_map_for_run(saved, _run_request()).screens[0].page_label == "Home"
