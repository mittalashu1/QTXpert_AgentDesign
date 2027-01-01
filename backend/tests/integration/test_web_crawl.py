"""Website discovery against awkward sites, with a real Chromium."""
import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from sqlalchemy import select, update

from app.api.routes import autopilot
from app.config import Settings
from app.database.models.autopilot_job import AutopilotJob, job_list_options, saved_analysis_sha, saved_analysis_text
from app.database.session import dump_json
from app.schemas.autopilot import (
    AutopilotAnalysis, AutopilotDiscoveryRequest, AutopilotJobStatus, AutopilotSuiteRequest, AutopilotTest,
    QTXIRStep, QTXTestIR,
)
from app.services import autopilot_stop, autopilot_web
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_ir import AutopilotIRCompiler

# Every page has a "Log in" link and a hidden sign-in dialog, like most shops.
MENU = """<nav><a id=home href=/>Home</a><a id=cart href=/cart>Cart</a><a id=login href=#>Log in</a></nav>
<div style="display:none"><input id=user name=username><input id=pw type=password><button>Log in now</button></div>"""
PAGES = {
    "/": f"<title>Shop</title>{MENU}<a id=busy href=/busy>Offers</a><a id=about href=/about>About us</a>",
    "/cart": f"<title>Shop</title>{MENU}<h1>Your cart</h1>",
    "/about": f"<title>About the shop</title>{MENU}",
    "/account": "<title>Shop</title><input id=user name=username><input id=pw type=password><button>Log in</button>",
    # The page loads, then its script never yields again.
    "/busy": f"<title>Offers</title>{MENU}<script>setTimeout(() => {{ while (true); }}, 0)</script>",
}


VISITS: list[str] = []


