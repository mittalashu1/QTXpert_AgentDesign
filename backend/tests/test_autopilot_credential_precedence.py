import asyncio
import json
from types import SimpleNamespace

import pytest

from app.api.routes import autopilot
from app.schemas.autopilot import (
    AutopilotAnalysis,
    AutopilotDiscoveryResult,
    AutopilotInputRequest,
    AutopilotSavedInput,
    AutopilotSetupProfile,
    AutopilotTest,
)
from app.services.autopilot_ir import credential_value_available
from app.services.autopilot_instructions import auth_binding_key


@pytest.mark.parametrize("field_time,bundle_time,expected", [
    (None, None, "corrected-user@example.test"),
    ("2026-09-27T11:00:00Z", "2026-09-27T10:00:00Z", "corrected-user@example.test"),
    ("2026-09-27T10:00:00Z", "2026-09-27T11:00:00Z", "old-user@example.test"),
])
def test_corrected_runtime_credential_takes_precedence_over_old_bundle(monkeypatch, field_time, bundle_time, expected):
    async def resolve(*args, **kwargs):
        assert kwargs.get("job_id") == "job"
        return {
            "runtime_user": "corrected-user@example.test",
            "credential_reference": json.dumps({
                "username": "old-user@example.test", "password": "synthetic-secret",
            }),
        }.get(args[-1])

    monkeypatch.setattr(autopilot, "resolve_value", resolve)
    request = SimpleNamespace(
        key="runtime_user", category="credential", input_hint="username",
        label="User ID", sensitive=True,
    )
    setup = SimpleNamespace(
        input_requests=[], runtime_input_requests=[request], safe_authentication_approved=True,
        saved_inputs=[
            SimpleNamespace(key="runtime_user", updated_at=field_time),
            SimpleNamespace(key="credential_reference", updated_at=bundle_time),
        ],
    )
    record = SimpleNamespace(surface_key="fh-money", job_id="job", owner_id="owner", project_id="project")
    values, sensitive = asyncio.run(autopilot._resolve_discovery_input_values(None, None, record, setup))

    assert values["runtime_user"] == expected
    assert values["__username"] == expected
    assert values["__password"] == "synthetic-secret"
    assert "runtime_user" in sensitive
    assert "credential_reference" not in values


def test_disabled_sign_in_can_resume_after_corrected_input():
    discovery = SimpleNamespace(status="partial", stop_reason="The observed sign-in button did not become enabled")
    setup = SimpleNamespace(safe_authentication_approved=True)
    assert autopilot._resume_should_run_discovery(False, discovery, setup)


@pytest.mark.parametrize("field_time, expected", [
    ("2026-12-11T09:00:00Z", "last-used@fixture.test"),
    ("2026-12-11T11:00:00Z", "entered@fixture.test"),
])
async def test_bound_sign_in_bundle_only_replaces_older_saved_field_aliases(monkeypatch, field_time, expected):
    key = "initial_auth_username"

    async def resolve(*args, **kwargs):
        return {
            key: "entered@fixture.test",
            "credential_reference": '{"username":"last-used@fixture.test","password":"fixture-only"}',
        }.get(args[-1])

    monkeypatch.setattr(autopilot, "resolve_value", resolve)
    setup = AutopilotSetupProfile(
        job_id="job", safe_authentication_approved=True, sign_in_bundle_bound_at="2026-12-11T10:00:00Z",
        saved_inputs=[
            AutopilotSavedInput(key=key, job_id="job", label="User ID", category="credential",
                                decision="provide", has_value=True, updated_at=field_time),
            AutopilotSavedInput(key="credential_reference", job_id="job", label="UAT sign-in credentials",
                                category="credential", decision="reuse", has_value=True),
        ],
    )
    record = SimpleNamespace(surface_key="fixture", job_id="job", owner_id="owner", project_id="project")

    values, _ = await autopilot._resolve_discovery_input_values(None, None, record, setup)

    assert values.get(auth_binding_key("User ID"), values["__username"]) == expected


