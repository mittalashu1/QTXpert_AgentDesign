from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import BackgroundTasks, HTTPException
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.routes import autopilot
from app.api.routes.autopilot import _run_suite_without_db_connection, _run_without_db_connection
from app.config import Settings
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.autopilot_suite_iteration import AutopilotSuiteIteration
from app.schemas.autopilot import AutopilotDiscoveryResult, AutopilotInputRequest, AutopilotSuiteRequest, AutopilotSuiteResult, DiscoveredControl, DiscoveredScreen
from app.services.autopilot_input_store import _fernet
from app.services.autopilot_suite_history import (
    get_suite_iteration,
    latest_case_outcomes,
    list_suite_iterations,
    queued_suite_iteration,
    save_suite_iteration,
)


@pytest.mark.asyncio
async def test_start_suite_queues_once_and_returns_before_device_execution(monkeypatch):
    record = SimpleNamespace(suite_run=None, suite_execution=None)
    iterations = []
    db = SimpleNamespace(scalar=AsyncMock(return_value=record), commit=AsyncMock(), add=iterations.append)
    background = BackgroundTasks()
    user = SimpleNamespace(id=uuid4())
    request = AutopilotSuiteRequest(run_all_eligible=True)

    monkeypatch.setattr(autopilot, "_service", lambda settings: object())
    monkeypatch.setattr(autopilot, "_require_owned_job", AsyncMock(return_value={"phase": "cases_approved"}))

    request_id = uuid4()
    first = await autopilot.start_autopilot_suite(
        "job", request, background, user, None, db, x_qtxpert_run_request_id=request_id,
    )
    try:
        second = await autopilot.start_autopilot_suite("job", request, background, user, None, db)
        assert first.status == "queued"
        assert second.run_id == first.run_id
        assert second.request_id == str(request_id)
        record.suite_run = {**record.suite_run, "status": "completed"}
        recovered = await autopilot.start_autopilot_suite(
            "job", request, background, user, None, db, x_qtxpert_run_request_id=request_id,
        )
        assert recovered.run_id == first.run_id
        assert recovered.status == "completed"
        assert record.suite_run["run_id"] == first.run_id
        assert [(row.run_id, row.status) for row in iterations] == [(first.run_id, "queued")]
        assert len(background.tasks) == 1
        db.commit.assert_awaited_once()
    finally:
        autopilot._ACTIVE_SUITE_RUNS.discard(first.run_id)


@pytest.mark.asyncio
async def test_retry_updates_only_its_cases_in_the_same_analysis():
    engine = create_engine("sqlite://")
    AutopilotJob.__table__.create(engine)
    AutopilotSuiteIteration.__table__.create(engine)
    when = datetime(2026, 12, 13, tzinfo=timezone.utc)
    with Session(engine, expire_on_commit=False) as session:
        db = SimpleNamespace(add=session.add, get=AsyncMock(side_effect=session.get))
        selection = AutopilotSuiteRequest(
            provider="local_runner", device_name="Android", run_all_eligible=True, coverage_modules=["Notes"],
            include_transaction_submissions=False,
        )
        for index, (job, outcomes) in enumerate([
            ("notes", {"search": "blocked", "manifest": "failed", "new-note": "blocked"}),
            ("different-build", {"unseen": "passed"}),
            ("notes", {"search": "passed"}),
        ]):
            run_id = str(uuid4())
            stamp = when + timedelta(minutes=index)
            iteration = queued_suite_iteration(job, run_id, selection)
            iteration.started_at = stamp
            session.add(iteration)
            session.flush()
            latest = AutopilotSuiteResult(
                job_id=job, run_id=run_id, provider="local_runner", device_name="Android",
                status="partial", started_at=stamp.isoformat(), finished_at=stamp.isoformat(), duration_seconds=5,
                tests=[{"test_id": key, "title": key, "status": value} for key, value in outcomes.items()],
            )
            await save_suite_iteration(db, job, run_id, "completed", result=latest)
            assert iteration.summary["selection"]["coverage_modules"] == ["Notes"]
            assert not iteration.summary["selection"]["include_transaction_submissions"]
            session.commit()

        class AsyncRows:
            def __init__(self, rows):
                self.rows = rows

            async def __aiter__(self):
                for row in self.rows:
                    yield row

            async def close(self):
                self.rows.close()

        db.stream_scalars = AsyncMock(side_effect=lambda query: AsyncRows(session.scalars(query)))
        result = await latest_case_outcomes(
            db, latest, {"search", "manifest", "new-note", "unseen"},
        )
        assert (result.passed_count, result.failed_count, result.deferred_count, result.remaining_count) == (1, 1, 1, 1)
        assert result.status == "partial"
        assert {case.test_id: case.status for case in result.tests} == {
            "search": "passed", "manifest": "failed", "new-note": "blocked",
        }
    engine.dispose()


