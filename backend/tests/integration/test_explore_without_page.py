"""Exploring goes on when the page that started it is closed, and never next to an open page."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from app.api.routes import autopilot
from app.schemas.autopilot import AutopilotDiscoveryResult
from app.services import autopilot_stop
from tests.integration.test_interrupted_runs import _add_suite


def _pass(job_id, number, last):
    return AutopilotDiscoveryResult(
        discovery_id=f"pass-{number}", job_id=job_id, status="partial", provider="playwright", device_name="chromium",
        target_kind="web", target_ready=True, duration_seconds=1, screen_count=number, control_count=number,
        safe_control_count=0, blocked_control_count=0, actions_attempted=1, stop_reason="-", screens=[], warnings=[],
        started_at="2027-01-02T10:00:00+00:00", finished_at=f"2027-01-02T10:0{number}:00+00:00",
        can_continue=number < last, exploration_cursor=f"cursor-{number}" if number < last else None,
    )


@pytest.fixture
async def site(world, monkeypatch):
    """A website that takes four passes to explore."""
    job_id, _ = await _add_suite(world, quiet_for=timedelta(hours=1))
    async with world.sessions() as db:
        record = await autopilot._safe_job_record(db, job_id, world.user.id)
        record.phase, record.suite_run = "plan_pending_review", None
        await db.commit()
    asked = []

    async def explore(_job, payload, *_, **__):
        asked.append(payload.continuation_token)
        result = _pass(job_id, len(asked), 4)
        async with world.sessions() as db:
            record = await autopilot._safe_job_record(db, job_id, world.user.id)
            record.discovery = result.model_dump(mode="json")
            await db.commit()
        return result

    monkeypatch.setattr(autopilot, "_discover_autopilot_target", explore)
    monkeypatch.setattr(autopilot, "_require_owned_job", AsyncMock(return_value={"job_id": job_id, "phase": "plan_pending_review"}))
    monkeypatch.setattr(autopilot.AutopilotPrototypeService, "load_job", AsyncMock(return_value={"job_id": job_id}))
    monkeypatch.setattr(autopilot, "_send_newest_cases_to_test_design", AsyncMock())
    for module in (autopilot, autopilot_stop):
        monkeypatch.setattr(module, "AsyncSessionLocal", world.sessions)
    monkeypatch.setattr(autopilot, "_PAGE_IS_GONE_SECONDS", 0)
    world.asked, world.path = asked, f"/api/v1/autopilot/{job_id}/discover"
    world.job_id = job_id
    return world


async def test_the_server_explores_the_rest_when_the_page_is_closed(site):
    answer = await site.client.post(site.path, json={"provider": "playwright", "finish_without_page": True})
    assert answer.status_code == 200, answer.text
    assert answer.json()["screen_count"] == 1, "The page still gets its own pass at once"
    assert site.asked == [None, "cursor-1", "cursor-2", "cursor-3"]


async def test_an_open_page_keeps_exploring_by_itself(site, monkeypatch):
    monkeypatch.setattr(autopilot, "_PAGE_IS_GONE_SECONDS", 0.5)
    first = asyncio.create_task(site.client.post(site.path, json={"provider": "playwright", "finish_without_page": True}))
    async with asyncio.timeout(10):
        while not site.asked:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    await site.client.post(site.path, json={"provider": "playwright", "continuation_token": "cursor-1"})
    await first
    assert site.asked == [None, "cursor-1"]


async def test_a_stopped_run_stays_stopped(site, monkeypatch):
    monkeypatch.setattr(autopilot, "_PAGE_IS_GONE_SECONDS", 0.5)
    first = asyncio.create_task(site.client.post(site.path, json={"provider": "playwright", "finish_without_page": True}))
    async with asyncio.timeout(10):
        while not site.asked:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    async with site.sessions() as db:
        (await autopilot._safe_job_record(db, site.job_id, site.user.id)).stop_requested = True
        await db.commit()
    await first
    assert site.asked == [None]
