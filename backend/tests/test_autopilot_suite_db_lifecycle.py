from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import BackgroundTasks
import pytest

from app.api.routes import autopilot
from app.api.routes.autopilot import _run_suite_without_db_connection, _run_without_db_connection
from app.config import Settings
from app.database.models.autopilot_job import AutopilotJob
from app.services.autopilot_input_store import _fernet
from app.schemas.autopilot import AutopilotDiscoveryResult, AutopilotSuiteRequest, DiscoveredScreen


@pytest.mark.asyncio
async def test_start_suite_queues_once_and_returns_before_device_execution(monkeypatch):
    record = SimpleNamespace(suite_run=None, suite_execution=None)
    db = SimpleNamespace(scalar=AsyncMock(return_value=record), commit=AsyncMock())
    background = BackgroundTasks()
    user = SimpleNamespace(id=uuid4())
    request = AutopilotSuiteRequest(run_all_eligible=True)

    monkeypatch.setattr(autopilot, "_service", lambda settings: object())
    monkeypatch.setattr(autopilot, "_require_owned_job", AsyncMock(return_value={"phase": "cases_approved"}))

    first = await autopilot.start_autopilot_suite("job", request, background, user, None, db)
    try:
        second = await autopilot.start_autopilot_suite("job", request, background, user, None, db)
        assert first.status == "queued"
        assert second.run_id == first.run_id
        assert record.suite_run["run_id"] == first.run_id
        assert len(background.tasks) == 1
        db.commit.assert_awaited_once()
    finally:
        autopilot._ACTIVE_SUITE_RUNS.discard(first.run_id)


async def test_queued_discovery_saves_sign_in_from_run_instructions(monkeypatch):
    settings = Settings(JWT_SECRET="synthetic-runtime-test-key")
    user = SimpleNamespace(id=uuid4())
    record = AutopilotJob(id=uuid4(), job_id="job", owner_id=user.id, project_id=uuid4(), surface_key="fixture")
    rows = []
    db = AsyncMock()
    db.scalar.return_value = record
    db.add = rows.append
    db.scalars.side_effect = lambda _query: SimpleNamespace(all=lambda: rows)
    service = SimpleNamespace(update_job=AsyncMock())
    monkeypatch.setattr(autopilot, "_service", lambda _: service)
    monkeypatch.setattr(autopilot, "_require_owned_job", AsyncMock(return_value={"phase": "plan_approved"}))
    background = BackgroundTasks()
    password = "FixturePasswordOnly42!"

    run = await autopilot.start_autopilot_suite(
        record.job_id,
        AutopilotSuiteRequest(
            run_instructions=f"User ID: qa@fixture.test\nPassword: {password}",
            reuse_existing_test_data=False,
            save_initial_inputs_for_reuse=False,
            discover_first=True,
        ),
        background, user, settings, db,
    )
    try:
        assert run.activity == "discovery"
        assert len(rows) == 1 and rows[0].save_for_reuse is True
        assert password.encode() in _fernet(settings).decrypt(rows[0].encrypted_value.encode())
        assert password not in str(record.setup_profile)
        assert background.tasks[0].args[-2].run_instructions is None
        db.commit.assert_awaited_once()
    finally:
        autopilot._ACTIVE_SUITE_RUNS.discard(run.run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnect, enabled_package, full_run", [
    (False, None, True), (True, None, True), (False, "com.qtx.demo", True),
    (False, "com.other.demo", True), (False, "com.qtx.demo", False),
])
async def test_queued_crawl_follows_the_cursor_and_approves_the_observed_cases(
    monkeypatch, reconnect, enabled_package, full_run,
):
    user = SimpleNamespace(id=uuid4())
    db = SimpleNamespace(get=AsyncMock(return_value=user))
    provider = "local_runner" if reconnect else "appium"
    first = AutopilotDiscoveryResult(
        job_id="job", status="partial", provider=provider, target_kind="android", device_name="test",
        started_at="2026-12-04T12:00:00Z", finished_at="2026-12-04T12:00:01Z", duration_seconds=1,
        screen_count=2, target_ready=True, interactive_surface_ready=True, can_continue=True,
        exploration_cursor="next-route",
        screens=[DiscoveredScreen(screen_id="screen-001", fingerprint="fixture", title="Fixture")],
    )
    final = first.model_copy(update={"status": "completed", "screen_count": 3, "can_continue": False})
    attempts = [first]
    expected_cursors = [None, "next-route"]
    if reconnect:
        attempts.append(first.model_copy(update={
            "local_session_interrupted": True, "exploration_cursor": "reattached-route",
        }))
        expected_cursors.append("reattached-route")
    discover = AsyncMock(side_effect=[*attempts, final])
    approve = AsyncMock()
    service = SimpleNamespace(
        load_job=AsyncMock(return_value={"phase": "cases_pending_review"}),
        load_analysis=AsyncMock(return_value=SimpleNamespace(package_name="com.qtx.demo")),
    )
    monkeypatch.setattr(autopilot, "_service", lambda _: service)
    monkeypatch.setattr(autopilot, "_safe_job_record", AsyncMock(return_value=None))
    monkeypatch.setattr(autopilot, "_discover_autopilot_target", discover)
    monkeypatch.setattr(autopilot, "approve_autopilot_cases", approve)

    settings = Settings(
        AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED=bool(enabled_package),
        AUTOPILOT_FULL_UAT_TARGET_ALLOWLIST=f"android:{enabled_package}" if enabled_package else "",
    )
    request = AutopilotSuiteRequest(
        execution_mode="functional" if full_run else "safe_navigation",
        run_all_eligible=full_run, discover_first=True, provider=provider,
    )
    execution, replay = await autopilot._discover_for_queued_suite("job", user.id, "run-id", request, settings, db)

    assert [call.args[1].continuation_token for call in discover.await_args_list] == expected_cursors
    assert all(call.kwargs["run_id"] == "run-id" for call in discover.await_args_list)
    assert execution.run_all_eligible is full_run
    expected_uat = full_run and enabled_package == "com.qtx.demo"
    assert all(call.args[1].full_uat_exploration is expected_uat for call in discover.await_args_list)
    assert all(call.args[1].confirm_isolated_uat is expected_uat for call in discover.await_args_list)
    assert replay is None
    assert approve.await_args.args[1].approve_all