@pytest.mark.asyncio
async def test_stop_applies_only_to_the_active_suite_iteration():
    run_id = uuid4()
    now = datetime.now(timezone.utc)
    record = SimpleNamespace(
        job_id="job", phase="running", status="analyzed", updated_at=now, stop_requested=False,
        suite_run={"run_id": str(run_id), "status": "running", "updated_at": now.isoformat()},
    )
    db = SimpleNamespace(scalar=AsyncMock(return_value=record), commit=AsyncMock())
    user = SimpleNamespace(id=uuid4())

    with pytest.raises(HTTPException) as changed:
        await autopilot.stop_autopilot_run(record.job_id, user, db, uuid4())
    assert changed.value.status_code == 409
    assert not record.stop_requested
    db.commit.assert_not_awaited()

    stopped = await autopilot.stop_autopilot_run(record.job_id, user, db, run_id)
    assert stopped.state == "stopping" and stopped.run_id == str(run_id)
    assert record.stop_requested and autopilot._suite_run_state(record).stop_requested
    assert (await autopilot.stop_autopilot_run(record.job_id, user, db, run_id)).state == "stopping"
    db.commit.assert_awaited_once()


def test_execution_pauses_at_an_unverified_sign_in_checkpoint():
    discovery = AutopilotDiscoveryResult(
        job_id="job", provider="local_runner", status="partial", device_name="Android",
        started_at="", finished_at="", duration_seconds=1, target_ready=True, interactive_surface_ready=True,
        input_requests=[AutopilotInputRequest(
            key="email", label="Email", category="credential", reason="Sign-in observed", input_hint="username",
        )],
        authenticated_surface_observed=False,
    )
    request = AutopilotSuiteRequest(run_all_eligible=True)

    with pytest.raises(autopilot.AutopilotSignInRequired):
        autopilot._require_verified_sign_in(discovery, request)
    autopilot._require_verified_sign_in(discovery, request.model_copy(update={"skip_sign_in": True}))
    autopilot._require_verified_sign_in(discovery.model_copy(update={"authenticated_surface_observed": True}), request)
    autopilot._require_verified_sign_in(discovery.model_copy(update={"input_requests": []}), request)


@pytest.mark.asyncio
async def test_discovery_sign_in_checkpoint_never_starts_the_queued_cases(monkeypatch):
    run_id = str(uuid4())
    owner_id = uuid4()
    evidence = AutopilotDiscoveryResult(
        job_id="job", provider="local_runner", status="partial", device_name="Android",
        started_at="", finished_at="", duration_seconds=1, checkpoint_message="The test account needs an updated sign-in.",
    )
    record = SimpleNamespace(
        suite_run={"run_id": run_id, "status": "queued", "updated_at": datetime.now(timezone.utc).isoformat()},
        stop_requested=False, suite_execution=None,
    )
    db = SimpleNamespace(scalar=AsyncMock(return_value=record), commit=AsyncMock())

    @asynccontextmanager
    async def session():
        yield db

    execute_cases = AsyncMock()
    save_iteration = AsyncMock()
    monkeypatch.setattr(autopilot, "AsyncSessionLocal", session)
    monkeypatch.setattr(autopilot, "_safe_job_record", AsyncMock(return_value=record))
    monkeypatch.setattr(autopilot, "_discover_for_queued_suite", AsyncMock(side_effect=autopilot.AutopilotSignInRequired(evidence)))
    monkeypatch.setattr(autopilot, "_execute_autopilot_suite", execute_cases)
    monkeypatch.setattr(autopilot, "save_suite_iteration", save_iteration)

    await autopilot._run_queued_suite("job", owner_id, run_id, AutopilotSuiteRequest(discover_first=True), None)

    execute_cases.assert_not_awaited()
    assert record.suite_run["status"] == "waiting_for_input"
    assert record.suite_run["error"] == evidence.checkpoint_message
    assert save_iteration.await_args.args[3] == "waiting_for_input"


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
        saved_inputs = [row for row in rows if isinstance(row, autopilot.AutopilotInputRecord)]
        iterations = [row for row in rows if isinstance(row, AutopilotSuiteIteration)]
        assert len(saved_inputs) == 1 and saved_inputs[0].save_for_reuse is True
        assert len(iterations) == 1 and iterations[0].run_id == run.run_id
        assert password.encode() in _fernet(settings).decrypt(saved_inputs[0].encrypted_value.encode())
        assert password not in str(iterations[0].summary)
        assert password not in str(record.setup_profile)
        assert background.tasks[0].args[-2].run_instructions is None
        db.commit.assert_awaited_once()
    finally:
        autopilot._ACTIVE_SUITE_RUNS.discard(run.run_id)


