"""A confirmed test shop is bought from, end to end, in a real Chromium."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.config import Settings
from app.database.models.autopilot_job import AutopilotJob
from app.schemas.autopilot import AutopilotAnalysis, AutopilotDiscoveryRequest, AutopilotSuiteRequest
from app.services import autopilot_web
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_ir import AutopilotIRCompiler
from app.services.autopilot_suite import AutopilotSuiteService
from app.services.autopilot_web_transactions import stable_confirmation
from app.services.confirmed_targets import settings_for_target

MENU = "<nav><a id=home href=/>Home</a> <a id=cartur href=/cart>Cart</a> <a id=contact href=/contact>Contact</a></nav>"
# Like many shops: a message after adding, a cart in the browser and an order form in a dialog.
PAGES = {
    "/": f"<title>Shop</title>{MENU}<a href=/item?id=1>Phone</a> <a href=/item?id=2>Laptop</a>",
    "/item": f"""<title>Item</title>{MENU}<h1>Phone</h1><a href=# onclick="add()">Add to cart</a>
<script>function add() {{ localStorage.n = 1; fetch('/').then(() => alert('Product added.')); }}</script>""",
    "/cart": f"""<title>Cart</title>{MENU}<h1>Your cart</h1><button onclick="f.hidden=!localStorage.n">Place Order</button>
<div id=f hidden><label for=name>Name</label><input id=name><label for=country>Country</label><input id=country>
<label for=card>Credit card</label><input id=card><label for=month>Month</label><input id=month>
<label for=size>Delivery</label><select id=size><option value="">Choose</option><option>Home</option></select>
<button>Close</button><button onclick="buy()">Purchase</button></div><div id=done></div>
<script>function buy() {{ if (!name_() || !card.value || !size.value) return alert('Please fill out Name and Credit card.');
f.hidden = true; done.innerHTML = '<h2>Thank you for your purchase!</h2><p>Id: ' + Math.random() + '</p>'; }}
function name_() {{ return document.getElementById('name').value; }}</script>""",
    "/contact": f"""<title>Contact</title>{MENU}<h1>Contact us</h1><label for=msg>Message</label><textarea id=msg></textarea>