@pytest.mark.asyncio
async def test_queued_crawl_keeps_a_verified_map_for_replay_after_a_timeout(monkeypatch):
    user = SimpleNamespace(id=uuid4())
    db = SimpleNamespace(get=AsyncMock(return_value=user))
    failed = AutopilotDiscoveryResult(
        job_id="job", status="failed", provider="appium", device_name="test",
        started_at="2026-12-04T12:10:00Z", finished_at="2026-12-04T12:20:00Z", duration_seconds=600,
        error="TimeoutError:",
    )
    saved = failed.model_copy(update={
        "status": "partial", "target_ready": True, "interactive_surface_ready": True,
        "screens": [DiscoveredScreen(screen_id="screen-001", fingerprint="fixture", title="Fixture")],
        "last_attempt_status": "failed", "error": None,
    })
    service = SimpleNamespace(load_job=AsyncMock(return_value={"phase": "partial"}))
    monkeypatch.setattr(autopilot, "_service", lambda _: service)
    monkeypatch.setattr(autopilot, "_safe_job_record", AsyncMock(return_value=None))
    monkeypatch.setattr(autopilot, "_record_discovery", lambda *_: saved)
    monkeypatch.setattr(autopilot, "_discover_autopilot_target", AsyncMock(return_value=failed))

    request = AutopilotSuiteRequest(run_all_eligible=True, discover_first=True, provider="appium", device_name="test")
    _, replay = await autopilot._discover_for_queued_suite("job", user.id, "run-id", request, Settings(), db)

    assert replay is not None and replay.screens == saved.screens
    assert replay.last_attempt_status is None
    assert saved.last_attempt_status == "failed"


class _SessionStub:
    def __init__(self):
        self.connection_checked_out = True
        self.rollback_calls = 0

    async def rollback(self):
        self.rollback_calls += 1
        self.connection_checked_out = False


@pytest.mark.asyncio
async def test_remote_suite_runs_only_after_request_db_transaction_is_released():
    db = _SessionStub()

    async def remote_run(job_id, *, batch_size):
        assert db.connection_checked_out is False
        assert job_id == "job-123"
        assert batch_size == 20
        return "suite-result"

    result = await _run_suite_without_db_connection(
        db,
        remote_run,
        "job-123",
        batch_size=20,
    )

    assert result == "suite-result"
    assert db.rollback_calls == 1



@pytest.mark.asyncio
async def test_runtime_discovery_releases_request_db_connection_before_remote_work():
    db = _SessionStub()

    async def remote_discovery(job_id, *, include_transaction_journeys):
        assert db.connection_checked_out is False
        assert job_id == "job-456"
        assert include_transaction_journeys is False
        return "discovery-result"

    result = await _run_without_db_connection(
        db,
        remote_discovery,
        "job-456",
        include_transaction_journeys=False,
    )

    assert result == "discovery-result"
    assert db.rollback_calls == 1