@pytest.mark.asyncio
async def test_suite_iterations_keep_case_outcomes_and_evidence_across_report_versions():
    engine = create_engine("sqlite://")
    AutopilotJob.__table__.create(engine)
    AutopilotSuiteIteration.__table__.create(engine)
    owner, project = uuid4(), uuid4()
    when = datetime(2026, 12, 13, tzinfo=timezone.utc)
    with Session(engine, expire_on_commit=False) as session:
        db = SimpleNamespace(
            add=session.add, get=AsyncMock(side_effect=session.get),
            scalar=AsyncMock(side_effect=session.scalar), execute=AsyncMock(side_effect=session.execute),
        )
        build = AutopilotJob(job_id="build", owner_id=owner, project_id=project, surface_key="same", filename="uat.apk")
        rerun = AutopilotJob(job_id="rerun", owner_id=owner, project_id=project, surface_key="same", filename="uat.apk")
        other = AutopilotJob(
            job_id="other", owner_id=owner, project_id=uuid4(), surface_key="same", filename="uat.apk",
        )
        other_owner = AutopilotJob(
            job_id="other-owner", owner_id=uuid4(), project_id=project, surface_key="same", filename="uat.apk",
        )
        session.add_all([build, rerun, other, other_owner])
        session.commit()
        recorded = []
        for index, (job, test_id, outcome) in enumerate([
            (build, "bill-payment", "failed"),
            (build, "bill-payment", "blocked"),
            (rerun, "bill-payment", "passed"),
            (rerun, "account-view", "passed"),
            (other, "bill-payment", "passed"),
            (other_owner, "bill-payment", "passed"),
        ]):
            run_id = str(uuid4())
            stamp = when + timedelta(minutes=index)
            iteration = queued_suite_iteration(job.job_id, run_id, AutopilotSuiteRequest(provider="appium"))
            iteration.started_at = stamp
            session.add(iteration)
            session.flush()
            asset_id = str(uuid4())
            result = AutopilotSuiteResult(
                job_id=job.job_id, run_id=run_id, provider="appium", device_name="Test phone",
                status=outcome, started_at=stamp.isoformat(), finished_at=stamp.isoformat(), duration_seconds=0,
                selected_count=1, executed_count=1, tests=[{
                    "test_id": test_id, "title": "Bill Payments", "status": outcome,
                    "evidence": {"evidence_assets": [{"asset_id": asset_id, "kind": "screenshot"}]},
                }],
            )
            await save_suite_iteration(db, job.job_id, run_id, "completed", result=result)
            recorded.append((result, asset_id))
            session.commit()

        first, first_asset = recorded[0]
        await save_suite_iteration(
            db, build.job_id, first.run_id, "running",
            result=first.model_copy(update={"status": "partial", "tests": []}),
        )
        history = await list_suite_iterations(db, rerun, limit=20, offset=0, case_id="bill-payment")

        assert history.total == 4
        assert [item.iteration for item in history.iterations] == [4, 3, 2, 1]
        assert [item.case_result.status if item.case_result else None for item in history.iterations] == [
            None, "passed", "blocked", "failed",
        ]
        assert history.iterations[-1].case_result.evidence["evidence_assets"][0]["asset_id"] == first_asset
        detail = await get_suite_iteration(db, rerun, first.run_id)
        assert detail.status == "completed"
        assert detail.result["tests"][0]["status"] == "failed"
        assert await get_suite_iteration(db, rerun, recorded[-1][0].run_id) is None
        assert await get_suite_iteration(db, rerun, recorded[-2][0].run_id) is None
        later_page = await list_suite_iterations(db, rerun, limit=2, offset=2)
        assert later_page.total == 4
        assert [item.iteration for item in later_page.iterations] == [2, 1]
    engine.dispose()