def test_mobile_replay_reuses_approved_login_without_consuming_a_one_time_code(monkeypatch):
    async def resolve(*args, **kwargs):
        assert not kwargs.get("consume")
        assert args[-1] != "runtime_otp"
        return json.dumps({
            "username": "qa@example.test", "password": "fixture-password", "otp": "fixture-otp",
        }) if args[-1] == "credential_reference" else None

    monkeypatch.setattr(autopilot, "resolve_value", resolve)
    setup = SimpleNamespace(
        input_requests=[], saved_inputs=[], safe_authentication_approved=True,
        runtime_input_requests=[SimpleNamespace(
            key="runtime_otp", category="credential", input_hint="otp", label="Verification code", sensitive=True,
        )],
    )
    record = SimpleNamespace(surface_key="fixture", job_id="job", owner_id="owner", project_id="project")

    values, _ = asyncio.run(autopilot._resolve_discovery_input_values(None, None, record, setup, consume_otp=False))

    assert values == {
        "__auth_approved": "1", "__username": "qa@example.test", "__password": "fixture-password",
    }


@pytest.mark.parametrize(
    ("bundle_job_id", "bundle_time", "expected_auth_approval"),
    [
        ("job", "2026-10-04T11:00:00Z", False),
        ("job", "2026-10-04T13:00:00Z", True),
        ("other-job", "2026-10-04T13:00:00Z", False),
    ],
)
def test_discovery_does_not_replay_rejected_credentials_without_a_new_value(
    monkeypatch, bundle_job_id, bundle_time, expected_auth_approval,
):
    async def resolve(*args, **kwargs):
        assert kwargs.get("job_id") == "job"
        return {
            "runtime_user": "saved-user@example.test",
            "credential_reference": json.dumps({
                "username": "saved-user@example.test", "password": "saved-secret",
            }),
        }.get(args[-1])

    monkeypatch.setattr(autopilot, "resolve_value", resolve)
    request = AutopilotInputRequest(
        key="runtime_user", category="credential", input_hint="username",
        label="User ID", sensitive=True, reason="Observed sign-in field.", status="provided",
    )
    setup = AutopilotSetupProfile(
        job_id="job", runtime_input_requests=[request], safe_authentication_approved=True,
        saved_inputs=[
            AutopilotSavedInput(
                key="runtime_user", job_id="job", label="User ID", category="credential",
                decision="provide", has_value=True, updated_at="2026-10-04T11:00:00Z",
            ),
            AutopilotSavedInput(
                key="credential_reference", job_id=bundle_job_id, label="UAT sign-in credentials",
                category="credential", decision="provide", has_value=True, updated_at=bundle_time,
            ),
        ],
    )
    record = SimpleNamespace(surface_key="fh-money", job_id="job", owner_id="owner", project_id="project")
    discovery = SimpleNamespace(
        status="partial",
        checkpoint_message="The app rejected the saved UAT sign-in details; no further sign-in was attempted.",
        stop_reason="",
        last_attempt_reason=None,
        error=None,
        warnings=[],
        last_attempt_at=None,
        finished_at="2026-10-04T12:00:00Z",
    )

    values, _ = asyncio.run(autopilot._resolve_discovery_input_values(None, None, record, setup, discovery))
    assert autopilot._resume_should_run_discovery(False, discovery, setup) is expected_auth_approval

    assert (values.get("__auth_approved") == "1") is expected_auth_approval
    if expected_auth_approval:
        assert values["__username"] == "saved-user@example.test"
        assert values["__password"] == "saved-secret"
    else:
        assert "runtime_user" not in values
        assert "__username" not in values
        assert "__password" not in values


