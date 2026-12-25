"""A written test case becomes a real browser run with a traceable report.

The site, database and browser are real. Only the model is replaced, by one
that maps the written steps to the controls it is offered.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock
from urllib.parse import parse_qs
from uuid import uuid4

import pytest

from app.api.routes import execution_plans, executions
from app.config import get_settings
from app.database.models.autopilot_input import AutopilotInputRecord
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.generation_run import RunStatus
from app.database.models.test_case import Priority, Severity, TestCase, TestCaseType
from app.llm.base import LLMResponse
from app.schemas.autopilot import (
    AutopilotDiscoveryResult, AutopilotSuiteRequest, DiscoveredScreen, QTXIRStep, QTXTestIR,
)
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_input_store import _fernet
from app.services.autopilot_web import AutopilotWebService
from app.services.upload_repository import UploadRepositoryService

ACCOUNT = {"username": "qa@example.com", "password": "Correct-Horse-1"}
SIGN_IN = """<h1>Sign in</h1>{note}<form method=post action=/login>
<label for=email>Email</label><input id=email name=email type=email>
<label for=pw>Password</label><input id=pw name=pw type=password><button>Sign in</button></form>"""
BOOKING = """<h1>Book a visit</h1>{note}<form method=post action=/book>
<label for=branch>Branch</label><select id=branch name=branch><option value="">Choose</option><option>Marina</option></select>
<label for=date>Date</label><input id=date name=date><button>Book visit</button></form>"""


class Site(BaseHTTPRequestHandler):
    """Books visits, with one defect: a date in the past is accepted."""

    def log_message(self, *_):
        pass

    def page(self, body, cookie=None):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(f"<!doctype html><title>Visits</title>{body}".encode())

    def do_GET(self):
        signed_in = "ok=1" in (self.headers.get("Cookie") or "")
        # Like most sites, a signed-in visitor cannot return to the sign-in page.
        if signed_in == (self.path == "/visits"):
            return self.page((BOOKING if signed_in else SIGN_IN).format(note=""))
        self.send_response(303)
        self.send_header("Location", "/visits" if signed_in else "/")
        self.end_headers()

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        form = {key: value[0] for key, value in parse_qs(self.rfile.read(length).decode()).items()}
        if self.path == "/login":
            if (form.get("email"), form.get("pw")) == tuple(ACCOUNT.values()):
                self.page(BOOKING.format(note=""), cookie="ok=1; Path=/")
            else:
                self.page(SIGN_IN.format(note="<p>Email or password is incorrect</p>"))
        elif not form.get("branch"):
            self.page(BOOKING.format(note="<p>Select a branch</p>"))
        else:
            self.page("<h1>Done</h1><p>Your visit is booked</p>")


class MappingModel:
    provider_name = model_name = "test"

    async def complete(self, messages, **_):
        payload = json.loads(messages[-1].content.split("INPUT JSON:\n", 1)[1])
        controls = {
            item["label"].casefold(): item for page in payload["pages"] for item in page["controls"] if item["type"] != "text"
        }
        cases = []
        for case in payload["cases"]:
            steps, inputs = [{"action": "navigate", "value": "/"}], []
            for written in case["steps"]:
                verb, name = written.split(" ", 1)
                control = next((item for label, item in controls.items() if name in label), None)
                if control is None:
                    steps = None
                    break
                step = {"action": "tap", "locator": control["locator"], "strategy": "css"}
                if verb != "Click":
                    key = "wrong_password" if verb == "Mistype" else name
                    kind = {"email": "username", "password": "password", "wrong_password": "invalid"}.get(key, "data")
                    step |= {"action": "fill", "input_key": key}
                    inputs.append({"key": key, "kind": kind, "value": (case["test_data"] or {}).get(name)})
                steps.append(step)
            if steps:
                steps.append({"action": "assert_text", "value": case["expected_result"].split("'")[1]})
            cases.append({
                "case_key": case["case_key"], "inputs": inputs, "reason": None if steps else "There is no export button.",
                "automation": {"target_kind": "web", "steps": steps} if steps else None,
            })
        return LLMResponse(content=json.dumps({"cases": cases}), model="test", provider="test")


@pytest.fixture
async def browser():
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as manager:
        try:
            instance = await manager.chromium.launch()
        except playwright.Error:
            pytest.skip("Chromium is not installed")
        yield instance
        await instance.close()


@pytest.fixture
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


async def explore(browser, site):
    """Record the controls with Autopilot's own reader, before and after sign-in."""
    settings = get_settings()
    reader = AutopilotWebService(settings, AutopilotPrototypeService(settings))
    page = await browser.new_page()
    screens = []
    await page.goto(site)
    for _ in range(2):
        controls = [item.model_dump(mode="json") for item in await reader._controls(page)]
        screens.append({"screen_id": f"screen-{len(screens)}", "url": page.url, "title": "Visits", "controls": controls})
        if len(screens) == 1:
            await page.fill("#email", ACCOUNT["username"])
            await page.fill("#pw", ACCOUNT["password"])
            await page.click("button")
    await page.close()
    return {"screens": screens}


