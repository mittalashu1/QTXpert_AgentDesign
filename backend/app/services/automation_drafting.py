"""Turn written Test Design cases into executable steps.

Design cases describe what a person does. The controls they need are known only
after Autopilot has explored the application, so the two are joined here. A
model proposes the steps, and every proposal is checked against the explored
controls and the wording of the case before it is kept.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.test_design_agent.nodes import _call_json
from app.config import Settings
from app.database.models.autopilot_input import AutopilotInputRecord
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.execution_plan import ExecutionPlan, ExecutionPlanCase
from app.llm.base import LLMProvider
from app.prompts.automation_prompts import draft_automation_prompt
from app.schemas.authored_execution import AuthoredAutomation
from app.services.authored_execution import origin_of, scoped_fixtures
from app.services.autopilot_input_store import _expiry, _fernet, _scope_key

logger = logging.getLogger(__name__)

MAX_CASES_PER_REQUEST = 20
CASES_PER_CALL = 5
MAX_PAGES = 40
MAX_CONTROLS_PER_PAGE = 60
# Two attempts have to finish before the hosting proxy closes the request.
CALL_TIMEOUT_SECONDS = 45
# Below this the explorer had only the element's tag name to go on.
MIN_LOCATOR_CONFIDENCE = 0.8
_MOBILE_STRATEGIES = ("accessibility_id", "id", "xpath")


@dataclass
class ObservedApp:
    pages: list[dict]
    paths: set[str]
    labels: dict[tuple[str, str], str]
    kinds: dict[tuple[str, str], str]
    guarded: set[tuple[str, str]]
    wording: str


@dataclass
class Draft:
    automation: dict | None = None
    inputs: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    reason: str | None = None


def _plain(value: object) -> str:
    return " ".join(str(value or "").split())


def _path_of(url: str) -> str:
    return urlparse(url).path or "/"


def _case_text(case: ExecutionPlanCase) -> str:
    return _plain(" ".join(str(part or "") for part in (
        case.scenario, case.objective, case.preconditions, case.expected_result, *(case.steps or []),
    )))


async def latest_exploration(
    db: AsyncSession, *, owner_id: UUID, project_id: UUID, target_kind: str,
    app_asset_id: UUID | None, base_url: str | None,
) -> AutopilotJob | None:
    """Return the newest Autopilot job that has explored exactly this target."""
    if target_kind == "web" and base_url:
        scope = func.rtrim(AutopilotJob.target_url, "/") == base_url.rstrip("/")
    elif target_kind in {"android", "ios"} and app_asset_id:
        scope = AutopilotJob.repository_asset_id == app_asset_id
    else:
        return None
    jobs = await db.scalars(
        select(AutopilotJob).where(
            AutopilotJob.owner_id == owner_id, AutopilotJob.project_id == project_id,
            AutopilotJob.target_kind == target_kind, AutopilotJob.discovery.is_not(None), scope,
        ).order_by(AutopilotJob.updated_at.desc()).limit(10)
    )
    return next((job for job in jobs if isinstance(job.discovery, dict) and job.discovery.get("screens")), None)


def observed_app(discovery: dict, target_kind: str, base_url: str | None) -> ObservedApp:
    """Keep the explored controls that can be addressed without ambiguity."""
    pages: list[dict] = []
    paths = {"/"}
    labels: dict[tuple[str, str], str] = {}
    kinds: dict[tuple[str, str], str] = {}
    guarded: set[tuple[str, str]] = set()
    wording: list[str] = []
    strategies = ("css",) if target_kind == "web" else _MOBILE_STRATEGIES
    for screen in (discovery.get("screens") or [])[:MAX_PAGES]:
        url = str(screen.get("url") or "")
        if target_kind == "web":
            if not url or origin_of(url) != origin_of(base_url or ""):
                continue
            paths.add(_path_of(url))
        found: list[tuple[tuple[str, str], dict, dict]] = []
        for control in screen.get("controls") or []:
            wording.extend(filter(None, (control.get("semantic_label"), control.get("text"))))
            usable = [
                item for item in control.get("locators") or []
                if item.get("strategy") in strategies and item.get("value")
                and len(item["value"]) <= 700 and float(item.get("confidence") or 0) >= MIN_LOCATOR_CONFIDENCE
            ]
            if not usable:
                continue
            best = max(usable, key=lambda item: float(item["confidence"]))
            identity = (best["strategy"], best["value"])
            kind = (
                "field" if control.get("input_capable") else "action" if control.get("clickable") else "text"
            )
            found.append((identity, control, {
                "label": str(control.get("semantic_label") or "")[:160], "type": kind,
                "strategy": identity[0], "locator": identity[1],
            }))
        counts: dict[tuple[str, str], int] = {}
        for identity, _, _ in found:
            counts[identity] = counts.get(identity, 0) + 1
        controls = []
        for identity, control, described in found:
            # Two controls behind one locator cannot be told apart at run time.
            if counts[identity] > 1:
                continue
            labels.setdefault(identity, described["label"])
            kinds.setdefault(identity, described["type"])
            if control.get("risk") == "blocked" and described["type"] == "action":
                guarded.add(identity)
            controls.append(described)
        wording.append(str(screen.get("title") or ""))
        if controls:
            page: dict[str, Any] = {
                "page": screen.get("page_label") or screen.get("title") or screen.get("screen_id"),
                "controls": controls[:MAX_CONTROLS_PER_PAGE],
            }
            if target_kind == "web":
                page["path"] = _path_of(url)
            pages.append(page)
    return ObservedApp(pages, paths, labels, kinds, guarded, "\n".join(_plain(item) for item in wording))


def checked_draft(case: ExecutionPlanCase, raw: object, app: ObservedApp, target_kind: str) -> Draft:
    """Accept a proposal only if it stays inside what was explored and written."""
    if not isinstance(raw, dict):
        return Draft(reason="The AI returned no steps for this case. Try again or edit the steps.")
    if not raw.get("automation"):
        detail = " ".join(str(raw.get("reason") or "").split())[:300]
        return Draft(reason=f"No steps were prepared. {detail or 'A control this case needs was not found when the app was explored.'}")
    try:
        automation = AuthoredAutomation.model_validate(raw["automation"])
    except ValidationError:
        return Draft(reason="The AI returned steps in an unsupported format. Try again or edit the steps.")
    if automation.target_kind != target_kind or automation.outcome is not None:
        return Draft(reason="The AI returned steps for a different kind of target. Try again or edit the steps.")
    text = _case_text(case)
    for step in automation.steps:
        if step.action == "navigate":
            if (step.value or "") not in app.paths:
                return Draft(reason=f"The prepared steps open {step.value!r}, which was not found when the app was explored.")
        elif step.action == "assert_text":
            wanted = _plain(step.value)
            if wanted not in text and wanted not in app.wording:
                return Draft(reason=f"The prepared steps expect {step.value!r}, which is not in this case. Add the exact message to the expected result.")
        elif step.locator:
            identity = (step.strategy or "", step.locator)
            if identity not in app.labels:
                return Draft(reason="The prepared steps use a control that was not found when the app was explored.")
            if step.action == "fill" and app.kinds[identity] != "field":
                return Draft(reason=f"The prepared steps type into {app.labels[identity]!r}, which is not an input field.")
            if step.action == "tap" and identity in app.guarded and _plain(app.labels[identity]).casefold() not in text.casefold():
                return Draft(reason=f"The prepared steps use {app.labels[identity]!r}, which this case does not mention.")
    described = {
        str(item.get("key")): item for item in raw.get("inputs") or [] if isinstance(item, dict)
    }
    inputs: dict[str, tuple[str, str | None]] = {}
    for step in automation.steps:
        if not step.input_key:
            continue
        item = described.get(step.input_key, {})
        kind = item.get("kind") if item.get("kind") in {"username", "password", "invalid", "data"} else "data"
        value = item.get("value")
        value = str(value).strip()[:1000] if kind == "data" and value not in (None, "") else None
        inputs[step.input_key] = (kind, value)
    return Draft(automation=automation.model_dump(mode="json"), inputs=inputs)


async def draft_cases(
    provider: LLMProvider, cases: list[ExecutionPlanCase], app: ObservedApp, target_kind: str,
) -> dict[UUID, Draft]:
    semaphore = asyncio.Semaphore(4)

    async def draft_batch(batch: list[ExecutionPlanCase]) -> dict[UUID, Draft]:
        described = [{
            "case_key": case.test_case_key, "scenario": case.scenario, "preconditions": case.preconditions,
            "test_data": case.test_data, "steps": case.steps, "expected_result": case.expected_result,
        } for case in batch]
        system, user = draft_automation_prompt(target_kind, described, app.pages)
        try:
            async with semaphore:
                result = await _call_json(
                    provider, system, user, timeout_seconds=CALL_TIMEOUT_SECONDS, max_retries=1,
                )
        except Exception as exc:  # noqa: BLE001 - one failed batch must not lose the others
            logger.warning("Automation drafting failed for %s cases (%s)", len(batch), type(exc).__name__)
            return {case.id: Draft(reason="The AI did not respond. Prepare the steps again.") for case in batch}
        rows = result.get("cases")
        by_key = {
            str(item.get("case_key")): item for item in (rows if isinstance(rows, list) else []) if isinstance(item, dict)
        }
        return {case.id: checked_draft(case, by_key.get(case.test_case_key), app, target_kind) for case in batch}

    batches = [cases[index:index + CASES_PER_CALL] for index in range(0, len(cases), CASES_PER_CALL)]
    drafts: dict[UUID, Draft] = {}
    for result in await asyncio.gather(*(draft_batch(batch) for batch in batches)):
        drafts.update(result)
    return drafts


def save_test_value(
    db: AsyncSession, settings: Settings, plan: ExecutionPlan, job: AutopilotJob, owner_id: UUID,
    *, key: str, value: str, category: str,
) -> dict:
    """Encrypt one value for this target and return its plan binding."""
    row = AutopilotInputRecord(
        id=uuid4(),
        owner_id=owner_id, project_id=plan.project_id, job_id=job.job_id, surface_key=_scope_key(job),
        # One row per value. Execution values are marked "plan" so Autopilot
        # does not type a deliberately invalid value into a matching field.
        input_key=f"execution_{plan.id.hex[:8]}_{key}_{secrets.token_hex(4)}"[:120],
        label=f"{key.replace('_', ' ').capitalize()} ({plan.name})"[:240], category=category,
        decision="provide", save_for_reuse=True, source="plan",
        encrypted_value=_fernet(settings).encrypt(value.encode("utf-8")).decode("ascii"),
        expires_at=_expiry(settings, True),
    )
    db.add(row)
    return {"record_id": str(row.id), "part": "value"}


async def apply_drafts(
    db: AsyncSession, settings: Settings, plan: ExecutionPlan, job: AutopilotJob, owner_id: UUID,
    drafts: dict[UUID, Draft], *, target_kind: str, app_asset_id: UUID | None, base_url: str | None,
) -> int:
    """Store accepted steps and bind the values they need. Returns the number prepared."""
    saved = await scoped_fixtures(
        db, owner_id=owner_id, project_id=plan.project_id, target_kind=target_kind,
        app_asset_id=app_asset_id, base_url=base_url,
    )
    account = next((row for row in saved if row.input_key == "credential_reference"), None)
    bindings = dict(plan.fixture_bindings or {})
    chosen: dict[str, tuple[str, str | None]] = {}
    prepared = 0
    for case in plan.cases:
        draft = drafts.get(case.id)
        if draft is None:
            continue
        if draft.automation is None:
            case.readiness = "blocked"
            case.blocker_reason = draft.reason
            continue
        renamed: dict[str, str] = {}
        for key, wanted in draft.inputs.items():
            # The same key can mean a different value in another case.
            name, suffix = key, 2
            shared = {"record_id": str(account.id), "part": wanted[0]} if account is not None else None
            while (chosen[name] != wanted) if name in chosen else (name in bindings and bindings[name] != shared):
                tail = f"_{suffix}"
                name, suffix = f"{key[:64 - len(tail)]}{tail}", suffix + 1
            renamed[key] = name
            if name in chosen:
                continue
            chosen[name] = wanted
            kind, value = wanted
            if kind in {"username", "password"}:
                if account is not None:
                    bindings[name] = {"record_id": str(account.id), "part": kind}
            elif kind == "invalid":
                bindings[name] = save_test_value(
                    db, settings, plan, job, owner_id, key=name,
                    value=f"not-valid-{secrets.token_hex(4)}@example.test", category="credential",
                )
            elif value:
                bindings[name] = save_test_value(
                    db, settings, plan, job, owner_id, key=name, value=value, category="test_data",
                )
        automation = copy.deepcopy(draft.automation)
        for step in automation["steps"]:
            if step.get("input_key"):
                step["input_key"] = renamed[step["input_key"]]
        case.automation = automation
        case.readiness = "pending"
        case.blocker_reason = None
        prepared += 1
    plan.fixture_bindings = bindings
    plan.status = "draft"
    return prepared