class Shop(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        VISITS.append(self.path)
        if self.path.startswith("/late"):
            time.sleep(1.5)
        refused = self.path == "/refused"
        missing = self.path == "/gone" or self.path.startswith("/qtxpert-missing")
        self.send_response(403 if refused else 404 if missing else 200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        body = "<title>Just a moment</title><h1>Access denied</h1>" if refused else PAGES.get(self.path, "")
        self.wfile.write(f"<!doctype html>{body}".encode())


@pytest.fixture
def shop():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
async def crawl(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as manager:
        try:
            await (await manager.chromium.launch()).close()
        except playwright.Error:
            pytest.skip("Chromium is not installed")
    prototype = SimpleNamespace(
        load_job=AsyncMock(return_value={}), validate_web_url=lambda url, **_: url,
        _job_dir=lambda _: tmp_path, _redact_context=lambda value: value,
    )
    service = autopilot_web.AutopilotWebService(Settings(APP_ENV="local", AUTOPILOT_WEB_TIMEOUT_SECONDS=5), prototype)

    async def run(url, **options):
        request = AutopilotDiscoveryRequest(provider="playwright", target_kind="web", target_url=url, **options)
        return await service.discover("shop", request)

    run.service = service
    return run


async def test_a_page_that_hangs_does_not_stop_the_crawl(crawl, shop, monkeypatch):
    monkeypatch.setattr(autopilot_web, "_PAGE_INSPECTION_SECONDS", 3)

    result = await crawl(shop)

    assert {screen.url for screen in result.screens} >= {f"{shop}/", f"{shop}/cart", f"{shop}/about"}
    assert any("/busy stopped responding" in warning for warning in result.warnings)


async def test_the_time_limit_ends_a_hung_crawl_and_keeps_its_screens(crawl, shop, monkeypatch):
    # End five seconds in, while the page that hangs is still loading.
    monkeypatch.setattr(autopilot_web, "_DEADLINE_GRACE_SECONDS", -565)

    started = time.monotonic()
    result = await crawl(shop)

    assert time.monotonic() - started < 15
    assert f"{shop}/" in {screen.url for screen in result.screens}
    assert "ended at its time limit" in result.stop_reason


async def test_stop_ends_a_hung_crawl_and_keeps_its_screens(crawl, shop, monkeypatch):
    monkeypatch.setattr(autopilot_web, "_STOP_GRACE_SECONDS", 1)
    began = time.monotonic()
    monkeypatch.setattr(autopilot_web, "stop_requested", lambda: time.monotonic() - began > 3)

    result = await crawl(shop)

    assert time.monotonic() - began < 15
    assert f"{shop}/" in {screen.url for screen in result.screens}


async def test_a_refused_visit_is_not_mapped_as_the_app(crawl, shop):
    result = await crawl(f"{shop}/refused")

    assert (result.status, result.screens, result.target_ready, result.can_continue) == ("blocked", [], False, False)
    assert "refused QTXpert's automated browser (HTTP 403)" in result.error
    message = autopilot._runtime_discovery_checkpoint_message(
        result, target_blocked=True, surface_blocked=False, pending_auth=[], pending_inputs=False, completed_message="",
    )
    assert message == result.error


async def test_pages_are_named_after_themselves_and_not_after_the_menu(crawl, shop, monkeypatch):
    monkeypatch.setitem(PAGES, "/busy", f"<title>Offers</title>{MENU}")

    names = {screen.url.removeprefix(shop): screen.page_label for screen in (await crawl(shop)).screens}
    account = (await crawl(f"{shop}/account")).screens[0]

    assert (names["/"], names["/cart"], names["/about"]) == ("Shop", "Your cart", "About the shop")
    assert account.page_label == "Authentication"


async def test_pages_that_share_the_sites_title_get_their_own_names(crawl, shop, monkeypatch):
    shared = "<title>STORE</title>"
    for path, body in {
        "/": """<a id=cart href=/cart.html>Cart</a><a id=one href="/prod.html?id=1">Phone</a>
            <a id=two href="/prod.html?id=2">Laptop</a><a id=terms href=/our-terms>Terms</a>
            <button id=open onclick="document.querySelector('.modal').style.display='block'">Log in</button>
            <div class=modal style=display:none><h5>Welcome back</h5><label for=other>Username:</label>
            <input id=loginusername><input id=loginpassword type=password><button>Log in</button></div>""",
        "/cart.html": "<h1>STORE</h1><h2>Products</h2>",
        "/prod.html?id=1": "<h1>STORE</h1><h2>Galaxy phone</h2>",
        "/prod.html?id=2": "<h1>STORE</h1>",
        "/our-terms": "<p>Terms</p>",
    }.items():
        monkeypatch.setitem(PAGES, path, shared + body)

    screens = (await crawl(shop, skip_sign_in=True)).screens

    names = {(screen.url.removeprefix(shop), screen.page_label) for screen in screens}
    assert names >= {
        ("/", "STORE"), ("/cart.html", "Products"), ("/prod.html?id=1", "Galaxy phone"),
        ("/prod.html?id=2", "Prod"), ("/our-terms", "Our terms"),
    }, names


async def test_a_sign_in_dialog_asks_for_named_fields(crawl, shop, monkeypatch):
    monkeypatch.setitem(PAGES, "/", """<title>STORE</title><label for=other>Username:</label><input id=loginusername>
        <input id=loginpassword type=password><button>Log in</button>""")

    discovery = await crawl(shop)

    assert [item.field_label for item in discovery.input_requests if item.category == "credential"] == ["Username", "Password"]


DIALOG_SHOP = """<title>STORE</title><nav><a href=/index.html>Home</a><a href="#" onclick="show('contact')">Contact</a>
    <a href="#" onclick="show('login')">Log in</a><a href=/cart>Cart</a></nav>
    <div class=modal id=contact style=display:none><h5>New message</h5><label for=mail>Contact email:</label><input id=mail>
    <button>Send message</button></div>
    <div class=modal id=login style=display:none><h5>Log in</h5><label for=who>Username:</label><input id=who>
    <label for=pw>Password:</label><input id=pw type=password><button>Log in</button></div>
    <script>const show = id => { document.getElementById(id).style.display = "block" }</script>"""


@pytest.fixture
def dialog_shop(shop, monkeypatch):
    for path in [path for path in PAGES if path != "/"]:
        monkeypatch.delitem(PAGES, path)
    products = "".join(f'<a href="/item?id={n}"><img src=/none></a><a href="/item?id={n}">Lamp {n}</a>' for n in range(1, 4))
    groups = "".join(f'<a href="#" id=group>{name}</a>' for name in ("Phones", "Laptops"))
    home = DIALOG_SHOP + groups + products
    pages = {"/": home, "/index.html": home, "/cart": DIALOG_SHOP + "<h2>Products</h2>"}
    pages |= {f"/item?id={n}": f"{DIALOG_SHOP}<h2>Lamp {n}</h2>" for n in range(1, 4)}
    for path, body in pages.items():
        monkeypatch.setitem(PAGES, path, body)
    return shop


async def test_a_login_dialog_does_not_keep_a_guest_from_the_pages(crawl, dialog_shop):
    discovery = await crawl(dialog_shop, max_actions=40, max_screens=40)

    assert [screen.page_label for screen in discovery.screens] == [
        "STORE", "New message", "Log in", "Products", "Lamp 1", "Lamp 2", "Lamp 3",
    ]
    assert [item.field_label for item in discovery.input_requests if item.category == "credential"] == ["Username", "Password"]
    assert "Authentication checkpoint" in discovery.stop_reason
    controls = {control.semantic_label: control for control in discovery.screens[0].controls}
    assert "a" not in controls
    assert controls["Laptops"].locators[0].value == 'a:has-text("Laptops")'

    openers = autopilot_web.AutopilotWebService._dialog_openers(discovery.screens, discovery.transitions)
    log_in = next(screen.screen_id for screen in discovery.screens if screen.page_label == "Log in")
    path = autopilot_web.AutopilotWebService._opening_path(openers, log_in)
    assert [control.semantic_label for _, control in path] == ["Log in"]

    guest = await crawl(dialog_shop, max_actions=40, max_screens=40, skip_sign_in=True)
    assert (len(guest.screens), guest.status) == (7, "completed")


@pytest.mark.parametrize("covers", [True, False])
async def test_only_a_dialog_that_covers_the_page_keeps_its_controls_from_being_tested(crawl, dialog_shop, monkeypatch, covers):
    # Bootstrap spreads the dialog over the whole window. A cookie banner leaves the page usable.
    place = "inset:0" if covers else "bottom:0;left:0;right:0;height:60px"
    style = f"<style>.modal {{ position: fixed; {place}; z-index: 1050; background: #0008 }}</style>"
    for path in ("/", "/index.html", "/cart"):
        monkeypatch.setitem(PAGES, path, PAGES[path] + style)

    discovery = await crawl(dialog_shop, max_actions=40, max_screens=40, skip_sign_in=True)

    page, dialog = (
        {control.semantic_label: control.risk for control in screen.controls}
        for label in ("STORE", "New message") for screen in discovery.screens if screen.page_label == label
    )
    assert page["Contact"] == page["Laptops"] == "safe"
    assert dialog["Contact"] == dialog["Laptops"] == ("review" if covers else "safe")
    assert {"Lamp 1", "Lamp 2", "Lamp 3"} <= {screen.page_label for screen in discovery.screens}


async def test_products_that_a_slow_site_loads_late_are_visited(crawl, shop, monkeypatch):
    load = "fetch('%s').then(r => r.text()).then(t => { document.getElementById('list').innerHTML = t })"
    monkeypatch.setitem(PAGES, "/", f"""<title>STORE</title><button id=laptops onclick="{load % '/late-laptops'}">Laptops tab</button>
        <div id=list></div><script>{load % '/late-phones'}</script>""")
    monkeypatch.setitem(PAGES, "/late-phones", '<a href="/item?id=1">Phone</a>')
    monkeypatch.setitem(PAGES, "/late-laptops", '<a href="/item?id=2">Laptop</a>')
    for number in (1, 2):
        monkeypatch.setitem(PAGES, f"/item?id={number}", f"<title>STORE</title><h2>Item {number}</h2>")

    names = [screen.page_label for screen in (await crawl(shop)).screens]

    assert {"Item 1", "Item 2"} <= set(names)
    assert len(names) == len(set(names)), names


async def test_a_slow_host_lookup_does_not_hold_up_the_server(crawl):
    lookups = []

    def look_up(url, **_):
        lookups.append(url)
        time.sleep(1)
        if "blocked" in url:
            raise ValueError
        return url

    crawl.service.prototype.validate_web_url = look_up
    checks = asyncio.gather(*(crawl.service._host_is_allowed(url) for url in (
        "https://shop.example/a", "https://shop.example/b", "https://blocked.example/",
    )))
    began = time.monotonic()
    await asyncio.sleep(0.01)
    assert time.monotonic() - began < 0.5
    assert await checks == [True, True, False]
    assert len(lookups) == 2


@pytest.fixture
async def run_cases(crawl, shop):
    """Check that each named page shows its menu, with a hook that runs before each page is opened."""
    discovery = await crawl(shop, max_actions=40, max_screens=40, skip_sign_in=True)

    async def run(*pages):
        return await crawl.service.safe_suite(
            "shop", AutopilotSuiteRequest(target_kind="web", target_url=shop, skip_sign_in=True), [QTXTestIR(
                test_id=page, title=page, suite="Page", priority="high", readiness="executable", source="deterministic",
                bucket="page_level", page_url=f"{shop}{page}", steps=[QTXIRStep(
                    action="assert_visible", description="menu", locator_strategy="css", locator_value="#home", target="menu",
                )],
            ) for page in pages], discovery=discovery, on_rest=run.rests.append,
        )

    run.rests = []

    return run


@pytest.mark.parametrize(("shows_on", "used", "status", "tries"), [
    (2, 0.2, "passed", 2),
    (9, 0.2, "failed", 2),
    (9, 0.85, "blocked", 2),
])
async def test_a_step_that_times_out_is_a_fault_only_when_it_happens_again(
    run_cases, shop, monkeypatch, shows_on, used, status, tries,
):
    monkeypatch.setattr(autopilot_web, "memory_used_share", lambda: used)
    monkeypatch.setitem(PAGES, "/about", MENU)
    find = autopilot_web._observed_element
    asked = []

    async def slow(page, value):
        asked.append(1)
        if len(asked) < shows_on:
            raise PlaywrightTimeoutError("Timeout 10000ms exceeded.")
        return await find(page, value)

    monkeypatch.setattr(autopilot_web, "_observed_element", slow)

    [case] = (await run_cases("/about")).tests

    assert (case.status, len(asked)) == (status, tries)
    assert ("Timeout" in (case.error or "")) == (status == "failed")


@pytest.mark.parametrize("lost", ["browser", "driver"])
async def test_a_browser_that_dies_is_started_again_and_the_case_is_retried(run_cases, shop, monkeypatch, lost):
    monkeypatch.setitem(PAGES, "/busy", MENU)
    host = autopilot_web.AutopilotWebService._playwright_context
    started = []

    class Remembered(host):
        async def __aenter__(self):
            started.append(await super().__aenter__())
            return started[-1]

    monkeypatch.setattr(autopilot_web.AutopilotWebService, "_playwright_context", Remembered)
    settle = autopilot_web._PageRequests.settle
    killed = []

    async def die_once(self, *args):
        if VISITS and VISITS[-1] == "/cart" and not killed:
            killed.append(1)
            manager, browser = started[0]
            if lost == "browser":
                await browser.close()
            else:
                manager._playwright._impl_obj._connection._transport._proc.kill()
                await asyncio.sleep(0.5)
        await settle(self, *args)

    monkeypatch.setattr(autopilot_web._PageRequests, "settle", die_once)

    result = await run_cases("/about", "/cart", "/busy")

    assert killed
    assert [(item.test_id, item.status, item.error) for item in result.tests] == [
        ("/about", "passed", None), ("/cart", "passed", None), ("/busy", "passed", None),
    ]


async def test_a_page_that_never_loads_is_not_a_failure_of_the_website(run_cases, monkeypatch):
    monkeypatch.setitem(PAGES, "/cart", f"{MENU}<script src=/late-1></script>")
    monkeypatch.setattr("time.sleep", lambda _, wait=time.sleep: wait(7))

    result = await run_cases("/cart", "/about")

    assert [(item.status, item.error) for item in result.tests] == [
        ("blocked", autopilot_web._PAGE_NOT_LOADED), ("passed", None),
    ]


async def test_a_run_without_room_pauses_and_says_so(run_cases, monkeypatch):
    monkeypatch.setattr(autopilot_web, "memory_used_share", lambda: 0.95)
    monkeypatch.setattr(autopilot_web, "_REST_SECONDS", 0)

    result = await run_cases("/", "/about", "/cart", "/account", "/refused")

    # No case is reported as checked, and none as a failure.
    assert {item.status for item in result.tests} <= {"blocked"}
    assert result.remaining_count == 5 - len(result.tests) > 0
    assert f"{result.remaining_count} of 5 cases were not checked" in result.error


async def test_a_run_short_of_memory_rests_and_then_finishes_every_case(run_cases, monkeypatch):
    rests = []

    async def rest():
        rests.append(1)

    monkeypatch.setattr(autopilot_web, "memory_used_share", lambda: 0.2 if rests else 0.95)
    monkeypatch.setattr(autopilot_web.AutopilotWebService, "_wait_for_room", staticmethod(rest))

    result = await run_cases("/", "/about", "/cart")

    assert rests == [1]
    assert run_cases.rests == [True, False]
    assert sorted((item.test_id, item.status) for item in result.tests) == [
        ("/", "passed"), ("/about", "passed"), ("/cart", "passed"),
    ]
    assert (result.error, result.remaining_count) == (None, 0)


async def test_past_runs_are_listed_without_their_documents(world):
    async with world.sessions() as db:
        job = AutopilotJob(
            job_id=str(uuid4()), owner_id=world.user.id, project_id=world.project.id, filename="shop.apk",
            analysis={"sha256": "a" * 64, "tests": [1]}, discovery={"screens": []},
        )
        db.add(job)
        await db.commit()
    async with world.sessions() as db:
        query = select(AutopilotJob).where(AutopilotJob.job_id == job.job_id)
        listed = await db.scalar(query.options(*job_list_options()))
        assert not {"analysis", "discovery"} & set(vars(listed))
        assert saved_analysis_sha(listed) == "a" * 64
        # The one job that is opened next is read completely.
        opened = await db.scalar(query)
        assert opened is listed
        assert (opened.analysis["tests"], opened.discovery) == ([1], {"screens": []})


async def test_one_unreadable_character_does_not_hide_the_past_runs(world):
    # A tested app can show a null character or half an emoji.
    odd = {"summary": "x\x00y \ud83d", "package_name": "com.shop.app", "sha256": "b" * 64}
    async with world.sessions() as db:
        jobs = [
            AutopilotJob(
                job_id=str(uuid4()), owner_id=world.user.id, project_id=world.project.id, filename="shop.apk",
                analysis=analysis,
            )
            for analysis in (odd, None, {"sha256": "c" * 64})
        ]
        db.add_all(jobs)
        await db.commit()
        ids = [job.job_id for job in jobs]
    async with world.sessions() as db:
        query = select(AutopilotJob).where(AutopilotJob.job_id.in_(ids)).options(*job_list_options())
        listed = {job.job_id: saved_analysis_sha(job) for job in await db.scalars(query)}
        assert [listed[job_id] for job_id in ids] == ["b" * 64, None, "c" * 64]
        same_app = saved_analysis_text(AutopilotJob.analysis, "package_name") == "com.shop.app"
        found = await db.scalars(select(AutopilotJob.job_id).where(AutopilotJob.job_id.in_(ids), same_app))
        assert list(found) == ids[:1]


def test_saved_json_keeps_everything_that_postgres_can_read():
    kept = {"text": 'A "quoted" \\u0000 path, \U0001f600 and \u0627'}
    assert json.loads(dump_json(kept)) == kept
    assert json.loads(dump_json({"text": "a\x00b\ud83d"})) == {"text": "a\ufffdb\ufffd"}


async def test_a_run_reports_and_saves_its_cases_and_loads_a_page_once_for_those_that_only_look(crawl, dialog_shop, monkeypatch):
    monkeypatch.setattr(autopilot_web, "_SAVE_RESULTS_SECONDS", 0)
    discovery = await crawl(dialog_shop, max_actions=40, max_screens=40, skip_sign_in=True)
    contact = next(screen for screen in discovery.screens if screen.page_label == "New message")
    cart = next(screen for screen in discovery.screens if screen.url.endswith("/cart"))

    def case(name, screen, action, locator, bucket="ui_positive"):
        return QTXTestIR(
            test_id=name, title=name, suite="UI", priority="high", readiness="executable", source="deterministic",
            bucket=bucket, page_url=screen.url, steps=[QTXIRStep(
                action=action, description=action, screen_id=screen.screen_id, locator_strategy="css",
                locator_value=locator, target=locator, value="a@b.example" if action == "fill" else None,
            )],
        )

    checked, saved = [], []

    async def save(result):
        saved.append(len(result.tests))
        return result

    VISITS.clear()
    result = await crawl.service.safe_suite(
        "shop", AutopilotSuiteRequest(target_kind="web", target_url=dialog_shop, skip_sign_in=True), [
            case("field", contact, "assert_visible", "#mail"),
            case("cart", cart, "assert_visible", "h2"),
            case("missing", contact, "assert_visible", "#nothing"),
            case("typing", contact, "fill", "#mail"),
            case("heading", contact, "assert_visible", "#contact h5"),
        ], discovery=discovery, on_case_progress=checked.append, on_results=save,
    )

    assert {item.test_id: item.status for item in result.tests} == {
        "field": "passed", "missing": "failed", "heading": "passed", "cart": "passed", "typing": "passed",
    }
    assert checked == [1, 2, 3, 4, 5]
    assert saved == [1, 2, 3, 4]
    # One visit for the three cases that look at the dialog, and one for the case that types.
    assert sum(path in {"/", "/index.html"} for path in VISITS) == 2, VISITS


@pytest.mark.parametrize("message, is_an_answer", [
    ("Product added", True), ("Thanks for the message!!", True),
    ("Error: cart is undefined", False), ("Could not save. Request failed", False),
])
def test_an_alert_after_a_click_fails_a_case_only_when_it_reports_a_fault(message, is_an_answer):
    assert autopilot_web._answers_the_user(f"{autopilot_web._ALERT_PREFIX} {message}") is is_an_answer


async def test_low_memory_restarts_the_browser_and_the_crawl_goes_on(crawl, dialog_shop, monkeypatch):
    # The memory fills up after about two seconds, until the browser is replaced.
    looks = 0
    restarts = []

    def used_share():
        nonlocal looks
        looks += 1
        return 0.95 if looks * autopilot_web._MEMORY_LOOK_SECONDS > 2 else 0.1

    monkeypatch.setattr(autopilot_web, "memory_used_share", used_share)
    restart = autopilot_web.AutopilotWebService._restart_browser

    async def counted(manager, browser):
        nonlocal looks
        looks = 0
        restarts.append(1)
        return await restart(manager, browser)

    monkeypatch.setattr(autopilot_web.AutopilotWebService, "_restart_browser", staticmethod(counted))

    discovery = await crawl(dialog_shop, max_actions=40, max_screens=40, skip_sign_in=True)

    assert restarts
    assert {"STORE", "Products", "Lamp 1", "Lamp 2", "Lamp 3"} <= {screen.page_label for screen in discovery.screens}


async def test_a_later_pass_opens_the_products_of_a_category_and_same_named_controls_are_told_apart(crawl, dialog_shop, monkeypatch):
    monkeypatch.setitem(PAGES, "/", """<title>STORE</title><div>
        <a href="#" onclick="list(1, 'Phone')">Phones</a> <a href="#" onclick="list(2, 'Laptop')">Laptops</a>
        <a href="#" onclick="list(4, 'Monitor')">Monitors</a></div>
        <nav><a href="#" id=back onclick="list(3, 'Tablet')">Previous</a></nav><button id=older>Previous</button>
        <div id=items><a href="/item?id=1"><img src=/none></a><a href="/item?id=1">Lamp 1</a></div>
        <script>const list = (id, name) => { document.getElementById("items").innerHTML =
            `<a href="/product?id=${id}">${name}</a><p>${name} offers</p>` }</script>""")
    for number, name in enumerate(("Phone", "Laptop", "Tablet", "Monitor"), 1):
        monkeypatch.setitem(PAGES, f"/product?id={number}", f"<title>STORE</title><a href=/cart>Cart</a><h2>{name} details</h2>")
    request = AutopilotDiscoveryRequest(
        provider="playwright", target_kind="web", target_url=dialog_shop, skip_sign_in=True, max_screens=4, max_actions=60,
    )

    discovery = await crawl.service.discover("shop", request)
    assert discovery.can_continue and discovery.unopened_links
    for _ in range(4):
        if not discovery.can_continue:
            break
        discovery = await crawl.service.discover("shop", request, previous_discovery=discovery)

    names = {screen.screen_id: screen.page_label for screen in discovery.screens}
    ways = {(names[edge.from_screen_id], edge.control_label, names[edge.to_screen_id]) for edge in discovery.transitions}
    assert {("Laptops", "Laptop", "Laptop details"), ("Phones", "Phone", "Phone details")} <= ways, sorted(way for way in ways if way[0] in {"STORE", "Laptops", "Phones", "Previous"})
    assert discovery.unopened_links == []

    analysis = AutopilotAnalysis(
        job_id="shop", filename="shop", platform="web", target_kind="web", target_url=dialog_shop, app_name="Shop",
        file_count=0, size_bytes=0, sha256="0" * 64, signing={}, tests=[AutopilotTest(
            id="AI", suite="Functional", title="Filter", priority="high", objective="Filter",
            steps=["Navigate to the website", "Click on 'Laptops' category in the sidebar", "Verify Laptop"], expected=["Laptop"],
        )],
    )
    analysis = AutopilotPrototypeService.expand_discovered_coverage(analysis, discovery)
    cases = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests
    runnable = [case for case in cases if case.readiness == "executable" and (case.test_id == "AI" or case.page_label == "Previous")]
    assert {"AI"} < {case.test_id for case in runnable}, [(case.title, case.readiness_reason) for case in cases]
    waiting = [(case.title, case.readiness_reason) for case in cases if "matched" in (case.readiness_reason or "") and case not in runnable]
    assert not [reason for _, reason in waiting if "No high-confidence" in reason], waiting

    result = await crawl.service.safe_suite(
        "shop", AutopilotSuiteRequest(target_kind="web", target_url=dialog_shop, skip_sign_in=True), runnable, discovery=discovery,
    )
    assert {case.status for case in result.tests} == {"passed"}, [(case.title, case.error) for case in result.tests]


async def test_a_server_without_memory_is_named_as_the_reason(crawl, shop, monkeypatch):
    monkeypatch.setattr(autopilot_web, "memory_used_share", lambda: 0.95)

    discovery = await crawl(shop)

    assert (discovery.status, discovery.screens) == ("failed", [])
    assert discovery.checkpoint_message == discovery.error == autopilot_web._NOT_OPENED_LOW_MEMORY

    earlier = discovery.model_copy(update={"screen_count": 1, "target_ready": True, "interactive_surface_ready": True, "status": "partial"})
    kept = autopilot._merge_discovery_snapshot(earlier, discovery)
    assert autopilot._discovery_is_ready_for_cases(kept)
    assert kept.checkpoint_message == autopilot_web._NOT_OPENED_LOW_MEMORY


async def test_continuing_as_a_guest_reuses_a_complete_guest_map(crawl, dialog_shop):
    discovery = await crawl(dialog_shop, max_actions=40, max_screens=40)
    request = AutopilotDiscoveryRequest(
        provider="playwright", target_kind="web", target_url=dialog_shop, skip_sign_in=True,
    )

    assert autopilot._web_map_is_ready(discovery, request)
    # A test run reuses the crawl that the person just watched. Running discovery again crawls again.
    crawled_as_guest = discovery.model_copy(update={"skip_sign_in": True})
    assert autopilot._web_map_is_ready(crawled_as_guest, request, for_cases=True)
    assert not autopilot._web_map_is_ready(crawled_as_guest, request)
    assert not autopilot._web_map_is_ready(discovery.model_copy(update={"can_continue": True}), request)
    assert not autopilot._web_map_is_ready(discovery, request.model_copy(update={"skip_sign_in": False}))
    assert not autopilot._web_map_is_ready(discovery, request.model_copy(update={"scope_modules": ["Cart"]}))


async def test_a_link_whose_name_starts_another_links_name_is_still_found(crawl, shop, monkeypatch):
    monkeypatch.setitem(PAGES, "/", "<title>Shop</title><a href=/about>Item 1</a><a href=/cart>Item 10</a>")

    discovery = await crawl(shop)

    home = next(screen for screen in discovery.screens if screen.title == "Shop" and len(screen.controls) == 2)
    assert [control.locators[0].value for control in home.controls] == ['a:text-is("Item 1")', 'a:has-text("Item 10")']


async def test_a_very_long_page_is_captured_without_rendering_all_of_it(crawl, shop, monkeypatch):
    monkeypatch.setitem(PAGES, "/", "<title>Long</title><h1>Long</h1><div style=height:20000px></div>")

    screen = (await crawl(shop)).screens[0]

    # The height is stored in bytes 20 to 24 of a PNG file.
    assert int.from_bytes(Path(screen.screenshot_path).read_bytes()[20:24], "big") < 4000


async def test_a_discovery_whose_worker_was_lost_ends_with_the_reason(world):
    job_id = str(uuid4())
    async with world.sessions() as db:
        db.add(AutopilotJob(
            job_id=job_id, owner_id=world.user.id, project_id=world.project.id, filename="shop", target_kind="web",
            target_url="https://example.com", surface_key="shop", status="analyzed", phase="exploring", stop_requested=True,
        ))
        await db.commit()

    async def read():
        activity = await world.client.get("/api/v1/autopilot/activity", params={"project_id": str(world.project.id)})
        async with world.sessions() as db:
            record = await db.scalar(select(AutopilotJob).where(AutopilotJob.job_id == job_id))
        job = {"phase": "exploring", "phase_updated_at": (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()}
        shown = AutopilotJobStatus.model_construct(phase="exploring", analysis=None, error=None)
        shown = autopilot._apply_durable_suite_phase(shown, job, record)
        return (activity.json() or {}).get("state"), shown.phase, shown.error

    assert await read() == ("stopping", "exploring", None)
    async with world.sessions() as db:
        await db.execute(update(AutopilotJob).where(AutopilotJob.job_id == job_id).values(
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=4),
        ))
        await db.commit()
    assert await read() == (None, "failed", autopilot._DISCOVERY_LOST)


@pytest.mark.parametrize("operation", ["discover", "suite/start"])
async def test_a_lost_discovery_can_be_started_again_at_once(world, monkeypatch, operation):
    job_id = str(uuid4())
    earlier = datetime.now(timezone.utc) - timedelta(minutes=20)
    async with world.sessions() as db:
        db.add(AutopilotJob(
            job_id=job_id, owner_id=world.user.id, project_id=world.project.id, filename="shop", target_kind="web",
            target_url="https://example.com", surface_key="shop", status="analyzed", phase="exploring", updated_at=earlier,
        ))
        await db.commit()
    job = {"job_id": job_id, "owner_id": str(world.user.id), "phase": "exploring", "phase_updated_at": earlier.isoformat()}
    phases = []

    class Service:
        async def update_job(self, _, **changes):
            phases.append(changes["phase"])
            job.update(changes)

    async def started(_, __, ___, ____, db, **options):
        # The checks made again by the operation itself.
        record = await autopilot._safe_job_record(db, job_id, world.user.id)
        autopilot._ensure_runtime_operation_available(job, record, "start Runtime Discovery", owning_run_id=options.get("run_id"))
        raise autopilot.HTTPException(status_code=418)

    async def queued(_, owner_id, run_id, payload, settings):
        async with world.sessions() as db:
            try:
                await started(None, None, None, None, db, run_id=run_id)
            except autopilot.HTTPException as exc:
                phases.append(exc.status_code)

    monkeypatch.setattr(autopilot, "_service", lambda _: Service())
    monkeypatch.setattr(autopilot, "_require_owned_job", AsyncMock(return_value=job))
    monkeypatch.setattr(autopilot, "_discover_autopilot_target", started)
    monkeypatch.setattr(autopilot, "_execute_queued_suite", queued)
    monkeypatch.setattr(autopilot_stop, "AsyncSessionLocal", world.sessions)

    response = await world.client.post(f"/api/v1/autopilot/{job_id}/{operation}", json={
        "provider": "playwright", "target_kind": "web", "target_url": "https://example.com",
    })

    if operation == "discover":
        assert (response.status_code, phases) == (418, ["failed"])
    else:
        assert (response.status_code, phases) == (202, ["failed", 418])


async def test_a_working_discovery_stays_alive_while_it_is_stopping(world, monkeypatch):
    job_id = str(uuid4())
    long_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    async with world.sessions() as db:
        db.add(AutopilotJob(
            job_id=job_id, owner_id=world.user.id, project_id=world.project.id, filename="shop", target_kind="web",
            surface_key="shop", status="analyzed", phase="exploring", stop_requested=True, updated_at=long_ago,
        ))
        await db.commit()
    monkeypatch.setattr(autopilot_stop, "AsyncSessionLocal", world.sessions)
    monkeypatch.setattr(autopilot_stop, "DISCOVERY_HEARTBEAT_SECONDS", 0)

    async with autopilot_stop.watch_stop_request(job_id):
        assert autopilot_stop.stop_requested()
        await asyncio.sleep(4)

    async with world.sessions() as db:
        record = await db.scalar(select(AutopilotJob).where(AutopilotJob.job_id == job_id))
    assert datetime.now(timezone.utc) - record.updated_at < timedelta(minutes=1)


MESSAGE_SHOP = """<title>STORE</title><style>.modal { position: fixed; inset: 0; z-index: 1050; background: #fff }
    .hidden-text { position: absolute; width: 1px; height: 1px; overflow: hidden }</style>
    <nav><a href=/>Home</a> <a href="#" onclick="show('contact')">Contact</a> <a href="#" onclick="show('video')">About us</a>
    <a href="#" onclick="show('join')">Sign up</a> <a href="#" onclick="done('Subscribed')">Subscribe</a></nav>
    <div class=modal id=contact style=display:none><h5>New message</h5>
    <button aria-label=Close onclick="hide()">&times;</button>
    <label for=name>Contact Email:</label><input id=mail><label for=name>Contact Name:</label><input id=name>
    <button onclick="hide()">Close</button><button onclick="done('Sent')">Send message</button></div>
    <div class=modal id=video style=display:none><h5>About us</h5>
    <div role=dialog>The video could not be loaded.</div><button onclick="hide()">Close</button></div>
    <div class=modal id=join style=display:none><h5>Sign up</h5><button onclick="done('Joined')">Join</button></div>
    <script>const show = id => { document.getElementById(id).style.display = "block" }
    const hide = () => document.querySelectorAll(".modal").forEach(item => { item.style.display = "none" })
    const done = text => fetch("/did/" + text)</script>"""


async def test_the_generated_cases_of_a_shop_with_pop_ups_can_run(crawl, shop, monkeypatch):
    for path in list(PAGES):
        monkeypatch.delitem(PAGES, path)
    monkeypatch.setitem(PAGES, "/", MESSAGE_SHOP + """<div>
        <a href="#" onclick="list('Phone')">Phones</a> <a href="#" onclick="list('Laptop')">Laptops</a>
        <a href="#" onclick="list('Monitor')">Monitors</a></div>
        <div><a href="#" onclick="done('Added')">Add to cart</a></div>
        <button id=back onclick="list('Back')">Previous</button><button id=back2 onclick="list('Back2')">Previous</button>
        <h2 id=shown>All</h2><a href=/item>Lamp</a> <a href=/gone>Old lamp</a><p style="width:700px">Wide</p>
        <script>const list = name => { document.getElementById("shown").textContent = name }</script>""")
    monkeypatch.setitem(PAGES, "/item", f"{MESSAGE_SHOP}<h2>Lamp</h2>")
    VISITS.clear()

    discovery = await crawl(shop, max_actions=60, max_screens=40, skip_sign_in=True)

    analysis = AutopilotAnalysis(
        job_id="shop", filename="shop", platform="web", target_kind="web", target_url=shop, app_name="Shop",
        file_count=0, size_bytes=0, sha256="0" * 64, signing={}, tests=AutopilotPrototypeService._build_web_tests({}),
    )
    analysis = AutopilotPrototypeService.expand_discovered_coverage(analysis, discovery)
    cases = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests
    waiting = {case.title: case.readiness_reason for case in cases if case.readiness != "executable"}
    pressed = "\u201c{}\u201d on {} works"
    for label, page in (("Subscribe", "STORE"), ("Add to cart", "STORE"), ("Send message", "New message"), ("Join", "Sign up")):
        assert "because it can change data" in waiting.pop(pressed.format(label, page), ""), (label, waiting)
    assert "has not opened Old lamp" in waiting.pop(pressed.format("Old lamp", "STORE"))
    assert not [title for title in waiting if title.endswith((" works", "accepts a valid value"))], waiting

    result = await crawl.service.safe_suite(
        "shop", AutopilotSuiteRequest(target_kind="web", target_url=shop, skip_sign_in=True),
        [case for case in cases if case.readiness == "executable"], discovery=discovery,
    )

    failed = {case.test_id: case.error for case in result.tests if case.status != "passed"}
    titles = [case.title for case in result.tests]
    assert titles.count("\u201cClose\u201d closes New message") == 2
    assert titles.count(pressed.format("Previous", "STORE")) == 2
    # Controls behind the video are tested on the page itself.
    assert not [title for title in titles if "on About us" in title and "Phones" in title]
    # The label of this field points at another field, so a screen reader cannot name it.
    unnamed = [failed.pop(key) for key in list(failed) if key.startswith("QT-RUNTIME-A11Y-")]
    assert len(unnamed) == 1 and '<input id="mail"' in unnamed[0], unnamed
    assert set(failed) == {"QT-WEB-UI-001", "QT-WEB-FUNC-POS-001"}, failed
    assert "phone width (390 px)" in failed["QT-WEB-UI-001"] and "desktop" not in failed["QT-WEB-UI-001"]
    assert f"{shop}/gone (HTTP 404)" in failed["QT-WEB-FUNC-POS-001"]
    assert not [path for path in VISITS if path.startswith("/did/")]