async def test_written_cases_run_in_a_browser_and_report_the_defect(world, browser, site, monkeypatch):
    # The hosted service refuses private addresses. This site has to be local.
    monkeypatch.setattr(executions, "_validated_target", lambda value: value)
    monkeypatch.setattr(executions, "AsyncSessionLocal", world.sessions)
    monkeypatch.setattr(execution_plans, "get_llm_provider", lambda: MappingModel())
    sign_in = ["Enter email", "Enter password", "Click sign in"]
    book = ["Choose branch", "Enter date", "Click book visit"]
    written = [
        ("Book a visit", [*sign_in, *book], {"branch": "Marina", "date": "2030-01-15"}, "'Your visit is booked' is shown"),
        ("Reject a wrong password", ["Enter email", "Mistype password", "Click sign in"], None, "'Email or password is incorrect' is shown"),
        ("Reject a past date", [*sign_in, *book], {"branch": "Marina", "date": "2020-01-01"}, "'Choose a future date' is shown"),
        ("Export visits", [*sign_in, "Click export"], None, "'Export ready' is shown"),
    ]
    async with world.sessions() as db:
        design = await db.merge(world.design)
        design.status = RunStatus.COMPLETED
        job = AutopilotJob(
            job_id=str(uuid4()), owner_id=world.user.id, project_id=world.project.id, filename="site",
            target_kind="web", target_url=site, surface_key="site", discovery=await explore(browser, site),
        )
        db.add(job)
        db.add(AutopilotInputRecord(
            owner_id=world.user.id, project_id=world.project.id, job_id=job.job_id, surface_key="site",
            input_key="credential_reference", label="Sign in", category="credential", save_for_reuse=True,
            encrypted_value=_fernet(get_settings()).encrypt(json.dumps(ACCOUNT).encode()).decode(),
        ))
        db.add_all([
            TestCase(
                generation_run_id=design.id, test_case_key=f"WEB-{index}", scenario=scenario, objective=scenario,
                requirement_traceability=f"REQ-{index}", steps=steps, test_data=data, expected_result=expected,
                test_type=TestCaseType.FUNCTIONAL, priority=Priority.HIGH, severity=Severity.MAJOR,
                is_automation_candidate=True,
            )
            for index, (scenario, steps, data, expected) in enumerate(written, 1)
        ])
        await db.commit()

    async def call(method, path, **body):
        response = await world.client.request(method, f"/api/v1{path}", json=body)
        assert response.status_code < 300, response.text
        return response.json()

    plan = await call("POST", "/execution-plans/import", project_id=str(world.project.id), generation_run_id=str(design.id))
    path, target = f"/execution-plans/{plan['id']}", {"target_kind": "web", "base_url": site}
    plan = await call("POST", f"{path}/prepare-automation", **target)

    cases = {item["test_case_key"]: item for item in plan["cases"]}
    assert "no export button" in cases["WEB-4"]["blocker_reason"]
    assert "2020-01-01" not in json.dumps(cases["WEB-3"]["automation"])
    # The two cases need different dates, so the plan holds one value for each.
    keys = [
        next(step["input_key"] for step in cases[key]["automation"]["steps"] if step["locator"] == "#date")
        for key in ("WEB-1", "WEB-3")
    ]
    assert len({plan["fixture_bindings"][key]["record_id"] for key in keys}) == 2

    await call("PATCH", f"{path}/cases", cases=[
        {"id": item["id"], "selected": bool(item["automation"])} for item in plan["cases"]
    ])
    plan = await call("POST", f"{path}/preflight", **target)
    assert (plan["status"], plan["ready_cases"]) == ("ready", 3)
    # The background task has finished when the test client returns.
    run = await call("POST", f"{path}/execute", **target)
    run = await call("GET", f"/executions/{run['id']}")

    results = {item["test_case_key"]: item for item in run["results"]}
    assert list(results) == ["WEB-1", "WEB-2", "WEB-3"]
    assert [item["status"] for item in results.values()] == ["passed", "passed", "failed"], results
    assert "'Choose a future date' was not shown" in results["WEB-3"]["error_message"]
    assert results["WEB-3"]["traceability"]["requirement_ref"] == "REQ-3"
    async with world.sessions() as db:
        picture = await UploadRepositoryService.get_owned(
            db, results["WEB-3"]["evidence"]["screenshot_asset_id"], world.user.id,
        )
        assert picture.content_type == "image/png" and picture.size_bytes > 1000


