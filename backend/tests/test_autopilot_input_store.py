"""Focused tests for the secure Autopilot checkpoint input contract."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from app.config import Settings
from app.database.models.autopilot_input import AutopilotInputRecord
from app.database.models.autopilot_job import AutopilotJob
from app.schemas.autopilot import (
    AutopilotInputRequest,
    AutopilotInputSubmission,
    AutopilotRandomSpec,
    AutopilotSavedInput,
    AutopilotSetupProfile,
)
from app.services.autopilot_input_store import (
    AutopilotInputStoreError,
    _current_submissions,
    _reconcile_runtime_reuse_submissions,
    _fernet,
    _metadata,
    apply_submissions,
    generate_synthetic_value,
    list_metadata,
)
from app.services.autopilot_ir import credential_value_available


def test_sensitive_values_are_fernet_encrypted_and_not_recoverable_from_metadata():
    settings = Settings(JWT_SECRET="unit-test-secret")
    plaintext = "SmokePassword!not-real"
    ciphertext = _fernet(settings).encrypt(plaintext.encode()).decode("ascii")
    assert plaintext not in ciphertext
    assert _fernet(settings).decrypt(ciphertext.encode()).decode() == plaintext


def test_random_generators_are_bounded_and_non_production():
    digits = generate_synthetic_value(AutopilotRandomSpec(kind="digits", length=8, seed="smoke"))
    amount = float(generate_synthetic_value(AutopilotRandomSpec(kind="amount", minimum=10, maximum=20, seed="smoke")))
    email = generate_synthetic_value(AutopilotRandomSpec(kind="email", length=8, seed="smoke"))
    assert len(digits) == 8 and digits.isdigit()
    assert 10 <= amount <= 20
    assert email.endswith("@example.test")


def test_checkpoint_decisions_accept_skip_reuse_and_random_without_a_value():
    for decision in ("skip", "reuse", "random"):
        submission = AutopilotInputSubmission(key="runtime_demo", decision=decision)
        assert submission.decision == decision


def test_obsolete_skip_only_checkpoint_does_not_block_current_inputs():
    submissions = [
        AutopilotInputSubmission(key="old_reset_hook", decision="skip"),
        AutopilotInputSubmission(key="current_username", decision="reuse"),
    ]

    accepted = _current_submissions(submissions, {"current_username": object()})

    assert [item.key for item in accepted] == ["current_username"]


def test_obsolete_checkpoint_cannot_write_or_reuse_a_value():
    for submission in (
        AutopilotInputSubmission(key="old_password", decision="provide", value="not-a-real-secret"),
        AutopilotInputSubmission(key="old_password", decision="reuse"),
    ):
        try:
            _current_submissions([submission], {})
        except AutopilotInputStoreError as exc:
            assert "no longer part of this analysis" in str(exc)
        else:
            raise AssertionError("stale value decisions must not be accepted")


def test_checkpoint_metadata_never_exposes_the_encrypted_value():
    plaintext = "qa-password-not-real"
    record = AutopilotInputRecord(
        owner_id=UUID("11111111-1111-1111-1111-111111111111"),
        project_id=UUID("22222222-2222-2222-2222-222222222222"),
        job_id="33333333-3333-3333-3333-333333333333",
        surface_key="uae-fintech-android-build",
        input_key="credential_reference",
        label="UAT sign-in credentials",
        category="credential",
        decision="provide",
        save_for_reuse=True,
        encrypted_value=_fernet(Settings(JWT_SECRET="unit-test-secret")).encrypt(plaintext.encode()).decode("ascii"),
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )

    metadata = _metadata(record)
    assert metadata.has_value is True
    assert metadata.job_id == record.job_id
    assert plaintext not in metadata.model_dump_json()
    assert record.encrypted_value not in metadata.model_dump_json()


def test_saved_credentials_do_not_satisfy_a_different_run_without_opt_in():
    saved = AutopilotSavedInput(
        key="credential_reference",
        job_id="previous-run",
        label="UAT sign-in credentials",
        category="credential",
        decision="provide",
        save_for_reuse=True,
        has_value=True,
    )
    setup = AutopilotSetupProfile(job_id="current-run", saved_inputs=[saved])

    assert credential_value_available(setup) is False


def test_saved_credentials_satisfy_the_run_after_explicit_reuse():
    saved = AutopilotSavedInput(
        key="credential_reference",
        job_id="current-run",
        label="UAT sign-in credentials",
        category="credential",
        decision="reuse",
        save_for_reuse=True,
        has_value=True,
    )
    setup = AutopilotSetupProfile(
        job_id="current-run",
        input_decisions={"credential_reference": "reuse"},
        saved_inputs=[saved],
    )

    assert credential_value_available(setup) is True


async def test_reusing_saved_test_data_preserves_earlier_run_bindings():
    settings = Settings(JWT_SECRET="unit-test-secret")
    owner_id = UUID("11111111-1111-1111-1111-111111111111")
    project_id = UUID("22222222-2222-2222-2222-222222222222")
    scope = "test-android-build"
    first = AutopilotJob(id=UUID(int=1), owner_id=owner_id, project_id=project_id, job_id="first", surface_key=scope)
    second = AutopilotJob(id=UUID(int=2), owner_id=owner_id, project_id=project_id, job_id="second", surface_key=scope)
    key = "credential_reference"
    request = AutopilotInputRequest(
        key=key, label="UAT sign-in credentials", category="credential",
        reason="Observed sign-in form.", source="plan", credential_bundle=True,
    )
    rows: list[AutopilotInputRecord] = []
    db = AsyncMock()
    db.add = rows.append
    db.scalars.side_effect = lambda _query: SimpleNamespace(all=lambda: list(reversed(rows)))
    original = AutopilotInputSubmission(
        key=key, decision="provide", value='{"username":"uat-user","password":"test-only-password"}',
        save_for_reuse=True,
    )

    await apply_submissions(db, settings, first, [original], {key: request})
    _, metadata = await apply_submissions(
        db, settings, second, [AutopilotInputSubmission(key=key, decision="reuse")],
        {key: request.model_copy(update={"source": "runtime"})},
    )
    assert [row.job_id for row in rows] == [first.job_id, second.job_id]
    assert rows[0].encrypted_value == rows[1].encrypted_value
    assert rows[0].updated_at == rows[1].updated_at
    assert rows[0].decision == "provide"
    assert [(item.job_id, item.decision) for item in metadata] == [(second.job_id, "reuse")]
    first_metadata = await list_metadata(db, owner_id, project_id, scope, job_id=first.job_id)
    assert [(item.job_id, item.decision) for item in first_metadata] == [(first.job_id, "provide")]

    await apply_submissions(
        db, settings, second, [AutopilotInputSubmission(key=key, decision="skip")], {key: request},
    )
    assert rows[0].encrypted_value and rows[1].encrypted_value is None
    saved = await list_metadata(db, owner_id, project_id, scope)
    assert [(item.job_id, item.decision) for item in saved] == [(first.job_id, "provide")]


async def test_autopilot_start_reuses_plan_test_data_and_runtime_credentials(monkeypatch):
    from app.api.routes import autopilot

    settings = Settings(JWT_SECRET="unit-test-secret")
    owner_id, project_id = UUID(int=1), UUID(int=2)
    previous = AutopilotJob(id=UUID(int=3), owner_id=owner_id, project_id=project_id,
                            job_id="previous", surface_key="fmon-uat-fixture")
    current = AutopilotJob(id=UUID(int=4), owner_id=owner_id, project_id=project_id,
                           job_id="current", surface_key=previous.surface_key)
    plaintext = {
        "test_data_reference": "uat-fixture-reference",
        "credential_reference": '{"username":"fixture-user","password":"fixture-password"}',
    }
    requests = {
        "test_data_reference": AutopilotInputRequest(
            key="test_data_reference", label="Synthetic test-data reference", reason="Configured fixture.",
            category="test_data", source="plan",
        ),
        "credential_reference": AutopilotInputRequest(
            key="credential_reference", label="UAT sign-in credentials", reason="Provided sign-in inputs.",
            category="credential", source="runtime", credential_bundle=True,
        ),
    }
    rows: list[AutopilotInputRecord] = []
    db = AsyncMock()
    db.add = rows.append
    db.scalars.side_effect = lambda _query: SimpleNamespace(all=lambda: list(reversed(rows)))
    await apply_submissions(db, settings, previous, [
        AutopilotInputSubmission(key=key, decision="provide", value=value, save_for_reuse=True)
        for key, value in plaintext.items()
    ], requests)
    monkeypatch.setattr(autopilot, "_safe_job_record", AsyncMock(return_value=current))
    service = SimpleNamespace(update_job=AsyncMock())
    request_id = UUID(int=5)

    await autopilot._save_initial_autopilot_inputs(
        db=db, settings=settings, service=service, job_id=current.job_id, owner_id=owner_id,
        initial_inputs=[], save_for_reuse=True, reuse_existing_test_data=True, safe_authentication_approved=True,
        execution_mode="functional", saved_run_instructions=None, analysis_request_id=request_id,
    )

    prior_rows = {row.input_key: row for row in rows if row.job_id == previous.job_id}
    new_rows = {row.input_key: row for row in rows if row.job_id == current.job_id}
    assert current.setup_profile["safe_authentication_approved"] is True
    assert current.setup_profile["analysis_request_id"] == str(request_id)
    assert current.setup_profile["input_decisions"] == dict.fromkeys(plaintext, "reuse")
    for key, request in requests.items():
        assert new_rows[key].source == request.source
        assert new_rows[key].encrypted_value == prior_rows[key].encrypted_value
        assert plaintext[key] not in str(current.setup_profile)
    service.update_job.assert_awaited_once_with(current.job_id, setup_profile=current.setup_profile)


def _saved_runtime_username(*, input_key="runtime_old_username", label="Sign-in · Username · User ID / email", source="runtime"):
    return AutopilotInputRecord(
        owner_id=UUID("11111111-1111-1111-1111-111111111111"),
        project_id=UUID("22222222-2222-2222-2222-222222222222"),
        job_id="33333333-3333-3333-3333-333333333333",
        surface_key="fh-money-android",
        input_key=input_key,
        label=label,
        category="credential",
        decision="provide",
        save_for_reuse=True,
        encrypted_value="encrypted-test-value",
        source=source,
        expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
    )


def _runtime_username_request(*, key="runtime_new_username", label="Sign-in · Username · User ID / email"):
    return AutopilotInputRequest(
        key=key,
        label=label,
        category="credential",
        reason="Observed sign-in field.",
        source="runtime",
        field_type="credential",
        input_hint="username",
    )


def test_stale_saved_runtime_reuse_rebinds_to_one_matching_current_field():
    old_row = _saved_runtime_username()
    current = _runtime_username_request()
    submission = AutopilotInputSubmission(key=old_row.input_key, decision="reuse")

    accepted, reusable = _reconcile_runtime_reuse_submissions(
        [submission],
        {current.key: current},
        [old_row],
    )

    assert [item.key for item in accepted] == [current.key]
    assert reusable[current.key] is old_row
    assert old_row.encrypted_value == "encrypted-test-value"


def test_current_runtime_key_can_reuse_a_uniquely_matched_legacy_saved_value():
    old_row = _saved_runtime_username()
    current = _runtime_username_request()

    accepted, reusable = _reconcile_runtime_reuse_submissions(
        [AutopilotInputSubmission(key=current.key, decision="reuse")],
        {current.key: current},
        [old_row],
    )

    assert [item.key for item in accepted] == [current.key]
    assert reusable[current.key] is old_row


def test_stale_saved_runtime_reuse_rejects_ambiguous_matching_fields():
    old_row = _saved_runtime_username()
    first = _runtime_username_request(key="runtime_first_username")
    second = _runtime_username_request(key="runtime_second_username")

    try:
        _reconcile_runtime_reuse_submissions(
            [AutopilotInputSubmission(key=old_row.input_key, decision="reuse")],
            {first.key: first, second.key: second},
            [old_row],
        )
    except AutopilotInputStoreError as exc:
        assert "no longer part of this analysis" in str(exc)
    else:
        raise AssertionError("ambiguous runtime fields must not receive a saved credential")


def test_stale_runtime_direct_value_is_not_rebound_to_another_field():
    old_row = _saved_runtime_username()

    try:
        _reconcile_runtime_reuse_submissions(
            [AutopilotInputSubmission(key=old_row.input_key, decision="provide", value="not-a-real-secret")],
            {"runtime_new_username": _runtime_username_request()},
            [old_row],
        )
    except AutopilotInputStoreError as exc:
        assert "no longer part of this analysis" in str(exc)
    else:
        raise AssertionError("direct values under stale runtime keys must be reviewed again")


def test_stale_legacy_user_source_value_can_rebind_when_field_match_is_unique():
    old_row = _saved_runtime_username(source="user")
    current = _runtime_username_request()

    accepted, reusable = _reconcile_runtime_reuse_submissions(
        [AutopilotInputSubmission(key=old_row.input_key, decision="reuse")],
        {current.key: current},
        [old_row],
    )

    assert [item.key for item in accepted] == [current.key]
    assert reusable[current.key] is old_row
async def test_automatic_sign_in_reuses_last_used_account_before_unused_credentials():
    settings = Settings(JWT_SECRET="synthetic-reusable-input-key")
    owner, project = UUID(int=1), UUID(int=2)
    scope = "fixture-build"
    key = "credential_reference"
    request = AutopilotInputRequest(key=key, label="UAT sign-in credentials", category="credential",
                                    reason="Fixture sign-in form.", source="runtime", credential_bundle=True)
    rows = []
    db = AsyncMock()
    db.add = rows.append
    db.scalars.side_effect = lambda _query: SimpleNamespace(all=lambda: list(reversed(rows)))

    def job(index):
        return AutopilotJob(id=UUID(int=index), job_id=f"fixture-{index}", owner_id=owner,
                            project_id=project, surface_key=scope)

    for index in (3, 4):
        await apply_submissions(db, settings, job(index), [AutopilotInputSubmission(
            key=key, decision="provide", value=f'{{"username":"user-{index}","password":"fixture-pass"}}',
            save_for_reuse=True,
        )], {key: request})
    first, second = rows
    first.last_used_at = datetime.now(timezone.utc)
    assert first.updated_at <= second.updated_at and second.last_used_at is None

    await apply_submissions(db, settings, job(5), [AutopilotInputSubmission(key=key, decision="reuse")],
                            {key: request}, prefer_last_used_credentials=True)
    assert rows[-1].encrypted_value == first.encrypted_value
    assert rows[-1].last_used_at == first.last_used_at

    await apply_submissions(db, settings, job(6), [AutopilotInputSubmission(key=key, decision="reuse")],
                            {key: request}, prefer_last_used_credentials=True, selected_records={key: second})
    assert rows[-1].encrypted_value == second.encrypted_value
