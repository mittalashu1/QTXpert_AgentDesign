from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks

from app.api.routes import autopilot
from app.schemas.autopilot import AutopilotSuiteResult, AutopilotSuiteRunStatus, AutopilotSuiteTestResult


def test_workspace_activity_reads_the_same_saved_run():
    now = datetime.now(timezone.utc)
    run = AutopilotSuiteRunStatus(
        run_id="queued-run", status="running", activity="execution", updated_at=now.isoformat(),
        completed_cases=8, remaining_cases=4,
    )
    job = SimpleNamespace(
        job_id="saved-analysis", status="analyzed", phase="running", updated_at=now, suite_run=run.model_dump(),
    )
    activity = autopilot._workspace_activity(job, now)
    assert activity.job_id == "saved-analysis"
    assert activity.run_id == "queued-run"
    assert activity.cases_checked == 8
    assert activity.total_cases == 12
    job.suite_run = run.model_copy(update={"status": "completed"}).model_dump()
    assert autopilot._workspace_activity(job, now).state == "completed"
    job.phase = "exploring"
    assert autopilot._workspace_activity(job, now).state == "discovering"


def test_workspace_activity_distinguishes_fresh_analysis_from_an_abandoned_job():
    now = datetime.now(timezone.utc)
    job = SimpleNamespace(
        job_id="analysis", status="uploaded", phase="draft", progress=5, updated_at=now, suite_run=None,
    )
    assert autopilot._workspace_activity(job, now).state == "queued"
    job.status = "analyzing"
    job.progress = 15
    assert autopilot._workspace_activity(job, now).percent == 15
    job.updated_at = now - timedelta(days=1)
    assert autopilot._workspace_activity(job, now) is None
    job.phase = "exploring"
    assert autopilot._workspace_activity(job, now) is None
    job.status = "waiting_for_input"
    assert autopilot._workspace_activity(job, now).state == "waiting_for_input"


@pytest.mark.asyncio
async def test_recover_analysis_start_uses_the_exact_owner_project_and_request(monkeypatch):
    user = SimpleNamespace(id=uuid4())
    project_id, request_id = uuid4(), uuid4()
    db = SimpleNamespace(scalar=AsyncMock(return_value="accepted-job"))
    settings, background_tasks = SimpleNamespace(), BackgroundTasks()
    job_status = AsyncMock(return_value=SimpleNamespace(job_id="accepted-job"))
    monkeypatch.setattr(autopilot, "get_autopilot_job_status", job_status)

    recovered = await autopilot.get_autopilot_job_by_request(
        request_id, project_id, background_tasks, user, settings, db,
    )

    assert recovered.job_id == "accepted-job"
    query = db.scalar.await_args.args[0]
    assert {user.id, project_id, str(request_id)} <= set(query.compile().params.values())
    job_status.assert_awaited_once_with("accepted-job", background_tasks, user, settings, db, project_id)


@pytest.mark.asyncio
async def test_failure_screenshot_is_saved_after_the_optional_evidence_limit(tmp_path, monkeypatch):
    saved = [{"asset_id": str(uuid4()), "kind": "screenshot"} for _ in range(120)]
    directory = tmp_path / "case-failure"
    directory.mkdir()
    screenshot = directory / "failure.png"
    screenshot.write_bytes(b"test capture")
    (directory / "page-source.html").write_text("<p>Optional evidence</p>", encoding="utf-8")
    capture_id = uuid4()
    paths = []

    async def save_asset(*args, **kwargs):
        paths.append(args[4])
        return capture_id

    monkeypatch.setattr(autopilot, "_persist_evidence_asset", save_asset)
    now = datetime.now(timezone.utc).isoformat()
    suite = AutopilotSuiteResult(
        job_id="job", run_id="second-iteration", status="partial", provider="playwright",
        started_at=now, finished_at=now, duration_seconds=1, device_name="Chromium",
        tests=[
            AutopilotSuiteTestResult(
                test_id="earlier", title="Earlier case", status="passed", evidence={"evidence_assets": saved},
            ),
            AutopilotSuiteTestResult(
                test_id="failure", title="Later failure", status="failed", evidence={"evidence_dir": str(directory)},
            ),
        ],
    )
    result = await autopilot._persist_suite_evidence(
        None, SimpleNamespace(id=uuid4()), SimpleNamespace(repository_asset_id=None),
        SimpleNamespace(), suite,
    )
    assert paths == [str(screenshot)]
    assert result.tests[1].evidence["evidence_assets"] == [
        {"asset_id": str(capture_id), "filename": "failure.png", "kind": "screenshot"},
    ]
