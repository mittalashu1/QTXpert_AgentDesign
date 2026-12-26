import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from appium.webdriver.errorhandler import MobileErrorHandler
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from selenium.common.exceptions import NoSuchElementException

from app.api.middleware import RateLimitMiddleware
from app.config import Settings
from app.schemas.autopilot import AutopilotDiscoveryRequest, DiscoveredScreen
from app.services.autopilot_discovery import AutopilotDiscoveryService
from app.services import local_autopilot
from app.services.local_autopilot import LocalAndroidTarget, LocalAutopilotTransport


@pytest.mark.asyncio
async def test_android_discovery_keeps_unreachable_frontier_partial(tmp_path, monkeypatch):
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"apk")

    class Prototype:
        async def load_job(self, _job_id):
            return {"apk_path": str(apk), "filename": apk.name}

        async def load_analysis(self, _job_id):
            return SimpleNamespace(package_name="com.qtx.demo", main_activity=".MainActivity")

        def resolve_appium_url(self, _request):
            return "http://127.0.0.1:4723"

        async def _stop_device_farm_session(self, _service, _session):
            return None

    service = AutopilotDiscoveryService(Settings(), Prototype())
    monkeypatch.setattr(service, "_run_sync", lambda *args, **kwargs: {
        "screens": [DiscoveredScreen(screen_id="screen-1", fingerprint="demo")],
        "transitions": [], "actions_attempted": 1, "warnings": [],
        "target_ready": True, "interactive_surface_ready": True,
        "stop_reason": "Discovery stopped with 2 controls beyond the routes it could reopen.",
        "unvisited_edge_count": 2, "frontier_unreachable": True,
    })
    request = AutopilotDiscoveryRequest(provider="appium")

    first = await service.run("demo", request)
    assert first.status == "partial" and first.can_continue and first.exploration_cursor

    repeated = await service.run("demo", request, previous_discovery=first)
    assert repeated.status == "partial" and not repeated.can_continue
    assert repeated.unvisited_edge_count == 2


def test_runner_rpc_rate_does_not_consume_browser_quota():
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, settings=Settings(RATE_LIMIT_PER_MINUTE=2))
    runner_rpc = "/api/v1/local-runners/11111111-1111-1111-1111-111111111111/autopilot/claim"

    @app.post(runner_rpc)
    @app.get("/api/v1/history")
    async def endpoint():
        return Response(status_code=204)

    headers = {"Authorization": f"Bearer qtxrunner_{'a' * 64}"}
    with TestClient(app) as client:
        for _ in range(65):
            assert client.post(runner_rpc, headers=headers).status_code == 204
        assert client.get("/api/v1/history").status_code == 204
        assert client.post(runner_rpc).status_code == 204
        assert client.get("/api/v1/history", headers=headers).status_code == 429
        assert client.post(runner_rpc, headers=headers).status_code == 204


@pytest.mark.asyncio
async def test_paired_android_raises_an_appium_error_for_a_missing_locator(monkeypatch):
    target = LocalAndroidTarget(uuid4(), uuid4(), uuid4(), uuid4(), "qa-usb", "com.qtx.demo", "a" * 64)
    transport = LocalAutopilotTransport(Settings(), target)

    async def exchange(command, _params):
        if command == "findElement":
            return {"status": "no such element", "value": {"message": "Native control missing"}}
        return {"value": []}

    monkeypatch.setattr(transport, "_exchange", exchange)
    connection = transport.connection()
    failure = await asyncio.to_thread(connection.execute, "findElement", {})
    with pytest.raises(NoSuchElementException, match="Native control missing"):
        MobileErrorHandler().check_response(failure)
    assert await asyncio.to_thread(connection.execute, "findElements", {}) == {"value": []}


@pytest.mark.asyncio
async def test_paired_android_learns_the_build_number_before_installing(monkeypatch):
    target = LocalAndroidTarget(uuid4(), uuid4(), uuid4(), uuid4(), "qa-usb", "com.qtx.demo", "a" * 64, "380")
    transport = LocalAutopilotTransport(Settings(), target)
    sent = []
    monkeypatch.setattr(local_autopilot, "pack", lambda _settings, value: sent.append(value))
    monkeypatch.setattr(local_autopilot, "unpack", lambda _settings, _value: {"value": None})
    monkeypatch.setattr(transport, "_enqueue", AsyncMock())
    monkeypatch.setattr(transport, "_answer", AsyncMock(return_value="answer"))

    await transport._exchange("newSession", {"capabilities": {}})
    await transport._exchange("getPageSource", {})

    assert sent == [
        {"name": "newSession", "params": {"capabilities": {}, "app_version_code": "380"}},
        {"name": "getPageSource", "params": {}},
    ]


@pytest.mark.asyncio
async def test_android_relay_recovers_lost_database_responses_and_reuses_the_replied_slot(monkeypatch):
    target = LocalAndroidTarget(uuid4(), uuid4(), uuid4(), uuid4(), "qa-usb", "com.qtx.demo", "a" * 64)
    transport = LocalAutopilotTransport(Settings(), target)
    reservation = SimpleNamespace(
        session_id=transport.session_id, expires_at=local_autopilot.now() + timedelta(minutes=1),
        command_id=None, command_answer=None,
    )
    queued_ids = []

    async def commit():
        queued_ids.append(reservation.command_id)
        reservation.command_answer = "answer"
        if len(queued_ids) == 1:
            raise OSError("The connection closed after the write.")

    async def execute(_query):
        if len(queued_ids) == 1 and db.execute.await_count == 1:
            raise TimeoutError("Temporary read delay.")
        return SimpleNamespace(one_or_none=lambda: reservation)

    db = AsyncMock()
    db.__aenter__.return_value = db
    db.get.return_value = reservation
    db.commit.side_effect = commit
    db.execute.side_effect = execute
    monkeypatch.setattr(local_autopilot, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(local_autopilot, "pack", lambda settings, value: "payload")
    monkeypatch.setattr(local_autopilot, "unpack", lambda settings, value: {"value": value})

    assert await transport._exchange("clickElement", {}) == {"value": "answer"}
    assert await transport._exchange("getPageSource", {}) == {"value": "answer"}
    assert len(queued_ids) == 2 and queued_ids[0] != queued_ids[1]
    assert transport.interruption is None