<button onclick="out.textContent='The service is unavailable: error'">Send message</button><p id=out></p>""",
}


class Shop(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<!doctype html>{PAGES.get(self.path.split('?')[0], '')}".encode())


@pytest.fixture
def shop():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
async def chromium():
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as manager:
        try:
            await (await manager.chromium.launch()).close()
        except playwright.Error:
            pytest.skip("Chromium is not installed")


def service(settings, tmp_path):
    prototype = SimpleNamespace(
        load_job=AsyncMock(return_value={}), validate_web_url=lambda url, **_: url,
        _job_dir=lambda _: tmp_path, _redact_context=lambda value: value,
    )
    return autopilot_web.AutopilotWebService(settings, prototype)


def confirmed(shop):
    return Settings(
        APP_ENV="local", AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED=True,
        AUTOPILOT_FULL_UAT_TARGET_ALLOWLIST=f"web:{shop.removeprefix('http://')}",
    )


def discovery_request(shop, **options):
    return AutopilotDiscoveryRequest(
        provider="playwright", target_kind="web", target_url=shop, full_uat_exploration=True, confirm_isolated_uat=True,
        **options,
    )


class ServerLost(BaseException):
    pass


def compile_cases(discovery, full_uat=True, only_transactions=True):
    plan = AutopilotAnalysis(job_id="shop", filename="shop", sha256="x", target_kind="web")
    plan = AutopilotPrototypeService.expand_discovered_coverage(plan, discovery)
    tests = AutopilotIRCompiler().compile_bundle(plan, discovery, full_uat=full_uat).tests
    if not only_transactions:
        return tests
    return {item.title.split(": ")[-1]: item for item in tests if "Complete transaction" in item.title}


async def test_a_confirmed_shop_is_ordered_from_and_the_order_is_replayed(chromium, shop, tmp_path, monkeypatch):
    web = service(confirmed(shop), tmp_path)

    discovery = await web.discover("shop", discovery_request(shop))

    journeys = {item.title: item for item in discovery.web_journeys}
    order = journeys["Add to cart"]
    assert order.confirmation == "Thank you for your purchase!", order
    assert [step.target for step in order.steps if step.action == "tap"] == ["Add to cart", "Cart", "Place Order", "Purchase"]
    assert {step.target: step.value for step in order.steps if step.action != "tap"} == {
        "Name": "Taylor Reed", "Country": "United Arab Emirates", "Credit card": "4111111111111111", "Month": "12",
        "Delivery": "Home",
    }
    message = journeys["Send message"]
    assert message.confirmation is None and "The service is unavailable: error" in message.stopped_reason

    cases = compile_cases(discovery)
    assert cases["Add to cart"].readiness == "executable"
    assert (cases["Send message"].readiness, cases["Send message"].readiness_reason) == (
        "discovery_required", message.stopped_reason,
    )
    assert {case.readiness for case in compile_cases(discovery, full_uat=False).values()} == {"approval_required"}

    request = AutopilotSuiteRequest(provider="playwright", target_kind="web", target_url=shop, run_all_eligible=True)
    passed = await web.safe_suite("shop", request, [cases["Add to cart"]], discovery=discovery)
    assert (passed.tests[0].status, passed.tests[0].error) == ("passed", None)

    # When the server restarts, the run goes on. An order that may have been sent is not sent again.
    saves = []

    async def lose_the_server(result):
        saves.append(result)
        raise ServerLost

    with pytest.raises(ServerLost):
        await web.safe_suite("shop", request, [cases["Add to cart"]], discovery=discovery, on_results=lose_the_server)
    assert (saves[0].tests[0].status, "not sent a second time" in saves[0].tests[0].error) == ("blocked", True)
    page = next(
        item for item in compile_cases(discovery, only_transactions=False) if item.suite == "Page-level"
    )
    continued = await web.safe_suite(
        "shop", request, [cases["Add to cart"], page], discovery=discovery, earlier=saves[0],
    )
    assert [(test.test_id, test.status) for test in continued.tests] == [
        (cases["Add to cart"].test_id, "blocked"), (page.test_id, "passed"),
    ]
    assert continued.started_at == saves[0].started_at

    # A shop that breaks after discovery is reported as a failure.
    monkeypatch.setitem(PAGES, "/cart", PAGES["/cart"].replace("Thank you for your purchase!", "Sorry"))
    failed = await web.safe_suite("shop", request, [cases["Add to cart"]], discovery=discovery)
    assert failed.tests[0].status == "failed"
    assert 'did not confirm the transaction with "Thank you for your purchase!"' in failed.tests[0].error


async def test_a_case_that_hangs_or_exhausts_memory_is_blocked_and_the_next_one_runs(chromium, shop, tmp_path, monkeypatch):
    web = service(Settings(APP_ENV="local"), tmp_path)
    discovery = await web.discover("shop", AutopilotDiscoveryRequest(provider="playwright", target_kind="web", target_url=shop))
    plan = AutopilotAnalysis(job_id="shop", filename="shop", sha256="x", target_kind="web")
    plan = AutopilotPrototypeService.expand_discovered_coverage(plan, discovery)
    cases = AutopilotIRCompiler().compile_bundle(plan, discovery).tests
    contact, cart = (next(
        item for item in cases if item.suite == "Page-level" and item.page_url == f"{shop}/{page}"
    ) for page in ("contact", "cart"))
    request = AutopilotSuiteRequest(provider="playwright", target_kind="web", target_url=shop, run_all_eligible=True)
    healthy = PAGES["/contact"]
    monkeypatch.setitem(PAGES, "/contact", healthy + "<script>setTimeout(() => { while (true); }, 0)</script>")
    monkeypatch.setattr(autopilot_web, "_CASE_SECONDS", 3)

    hung, after = (await web.safe_suite("shop", request, [contact, cart], discovery=discovery)).tests

    assert (hung.status, hung.error) == ("blocked", "The page stopped responding, so this case was not checked.")
    assert after.status == "passed"

    monkeypatch.setitem(PAGES, "/contact", healthy)
    monkeypatch.setattr(autopilot_web, "memory_used_share", lambda: 0.95)
    starved = (await web.safe_suite("shop", request, [contact], discovery=discovery)).tests[0]
    assert starved.status == "blocked" and "low on memory" in starved.error


async def test_nothing_is_ordered_without_a_confirmation(chromium, shop, tmp_path):
    discovery = await service(Settings(APP_ENV="local"), tmp_path).discover("shop", discovery_request(shop))

    assert len(discovery.screens) >= 4 and discovery.web_journeys == []


async def test_the_owner_confirms_and_withdraws_one_exact_website(world):
    job_id = str(uuid4())
    async with world.sessions() as db:
        db.add(AutopilotJob(
            job_id=job_id, owner_id=world.user.id, project_id=world.project.id, filename="shop", target_kind="web",
            target_url="https://shop.example.com/start", surface_key="shop", status="analyzed",
        ))
        await db.commit()
    path = f"/api/v1/autopilot/{job_id}/test-system"

    async def allowed(identity):
        async with world.sessions() as db:
            settings = await settings_for_target(db, Settings(), world.project.id, "web", identity)
        return settings.full_uat_target_is_allowed("web", identity, identity)

    before = (await world.client.get(path)).json()
    assert (before["identity"], before["confirmed"]) == ("shop.example.com", False)
    assert (await world.client.put(path, json={"identity": "other.example.com", "confirmed": True})).status_code == 409

    for _ in range(2):
        assert (await world.client.put(path, json={"identity": "shop.example.com", "confirmed": True})).json()["confirmed"]
    assert await allowed("shop.example.com") and not await allowed("other.example.com")

    withdrawn = await world.client.put(path, json={"identity": "shop.example.com", "confirmed": False})
    assert withdrawn.json()["confirmed"] is False
    assert not await allowed("shop.example.com")


def test_only_the_repeating_part_of_a_confirmation_is_compared():
    assert stable_confirmation("Thank you! Order #48213 was placed on 26 Dec") == "Thank you! Order"
    assert stable_confirmation("Your visit is booked") == "Your visit is booked"


def test_a_confirmed_website_enables_transactions_for_its_suite():
    settings = Settings(AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED=True, AUTOPILOT_FULL_UAT_TARGET_ALLOWLIST="web:shop.example.com")
    discovery = SimpleNamespace(target_ready=True, target_identity="shop.example.com")
    request = AutopilotSuiteRequest(target_kind="web", run_all_eligible=True, include_transaction_submissions=True)
    suite = AutopilotSuiteService(settings, None)
    assert suite._verified_uat_enabled(request, discovery, "shop.example.com")
    assert not suite._verified_uat_enabled(request, discovery, "other.example.com")
    assert not suite._verified_uat_enabled(
        request.model_copy(update={"include_transaction_submissions": False}), discovery, "shop.example.com",
    )
