"""Secure storage and bounded generation for Autopilot checkpoint inputs.

The checkpoint UI may collect a value, but this service is the only place that
handles it. Values are encrypted before the database session is committed and
metadata is the only representation copied into a job manifest or response.
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import string
from datetime import datetime, timedelta, timezone
from typing import Iterable, Mapping, Optional
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.database.models.autopilot_input import AutopilotInputRecord
from app.database.models.autopilot_job import AutopilotJob, saved_analysis_text
from app.schemas.autopilot import (
    MAX_AUTOPILOT_INPUT_SUBMISSIONS,
    AutopilotInputDecision,
    AutopilotInputRequest,
    AutopilotInputSubmission,
    AutopilotRandomSpec,
    AutopilotSavedInput,
)


class AutopilotInputStoreError(ValueError):
    """A safe, user-facing validation error with no secret values attached."""


def _checkpoint_label_identity(label: str) -> str:
    """Normalize user-facing field labels for a safe same-surface rebind."""
    return " ".join(str(label or "").split()).casefold()


def _reusable_runtime_record(record: Optional[AutopilotInputRecord]) -> bool:
    """Return whether a stored runtime value is safe to reuse or remap."""
    return bool(record is not None and record.source in {"runtime", "user"} and _available_for_reuse(record))


def _available_for_reuse(record: AutopilotInputRecord) -> bool:
    if not record.save_for_reuse or not record.encrypted_value:
        return False
    expires_at = record.expires_at
    if expires_at is None:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > _now()


def _stored_value_scope(surface_key: str, reuse_for_job: Optional[AutopilotJob]):
    same_surface = AutopilotInputRecord.surface_key == surface_key
    if reuse_for_job is None or reuse_for_job.project_id is None:
        return same_surface
    if reuse_for_job.target_kind == "web":
        identity = reuse_for_job.surface_identity or ""
        if not identity.startswith(("https://", "http://")):
            return same_surface
        same_app = AutopilotJob.surface_identity == identity
    else:
        analysis = reuse_for_job.analysis or {}
        if not isinstance(analysis, dict):
            return same_surface
        package = str(analysis.get("package_name") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+", package):
            return same_surface
        same_app = saved_analysis_text(AutopilotJob.analysis, "package_name") == package

    app_jobs = select(AutopilotJob.job_id).where(
        AutopilotJob.owner_id == reuse_for_job.owner_id,
        AutopilotJob.project_id == reuse_for_job.project_id,
        AutopilotJob.target_kind == reuse_for_job.target_kind,
        same_app,
    )
    return or_(same_surface, and_(
        AutopilotInputRecord.category == "credential",
        AutopilotInputRecord.job_id.in_(app_jobs),
    ))


def _reusable_by_key(
    rows: Iterable[AutopilotInputRecord], *, prefer_last_used: bool,
) -> dict[str, AutopilotInputRecord]:
    reusable: dict[str, AutopilotInputRecord] = {}
    for row in rows:
        if not _available_for_reuse(row):
            continue
        previous = reusable.setdefault(row.input_key, row)
        if prefer_last_used and row.category == "credential" and row.last_used_at:
            if previous.last_used_at is None or row.last_used_at.timestamp() > previous.last_used_at.timestamp():
                reusable[row.input_key] = row
    return reusable


def _runtime_record_matches_request(
    record: AutopilotInputRecord,
    request: AutopilotInputRequest,
) -> bool:
    """Match saved ciphertext to one observed field without relying on volatile IDs."""
    return (
        request.source == "runtime"
        and record.source in {"runtime", "user"}
        and record.category == request.category
        and _checkpoint_label_identity(record.label) == _checkpoint_label_identity(request.label)
    )


def _reconcile_runtime_reuse_submissions(
    submissions: Iterable[AutopilotInputSubmission],
    requests: Mapping[str, AutopilotInputRequest],
    stored_rows: Iterable[AutopilotInputRecord],
) -> tuple[list[AutopilotInputSubmission], dict[str, AutopilotInputRecord]]:
    """Rebind a saved runtime value only when its observed field is unambiguous.

    Runtime screen/control IDs can change after a fresh mobile discovery.  A
    stale *reuse* decision is recoverable only from an encrypted, reusable
    row in the same owner/project/surface query, and only when exactly one
    current runtime request has the same source, category and human field
    label.  Direct values, random recipes, ambiguous matches and unmatched
    values remain rejected by the normal stale-key validator.
    """
    submitted = list(submissions)
    request_keys = {str(key).strip() for key in requests}
    rows_by_key = {row.input_key: row for row in stored_rows}
    accepted: list[AutopilotInputSubmission] = []
    reusable_rows: dict[str, AutopilotInputRecord] = {}
    used_request_keys: set[str] = set()

    for item in submitted:
        if item.key in request_keys:
            accepted.append(item)
            used_request_keys.add(item.key)
            if item.decision == "reuse":
                request = requests[item.key]
                exact = rows_by_key.get(item.key)
                if (
                    _reusable_runtime_record(exact)
                    and exact.category == request.category
                    and exact.source in {"runtime", "user"}
                    and _checkpoint_label_identity(exact.label) == _checkpoint_label_identity(request.label)
                ):
                    reusable_rows[item.key] = exact
                else:
                    aliases = [
                        row for row in stored_rows
                        if row.input_key != item.key
                        and _reusable_runtime_record(row)
                        and _runtime_record_matches_request(row, request)
                    ]
                    if aliases and all(row.encrypted_value == aliases[0].encrypted_value for row in aliases):
                        reusable_rows[item.key] = aliases[0]
            continue

        stale_skip_only = (
            item.decision == "skip"
            and not item.value
            and not item.save_for_reuse
            and item.random_spec is None
        )
        if stale_skip_only:
            continue

        if item.decision == "reuse":
            saved_row = rows_by_key.get(item.key)
            if _reusable_runtime_record(saved_row):
                matches = [
                    request for request in requests.values()
                    if _runtime_record_matches_request(saved_row, request)
                ]
                if len(matches) == 1 and matches[0].key not in used_request_keys:
                    request = matches[0]
                    accepted.append(item.model_copy(update={"key": request.key}))
                    reusable_rows[request.key] = saved_row
                    used_request_keys.add(request.key)
                    continue

        raise AutopilotInputStoreError(
            "One or more checkpoint inputs are no longer part of this analysis. Refresh and try again."
        )

    return accepted, reusable_rows


def _current_submissions(
    submissions: Iterable[AutopilotInputSubmission],
    requests: Mapping[str, AutopilotInputRequest],
) -> list[AutopilotInputSubmission]:
    """Discard only obsolete skip-only drafts from a refreshed checkpoint.

    A stale draft cannot write or reuse a value. It is safe to ignore only an
    old Skip with no value, save flag, or random-data configuration.
    """
    accepted: list[AutopilotInputSubmission] = []
    known_keys = {str(key).strip() for key in requests}
    for item in submissions:
        if item.key in known_keys:
            accepted.append(item)
            continue
        stale_skip_only = (
            item.decision == "skip"
            and not item.value
            and not item.save_for_reuse
            and item.random_spec is None
        )
        if not stale_skip_only:
            raise AutopilotInputStoreError(
                "One or more checkpoint inputs are no longer part of this analysis. Refresh and try again."
            )
    return accepted


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fernet(settings: Settings) -> Fernet:
    key_material = (settings.AUTOPILOT_INPUT_ENCRYPTION_KEY or settings.JWT_SECRET or "").strip()
    if not key_material or key_material == "CHANGE_ME_IN_ENV":
        raise AutopilotInputStoreError("Secure input storage is not configured for this environment.")
    # Accept a real Fernet key, otherwise derive a stable key from the existing
    # deployment secret. This permits a zero-downtime migration while allowing
    # operators to rotate to a dedicated key later.
    try:
        return Fernet(key_material.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        digest = hashlib.sha256(key_material.encode("utf-8")).digest()
        return Fernet(base64.urlsafe_b64encode(digest))


def _scope_key(job: AutopilotJob) -> str:
    return (job.surface_key or job.job_id or "autopilot").strip()[:128]


def _expiry(settings: Settings, save_for_reuse: bool) -> datetime:
    if save_for_reuse:
        return _now() + timedelta(days=settings.AUTOPILOT_INPUT_SAVED_TTL_DAYS)
    return _now() + timedelta(seconds=settings.AUTOPILOT_INPUT_SESSION_TTL_SECONDS)


def _validate_generator(request: AutopilotInputRequest, spec: Optional[AutopilotRandomSpec]) -> AutopilotRandomSpec:
    if spec is None:
        raise AutopilotInputStoreError("Choose a random-data generator before continuing.")
    if request.category in {"credential", "approval", "acceptance", "integration"} or request.field_type in {"password", "otp", "credential"}:
        raise AutopilotInputStoreError("Random data is available only for non-sensitive test-data fields.")
    if spec.minimum is not None and spec.maximum is not None and spec.minimum > spec.maximum:
        raise AutopilotInputStoreError("The random-data minimum cannot be greater than its maximum.")
    if spec.kind in {"number", "amount"} and spec.minimum is None and spec.maximum is None:
        # Keep generated financial fixtures bounded and deterministic enough for
        # a safe test run when the user leaves the range blank.
        return spec.model_copy(update={"minimum": 0, "maximum": 100000})
    return spec


def generate_synthetic_value(spec: AutopilotRandomSpec) -> str:
    """Generate a bounded fixture in memory; callers encrypt it immediately."""
    rng = random.Random(spec.seed)  # None uses OS entropy; a seed is never a secret.
    if spec.kind in {"number", "amount"}:
        minimum = spec.minimum if spec.minimum is not None else 0
        maximum = spec.maximum if spec.maximum is not None else 100000
        value = rng.uniform(minimum, maximum)
        return f"{value:.2f}" if spec.kind == "amount" else f"{value:.6f}".rstrip("0").rstrip(".")
    if spec.kind == "digits":
        return "".join(rng.choice(string.digits) for _ in range(spec.length))
    if spec.kind == "email":
        token = "".join(rng.choice(string.ascii_lowercase + string.digits) for _ in range(max(6, min(spec.length, 32))))
        return f"qtxpert+{token}@example.test"
    if spec.kind == "phone":
        return "+9715" + "".join(rng.choice(string.digits) for _ in range(max(7, min(spec.length, 9))))
    if spec.kind == "date":
        return _now().date().isoformat()
    alphabet = string.ascii_letters + string.digits + " -_"
    return "".join(rng.choice(alphabet) for _ in range(spec.length)).strip() or "test-data"


def _metadata(record: AutopilotInputRecord) -> AutopilotSavedInput:
    spec = record.generator_spec or {}
    return AutopilotSavedInput(
        key=record.input_key,
        job_id=record.job_id,
        label=record.label,
        category=record.category,  # type: ignore[arg-type]
        decision=record.decision,  # type: ignore[arg-type]
        save_for_reuse=record.save_for_reuse,
        has_value=bool(record.encrypted_value or record.generator_spec),
        generator_kind=spec.get("kind"),
        source=record.source if record.source in {"plan", "runtime", "user"} else "user",
        created_at=record.created_at.isoformat() if record.created_at else None,
        updated_at=record.updated_at.isoformat() if record.updated_at else None,
        expires_at=record.expires_at.isoformat() if record.expires_at else None,
    )


async def list_metadata(
    db: AsyncSession,
    owner_id: UUID,
    project_id: Optional[UUID],
    surface_key: str,
    *,
    job_id: Optional[str] = None,
    reuse_for_job: Optional[AutopilotJob] = None,
) -> list[AutopilotSavedInput]:
    query = select(AutopilotInputRecord).where(
        AutopilotInputRecord.owner_id == owner_id,
        _stored_value_scope(surface_key, reuse_for_job),
        or_(AutopilotInputRecord.expires_at.is_(None), AutopilotInputRecord.expires_at > _now()),
    )
    if project_id is None:
        query = query.where(AutopilotInputRecord.project_id.is_(None))
    else:
        query = query.where(AutopilotInputRecord.project_id == project_id)
    rows = (await db.scalars(query.order_by(
        AutopilotInputRecord.updated_at.desc(), AutopilotInputRecord.id.desc(),
    ))).all()
    latest: dict[str, AutopilotInputRecord] = {}
    current: dict[str, AutopilotInputRecord] = {}
    for row in rows:
        if row.surface_key == surface_key:
            latest.setdefault(row.input_key, row)
        if row.job_id == job_id:
            current.setdefault(row.input_key, row)
    reusable = _reusable_by_key(rows, prefer_last_used=reuse_for_job is not None)
    return [_metadata(row) for row in {**latest, **reusable, **current}.values()]


async def apply_submissions(
    db: AsyncSession,
    settings: Settings,
    job: AutopilotJob,
    submissions: Iterable[AutopilotInputSubmission],
    requests: Mapping[str, AutopilotInputRequest],
    *,
    prefer_last_used_credentials: bool = False,
    selected_records: Mapping[str, AutopilotInputRecord] | None = None,
) -> tuple[dict[str, AutopilotInputDecision], list[AutopilotSavedInput]]:
    """Validate, encrypt and upsert checkpoint decisions for one job surface."""
    submissions = list(submissions)
    if len(submissions) > MAX_AUTOPILOT_INPUT_SUBMISSIONS:
        raise AutopilotInputStoreError(
            f"At most {MAX_AUTOPILOT_INPUT_SUBMISSIONS} checkpoint inputs can be submitted at once."
        )
    scope = _scope_key(job)
    if not submissions:
        return {}, await list_metadata(db, job.owner_id, job.project_id, scope, job_id=job.job_id)

    # Concurrent checkpoint submissions for this job share one binding per
    # key. Other jobs can copy the saved ciphertext without moving its row.
    await db.scalar(select(AutopilotJob.id).where(AutopilotJob.id == job.id).with_for_update())

    key_set = {str(key).strip() for key in requests}
    submitted_keys = {str(item.key).strip() for item in submissions}
    lookup_keys = key_set | submitted_keys
    runtime_requests = [request for request in requests.values() if request.source == "runtime"]
    runtime_labels = {request.label[:240] for request in runtime_requests}
    runtime_categories = {request.category for request in runtime_requests}
    row_filters = []
    if lookup_keys:
        row_filters.append(AutopilotInputRecord.input_key.in_(lookup_keys))
    if runtime_labels and runtime_categories:
        row_filters.append(
            and_(
                AutopilotInputRecord.source.in_({"runtime", "user"}),
                AutopilotInputRecord.category.in_(runtime_categories),
                AutopilotInputRecord.label.in_(runtime_labels),
                AutopilotInputRecord.save_for_reuse.is_(True),
                AutopilotInputRecord.encrypted_value.is_not(None),
                or_(
                    AutopilotInputRecord.expires_at.is_(None),
                    AutopilotInputRecord.expires_at > _now(),
                ),
            )
        )

    # Reuse is deliberately scoped to the exact owner *and project*.  A
    # surface key identifies the profile/target/build, but it is not a tenant
    # boundary: two projects can legitimately use the same profile and APK
    # digest.  Without this predicate an upsert could read a saved credential
    # from another project and attach it to the current job.
    project_scope = (
        AutopilotInputRecord.project_id == job.project_id
        if job.project_id is not None
        else AutopilotInputRecord.project_id.is_(None)
    )
    existing_rows = (
        await db.scalars(
            select(AutopilotInputRecord).where(
                AutopilotInputRecord.owner_id == job.owner_id,
                project_scope,
                _stored_value_scope(scope, job if prefer_last_used_credentials else None),
                or_(*row_filters),
            ).order_by(AutopilotInputRecord.updated_at.desc(), AutopilotInputRecord.id.desc())
        )
    ).all()
    current: dict[str, AutopilotInputRecord] = {}
    for row in existing_rows:
        if row.job_id == job.job_id:
            current.setdefault(row.input_key, row)
    candidates = _reusable_by_key(existing_rows, prefer_last_used=prefer_last_used_credentials)
    candidates.update({
        key: row for key, row in current.items()
        if _available_for_reuse(row) and not (prefer_last_used_credentials and row.category == "credential")
    })
    candidates.update(selected_records or {})
    submissions, reusable_rows = _reconcile_runtime_reuse_submissions(
        submissions,
        requests,
        candidates.values(),
    )
    submissions = _current_submissions(submissions, requests)
    if not submissions:
        return {}, await list_metadata(db, job.owner_id, job.project_id, scope, job_id=job.job_id)

    cipher = _fernet(settings)
    decisions: dict[str, AutopilotInputDecision] = {}
    for item in submissions:
        request = requests[item.key]
        decision = item.decision
        source = (selected_records or {}).get(item.key) or reusable_rows.get(item.key) or candidates.get(item.key)
        one_time_code = request.input_hint == "otp"
        if one_time_code and decision in {"random", "reuse"}:
            raise AutopilotInputStoreError(f"Enter a fresh verification code for {request.label}, or choose Skip.")
        if decision == "provide":
            # Approval is a boolean checkpoint, not a data field.  The UI can
            # submit the decision without inventing a placeholder value; the
            # setup profile persists the actual approval flag separately.
            approval_only = request.category == "approval" and request.key == "safe_authentication_approved"
            if approval_only:
                encrypted = None
                generator_spec = None
            else:
                if item.value is None or not item.value.strip():
                    raise AutopilotInputStoreError(f"Enter a value for {request.label}, or choose Skip.")
                if len(item.value) > 4000:
                    raise AutopilotInputStoreError(f"The value for {request.label} is too long.")
            if not approval_only and request.credential_bundle and item.value.lstrip().startswith("{"):
                # The UI submits the User ID and password as one encrypted
                # bundle so neither value is ever returned in a response. Keep
                # accepting a vault reference string for older API clients.
                try:
                    bundle = json.loads(item.value)
                except json.JSONDecodeError as exc:
                    raise AutopilotInputStoreError(
                        "Enter both the UAT user ID/email and password, or provide a credential-set reference."
                    ) from exc
                if not isinstance(bundle, dict) or not str(bundle.get("username") or "").strip() or not str(bundle.get("password") or ""):
                    raise AutopilotInputStoreError(
                        "Enter both the UAT user ID/email and password before continuing."
                    )
            if not approval_only:
                encrypted = cipher.encrypt(item.value.encode("utf-8")).decode("ascii")
                generator_spec = None
        elif decision == "random":
            spec = _validate_generator(request, item.random_spec)
            encrypted = cipher.encrypt(generate_synthetic_value(spec).encode("utf-8")).decode("ascii")
            generator_spec = spec.model_dump(mode="json")
        elif decision == "reuse":
            if (
                source is None
                or not _available_for_reuse(source)
                or source.category != request.category
                or _checkpoint_label_identity(source.label) != _checkpoint_label_identity(request.label)
                or (
                    request.source == "runtime"
                    and source.source not in {"runtime", "user"}
                    and not request.credential_bundle
                )
            ):
                raise AutopilotInputStoreError(f"No saved value is available for {request.label}. Choose Enter, Random or Skip.")
            encrypted = source.encrypted_value
            generator_spec = source.generator_spec
        else:  # skip
            encrypted = None
            generator_spec = None

        row = current.get(item.key)
        if row is None and decision == "reuse" and source is not None and source.job_id == job.job_id:
            # A control rediscovered with a new key can move its own binding.
            current.pop(source.input_key, None)
            row = source
        if row is None:
            row = AutopilotInputRecord(
                owner_id=job.owner_id,
                project_id=job.project_id,
                job_id=job.job_id,
                surface_key=scope,
                input_key=item.key,
                label=request.label[:240],
                category=request.category,
                source=request.source or "user",
            )
            db.add(row)
        now = _now()
        if decision != "reuse":
            row.updated_at = now
            row.last_used_at = None
        elif row.encrypted_value != encrypted:
            # Copy the value's revision, so reusing it cannot look like a
            # correction after the app has rejected the same sign-in.
            row.updated_at = source.updated_at or now
            row.last_used_at = source.last_used_at
        row.input_key = item.key
        row.label = request.label[:240]
        row.category = request.category
        row.decision = decision
        row.save_for_reuse = decision == "reuse" or (decision in {"provide", "random"} and item.save_for_reuse)
        if one_time_code:
            row.save_for_reuse = False
        row.encrypted_value = encrypted
        row.generator_spec = generator_spec
        row.source = request.source or "user"
        row.expires_at = now + timedelta(minutes=5) if one_time_code else _expiry(settings, row.save_for_reuse)
        current[item.key] = row
        decisions[item.key] = decision

    await db.flush()
    return decisions, await list_metadata(db, job.owner_id, job.project_id, scope, job_id=job.job_id)


async def resolve_value(
    db: AsyncSession,
    settings: Settings,
    owner_id: UUID,
    project_id: Optional[UUID],
    surface_key: str,
    input_key: str,
    job_id: Optional[str] = None,
    *,
    consume: bool = False,
) -> Optional[str]:
    """Resolve one value inside a runner without ever returning it to HTTP.

    A job id limits resolution to inputs explicitly supplied or reused for the
    current run. Omitting it preserves the legacy lookup behavior for callers
    that intentionally manage surface-level access themselves.
    """
    query = select(AutopilotInputRecord).where(
        AutopilotInputRecord.owner_id == owner_id,
        AutopilotInputRecord.surface_key == surface_key,
        AutopilotInputRecord.input_key == input_key,
        AutopilotInputRecord.encrypted_value.is_not(None),
        or_(AutopilotInputRecord.expires_at.is_(None), AutopilotInputRecord.expires_at > _now()),
    )
    if project_id is None:
        query = query.where(AutopilotInputRecord.project_id.is_(None))
    else:
        query = query.where(AutopilotInputRecord.project_id == project_id)
    if job_id is not None:
        query = query.where(AutopilotInputRecord.job_id == job_id)
    query = query.order_by(AutopilotInputRecord.updated_at.desc()).limit(1)
    row = await db.scalar(query.with_for_update() if consume else query)
    if row is None or not row.encrypted_value:
        return None
    try:
        value = _fernet(settings).decrypt(row.encrypted_value.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        return None
    row.last_used_at = _now()
    if consume:
        row.encrypted_value = None
    return value


async def resolve_value_by_label(
    db: AsyncSession,
    settings: Settings,
    owner_id: UUID,
    project_id: Optional[UUID],
    surface_key: str,
    job_id: str,
    label: str,
    category: str,
) -> Optional[str]:
    """Resolve a current-run value when a discovered control key changes.

    Matching is limited to encrypted rows already bound to this job. Reuse
    across runs must first be explicitly selected and rebound by the start or
    checkpoint submission path.
    """
    query = select(AutopilotInputRecord).where(
        AutopilotInputRecord.owner_id == owner_id,
        AutopilotInputRecord.surface_key == surface_key,
        AutopilotInputRecord.job_id == job_id,
        AutopilotInputRecord.category == category,
        AutopilotInputRecord.encrypted_value.is_not(None),
        or_(AutopilotInputRecord.expires_at.is_(None), AutopilotInputRecord.expires_at > _now()),
    )
    if project_id is None:
        query = query.where(AutopilotInputRecord.project_id.is_(None))
    else:
        query = query.where(AutopilotInputRecord.project_id == project_id)
    rows = await db.scalars(query.order_by(AutopilotInputRecord.updated_at.desc()))
    normalized_label = " ".join(str(label or "").split()).casefold()
    row = next(
        (
            item for item in rows.all()
            if " ".join(str(item.label or "").split()).casefold() == normalized_label
        ),
        None,
    )
    if row is None or not row.encrypted_value:
        return None
    try:
        value = _fernet(settings).decrypt(row.encrypted_value.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        return None
    row.last_used_at = _now()
    return value
