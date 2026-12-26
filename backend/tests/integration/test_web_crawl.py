"""Website discovery against awkward sites, with a real Chromium."""
import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.api.routes import autopilot
from app.config import Settings
from app.database.models.autopilot_job import AutopilotJob
from app.schemas.autopilot import AutopilotDiscoveryRequest, AutopilotJobStatus
from app.services import autopilot_stop, autopilot_web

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


class Shop(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        refused = self.path == "/refused"
        self.send_response(403 if refused else 200)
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

    return run


async def test_a_page_that_hangs_does_not_stop_the_crawl(crawl, shop, monkeypatch):
    monkeypatch.setattr(autopilot_web, "_PAGE_INSPECTION_SECONDS", 3)

    result = await crawl(shop)

    assert {screen.url for screen in result.screens} >= {f"{shop}/", f"{shop}/cart", f"{shop}/about"}
    assert any("/busy stopped responding" in warning for warning in result.warnings)


async def test_the_time_limit_ends_a_hung_crawl_and_keeps_its_screens(crawl, shop, monkeypatch):
    # End two seconds in, while the page that hangs is still loading.
    monkeypatch.setattr(autopilot_web, "_DEADLINE_GRACE_SECONDS", -568)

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