@pytest.mark.asyncio
async def test_progress_commits_evidence_before_an_interrupted_run_finishes(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    AutopilotJob.__table__.create(engine)
    AutopilotSuiteIteration.__table__.create(engine)
    owner_id, run_id, asset_id = uuid4(), str(uuid4()), uuid4()
    now = datetime.now(timezone.utc).isoformat()
    stage = tmp_path / "completed-case"
    stage.mkdir()
    (stage / "failure.png").write_bytes(b"fixture")
    with Session(engine, expire_on_commit=False) as session:
        record = AutopilotJob(
            job_id="job", owner_id=owner_id, filename="uat.apk",
            suite_run={"run_id": run_id, "status": "running", "updated_at": now},
        )
        session.add(record)
        session.flush()
        session.add(queued_suite_iteration(record.job_id, run_id, AutopilotSuiteRequest()))
        session.commit()
        actor = SimpleNamespace(id=owner_id)
        db = SimpleNamespace(
            add=session.add,
            get=AsyncMock(side_effect=lambda model, key: actor if model is autopilot.User else session.get(model, key)),
            scalar=AsyncMock(side_effect=session.scalar),
            commit=AsyncMock(side_effect=session.commit),
        )

        @asynccontextmanager
        async def session_factory():
            yield db

        persist_asset = AsyncMock(return_value=asset_id)
        monkeypatch.setattr(autopilot, "AsyncSessionLocal", session_factory)
        monkeypatch.setattr(autopilot, "_persist_evidence_asset", persist_asset)
        partial = AutopilotSuiteResult(
            job_id="job", provider="appium", device_name="Test phone", status="partial",
            started_at=now, finished_at=now, duration_seconds=1, selected_count=2, executed_count=1,
            remaining_count=1, failed_count=1, tests=[{
                "test_id": "bill-payment", "title": "Bill Payments", "status": "failed",
                "evidence": {"evidence_dir": str(stage)},
            }],
        )
        saved = await autopilot._save_suite_run_progress("job", owner_id, run_id, partial, Settings())
        assert saved.run_id == run_id
        assert run_id in persist_asset.await_args.kwargs["filename"]
        assert saved.tests[0].evidence["evidence_assets"][0]["asset_id"] == str(asset_id)
        assert "evidence_dir" not in record.suite_execution["tests"][0]["evidence"]

        await save_suite_iteration(db, "job", run_id, "failed", error="The phone disconnected.")
        detail = await get_suite_iteration(db, record, run_id)
        assert detail.status == "failed"
        assert detail.summary["error"] == "The phone disconnected."
        assert detail.result["executed_count"] == 1
        assert detail.result["tests"][0]["evidence"]["evidence_assets"][0]["asset_id"] == str(asset_id)
    engine.dispose()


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


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnects", [True, False])
async def test_queued_crawl_reports_a_lost_phone_instead_of_asking_for_sign_in(monkeypatch, reconnects):
    user = SimpleNamespace(id=uuid4())
    db = SimpleNamespace(get=AsyncMock(return_value=user))
    signed_in = AutopilotDiscoveryResult(
        job_id="job", status="completed", provider="local_runner", target_kind="android", device_name="usb",
        started_at="", finished_at="", duration_seconds=1, target_ready=True, interactive_surface_ready=True,
        authenticated_surface_observed=True, last_attempt_reason=None,
        screens=[DiscoveredScreen(screen_id="screen-001", fingerprint="fixture", title="Fixture")],
    )
    lost = signed_in.model_copy(update={
        "status": "blocked", "local_session_interrupted": True, "authenticated_surface_observed": False,
        "last_attempt_status": "blocked", "last_attempt_reason": "The phone is not reachable from the laptop.",
        "input_requests": [AutopilotInputRequest(
            key="email", label="Email", category="credential", reason="Sign-in observed", input_hint="username",
        )],
    })
    discover = AsyncMock(side_effect=[lost, signed_in] if reconnects else [lost, lost, lost])
    monkeypatch.setattr(autopilot, "_service", lambda _: SimpleNamespace(load_job=AsyncMock(return_value={"phase": "ready"})))
    monkeypatch.setattr(autopilot, "_safe_job_record", AsyncMock(return_value=None))
    monkeypatch.setattr(autopilot, "_discover_autopilot_target", discover)
    request = AutopilotSuiteRequest(run_all_eligible=True, discover_first=True, provider="local_runner")

    run = autopilot._discover_for_queued_suite("job", user.id, "run-id", request, Settings(), db)
    if reconnects:
        await run
        assert discover.await_count == 2
        return
    with pytest.raises(HTTPException, match="The phone is not reachable") as stopped:
        await run
    assert not isinstance(stopped.value, autopilot.AutopilotSignInRequired)
    assert discover.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("transactions, allowed, expected", [
    (True, True, True), (True, False, False), (False, True, False),
])
async def test_transaction_run_lets_the_crawl_accept_app_confirmations(monkeypatch, transactions, allowed, expected):
    user = SimpleNamespace(id=uuid4())
    db = SimpleNamespace(get=AsyncMock(return_value=user))
    found = AutopilotDiscoveryResult(
        job_id="job", status="completed", provider="local_runner", target_kind="android", device_name="usb",
        started_at="", finished_at="", duration_seconds=1, target_ready=True, interactive_surface_ready=True,
        screens=[DiscoveredScreen(screen_id="screen-001", fingerprint="fixture", title="Fixture")],
    )
    discover = AsyncMock(return_value=found)
    monkeypatch.setattr(autopilot, "_service", lambda _: SimpleNamespace(
        load_job=AsyncMock(return_value={"phase": "ready"}),
        load_analysis=AsyncMock(return_value=SimpleNamespace(package_name="com.qtx.demo")),
    ))
    monkeypatch.setattr(autopilot, "_safe_job_record", AsyncMock(return_value=None))
    monkeypatch.setattr(autopilot, "_discover_autopilot_target", discover)
    settings = Settings(
        AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED=True,
        AUTOPILOT_FULL_UAT_TARGET_ALLOWLIST="android:com.qtx.demo" if allowed else "android:com.other.demo",
    )
    request = AutopilotSuiteRequest(
        run_all_eligible=True, discover_first=True, provider="local_runner",
        include_transaction_submissions=transactions, confirm_isolated_uat=transactions,
    )

    await autopilot._discover_for_queued_suite("job", user.id, "run-id", request, settings, db)

    assert discover.await_args.args[1].full_uat_exploration is expected
    assert discover.await_args.args[1].confirm_isolated_uat is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason, public_screen, continues", [
    ("The observed sign-in form stayed unchanged after bounded submission.", True, True),
    ("The observed sign-in form stayed unchanged after bounded submission.", False, False),
    ("Authentication checkpoint detected. Provide the observed sign-in input needed to continue: Password.", True, False),
    ("The app rejected the saved UAT sign-in details.", True, False),
])
async def test_failed_sign_in_still_runs_the_cases_that_need_no_account(monkeypatch, stop_reason, public_screen, continues):
    user = SimpleNamespace(id=uuid4())
    db = SimpleNamespace(get=AsyncMock(return_value=user))
    form = DiscoveredScreen(screen_id="screen-002", fingerprint="form", title="Login", controls=[DiscoveredControl(
        control_id="password", semantic_label="Password", class_name="android.widget.EditText",
        input_capable=True, input_kind="credential",
    )])
    screens = [form, DiscoveredScreen(screen_id="screen-001", fingerprint="public", title="Welcome")]
    failed = AutopilotDiscoveryResult(
        job_id="job", status="partial", provider="local_runner", target_kind="android", device_name="usb",
        started_at="", finished_at="", duration_seconds=1, target_ready=True, interactive_surface_ready=True,
        authenticated_surface_observed=False, stop_reason=stop_reason, can_continue=True, exploration_cursor="next",
        screens=screens if public_screen else screens[:1],
        input_requests=[AutopilotInputRequest(
            key="password", label="Password", category="credential", reason="Sign-in observed", input_hint="password",
        )],
    )
    discover = AsyncMock(return_value=failed)
    monkeypatch.setattr(autopilot, "_service", lambda _: SimpleNamespace(load_job=AsyncMock(return_value={"phase": "ready"})))
    monkeypatch.setattr(autopilot, "_safe_job_record", AsyncMock(return_value=None))
    monkeypatch.setattr(autopilot, "_discover_autopilot_target", discover)
    request = AutopilotSuiteRequest(run_all_eligible=True, discover_first=True, provider="local_runner")

    run = autopilot._discover_for_queued_suite("job", user.id, "run-id", request, Settings(), db)
    if continues:
        execution, _ = await run
        assert execution.skip_sign_in is True
        assert request.skip_sign_in is False
    else:
        with pytest.raises(autopilot.AutopilotSignInRequired):
            await run
    # The same sign-in is never sent twice.
    assert discover.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cases_ran", [True, False])