async def test_steps_cannot_be_prepared_before_the_site_is_explored(world):
    async with world.sessions() as db:
        design = await db.merge(world.design)
        design.status = RunStatus.COMPLETED
        await db.commit()
    imported = await world.client.post("/api/v1/execution-plans/import", json={
        "project_id": str(world.project.id), "generation_run_id": str(world.design.id),
    })
    plan = imported.json()
    await world.client.patch(f"/api/v1/execution-plans/{plan['id']}/cases", json={
        "cases": [{"id": plan["cases"][0]["id"], "selected": True}],
    })

    refused = await world.client.post(
        f"/api/v1/execution-plans/{plan['id']}/prepare-automation",
        json={"target_kind": "web", "base_url": "https://example.com"},
    )

    assert refused.status_code == 409
    assert "Autopilot" in refused.json()["detail"]


async def test_autopilot_suite_checks_the_sign_in_page_and_the_pages_behind_it(browser, site, tmp_path, monkeypatch):
    """Checking the sign-in page must not be mistaken for a failed sign-in, which stops the suite."""
    settings = get_settings()
    prototype = AutopilotPrototypeService(settings)
    monkeypatch.setattr(prototype, "load_job", AsyncMock(return_value={"target_url": site}))
    monkeypatch.setattr(prototype, "validate_web_url", lambda url, **_: url)
    monkeypatch.setattr(prototype, "_job_dir", lambda _: tmp_path)
    service = AutopilotWebService(settings, prototype)
    monkeypatch.setattr(service, "_safe_route", lambda route: route.continue_())
    page = await browser.new_page()
    screens = []
    for path in ("/", "/visits"):
        await page.goto(site + path)
        screens.append(DiscoveredScreen(
            screen_id=f"screen-{len(screens)}", fingerprint=path, url=page.url, title="Visits",
            controls=service._ensure_auth_input_semantics(await service._controls(page)),
        ))
        if path == "/":
            await page.fill("#email", ACCOUNT["username"])
            await page.fill("#pw", ACCOUNT["password"])
            await page.click("button")
            await page.wait_for_load_state()
    await page.close()
    discovery = AutopilotDiscoveryResult(
        job_id="job", status="completed", provider="playwright", target_kind="web", device_name="Chromium",
        started_at="2026-01-01T00:00:00Z", finished_at="2026-01-01T00:00:01Z", duration_seconds=1, screens=screens,
    )

    def case(name, screen, *steps, **extra):
        return QTXTestIR(
            test_id=name, title=name, suite="Functional", priority="high", readiness="executable",
            source="deterministic", page_url=screens[screen].url, **extra,
            steps=[QTXIRStep(
                action=action, description=action, screen_id=f"screen-{screen}", locator_strategy="css",
                locator_value=locator, value=value, target=locator,
            ) for action, locator, value in steps],
        )

    secrets = {f"__{key}": value for key, value in ACCOUNT.items()}
    branch = [("fill", "#branch", "QTXpert sample"), ("assert_value", "#branch", "QTXpert sample")]
    result = await service.safe_suite("job", AutopilotSuiteRequest(target_kind="web"), [
        case("sign-in page", 0, ("assert_visible", "#email", None)),
        case("visits", 1, ("assert_visible", "#date", None)),
        case("sign-in page again", 0, ("assert_visible", "#pw", None)),
        case("branch list", 1, *branch, synthetic_data_strategy="valid_field_probe"),
        case("unknown branch", 1, *branch),
    ], {**secrets, "__auth_approved": "1"}, set(secrets), discovery=discovery)

    assert {item.test_id: (item.status, item.error) for item in result.tests} == {
        "sign-in page": ("passed", None),
        "visits": ("passed", None),
        "sign-in page again": ("passed", None),
        "branch list": ("passed", None),
        "unknown branch": ("failed", "The saved value is not an option in #branch"),
    }
    assert result.sign_in_required is False