@pytest.mark.parametrize("reuse", [True, False])
@pytest.mark.parametrize("save_for_reuse", [True, False])
async def test_resume_uses_saved_sign_in_from_the_same_target(monkeypatch, reuse, save_for_reuse):
    record = SimpleNamespace(
        job_id="current", owner_id="owner", project_id="project", surface_key="web-app",
        setup_profile={"reuse_existing_test_data": reuse, "progressive_intake": True},
    )
    bundle = AutopilotSavedInput(
        key="credential_reference", job_id="previous", category="credential",
        label="UAT sign-in credentials", decision="provide", has_value=True, save_for_reuse=save_for_reuse,
    )
    available = reuse and save_for_reuse
    auth_fields = [
        AutopilotInputRequest(
            key=f"runtime_{hint}", label=label, field_label=label, category="credential",
            reason="Observed sign-in", input_hint=hint, source="runtime", sensitive=True,
        )
        for hint, label in (("username", "User ID"), ("password", "Password"))
    ]
    discovery = AutopilotDiscoveryResult(
        job_id=record.job_id, status="partial", provider="playwright", target_kind="web",
        started_at="2026-12-04T10:00:00Z", finished_at="2026-12-04T10:00:01Z",
        duration_seconds=1, device_name="test", input_requests=auth_fields,
    )
    analysis = AutopilotAnalysis(
        job_id=record.job_id, filename="fixture", sha256="a" * 64,
        tests=[AutopilotTest(
            id="AUTH-1", title="Account overview", suite="Functional",
            objective="Open the account overview", requires_auth=True,
        )],
    )

    async def list_saved(db, owner, project, target, *, job_id):
        assert (owner, project, target, job_id) == ("owner", "project", "web-app", "current")
        return [bundle]

    async def read_saved(db, settings, owner, project, target, key, *, job_id):
        assert (owner, project, target) == ("owner", "project", "web-app")
        if (job_id, key) == ("previous", "credential_reference"):
            assert available
            return json.dumps({"username": "fixture@example.test", "password": "test-fixture-secret"})
        assert job_id == "current"
        return None

    monkeypatch.setattr(autopilot, "list_metadata", list_saved)
    monkeypatch.setattr(autopilot, "resolve_value", read_saved)
    setup = await autopilot._setup_with_input_metadata(None, record, record.job_id, analysis, discovery)
    values, _ = await autopilot._resolve_discovery_input_values(None, None, record, setup)

    assert setup.safe_authentication_approved is available
    assert bool(autopilot._pending_runtime_auth_requests(setup)) is not available
    assert credential_value_available(setup) is available
    assert values.get("__username") == ("fixture@example.test" if available else None)
    assert values.get("__password") == ("test-fixture-secret" if available else None)
    assert "test-fixture-secret" not in setup.model_dump_json()


async def test_prompt_sign_in_overrides_an_older_bound_username(monkeypatch):
    record = SimpleNamespace(job_id="current", owner_id="owner", project_id="project", surface_key="test-app")
    _, inputs, _, _ = autopilot._starting_instructions(
        "User ID: new-test-user\nPassword: new-test-password", [], True,
    )
    prompt_values = {autopilot._initial_input_key(item): item for item in inputs}
    user_request = AutopilotInputRequest(
        key="runtime_user", label="User ID", category="credential", input_hint="username",
        reason="Observed sign-in", source="runtime", sensitive=True,
    )
    setup = AutopilotSetupProfile(
        job_id=record.job_id, safe_authentication_approved=True, progressive_intake=True,
        runtime_input_requests=[user_request],
        input_decisions={user_request.key: "reuse"},
        saved_inputs=[
            AutopilotSavedInput(
                key=key, job_id=record.job_id, label=item.label, category="credential",
                decision="provide", has_value=True, source="runtime",
            )
            for key, item in prompt_values.items()
        ] + [AutopilotSavedInput(
            key=user_request.key, job_id=record.job_id, label=user_request.label, category="credential",
            decision="reuse", has_value=True, source="runtime",
        )],
    )

    async def read_value(db, settings, owner, project, target, key, *, job_id):
        assert job_id == record.job_id
        if key == user_request.key:
            return "old-test-user"
        return prompt_values[key].value if key in prompt_values else None

    monkeypatch.setattr(autopilot, "resolve_value", read_value)
    values, _ = await autopilot._resolve_discovery_input_values(None, None, record, setup)

    assert credential_value_available(setup)
    assert values[user_request.key] == values["__username"] == "new-test-user"
    assert values["__password"] == "new-test-password"


async def test_a_supplied_server_address_is_known_before_its_field_is_observed(monkeypatch):
    async def resolve(*args, **kwargs):
        return {"initial_data_address": " http://test.local ", "initial_data_city": "Dubai"}.get(args[-1])

    monkeypatch.setattr(autopilot, "resolve_value", resolve)
    setup = AutopilotSetupProfile(job_id="job", saved_inputs=[
        AutopilotSavedInput(key=f"initial_data_{key}", job_id="job", label=label, category="test_data", decision="provide", has_value=True)
        for key, label in (("address", "API URL"), ("city", "City"))
    ])
    record = SimpleNamespace(surface_key="fixture", job_id="job", owner_id="owner", project_id="project")

    values, sensitive = await autopilot._resolve_discovery_input_values(None, None, record, setup)

    assert values == {"__server_address:api url": "http://test.local"}
    assert sensitive == set()