@pytest.mark.parametrize("after_restart", [True, False])
async def test_run_without_sign_in_still_asks_for_the_sign_in(monkeypatch, cases_ran, after_restart):
    run_id = str(uuid4())
    record = SimpleNamespace(
        suite_run={"run_id": run_id, "status": "queued", "updated_at": datetime.now(timezone.utc).isoformat()},
        stop_requested=False, suite_execution=None,
    )
    iteration = SimpleNamespace(id=uuid4(), summary={})
    db = SimpleNamespace(
        scalar=AsyncMock(return_value=record), commit=AsyncMock(), get=AsyncMock(return_value=iteration),
    )

    @asynccontextmanager
    async def session():
        yield db

    request = AutopilotSuiteRequest(discover_first=True)
    public = AutopilotSuiteResult(
        job_id="job", provider="local_runner", status="passed", started_at="", finished_at="",
        duration_seconds=1, device_name="usb", executed_count=3, passed_count=3,
    )
    monkeypatch.setattr(autopilot, "AsyncSessionLocal", session)
    monkeypatch.setattr(autopilot, "_safe_job_record", AsyncMock(return_value=record))
    monkeypatch.setattr(autopilot, "_discover_for_queued_suite", AsyncMock(
        return_value=(request.model_copy(update={"skip_sign_in": True}), None),
    ))
    monkeypatch.setattr(autopilot, "_execute_autopilot_suite", AsyncMock(
        **({"return_value": public} if cases_ran else {"side_effect": HTTPException(409, "No case is ready.")}),
    ))
    monkeypatch.setattr(autopilot, "save_suite_iteration", AsyncMock())
    service = SimpleNamespace(
        load_job=AsyncMock(return_value={"job_id": "job", "phase": "exploring"}), update_job=AsyncMock(),
    )
    monkeypatch.setattr(autopilot, "_service", lambda _: service)

    await autopilot._run_queued_suite("job", uuid4(), run_id, request, None, resumed=after_restart)

    # The crawl that the restart ended does not refuse its own successor.
    assert service.update_job.await_count == int(after_restart)
    assert record.suite_run["status"] == "waiting_for_input"
    assert "Sign-in could not be verified" in record.suite_run["error"]
    # What a new server process needs to go on with the cases and not with the crawl.
    assert iteration.summary["sign_in_failed"] is True
    assert (iteration.summary["request"]["discover_first"], iteration.summary["request"]["skip_sign_in"]) == (False, True)
    if cases_ran:
        assert record.suite_execution["passed_count"] == 3
        assert record.suite_execution["sign_in_required"] is True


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
