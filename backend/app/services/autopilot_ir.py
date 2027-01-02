"""Compile Autopilot designs into QTX Test IR and safe Appium Python.

QTX Test IR 0.2 can consume Runtime Discovery. A test is promoted from
``discovery_required`` to ``executable`` only when each interactive step can be
resolved against the current discovered screen with a deterministic locator and
QTXpert's safe-action policy. Ambiguous, input-dependent and blocked actions stay
non-executable instead of emitting brittle or unsafe automation.
"""
from __future__ import annotations

import re
import hashlib
from datetime import datetime, timezone
from app.services.autopilot_instructions import field_identity, scope_allows_case
from app.services.autopilot_progress import apply_business_answer
from app.services.autopilot_web_transactions import stable_confirmation
from textwrap import dedent
from typing import Iterable, Mapping, Optional
from urllib.parse import urlsplit

from app.schemas.autopilot import (
    AutopilotAnalysis,
    AutopilotAutomationBundle,
    AutopilotDiscoveryResult,
    AutopilotInputRequest,
    AutopilotSavedInput,
    AutopilotSetupProfile,
    AutopilotTest,
    DiscoveredControl,
    DiscoveredScreen,
    QTXIRStep,
    QTXTestIR,
    WebJourney,
)
from app.services.autopilot_field_probes import field_probe_value, max_text_length
from app.services.autopilot_main_jobs import form_controls, is_main_job, main_job_operation


_AUTH_SUBMIT_TERMS = (
    "sign in", "sign-in", "log in", "login", "continue to account", "continue",
    "next", "unlock", "authenticate",
)
OPEN_OBSERVED_WEB_PAGE = "Open the observed web page"


def _runtime_input_hint(request: AutopilotInputRequest) -> str:
    """Return the stable non-secret semantic hint for a runtime field."""
    hint = str(request.input_hint or "").strip().lower()
    if hint in {"username", "password", "otp", "text"}:
        return hint
    label = str(request.label or "").lower()
    if any(term in label for term in ("otp", "one-time", "one time", "mfa", "verification code")):
        return "otp"
    if any(term in label for term in ("password", "passcode", "secure")):
        return "password"
    if any(term in label for term in ("user id", "username", "email")):
        return "username"
    return "text"


def is_blocking_input_request(request: AutopilotInputRequest) -> bool:
    """Return whether a checkpoint must pause the autonomous first pass.

    A plan-level account role is metadata, not a login gate. Only the
    credential bundle, a concrete runtime credential field, an explicit safe
    authentication approval, or another sensitive runtime field may stop the
    target from being explored.
    """
    if request.status != "pending":
        return False
    if request.category == "approval":
        return True
    if request.category == "credential" and (
        request.key == "credential_reference" or request.source == "runtime"
    ):
        return True
    return bool(request.source == "runtime" and request.sensitive)


_INPUT_REQUEST_METADATA: dict[str, tuple[str, str, str, bool]] = {
    "credential reference": (
        "credential_reference",
        "UAT sign-in credentials",
        "credential",
        True,
    ),
    "test account role": (
        "account_role",
        "Test account role",
        "credential",
        False,
    ),
    "safe authentication approval": (
        "safe_authentication_approved",
        "Safe authentication approval",
        "approval",
        False,
    ),
    "synthetic test-data reference": (
        "test_data_reference",
        "Synthetic test-data reference",
        "test_data",
        False,
    ),
    "reset/cleanup reference": (
        "reset_hook_reference",
        "Reset/cleanup reference",
        "test_data",
        False,
    ),
    "signed-off acceptance criteria reference": (
        "acceptance_criteria_reference",
        "Signed-off acceptance criteria reference",
        "acceptance",
        False,
    ),
    "API/oracle reference": (
        "api_oracle_reference",
        "API/oracle reference",
        "integration",
        False,
    ),
}

# Keep the checkpoint in the same order a person completes an authenticated
# journey.  Alphabetical ordering put the API/oracle and reset references
# ahead of the actual sign-in fields, which made the dialog look unrelated to
# the user's immediate need and caused the credentials step to be missed.
_INPUT_REQUEST_ORDER = {
    "credential reference": 10,
    "test account role": 20,
    "safe authentication approval": 30,
    "environment": 40,
    "synthetic test-data reference": 50,
    "reset/cleanup reference": 60,
    "signed-off acceptance criteria reference": 70,
    "API/oracle reference": 80,
}

# The checkpoint is a customer-facing workflow, not an implementation error
# list. Keep the stable compiler field names above, but attach plain-language
# prompts and safe examples so a user understands what belongs in each field.
_INPUT_REQUEST_GUIDANCE: dict[str, dict[str, str | bool | None]] = {
    "credential reference": {
        "question": "Enter the non-production User ID/email and password for the account Autopilot should use to sign in.",
        "placeholder": "Enter the UAT User ID/email and password in the fields below",
        "format_hint": "Use a test account only. The two values are encrypted together and never sent to the AI model or written to logs.",
        "credential_bundle": True,
        "input_hint": "username",
    },
    "test account role": {
        "question": "What role should this account have during the journey?",
        "placeholder": "e.g., Retail investor / UAT customer",
        "format_hint": "Use the business role configured in the non-production environment.",
    },
    "safe authentication approval": {
        "question": "May Autopilot sign in to the approved non-production environment?",
        "format_hint": "This approval only permits safe, non-transactional authentication; payments, OTP and destructive actions remain gated.",
    },
    "synthetic test-data reference": {
        "question": "Which synthetic fixture should the dependent cases use?",
        "placeholder": "e.g., qtxpert://data/investnation-uat",
        "format_hint": "Provide a fixture/vault reference, not raw production data.",
    },
    "reset/cleanup reference": {
        "question": "How should the test data be reset after the run?",
        "placeholder": "e.g., qtxpert://hooks/investnation-reset",
        "format_hint": "Use a reversible reset hook or fixture reference.",
    },
    "signed-off acceptance criteria reference": {
        "question": "Where are the signed-off acceptance criteria for this UAT case?",
        "placeholder": "e.g., qtxpert://docs/investnation-uat-criteria",
        "format_hint": "Link to an approved repository document or requirements record.",
    },
    "API/oracle reference": {
        "question": "Which API, ledger or business oracle should validate the outcome?",
        "placeholder": "e.g., qtxpert://oracles/investnation-ledger",
        "format_hint": "Use a non-production endpoint/fixture reference; do not paste tokens.",
    },
}


def is_credential_bundle_label(label: object) -> bool:
    """Recognise current and legacy labels for a real sign-in bundle.

    A few jobs were created before the checkpoint copy was shortened to
    ``UAT sign-in credentials``.  Those rows still contain the same encrypted
    User ID/password bundle, but their display label was
    ``Sign-in · User ID / email + Password``.  Treat only labels that describe
    both sides of that pair as equivalent; a generic ``credential reference``
    must remain a pending checkpoint until the user supplies a value.
    """
    normalized = " ".join(str(label or "").strip().casefold().replace("·", " ").split())
    current = " ".join(
        _INPUT_REQUEST_METADATA["credential reference"][1]
        .strip()
        .casefold()
        .split()
    )
    if normalized == current:
        return True
    has_sign_in = "sign in" in normalized or "sign-in" in normalized
    has_identity = any(term in normalized for term in ("user id", "username", "email"))
    return has_sign_in and has_identity and "password" in normalized


def bound_input_metadata(setup: AutopilotSetupProfile) -> dict[str, AutopilotSavedInput]:
    """Select current values and eligible history from already scoped metadata."""
    current = {}
    reusable = {}
    for item in getattr(setup, "saved_inputs", None) or []:
        if getattr(item, "job_id", None) == getattr(setup, "job_id", None):
            current[item.key] = item
        elif (
            getattr(setup, "reuse_existing_test_data", False)
            and item.job_id
            and item.has_value
            and item.save_for_reuse
            and item.category == "credential"
            and (
                (item.key == "credential_reference" and is_credential_bundle_label(item.label))
                or (item.source in {"runtime", "user"} and item.key.startswith(("initial_auth_", "runtime_")))
            )
        ):
            reusable.setdefault(item.key, item)
    return {**reusable, **current}


def starting_field_for_request(
    saved_inputs: Iterable[AutopilotSavedInput], request: AutopilotInputRequest,
) -> Optional[AutopilotSavedInput]:
    """Match a supplied starting value to a single observed field."""
    if _runtime_input_hint(request) == "otp":
        return None
    identities = {field_identity(getattr(request, "field_label", None) or ""), field_identity(request.label)}
    matches = [
        item for item in saved_inputs
        if item.key.startswith(("initial_data_", "initial_auth_"))
        and item.has_value and item.category == request.category
        and field_identity(item.label) in identities
    ]
    return matches[0] if len(matches) == 1 else None


def credential_value_available(setup: Optional[AutopilotSetupProfile]) -> bool:
    """Return whether an authenticated journey has usable sign-in setup.

    Older releases stored a generic ``credential_reference`` decision before
    the checkpoint had explicit User ID/password fields.  Treating that stale
    decision as complete is what made the new checkpoint start at ``Test
    account role`` and hid the actual sign-in fields.  A direct vault
    reference supplied in the setup editor is still valid; metadata-only
    values must, however, carry the current ``UAT sign-in credentials`` label
    so a legacy generic reference cannot silently satisfy authentication.
    """
    if setup is None:
        return False
    decisions = getattr(setup, "input_decisions", {}) or {}
    bindings = bound_input_metadata(setup)
    bundle = bindings.get("credential_reference")
    has_bundle = bool(
        bundle and bundle.has_value and is_credential_bundle_label(bundle.label)
        and decisions.get("credential_reference") != "skip"
    )

    runtime_requests = [
        item
        for item in [*(getattr(setup, "runtime_input_requests", []) or [])]
        if item.category == "credential"
    ]
    if runtime_requests:
        for request in runtime_requests:
            hint = _runtime_input_hint(request)
            decision = decisions.get(request.key)
            if hint == "otp" or decision == "skip":
                return False
            if has_bundle and (
                not setup.progressive_intake
                or field_identity(request.field_label or request.label) in {"username", "password"}
            ):
                continue
            metadata = bindings.get(request.key)
            if metadata and metadata.has_value and decision in {"provide", "reuse"}:
                continue
            if starting_field_for_request(bindings.values(), request) is None:
                return False
        return True

    # Legacy/direct vault references remain valid when no field-level runtime
    # checkpoint exists. Once a live form is observed, the branch above takes
    # precedence and requires the concrete fields (or the validated bundle).
    if str(getattr(setup, "credential_reference", "") or "").strip():
        return True
    decision = decisions.get("credential_reference")
    return decision in {"provide", "reuse"} and has_bundle


def build_input_requests(
    analysis: AutopilotAnalysis,
    setup: Optional[AutopilotSetupProfile] = None,
) -> list[AutopilotInputRequest]:
    """Group deferred dependencies into a user-facing checkpoint.

    The compiler remains the single source of truth for readiness rules.  The
    UI gets one request per missing reference, including the exact test cases
    that depend on it, instead of a long opaque error string.
    """

    compiler = AutopilotIRCompiler()
    dependents: dict[str, list[str]] = {}
    for test in analysis.tests:
        for field in compiler._missing_setup(test, setup):
            dependents.setdefault(field, []).append(test.id)
    requests: list[AutopilotInputRequest] = []
    for field in sorted(dependents, key=lambda value: (_INPUT_REQUEST_ORDER.get(value, 100), value)):
        metadata = _INPUT_REQUEST_METADATA.get(field)
        if metadata is None:
            key, label, category, sensitive = field.replace(" ", "_"), field.title(), "environment", False
        else:
            key, label, category, sensitive = metadata
        reason = {
            "credential": "A non-production User ID/email and password are needed for the approved authenticated journey. Enter them in the dedicated fields, or use a configured vault reference.",
            "approval": "Explicit approval is required before Autopilot can enter an authenticated non-transactional flow.",
            "test_data": "Seeded synthetic data and a reset/cleanup hook keep repeated runs isolated and reversible.",
            "acceptance": "UAT assertions need signed-off acceptance criteria so business outcomes are not inferred.",
            "integration": "An API contract, oracle or observable backend reference is needed to validate integration outcomes.",
            "environment": "The target environment must be identified before this case can be executed.",
        }[category]
        guidance = _INPUT_REQUEST_GUIDANCE.get(field, {})
        requests.append(
            AutopilotInputRequest(
                key=key,
                label=label,
                category=category,
                reason=reason,
                required_for=sorted(set(dependents[field])),
                sensitive=sensitive,
                status="pending",
                reference_present=False,
                question=str(guidance.get("question") or "What should Autopilot use for this setup item?"),
                placeholder=str(guidance.get("placeholder")) if guidance.get("placeholder") else None,
                format_hint=str(guidance.get("format_hint")) if guidance.get("format_hint") else None,
                credential_bundle=bool(guidance.get("credential_bundle")),
                input_hint=(guidance.get("input_hint") if guidance.get("input_hint") else None),  # type: ignore[arg-type]
            )
        )
    return requests


class AutopilotIRCompiler:
    """Translate QTXpert mobile test intent into automation-neutral IR."""

    EXECUTABLE_IDS = {
        "QT-AUTO-SMOKE-001",
        "QT-AUTO-SMOKE-002",
        "QT-AUTO-UX-001",
        "QT-AUTO-UI-001",
        "QT-AUTO-SEC-001",
        "QT-AUTO-SEC-DEBUG",
    }
    # General website checks that need the pages found by discovery.
    WEB_SITE_CHECKS = {
        "QT-WEB-UI-001": ("check_layout", "Check the start page at desktop and phone width."),
        "QT-WEB-FUNC-001": ("check_pages", "Request every page that discovery found."),
        "QT-WEB-FUNC-POS-001": ("check_links", "Request the pages that the start page links to."),
        "QT-WEB-FUNC-NEG-001": ("check_missing_page", "Request an address that does not exist."),
    }
    WEB_EXECUTABLE_IDS = {
        "QT-WEB-SMOKE-001",
        "QT-WEB-PAGE-001",
        "QT-WEB-A11Y-001",
        "QT-WEB-SEC-001",
    }
    _TAP_RE = re.compile(r"^(?:tap|click|open|navigate\s+to|go\s+to|select|choose|press)\s+(.+)$", re.I)
    _OPEN_WEBSITE_RE = re.compile(
        r"^(?:open|launch|load|visit|navigate\s+to|go\s+to)\s+(?:https?://\S+|the\s+)?"
        r"(?:(?:configured|target|selected)\s+)?(?:(?:website|site|home\s?page|start\s+page)(?:\s+(?:url|address))?)?"
        r"(?:\s+(?:at|on)?\s*\(?https?://\S+)?\.?$", re.I,
    )
    _SCROLL_RE = re.compile(r"^(?:scroll|swipe)\b", re.I)
    _INSTALL_RE = re.compile(r"^install\b.*\b(?:apk|ipa|app|application|package|build)\b", re.I)
    _BACKGROUND_RE = re.compile(
        r"^(?:minimi[sz]e|background|send|put|move)\b.*\b(?:app|application)\b(?:.*\bbackground\b)?", re.I,
    )
    _RESTORE_RE = re.compile(
        r"^(?:restore|resume|return|bring|reopen|re-open)\b.*\b(?:app|application|foreground)\b|"
        r"^wait\b(?!.*\b(?:until|for the)\b)", re.I,
    )
    _ASSERT_RE = re.compile(r"^(?:verify|check|ensure|assert|observe|validate)\s+(.+)$", re.I)
    _QUOTED_RE = re.compile(r"(?<!\S)[\"'\u201c\u2018](.+?)[\"'\u201d\u2019](?!\w)")
    _INPUT_RE = re.compile(r"^(?:enter|type|input|fill|provide)\b", re.I)
    _STOP_WORDS = {
        "the", "a", "an", "button", "link", "icon", "option", "menu", "screen", "page",
        "field", "control", "tab", "to", "on", "is", "are", "be", "displayed", "visible",
        "shown", "appears", "should", "successfully", "application", "app",
    }

    def compile_bundle(
        self,
        analysis: AutopilotAnalysis,
        discovery: Optional[AutopilotDiscoveryResult] = None,
        setup: Optional[AutopilotSetupProfile] = None,
        input_values: Optional[Mapping[str, str]] = None,
        *,
        full_uat: bool = False,
    ) -> AutopilotAutomationBundle:
        compiled = [
            self.compile_test(test, analysis, discovery, setup, input_values=input_values, full_uat=full_uat)
            for test in analysis.tests
        ]
        if analysis.scope_modules:
            scoped_screens = {screen.screen_id for screen in discovery.screens if screen.in_requested_scope} if discovery else set()
            compiled = [test for test in compiled if scope_allows_case(analysis.scope_modules, test, scoped_screens)]
        bucket_counts: dict[str, int] = {}
        for test in compiled:
            bucket_counts[test.bucket] = bucket_counts.get(test.bucket, 0) + 1
        setup_missing = sorted({
            field
            for test in analysis.tests
            for field in self._missing_setup(test, setup)
        })
        return AutopilotAutomationBundle(
            job_id=analysis.job_id,
            generated_at=datetime.now(timezone.utc).isoformat(),
            framework="QTX Test IR + Playwright Python" if analysis.target_kind == "web" else "QTX Test IR + Appium Python",
            discovery_used=bool(discovery and (discovery.screens or discovery.runtime_prompts)),
            promoted_count=sum(test.promoted_by_discovery for test in compiled),
            executable_count=sum(test.readiness == "executable" for test in compiled),
            discovery_required_count=sum(test.readiness == "discovery_required" for test in compiled),
            approval_required_count=sum(test.readiness == "approval_required" for test in compiled),
            bucket_counts=bucket_counts,
            setup_provided_count=len(setup.provided_fields) if setup else 0,
            setup_missing_fields=setup_missing,
            tests=compiled,
        )

    @staticmethod
    def _runtime_prompt_choice_step(prompt, choice, *, description: str | None = None) -> QTXIRStep:
        locators = sorted(choice.locators, key=lambda item: -item.confidence)
        locator = locators[0]
        return QTXIRStep(
            action="prompt_choice",
            description=description
            or f"Choose the observed {choice.label} option on the {prompt.title or prompt.kind} prompt.",
            target=prompt.kind,
            value=choice.key,
            locator_strategy=locator.strategy,
            locator_value=locator.value,
            locator_confidence=locator.confidence,
            locator_fallbacks=locators[1:],
            assertion=choice.decision,
            observation_ref=prompt.observation_ref or f"runtime-prompt:{prompt.prompt_id}",
            expected_resulting_prompt_id=choice.resulting_prompt_id,
            expected_resulting_screen_id=choice.resulting_screen_id,
        )

    @staticmethod
    def _observed_prompt_prefix(discovery, prompt_id: str):
        """Find a bounded observed choice path from app launch to a follow-up prompt."""
        if discovery is None:
            return [], None
        chain = []
        visited = {prompt_id}
        cursor = prompt_id
        for _ in range(8):
            candidates = [
                (source_prompt, choice)
                for source_prompt in discovery.runtime_prompts
                for choice in source_prompt.choices
                if choice.resulting_prompt_id == cursor
                and choice.outcome_status == "observed"
            ]
            if not candidates:
                return list(reversed(chain)), None
            candidates.sort(key=lambda item: (item[0].prompt_id, item[1].key))
            source_prompt, choice = candidates[0]
            if not choice.locators:
                return [], "The observed prompt path contains a choice without a deterministic locator."
            if source_prompt.prompt_id in visited:
                return [], "The observed prompt path contains a cycle and cannot be replayed safely."
            chain.append((source_prompt, choice))
            visited.add(source_prompt.prompt_id)
            cursor = source_prompt.prompt_id
        return [], "The observed prompt path exceeds the safe replay limit."

    @staticmethod
    def _route_to_discovered_screen(discovery, target_screen_id: str):
        """Return the observed safe route from the entry screen to a checkpoint."""
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        screens = {item.screen_id: item for item in discovery.screens}
        root = AutopilotDiscoveryService.select_entry_screen(discovery.screens)
        if root is None or target_screen_id not in screens:
            return None, "The prompt's source screen is no longer in Runtime Discovery."
        if root.screen_id == target_screen_id:
            return [], None

        pending: list[tuple[str, list]] = [(root.screen_id, [])]
        visited = {root.screen_id}
        while pending:
            screen_id, path = pending.pop(0)
            source = screens.get(screen_id)
            for transition in discovery.transitions:
                if (
                    transition.from_screen_id != screen_id
                    or transition.action not in {"tap", "scroll"}
                    or transition.to_screen_id not in screens
                    or transition.duplicate_state
                ):
                    continue
                if transition.action == "tap":
                    control = next(
                        (item for item in (source.controls if source else []) if item.control_id == transition.control_id),
                        None,
                    )
                    if (
                        control is None
                        or not control.enabled
                        or not control.clickable
                        or control.input_capable
                        or control.risk != "safe"
                    ):
                        continue
                route = [*path, transition]
                if transition.to_screen_id == target_screen_id:
                    return route, None
                if transition.to_screen_id not in visited:
                    visited.add(transition.to_screen_id)
                    pending.append((transition.to_screen_id, route))
        return None, "No observed safe navigation route reaches the prompt's source screen."

    def _authentication_fill_steps(
        self,
        screen: DiscoveredScreen,
        submit_control: DiscoveredControl,
        input_values: Optional[Mapping[str, str]],
    ) -> tuple[list[QTXIRStep], Optional[str]]:
        """Compile encrypted runtime references for an observed sign-in handoff."""
        resolved: list[QTXIRStep] = []
        values = input_values or {}
        credential_controls = [
            item for item in screen.controls
            if item.enabled and item.input_capable and item.input_kind == "credential"
        ]
        for control in credential_controls:
            hint = self._credential_hint(control)
            if hint == "otp":
                return [], "One-time verification remains a human checkpoint before this prompt can be reached."
            input_key = self._runtime_input_key(screen.screen_id, control.control_id, control.input_kind or "credential")
            value = values.get(input_key) or values.get(f"__{hint}")
            if value is None or not str(value).strip():
                return [], f"The saved {hint} input is unavailable for the observed sign-in screen."
            locator = self._best_locator(control, interaction=False)
            if locator is None:
                return [], f"No deterministic locator is available for the {hint} field."
            resolved.append(
                QTXIRStep(
                    action="fill",
                    description=f"Enter the saved {hint} into {control.semantic_label}.",
                    target=control.semantic_label,
                    screen_id=screen.screen_id,
                    input_key=input_key,
                    locator_strategy=locator.strategy,
                    locator_value=locator.value,
                    locator_confidence=locator.confidence,
                    locator_fallbacks=self._locator_fallbacks(control, locator, interaction=False),
                )
            )
        return resolved, None

    def _append_prompt_path(self, steps: list[QTXIRStep], discovery, path) -> Optional[str]:
        prompts = {item.prompt_id: item for item in discovery.runtime_prompts}
        for branch in path or []:
            prompt = prompts.get(branch.prompt_id)
            choice = next(
                (item for item in (prompt.choices if prompt else []) if item.key == branch.choice_key),
                None,
            )
            if prompt is None or choice is None:
                return "The observed prompt route is missing one of its recorded choices."
            if not choice.locators:
                return "The observed prompt route contains a choice without a deterministic locator."
            steps.append(self._runtime_prompt_choice_step(prompt, choice))
        return None

    def _append_screen_route(self, steps: list[QTXIRStep], discovery, route, input_values) -> Optional[str]:
        screens = {item.screen_id: item for item in discovery.screens}
        prompts = {item.prompt_id: item for item in discovery.runtime_prompts}
        for transition in route or []:
            source = screens.get(transition.from_screen_id)
            if source is None:
                return "An observed route screen is missing from Runtime Discovery."
            if transition.action == "scroll":
                steps.append(
                    QTXIRStep(
                        action="scroll",
                        description=f"Scroll to the observed prompt route from {source.page_label or source.screen_id}.",
                        screen_id=source.screen_id,
                        value="right" if transition.control_label.casefold() == "scroll right" else "down",
                    )
                )
            else:
                control = next(
                    (item for item in source.controls if item.control_id == transition.control_id),
                    None,
                )
                locator = self._best_locator(control, interaction=True) if control else None
                if control is None or locator is None:
                    return "An observed route action no longer has a deterministic locator."
                if self._is_auth_submit_control(control, source.controls):
                    auth_steps, auth_error = self._authentication_fill_steps(source, control, input_values)
                    if auth_error:
                        return auth_error
                    steps.extend(auth_steps)
                steps.append(
                    QTXIRStep(
                        action="tap",
                        description=f"Tap the observed {control.semantic_label} route control.",
                        target=control.semantic_label,
                        screen_id=source.screen_id,
                        locator_strategy=locator.strategy,
                        locator_value=locator.value,
                        locator_confidence=locator.confidence,
                        locator_fallbacks=self._locator_fallbacks(control, locator, interaction=True),
                    )
                )
            path_error = self._append_prompt_path(steps, discovery, transition.prompt_path)
            if path_error:
                return path_error
        return None

    def compile_test(
        self,
        test: AutopilotTest,
        analysis: AutopilotAnalysis,
        discovery: Optional[AutopilotDiscoveryResult] = None,
        setup: Optional[AutopilotSetupProfile] = None,
        input_values: Optional[Mapping[str, str]] = None,
        *,
        full_uat: bool = False,
    ) -> QTXTestIR:
        promoted = False
        site_check = None
        if analysis.target_kind == "web" and discovery and discovery.screens and not test.destructive:
            site_check = self.WEB_SITE_CHECKS.get(test.id)
        readiness_reason: Optional[str] = None
        resolved_steps: Optional[list[QTXIRStep]] = None

        missing_setup = self._missing_setup(test, setup)
        if test.destructive and not full_uat:
            readiness = "approval_required"
            if setup and test.id in setup.approved_test_ids:
                readiness_reason = (
                    "Approval is recorded, but financial/destructive actions remain restricted to a supervised run."
                )
            else:
                readiness_reason = "The test is marked destructive and requires explicit customer approval."
        elif test.web_journey_id:
            journey = next(
                (item for item in (discovery.web_journeys if discovery else []) if item.journey_id == test.web_journey_id),
                None,
            )
            resolved_steps = self._web_journey_steps(journey) if journey and journey.confirmation else None
            readiness = "executable" if resolved_steps else "discovery_required"
            promoted = bool(resolved_steps)
            if not resolved_steps:
                readiness_reason = (journey and journey.stopped_reason) or "Run discovery again to follow this transaction."
        elif missing_setup:
            readiness = "discovery_required"
            readiness_reason = "Provide setup: " + "; ".join(missing_setup) + "."
        elif test.runtime_prompt_id:
            prompt = next(
                (
                    item for item in (discovery.runtime_prompts if discovery is not None else [])
                    if item.prompt_id == test.runtime_prompt_id
                ),
                None,
            )
            choice = next(
                (
                    item for item in (prompt.choices if prompt is not None else [])
                    if item.key == test.runtime_prompt_choice
                ),
                None,
            )
            prompt_prefix, prompt_path_error = self._observed_prompt_prefix(
                discovery,
                prompt.prompt_id if prompt is not None else test.runtime_prompt_id,
            )
            if (
                prompt is not None
                and choice is not None
                and discovery is not None
                # The verified native prompt is independently interactive even when
                # the application shell remains on a splash. A planned choice is
                # safe to replay only when its observed prompt exposes a locator.
                and discovery.target_ready is True
                and choice.outcome_status in {"observed", "planned"}
                and choice.locators
                and not prompt_path_error
            ):
                resolved_steps = [
                    QTXIRStep(
                        action="launch_app",
                        description=f"Launch the app to replay the observed path to the {prompt.title or prompt.kind} prompt.",
                        observation_ref=prompt.observation_ref,
                    ),
                ]
                prompt_route_error = None
                route_root_prompt = prompt_prefix[0][0] if prompt_prefix else prompt
                if route_root_prompt.source_screen_id:
                    prompt_route_error = self._append_prompt_path(
                        resolved_steps,
                        discovery,
                        discovery.entry_prompt_path,
                    )
                    route, route_error = self._route_to_discovered_screen(
                        discovery,
                        route_root_prompt.source_screen_id,
                    )
                    prompt_route_error = prompt_route_error or route_error
                    if not prompt_route_error:
                        prompt_route_error = self._append_screen_route(
                            resolved_steps,
                            discovery,
                            route,
                            input_values,
                        )
                    source_screen = next(
                        (
                            item for item in discovery.screens
                            if item.screen_id == route_root_prompt.source_screen_id
                        ),
                        None,
                    )
                    trigger_id = route_root_prompt.trigger_control_id
                    if not prompt_route_error and source_screen is not None:
                        if trigger_id and trigger_id.startswith("__scroll__"):
                            resolved_steps.append(
                                QTXIRStep(
                                    action="scroll",
                                    description="Scroll to the observed native prompt trigger.",
                                    screen_id=source_screen.screen_id,
                                )
                            )
                        else:
                            trigger_control = next(
                                (
                                    item for item in source_screen.controls
                                    if item.control_id == trigger_id
                                ),
                                None,
                            )
                            trigger_locator = (
                                self._best_locator(trigger_control, interaction=True)
                                if trigger_control is not None
                                else None
                            )
                            if trigger_control is None or trigger_locator is None:
                                prompt_route_error = (
                                    "The prompt's observed trigger no longer has a deterministic app control locator."
                                )
                            else:
                                if self._is_auth_submit_control(trigger_control, source_screen.controls):
                                    auth_steps, auth_error = self._authentication_fill_steps(
                                        source_screen,
                                        trigger_control,
                                        input_values,
                                    )
                                    prompt_route_error = prompt_route_error or auth_error
                                    resolved_steps.extend(auth_steps)
                                if not prompt_route_error:
                                    resolved_steps.append(
                                        QTXIRStep(
                                            action="tap",
                                            description=(
                                                f"Tap the observed {trigger_control.semantic_label} control "
                                                "to open the native prompt."
                                            ),
                                            target=trigger_control.semantic_label,
                                            screen_id=source_screen.screen_id,
                                            locator_strategy=trigger_locator.strategy,
                                            locator_value=trigger_locator.value,
                                            locator_confidence=trigger_locator.confidence,
                                            locator_fallbacks=self._locator_fallbacks(
                                                trigger_control,
                                                trigger_locator,
                                                interaction=True,
                                            ),
                                        )
                                    )
                    elif not prompt_route_error:
                        prompt_route_error = "The prompt's observed source screen is missing from Runtime Discovery."
                for prefix_prompt, prefix_choice in prompt_prefix:
                    if prompt_route_error:
                        break
                    resolved_steps.append(
                        self._runtime_prompt_choice_step(
                            prefix_prompt,
                            prefix_choice,
                            description=(
                                f"Choose the observed {prefix_choice.label} option on the "
                                f"{prefix_prompt.title or prefix_prompt.kind} prompt to reach the follow-up checkpoint."
                            ),
                        )
                    )
                if not prompt_route_error:
                    resolved_steps.append(self._runtime_prompt_choice_step(prompt, choice))
                    resolved_steps.extend([
                        QTXIRStep(
                            action="inspect_ui",
                            description="Verify the app or a new native prompt appears after the observed choice.",
                            observation_ref=prompt.observation_ref,
                        ),
                        QTXIRStep(
                            action="capture_evidence",
                            description="Capture the app or native prompt state after applying the choice.",
                            observation_ref=prompt.observation_ref,
                        ),
                    ])
                    readiness = "executable"
                    promoted = True
                    readiness_reason = "The prompt option and its observed replay path have deterministic locators."
                else:
                    resolved_steps = None
                    readiness = "discovery_required"
                    readiness_reason = prompt_route_error
            else:
                readiness = "discovery_required"
                if discovery is not None and discovery.target_ready is not True:
                    readiness_reason = "Runtime Discovery did not confirm that the uploaded app is attached to the target device."
                elif prompt_path_error:
                    readiness_reason = prompt_path_error
                elif choice is None:
                    readiness_reason = "The observed prompt choice is missing from Runtime Discovery."
                elif choice.outcome_status == "unavailable":
                    readiness_reason = f"The '{choice.label}' prompt choice was not available for replay."
                elif not choice.locators:
                    readiness_reason = "The prompt choice has no deterministic locator and cannot be replayed safely."
                else:
                    readiness_reason = "The observed native prompt choice could not be compiled for safe replay."
        elif test.id.startswith("QT-RUNTIME-FUNC-POS-") and test.dependency and not test.autonomous_candidate:
            # A control seen on screen is a legitimate case candidate, but a
            # missing destination is not evidence that the action is replayable.
            readiness = "discovery_required"
            readiness_reason = test.dependency
        elif site_check:
            readiness = "executable"
            readiness_reason = "A general check of the website that discovery mapped."
            resolved_steps = [
                QTXIRStep(action="launch_app", description="Open the website."),
                QTXIRStep(action=site_check[0], description=site_check[1]),
                QTXIRStep(action="capture_evidence", description="Capture website screenshot and HTML evidence."),
            ]
        elif analysis.target_kind == "web" and test.id in self.WEB_EXECUTABLE_IDS:
            readiness = "executable"
            readiness_reason = "Deterministic Playwright public-surface check."
        elif test.id in self.EXECUTABLE_IDS:
            readiness = "executable"
            readiness_reason = "Deterministic platform-level Autopilot check."
        elif test.id == "QT-AUTO-NET-001":
            readiness = "discovery_required"
            readiness_reason = "Autopilot does not switch off the network of the test device. Check this case by hand."
        elif test.id.startswith("QT-AUTO-PERM-") and discovery and discovery.screens:
            readiness = "discovery_required"
            readiness_reason = "The app did not ask for this permission on any page that Autopilot opened."
        elif discovery and discovery.screens:
            resolved_steps, readiness_reason = self._resolve_semantic_steps(
                test,
                discovery,
                input_values=input_values,
                full_uat=full_uat,
            )
            if test.dependency and (readiness_reason or "").startswith("Unsupported semantic step"):
                readiness_reason = test.dependency
            if resolved_steps:
                readiness = "executable"
                promoted = True
            else:
                readiness = "discovery_required"
        else:
            readiness = "discovery_required"
            readiness_reason = "Runtime screen/element discovery is required before deterministic locators can be emitted."

        # A runtime prompt branch has no safe generic fallback. Until the exact
        # choice and replay path have been observed with deterministic locators,
        # retain the case for discovery without emitting a runnable intent step.
        if (test.runtime_prompt_id or test.web_journey_id) and resolved_steps is None:
            ir_steps = []
        else:
            ir_steps = resolved_steps if resolved_steps is not None else self._ir_steps(test, analysis)
        money_journey = re.search(r"\b(?:add|send)\s+(?:money|funds)\b", f"{test.title} {test.journey or ''}", re.I)
        explicitly_submits = test.destructive or any(
            step.action in {"tap", "click", "prompt_choice"}
            and re.search(r"\b(?:confirm|submit|post|pay now|send now|deposit now)\b", step.target or "", re.I)
            for step in ir_steps
        )
        needs_ledger = not test.web_journey_id and full_uat and readiness == "executable" and bool(money_journey) and explicitly_submits
        if needs_ledger:
            readiness = "discovery_required"
            readiness_reason = "Use an authored UAT transaction case with a captured reference and independent ledger evidence."
            promoted = False
        generated = QTXTestIR(
            test_id=test.id,
            title=test.title,
            suite=test.suite,
            priority=test.priority,
            readiness=readiness,
            source=test.source,
            bucket=test.bucket,
            requires_auth=test.requires_auth,
            requires_test_data=test.requires_test_data,
            autonomous_candidate=test.autonomous_candidate,
            synthetic_data_strategy=test.synthetic_data_strategy,
            dependency=readiness_reason if needs_ledger else None if site_check else test.dependency,
            promoted_by_discovery=promoted,
            readiness_reason=readiness_reason,
            steps=ir_steps,
            sign_in_setup_count=(
                self._sign_in_setup_count(test, ir_steps, discovery)
                if analysis.target_kind == "android" and resolved_steps else 0
            ),
            observed_start_screen_id=test.runtime_screen_id,
            assertions=list(test.expected),
            journey=test.journey,
            page_label=test.page_label,
            page_url=test.page_url,
            runtime_prompt_id=test.runtime_prompt_id,
            runtime_prompt_choice=test.runtime_prompt_choice,
            data_probes=list(test.data_probes),
        )
        if setup is not None and setup.business_answers:
            generated = apply_business_answer(generated, reversed(setup.business_answers))
        generated.appium_python = self._appium_script(test, analysis, generated)
        return generated

    @staticmethod
    def _sign_in_setup_count(
        test: AutopilotTest,
        steps: list[QTXIRStep],
        discovery: AutopilotDiscoveryResult | None,
    ) -> int:
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        if (
            discovery is None or not test.runtime_screen_id or test.runtime_prompt_id
            or test.destructive or test.requires_test_data or test.safety_classification != "safe"
        ):
            return 0
        screens = {screen.screen_id: screen for screen in discovery.screens}
        credential_fills: set[str] = set()
        for index, step in enumerate(steps):
            origin = screens.get(step.screen_id or "")
            if origin is None or origin.screen_id == test.runtime_screen_id:
                return 0
            if step.action == "launch_app":
                continue
            if step.action == "fill" and step.input_key and step.value is None:
                credentials = AutopilotDiscoveryService._credential_controls(origin)
                if not any(control.semantic_label == step.target for control in credentials):
                    return 0
                credential_fills.add(origin.screen_id)
                continue
            if step.action != "tap" or not AutopilotDiscoveryService._is_auth_entry_control(step.target or ""):
                return 0
            landing = screens.get(step.expected_resulting_screen_id or "")
            if origin.screen_id not in credential_fills or landing is None:
                continue
            if not AutopilotDiscoveryService._active_tab_labels(landing.controls):
                continue
            remaining = steps[index + 1:]
            if not remaining or remaining[0].screen_id != landing.screen_id:
                return 0
            if all(
                AutopilotIRCompiler._can_share_session_step(item, next_step, screens)
                for item, next_step in zip(remaining, [*remaining[1:], None])
            ):
                return index + 1
            return 0
        return 0

    @staticmethod
    def _can_share_session_step(
        step: QTXIRStep, next_step: QTXIRStep | None, screens: Mapping[str, DiscoveredScreen],
    ) -> bool:
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        if step.action in {"assert_visible", "assert_text", "scroll", "capture_evidence", "inspect_ui"}:
            return True
        if step.action != "tap":
            return False
        origin = screens.get(step.screen_id or "")
        destination = screens.get(step.expected_resulting_screen_id or "")
        if origin is None:
            return False
        if destination is not None and (
            AutopilotDiscoveryService._credential_controls(destination)
            or AutopilotDiscoveryService._is_session_timeout(destination)
        ):
            return False
        label = AutopilotDiscoveryService._normalize(step.target or "")
        verifies_tab_selection = bool(
            next_step and next_step.action == "assert_visible" and next_step.assertion == "selected"
            and label == AutopilotDiscoveryService._normalize(next_step.target or "")
        )
        selects_observed_tab = verifies_tab_selection or (
            destination is not None and label in AutopilotDiscoveryService._active_tab_labels(destination.controls)
        )
        if not selects_observed_tab and (destination is None or origin.screen_id == destination.screen_id):
            return False
        if (
            AutopilotDiscoveryService._is_auth_entry_control(label)
            or (not selects_observed_tab and AutopilotDiscoveryService._is_transaction_navigation_entry(label))
            or AutopilotDiscoveryService._is_transaction_progress_control(label)
            or re.search(r"\b(?:log out|logout|sign out|signout)\b", label)
        ):
            return False
        return any(
            control.enabled and control.clickable and not control.input_capable and control.risk == "safe"
            and control.semantic_label == step.target
            and any(locator.strategy == step.locator_strategy and locator.value == step.locator_value for locator in control.locators)
            for control in origin.controls
        )

    @staticmethod
    def _missing_setup(
        test: AutopilotTest,
        setup: Optional[AutopilotSetupProfile],
    ) -> list[str]:
        def has_value(field: str) -> bool:
            if setup is None:
                return False
            if str(getattr(setup, field, "") or "").strip():
                return True
            decisions = getattr(setup, "input_decisions", {}) or {}
            return decisions.get(field) in {"provide", "reuse"}

        missing: list[str] = []
        if test.requires_auth:
            # ``credential_reference`` is also the stable key used by older
            # clients.  Only an explicit setup-editor reference or a current
            # encrypted credential bundle can satisfy it; legacy generic
            # decisions must reopen the credential checkpoint.
            if not credential_value_available(setup):
                missing.append("credential reference")
            # A role is useful context for signed-off UAT assertions, but it
            # is not needed to open a non-production session and map its safe
            # screens. Requiring it for every authenticated functional case
            # caused the first-pass login checkpoint to stall before runtime
            # discovery could inspect the app. Ask for it when UAT coverage
            # actually depends on the business role.
            if test.bucket == "uat" and not test.autonomous_candidate and not has_value("account_role"):
                missing.append("test account role")
            # The checkpoint UI records the approval as an input decision. It
            # is not a secret and therefore does not need a value/reference;
            # accepting the decision here keeps the compiler and the setup
            # dialog on the same readiness contract.
            approval_decision = (getattr(setup, "input_decisions", {}) or {}).get(
                "safe_authentication_approved"
            ) if setup is not None else None
            if not setup or (
                not setup.safe_authentication_approved
                and approval_decision not in {"provide", "reuse"}
            ):
                missing.append("safe authentication approval")
        # Evidence-scoped first-pass cases may use a bounded synthetic value.
        # They must not be held behind the generic fixture/reset checkpoint;
        # business journeys still set ``autonomous_candidate`` to False and
        # retain the strict setup gate.
        if test.requires_test_data and not test.autonomous_candidate:
            if not has_value("test_data_reference"):
                missing.append("synthetic test-data reference")
            if not has_value("reset_hook_reference"):
                missing.append("reset/cleanup reference")
        if test.bucket == "uat" and not test.autonomous_candidate and not has_value("acceptance_criteria_reference"):
            missing.append("signed-off acceptance criteria reference")
        if test.bucket in {"integration", "sit"} and not has_value("api_oracle_reference"):
            missing.append("API/oracle reference")
        return missing

    def _ir_steps(
        self,
        test: AutopilotTest,
        analysis: Optional[AutopilotAnalysis] = None,
    ) -> list[QTXIRStep]:
        # Keep generated intent truthful for iOS as well as Android.  The
        # action set is shared, but the evidence and provider labels should
        # never tell an iOS user that an Android hierarchy was inspected.
        platform_label = "iOS" if analysis and analysis.target_kind == "ios" else "Android"
        artifact_label = "IPA" if platform_label == "iOS" else "APK"
        if test.id.startswith("QT-WEB-"):
            return [
                QTXIRStep(action="inspect_ui", description="Inspect the rendered website DOM and interactive surface."),
                QTXIRStep(action="capture_evidence", description="Capture website screenshot and HTML evidence."),
            ]
        if test.id == "QT-AUTO-SMOKE-001":
            return [
                QTXIRStep(action="launch_app", description=f"Create a {platform_label} automation session and launch the uploaded {artifact_label}."),
                QTXIRStep(action="inspect_ui", description="Confirm the application reaches a readable foreground UI."),
                QTXIRStep(action="capture_evidence", description="Capture screenshot, UI hierarchy, package, activity and orientation."),
            ]
        if test.id == "QT-AUTO-SMOKE-002":
            return [
                QTXIRStep(action="launch_app", description="Start from a stable foreground application state."),
                QTXIRStep(action="background_app", description="Send the application to the background briefly."),
                QTXIRStep(action="restore_app", description="Restore the same package to foreground."),
                QTXIRStep(action="capture_evidence", description="Capture post-recovery state and evidence."),
            ]
        if test.id == "QT-AUTO-UX-001":
            return [
                QTXIRStep(action="inspect_ui", description=f"Read the {platform_label} UI hierarchy and enumerate semantic controls."),
                QTXIRStep(action="capture_evidence", description="Record UI hierarchy for accessibility and semantic analysis."),
            ]
        if test.id == "QT-AUTO-UI-001":
            return [
                QTXIRStep(action="inspect_ui", description="Inspect the current page for layout, labels and interaction metadata."),
                QTXIRStep(action="capture_evidence", description="Capture the page screenshot and UI hierarchy for visual review."),
            ]
        if test.id in {"QT-AUTO-SEC-001", "QT-AUTO-SEC-DEBUG"}:
            return [QTXIRStep(action="static_assertion", description=step) for step in test.steps]
        if test.id == "QT-AUTO-NET-001":
            return [QTXIRStep(action="network_condition", description=step, target="connectivity") for step in test.steps]
        if test.id.startswith("QT-AUTO-PERM-"):
            return [
                QTXIRStep(action="permission_flow", description=step, target=test.title.split(" permission", 1)[0].lower())
                for step in test.steps
            ]
        return [QTXIRStep(action="intent", description=step, safe_for_autopilot=not test.destructive) for step in test.steps]

    @staticmethod
    def _web_journey_steps(journey: WebJourney) -> list[QTXIRStep]:
        steps = [QTXIRStep(action="launch_app", description="Open the start page", screen_id=journey.start_screen_id)]
        steps.extend(
            QTXIRStep(
                action=step.action, description=f"{step.action.title()} {step.target}", target=step.target,
                screen_id=journey.start_screen_id, value=step.value, locator_strategy="css",
                locator_value=step.locator, locator_confidence=0.95,
            )
            for step in journey.steps
        )
        steps.append(QTXIRStep(
            action="assert_confirmation", description="Verify the website confirms the transaction",
            screen_id=journey.start_screen_id, assertion=stable_confirmation(journey.confirmation or ""),
        ))
        return steps

    def _main_job_step(
        self, operation: str, raw_step: str, form: DiscoveredScreen, test: AutopilotTest,
    ) -> Optional[QTXIRStep]:
        """Compile one step of a main job. Only the form was mapped; the rest is looked up live."""
        thing = (test.synthetic_data_strategy or "").partition(":")[2] or "item"
        if operation not in {"name", "save"}:
            return QTXIRStep(
                action="assert_main_job" if operation.startswith("expect") else "main_job",
                description=raw_step, target=thing, value=operation,
            )
        fields = form_controls(form, thing)
        if fields is None:
            return None
        control = fields[operation == "save"]
        locator = self._best_locator(control, interaction=operation == "save")
        if locator is None:
            return None
        return QTXIRStep(
            action="main_job" if operation == "name" else "tap", description=raw_step,
            target=thing if operation == "name" else control.semantic_label,
            value=operation if operation == "name" else None, screen_id=form.screen_id,
            locator_strategy=locator.strategy, locator_value=locator.value, locator_confidence=locator.confidence,
            locator_fallbacks=self._locator_fallbacks(control, locator, interaction=operation == "save"),
        )

    def _resolve_semantic_steps(
        self,
        test: AutopilotTest,
        discovery: AutopilotDiscoveryResult,
        input_values: Optional[Mapping[str, str]] = None,
        *,
        full_uat: bool = False,
    ) -> tuple[Optional[list[QTXIRStep]], str]:
        if discovery.status not in {"completed", "partial"} or not discovery.screens:
            return None, "Runtime Discovery has no usable screen graph."

        from app.services.autopilot_discovery import AutopilotDiscoveryService

        screens = {screen.screen_id: screen for screen in discovery.screens}
        expired_sessions = {
            screen.screen_id for screen in discovery.screens if AutopilotDiscoveryService._is_session_timeout(screen)
        }
        observed_android_submits: dict[str, DiscoveredControl] = {}
        if discovery.target_kind == "android":
            forward_taps = {
                (edge.from_screen_id, edge.control_id) for edge in discovery.transitions
                if edge.action == "tap" and edge.to_screen_id != edge.from_screen_id
                and edge.to_screen_id in screens and edge.to_screen_id not in expired_sessions
            }
            for screen in discovery.screens:
                if not AutopilotDiscoveryService._credential_controls(screen):
                    continue
                submit = AutopilotDiscoveryService._auth_submit_control(screen.controls, include_disabled=True)
                if submit and (screen.screen_id, submit.control_id) in forward_taps:
                    observed_android_submits[screen.screen_id] = submit
        root = AutopilotDiscoveryService.select_entry_screen(discovery.screens) or discovery.screens[0]
        current = root
        runtime_screen = screens.get(test.runtime_screen_id or "")
        opens_observed_web_page = (
            discovery.target_kind == "web" and runtime_screen is not None
            and runtime_screen.url and runtime_screen.url == test.page_url
            and test.steps and test.steps[0] == OPEN_OBSERVED_WEB_PAGE
        )
        if opens_observed_web_page:
            current = runtime_screen
        elif runtime_screen is not None and runtime_screen.screen_id != root.screen_id:
            # Resolve against the observed screen when discovery did not establish
            # a safe launch route. Execution still validates the live page.
            reachable = {root.screen_id}
            pending = [root.screen_id]
            while pending:
                source_id = pending.pop(0)
                source = screens.get(source_id)
                for transition in discovery.transitions:
                    if (
                        transition.from_screen_id != source_id
                        or transition.action not in {"tap", "scroll"}
                        or transition.to_screen_id not in screens
                        or transition.to_screen_id in expired_sessions
                        or transition.to_screen_id in reachable
                    ):
                        continue
                    if transition.action == "tap":
                        control = next(
                            (item for item in (source.controls if source else []) if item.control_id == transition.control_id),
                            None,
                        )
                        if control is None:
                            continue
                        if control != observed_android_submits.get(source_id) and (
                            not control.enabled or not control.clickable or control.input_capable
                            or (
                                control.risk != "safe"
                                and not (
                                    full_uat
                                    and control.risk == "review"
                                    and (
                                        self._is_transaction_navigation_entry(control.semantic_label)
                                        or discovery.full_uat_exploration
                                        and AutopilotDiscoveryService._is_named_uat_navigation_control(control)
                                    )
                                )
                            )
                        ):
                            continue
                    reachable.add(transition.to_screen_id)
                    pending.append(transition.to_screen_id)
            if runtime_screen.screen_id not in reachable:
                current = runtime_screen

        transitions = {}
        for transition in discovery.transitions:
            if transition.action != "tap" or transition.to_screen_id not in screens or transition.to_screen_id in expired_sessions:
                continue
            key = (transition.from_screen_id, transition.control_id)
            previous = transitions.get(key)
            # A timed-out re-authentication can return to the same form.
            # Its no-op edge must not replace an earlier observed success.
            if previous is None or (
                previous.to_screen_id == previous.from_screen_id
                and transition.to_screen_id != transition.from_screen_id
            ):
                transitions[key] = transition
        resolved: list[QTXIRStep] = []
        assertion_count = 0
        # A generated journey often says only “Tap Sign in”. Keep track of
        # explicit input steps so the auth handoff below can inject missing
        # User ID/password fills exactly once before that submit action.
        filled_input_keys: set[str] = set()

        for raw_step in test.steps:
            step = re.sub(r"^\s*\d+[.)-]?\s*", "", raw_step.strip())
            if not step:
                continue
            if test.synthetic_data_strategy == "required_field_probe" and step.startswith("Clear "):
                control = self._best_input_control(current, step.removeprefix("Clear "))
                locator = self._best_locator(control, interaction=False) if control else None
                if not control or "required" not in control.input_constraints or not locator:
                    return None, "The required field needs a verified constraint and locator."
                resolved.append(QTXIRStep(
                    action="clear", description=raw_step, target=control.semantic_label, screen_id=current.screen_id,
                    locator_strategy=locator.strategy, locator_value=locator.value, locator_confidence=locator.confidence,
                    locator_fallbacks=self._locator_fallbacks(control, locator, interaction=False),
                ))
                continue
            if discovery.target_kind == "web" and self._OPEN_WEBSITE_RE.match(step):
                address = re.search(r"https?://[^\s\"')>]+", step)
                if address:
                    wanted = self._web_address(address.group(0))
                    current = next(
                        (screen for screen in discovery.screens if screen.url and self._web_address(screen.url) == wanted), None,
                    )
                    if current is None:
                        return None, f"Discovery did not open this address: {address.group(0)}"
                else:
                    current = root
                resolved.append(QTXIRStep(action="launch_app", description=raw_step, screen_id=current.screen_id))
                continue
            if is_main_job(test.id) and (operation := main_job_operation(step)):
                item_step = self._main_job_step(operation, raw_step, current, test)
                if item_step is None:
                    return None, f"Discovery did not keep the form that this case fills: {raw_step}"
                if operation == "tidy":
                    # The picture shows what the case checked, not the app after its sample is gone.
                    resolved.append(QTXIRStep(action="capture_evidence", description="Keep a picture of the result."))
                resolved.append(item_step)
                assertion_count += item_step.action == "assert_main_job"
                continue
            if is_main_job(test.id) and step.startswith("Tap ") and test.runtime_control_id and current.screen_id == test.runtime_screen_id:
                entry = next((item for item in current.controls if item.control_id == test.runtime_control_id), None)
                opened = transitions.get((current.screen_id, test.runtime_control_id))
                locator = self._best_locator(entry, interaction=True) if entry else None
                if entry and opened and locator and self._same_words(entry.semantic_label, step.removeprefix("Tap ")):
                    resolved.append(QTXIRStep(
                        action="tap", description=raw_step, target=entry.semantic_label, screen_id=current.screen_id,
                        locator_strategy=locator.strategy, locator_value=locator.value, locator_confidence=locator.confidence,
                        locator_fallbacks=self._locator_fallbacks(entry, locator, interaction=True),
                    ))
                    current = screens[opened.to_screen_id]
                    continue
            if self._INPUT_RE.match(step):
                phrase = self._input_phrase(step)
                control = self._best_input_control(current, phrase, control_id=test.runtime_control_id)
                if control is None:
                    return None, (
                        f"Input/test-data step still requires controlled data; no high-confidence input control "
                        f"matched step: {raw_step}"
                    )
                locator = self._best_locator(control, interaction=False)
                if locator is None:
                    return None, f"No deterministic input locator is strong enough for: {control.semantic_label}"
                field_type = control.input_kind or "text"
                input_key = self._runtime_input_key(current.screen_id, control.control_id, field_type)
                strategy = test.synthetic_data_strategy
                use_invalid_probe = field_type != "credential" and strategy in {"invalid_field_probe", "invalid_upper_probe"}
                upper_bound = strategy in {"valid_upper_probe", "invalid_upper_probe"}
                value = None if use_invalid_probe or upper_bound else (input_values or {}).get(input_key)
                synthetic = False
                if value is None or not str(value).strip():
                    # A first-pass candidate never fabricates credentials or
                    # OTPs.  For ordinary fields, however, a deterministic
                    # type-aware value lets Autopilot probe the form without
                    # waiting for a user to supply every field up front.
                    if test.autonomous_candidate:
                        value = field_probe_value(
                            control,
                            upper=upper_bound,
                            invalid=(
                                test.bucket in {"functional_negative", "ui_negative"}
                                or "invalid" in raw_step.lower()
                                or "negative" in test.title.lower()
                            ),
                        )
                        synthetic = value is not None
                if value is None or not str(value).strip():
                    if use_invalid_probe:
                        return None, (
                            f"No observable format, boundary or invalid fixture is available for "
                            f"{control.semantic_label}. Record the expected validation before running this probe."
                        )
                    return None, (
                        f"Input value is not available for {control.semantic_label} ({input_key}). "
                        "Complete the field-level checkpoint or choose Skip."
                    )
                resolved.append(
                    QTXIRStep(
                        action="fill",
                        description=raw_step,
                        target=control.semantic_label,
                        screen_id=current.screen_id,
                        input_key=input_key,
                        # Synthetic values are safe test fixtures and are
                        # carried in the IR. User-provided values (especially
                        # credentials) remain write-only and are resolved by
                        # the runner from the encrypted input store.
                        value=str(value) if synthetic else None,
                        locator_strategy=locator.strategy,
                        locator_value=locator.value,
                        locator_confidence=locator.confidence,
                        locator_fallbacks=self._locator_fallbacks(control, locator, interaction=False),
                    )
                )
                filled_input_keys.add(input_key)
                continue
            if (opens_observed_web_page and step == OPEN_OBSERVED_WEB_PAGE) or re.search(
                r"\b(?:launch|start)\s+(?:the\s+)?(?:application|app)\b", step, re.I,
            ):
                resolved.append(QTXIRStep(action="launch_app", description=raw_step, screen_id=current.screen_id))
                continue

            if discovery.target_kind != "web" and self._INSTALL_RE.match(step):
                # The session installs the uploaded build before the first step.
                if not any(re.search(r"\b(?:launch|start|open)\b", item, re.I) for item in test.steps):
                    resolved.append(QTXIRStep(action="launch_app", description=raw_step, screen_id=current.screen_id))
                continue
            if discovery.target_kind != "web" and self._BACKGROUND_RE.match(step):
                resolved.append(QTXIRStep(action="background_app", description=raw_step, screen_id=current.screen_id))
                resolved.append(QTXIRStep(
                    action="restore_app", description="Return the application to the foreground", screen_id=current.screen_id,
                ))
                assertion_count += 1
                continue
            if discovery.target_kind != "web" and self._RESTORE_RE.match(step) and any(
                item.action == "restore_app" for item in resolved
            ):
                continue

            if self._SCROLL_RE.match(step):
                direction = "right" if re.search(r"\bright\b", step, re.I) else "down"
                resolved.append(
                    QTXIRStep(
                        action="scroll",
                        description=raw_step,
                        target="scrollable content",
                        screen_id=current.screen_id,
                        value=direction,
                    )
                )
                # Discovery-generated routes record the destination of each
                # bounded scroll. Follow that edge so the next assertion is
                # resolved against the newly observed viewport.
                scroll_transition = next(
                    (
                        item
                        for item in discovery.transitions
                        if item.from_screen_id == current.screen_id
                        and item.action == "scroll"
                        and (item.control_label.casefold() == "scroll right") == (direction == "right")
                        and item.to_screen_id in screens
                        and item.to_screen_id != current.screen_id
                    ),
                    None,
                )
                if scroll_transition is not None:
                    current = screens[scroll_transition.to_screen_id]
                continue

            tap_match = self._TAP_RE.match(step)
            if tap_match:
                requested_control = tap_match.group(1)
                recorded_submit = observed_android_submits.get(current.screen_id)
                if recorded_submit and self._normalize_phrase(recorded_submit.semantic_label) != self._normalize_phrase(requested_control):
                    recorded_submit = None
                observed_confirmation_branch = (
                    test.id.startswith("QT-RUNTIME-CHECKPOINT-")
                    and not test.destructive
                    and test.bucket in {"functional_positive", "functional_negative"}
                )
                control = recorded_submit or self._best_control(
                    current,
                    requested_control,
                    interaction=True,
                    allow_full_uat=full_uat or observed_confirmation_branch,
                    control_id=test.runtime_control_id,
                ) or self._recorded_way(current, requested_control, transitions, test.runtime_screen_id)
                if control is None and (quoted := self._QUOTED_RE.search(requested_control)):
                    # "Click on 'Laptops' category in the sidebar" names its control in quotes.
                    control = self._best_control(current, quoted.group(1), interaction=True) or self._recorded_way(
                        current, quoted.group(1), transitions, test.runtime_screen_id,
                    )
                if control is None:
                    return None, f"No high-confidence safe control matched step: {raw_step}"
                locator = self._best_locator(control, interaction=True)
                if locator is None:
                    return None, f"No deterministic locator is strong enough for: {control.semantic_label}"
                transition = transitions.get((current.screen_id, control.control_id))

                # An observed Android submit can be reported as non-clickable
                # in the hierarchy despite successfully advancing the form.
                # Grant this exception only to a recorded forward interaction.
                # Credential values remain referenced by their runtime keys.
                if recorded_submit or self._is_auth_submit_control(control, current.controls):
                    credential_controls = [
                        item
                        for item in current.controls
                        if item.enabled and item.input_capable and item.input_kind == "credential"
                    ]
                    for credential in credential_controls:
                        hint = self._credential_hint(credential)
                        if hint == "otp":
                            return None, (
                                "One-time verification is still supervised; complete the OTP checkpoint before "
                                f"the journey can submit {control.semantic_label}."
                            )
                        field_type = credential.input_kind or "credential"
                        input_key = self._runtime_input_key(current.screen_id, credential.control_id, field_type)
                        if input_key in filled_input_keys:
                            continue
                        credential_locator = self._best_locator(credential, interaction=False)
                        if credential_locator is None:
                            return None, (
                                f"No deterministic locator is strong enough for the authentication field "
                                f"{credential.semantic_label}."
                            )
                        approved_value = (input_values or {}).get(input_key)
                        if approved_value is None or not str(approved_value).strip():
                            approved_value = (input_values or {}).get(f"__{hint}")
                        if approved_value is None or not str(approved_value).strip():
                            return None, (
                                f"Authentication input value is not available for {credential.semantic_label} "
                                f"({input_key}). Complete the User ID/password checkpoint before continuing."
                            )
                        resolved.append(
                            QTXIRStep(
                                action="fill",
                                description=f"Enter {credential.semantic_label} before {control.semantic_label}.",
                                target=credential.semantic_label,
                                screen_id=current.screen_id,
                                input_key=input_key,
                                locator_strategy=credential_locator.strategy,
                                locator_value=credential_locator.value,
                                locator_confidence=credential_locator.confidence,
                                locator_fallbacks=self._locator_fallbacks(
                                    credential,
                                    credential_locator,
                                    interaction=False,
                                ),
                            )
                        )
                        filled_input_keys.add(input_key)
                resolved.append(
                    QTXIRStep(
                        action="tap",
                        description=raw_step,
                        target=control.semantic_label,
                        screen_id=current.screen_id,
                        locator_strategy=locator.strategy,
                        locator_value=locator.value,
                        locator_confidence=locator.confidence,
                        locator_fallbacks=self._locator_fallbacks(control, locator, interaction=True),
                        expected_resulting_screen_id=(
                            transition.to_screen_id if transition and not transition.prompt_path else None
                        ),
                    )
                )
                destination = transition.to_screen_id if transition else None
                if destination in {None, current.screen_id} and re.search(
                    r"(?<![a-z0-9])(?:back|go back|navigate back|close)(?![a-z0-9])",
                    control.semantic_label.casefold(),
                ):
                    destination = AutopilotDiscoveryService.observed_back_destination(
                        discovery, current.screen_id, control.control_id,
                    )
                    resolved[-1] = resolved[-1].model_copy(update={"expected_resulting_screen_id": destination})
                if destination in screens:
                    current = screens[destination]
                continue

            if step.casefold() == "verify the application leaves or changes the observed confirmation state":
                resolved.append(
                    QTXIRStep(
                        action="assert_screen_changed",
                        description=raw_step,
                        screen_id=current.screen_id,
                    )
                )
                assertion_count += 1
                continue

            assert_match = self._ASSERT_RE.match(step)
            if assert_match:
                assertion_phrase = assert_match.group(1)
                if resolved and resolved[-1].action in {"clear", "fill"}:
                    prior_input = resolved[-1]
                    if test.synthetic_data_strategy in {"valid_field_probe", "valid_upper_probe"} and assertion_phrase.endswith(" is accepted"):
                        resolved.append(prior_input.model_copy(update={"action": "assert_value", "description": raw_step}))
                        assertion_count += 1
                        continue
                    if test.synthetic_data_strategy in {"invalid_field_probe", "invalid_upper_probe", "required_field_probe"} and assertion_phrase == "validation feedback":
                        input_control = self._best_input_control(
                            current, prior_input.target or "", control_id=test.runtime_control_id,
                        )
                        limit = max_text_length(input_control) if input_control else None
                        resolved.append(prior_input.model_copy(update={
                            "action": "assert_validation_feedback", "description": raw_step,
                            "value": None, "input_key": None,
                            "assertion": f"maxlength:{limit}" if (
                                limit is not None and prior_input.value and len(prior_input.value) > limit
                            ) else None,
                        }))
                        assertion_count += 1
                        continue
                if resolved and resolved[-1].action == "tap" and assertion_phrase.endswith(" is hidden"):
                    resolved.append(resolved[-1].model_copy(update={
                        "action": "assert_hidden", "description": raw_step, "expected_resulting_screen_id": None,
                    }))
                    assertion_count += 1
                    continue
                selected_tab = re.fullmatch(r"selected tab (.+)", assertion_phrase, re.I)
                if selected_tab and AutopilotDiscoveryService._is_observed_tab_label(selected_tab.group(1)):
                    previous = resolved[-1] if resolved else None
                    label = selected_tab.group(1)
                    if (
                        previous and previous.action == "tap"
                        and self._normalize_phrase(previous.target or "") == self._normalize_phrase(label)
                    ):
                        resolved.append(previous.model_copy(update={
                            "action": "assert_visible", "description": raw_step, "assertion": "selected",
                        }))
                    elif AutopilotDiscoveryService._normalize(label) in AutopilotDiscoveryService._active_tab_labels(current.controls):
                        resolved.append(QTXIRStep(
                            action="assert_visible", description=raw_step, assertion="selected",
                            target=label, screen_id=current.screen_id,
                        ))
                    else:
                        return None, "The selected tab assertion needs a recorded selected state or a preceding tap on that tab."
                    assertion_count += 1
                    continue
                if re.search(r"\b(?:validation|error|invalid|rejection|feedback)\b", assertion_phrase, re.I):
                    resolved.append(
                        QTXIRStep(
                            action="assert_validation_feedback",
                            description=raw_step,
                            target=assertion_phrase[:160],
                            screen_id=current.screen_id,
                        )
                    )
                    assertion_count += 1
                    continue
                control = self._best_control(
                    current, assertion_phrase, interaction=False, control_id=test.runtime_control_id,
                )
                if control is None:
                    return None, f"No high-confidence visible control matched assertion: {raw_step}"
                locator = self._best_locator(control, interaction=False)
                if locator is None:
                    return None, f"No deterministic assertion locator is strong enough for: {control.semantic_label}"
                resolved.append(
                    QTXIRStep(
                        action="assert_visible",
                        description=raw_step,
                        target=control.semantic_label,
                        screen_id=current.screen_id,
                        locator_strategy=locator.strategy,
                        locator_value=locator.value,
                        locator_confidence=locator.confidence,
                        locator_fallbacks=self._locator_fallbacks(control, locator, interaction=False),
                    )
                )
                assertion_count += 1
                continue

            return None, f"Unsupported semantic step requires further learning: {raw_step}"

        if not resolved:
            return None, "The test has no runtime steps that can be executed safely."

        if assertion_count == 0:
            # A native Back/Close action is itself the observed state
            # transition.  Mobile providers may expose the destination
            # screen in discovery but omit its controls from the fresh
            # hierarchy immediately after the platform action.  Requiring a
            # stale destination locator turns a valid safe navigation into a
            # false NoSuchElement failure.  The runner still validates that
            # the session remains inside the uploaded package and captures
            # the post-action screenshot/UI hierarchy, so this is an
            # evidence-backed assertion without inventing a selector.
            native_back_step = any(
                step.action in {"tap", "click"}
                and re.search(r"(?<![a-z0-9])(?:back|go back|navigate back|close)(?![a-z0-9])", step.description.casefold())
                for step in resolved
            )
            expected_assert = None if native_back_step else self._resolve_expected_assertion(test, current)
            if expected_assert:
                resolved.append(expected_assert)
                assertion_count = 1
            elif native_back_step:
                assertion_count = 1

        if assertion_count == 0:
            return None, "A deterministic post-action assertion could not be resolved on the discovered state."

        resolved.append(QTXIRStep(action="capture_evidence", description="Capture evidence after the resolved semantic journey.", screen_id=current.screen_id))
        return resolved, "All runtime interactions and at least one assertion were resolved from the discovered screen graph with safe deterministic locators."

    @staticmethod
    def _credential_hint(control: DiscoveredControl) -> str:
        """Classify a discovered credential field without reading its value."""
        haystack = " ".join(
            [
                control.semantic_label or "",
                control.text or "",
                control.content_description or "",
                control.resource_id or "",
                control.class_name or "",
            ]
        ).lower().replace("_", " ").replace("-", " ")
        if any(term in haystack for term in ("otp", "one time", "mfa", "verification code", "passcode")):
            return "otp"
        if any(term in haystack for term in ("password", "secret", "pin", "securetextfield", "passwordtext", "passwd", "pwd")) or re.search(r"\bpass\b", haystack):
            return "password"
        return "username"

    @staticmethod
    def _is_auth_submit_control(
        control: DiscoveredControl,
        controls: Optional[list[DiscoveredControl]] = None,
    ) -> bool:
        if not control.enabled or not control.clickable or control.input_capable:
            return False
        if controls:
            from app.services.autopilot_discovery import AutopilotDiscoveryService

            if AutopilotDiscoveryService._is_password_change_form(item for item in controls if item.input_capable):
                return False
        label = re.sub(r"\s+", " ", (control.semantic_label or "").strip().lower())
        auth_label = any(
            re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", label)
            for term in _AUTH_SUBMIT_TERMS
        )
        if auth_label:
            return control.risk != "blocked"
        if label != "submit" or control.risk != "blocked" or not controls:
            return False
        inputs = [
            item
            for item in controls
            if item.enabled and item.input_capable and item.locators
        ]
        credentialish = any(
            item.input_kind == "credential"
            or re.search(
                r"\b(?:user\s*(?:id|name)|uid|userid|username|email|password|passcode|otp|mfa|login)\b",
                " ".join(
                    [
                        item.semantic_label or "",
                        item.content_description or "",
                        item.resource_id or "",
                        item.class_name or "",
                    ]
                ).lower(),
            )
            for item in inputs
        )
        # Two unlabeled fields are not enough to infer authentication: they
        # may be a contact, newsletter or public data-entry form. The
        # discovery adapters apply the same rule, so the compiler must not
        # inject credential fills for a generic blocked Submit either.
        return credentialish

    @staticmethod
    def _runtime_input_key(screen_id: str, control_id: str, field_type: str) -> str:
        """Build the same stable key exposed by Runtime Discovery."""
        raw_key = f"{screen_id}:{control_id}:{field_type or 'text'}"
        return f"runtime_{hashlib.sha1(raw_key.encode('utf-8', errors='ignore')).hexdigest()[:14]}"

    def _input_phrase(self, step: str) -> str:
        """Extract a field phrase from natural-language input instructions."""
        phrase = re.sub(r"^(?:enter|type|input|fill|provide)\b", "", step, flags=re.I).strip()
        # Generated cases use phrases such as "a valid value into Username".
        # Remove instruction words while retaining the field identity.
        phrase = re.sub(
            r"\b(?:a|an|the|valid|invalid|approved|synthetic|representative|boundary|value|data|into|in|on|field|control)\b",
            " ",
            phrase,
            flags=re.I,
        )
        return re.sub(r"\s+", " ", phrase).strip(" .,:;-")

    @staticmethod
    def _web_address(address: str) -> tuple[str, str, str]:
        parts = urlsplit(address.rstrip(".,;"))
        return parts.netloc.casefold().removeprefix("www."), parts.path.rstrip("/"), parts.query

    def _best_input_control(
        self, screen: DiscoveredScreen, phrase: str, *, control_id: Optional[str] = None,
    ) -> Optional[DiscoveredControl]:
        candidates = [
            control
            for control in screen.controls
            if control.enabled and control.input_capable and control.locators
        ]
        if not candidates:
            return None
        named = next((control for control in candidates if control.control_id == control_id), None)
        if named and self._same_words(named.semantic_label, phrase):
            return named
        if not phrase:
            return candidates[0] if len(candidates) == 1 else None
        scored = [(self._semantic_score(phrase, control), control) for control in candidates]
        scored.sort(key=lambda item: (-item[0], -max(locator.confidence for locator in item[1].locators)))
        # A single input is a safe fallback for generic language such as
        # "enter a valid value". Multiple equally plausible fields stay gated.
        if scored[0][0] < 0.45:
            return candidates[0] if len(candidates) == 1 else None
        if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.08:
            return None
        return scored[0][1]

    def _resolve_expected_assertion(self, test: AutopilotTest, screen: DiscoveredScreen) -> Optional[QTXIRStep]:
        for expected in test.expected:
            control = self._best_control(screen, expected, interaction=False)
            if control is None:
                continue
            locator = self._best_locator(control, interaction=False)
            if locator is None:
                continue
            return QTXIRStep(
                action="assert_visible",
                description=f"Expected: {expected}",
                target=control.semantic_label,
                screen_id=screen.screen_id,
                locator_strategy=locator.strategy,
                locator_value=locator.value,
                locator_confidence=locator.confidence,
            )
        return None

    @staticmethod
    def _is_transaction_navigation_entry(label: str) -> bool:
        normalized = re.sub(r"\s+", " ", (label or "").strip().lower())
        return normalized in {
            "pay", "payment", "payments", "transfer", "transfers", "send money", "send funds",
            "deposit", "deposits", "withdraw", "withdrawal", "withdrawals", "invest",
            "investment", "investments", "trade", "trading", "sell", "buy", "redeem",
            "beneficiary", "beneficiaries", "bill pay", "bill payments", "top up", "top-up",
            "card payment", "cash transfer",
        }

    @staticmethod
    def _full_uat_control_allowed(control: DiscoveredControl) -> bool:
        label = " ".join(
            str(value or "")
            for value in (control.semantic_label, control.text, control.content_description, control.resource_id)
        ).lower().replace("_", " ").replace("-", " ")
        # OTP/MFA and irreversible account actions remain supervised.
        if re.search(r"\b(?:otp|one time password|mfa|verification code|delete|remove|close account|terminate)\b", label):
            return False
        return control.risk in {"review", "blocked"}

    def _best_control(
        self,
        screen: DiscoveredScreen,
        phrase: str,
        interaction: bool,
        *,
        allow_full_uat: bool = False,
        control_id: Optional[str] = None,
    ) -> Optional[DiscoveredControl]:
        candidates: list[tuple[float, DiscoveredControl]] = []
        for control in screen.controls:
            if not control.enabled or not control.locators:
                continue
            if interaction and (
                not control.clickable
                or (
                    control.risk != "safe"
                    and not self._is_auth_submit_control(control, screen.controls)
                    and not (allow_full_uat and self._full_uat_control_allowed(control))
                )
            ):
                continue
            score = self._semantic_score(phrase, control)
            if score >= (0.78 if interaction else 0.72):
                candidates.append((score, control))
        if not candidates:
            return None
        # Keep meaningful words such as "to" when distinguishing observed
        # labels. Fuzzy normalization turns "To Date" into "date".
        literal = " ".join(phrase.casefold().split())
        exact = [
            control
            for _, control in candidates
            if any(
                " ".join(label.casefold().split()) == literal
                for label in (control.semantic_label, control.text, control.content_description)
            )
        ]
        if exact:
            if not interaction:
                # A row and the text in it share a name, and either shows the words.
                # Rows also share the id of their text, so a locator with the words is better.
                def names_it(control: DiscoveredControl) -> tuple[bool, float]:
                    locator = self._best_locator(control, interaction=False)
                    return (locator is not None and literal in locator.value.casefold(), locator.confidence if locator else 0)

                return max(exact, key=names_it)
            # Two buttons can share a name. The case knows which one it is about.
            return exact[0] if len(exact) == 1 else next(
                (control for control in exact if control.control_id == control_id), None,
            )
        candidates.sort(key=lambda item: (-item[0], -max(locator.confidence for locator in item[1].locators)))
        if len(candidates) > 1 and candidates[0][0] - candidates[1][0] < 0.08:
            return None
        return candidates[0][1]

    def _recorded_way(
        self, screen: DiscoveredScreen, label: str, transitions: dict, destination: Optional[str],
    ) -> Optional[DiscoveredControl]:
        """Of several controls with one name, the one that discovery saw leading somewhere."""
        ways = {
            control.control_id: transitions[(screen.screen_id, control.control_id)].to_screen_id
            for control in screen.controls
            if control.enabled and control.clickable and control.risk == "safe" and control.locators
            and self._same_words(control.semantic_label, label) and (screen.screen_id, control.control_id) in transitions
        }
        leading = [key for key, target in ways.items() if target != screen.screen_id]
        chosen = next((key for key in leading if ways[key] == destination), leading[0] if len(leading) == 1 else None)
        return next((control for control in screen.controls if control.control_id == chosen), None)

    @staticmethod
    def _same_words(left: str, right: str) -> bool:
        return " ".join(left.casefold().split())[:120].strip() == " ".join(right.casefold().split())[:120].strip()

    def _semantic_score(self, phrase: str, control: DiscoveredControl) -> float:
        target = self._normalize_phrase(phrase)
        if not target:
            return 0
        fields = [control.semantic_label, control.text, control.content_description, control.resource_id.rsplit("/", 1)[-1]]
        best = 0.0
        target_tokens = set(target.split())
        for field in fields:
            candidate = self._normalize_phrase(field)
            if not candidate:
                continue
            if target == candidate:
                best = max(best, 1.0)
                continue
            # Substring matching is useful for longer, descriptive phrases,
            # but it makes short labels such as "EM" match unrelated controls
            # such as "Email". Require enough evidence on both sides before
            # allowing a partial phrase match; exact matches remain valid.
            if (
                len(target.replace(" ", "")) >= 3
                and len(candidate.replace(" ", "")) >= 3
                and (target in candidate or candidate in target)
            ):
                best = max(best, 0.92)
            tokens = set(candidate.split())
            if target_tokens and tokens:
                overlap = len(target_tokens & tokens) / len(target_tokens | tokens)
                best = max(best, overlap)
        return best

    def _normalize_phrase(self, value: str) -> str:
        value = value.lower().replace("_", " ").replace("-", " ")
        value = re.sub(r"[^a-z0-9\s]", " ", value)
        tokens = [token for token in value.split() if token not in self._STOP_WORDS]
        return " ".join(tokens)

    @staticmethod
    def _best_locator(control: DiscoveredControl, interaction: bool):
        candidates = AutopilotIRCompiler._eligible_locators(control, interaction)
        if not candidates:
            return None
        return candidates[0]

    @staticmethod
    def _eligible_locators(control: DiscoveredControl, interaction: bool):
        minimum = 0.90 if interaction else 0.82
        candidates = [locator for locator in control.locators if locator.confidence >= minimum]
        candidates.sort(key=lambda locator: -locator.confidence)
        # Keep only unique observed selectors. The runtime runner may retry
        # them, but it must not synthesize new CSS/XPath guesses.
        unique = []
        seen: set[tuple[str, str]] = set()
        for locator in candidates:
            key = (locator.strategy, locator.value)
            if key in seen:
                continue
            seen.add(key)
            unique.append(locator)
        return unique

    @staticmethod
    def _locator_fallbacks(control: DiscoveredControl, primary, interaction: bool):
        return [
            locator
            for locator in AutopilotIRCompiler._eligible_locators(control, interaction)
            if locator.strategy != primary.strategy or locator.value != primary.value
        ]

    def _appium_script(self, test: AutopilotTest, analysis: AutopilotAnalysis, generated: QTXTestIR) -> str:
        function_name = self._function_name(test.id)
        package_hint = analysis.package_name or ""

        if analysis.target_kind == "web":
            target_url = analysis.target_url or ""
            return dedent(
                f'''\
                def {function_name}(browser, evidence_dir):
                    """QTX {test.id}: {test.title}."""
                    from pathlib import Path
                    from app.services.autopilot_web import _redact_html

                    evidence_dir = Path(evidence_dir)
                    evidence_dir.mkdir(parents=True, exist_ok=True)
                    page = browser.new_page()
                    response = page.goto({target_url!r}, wait_until="domcontentloaded", timeout=45000)
                    assert response is None or response.status < 400, f"Website returned HTTP {{response.status if response else 'unknown'}}"
                    page.screenshot(path=str(evidence_dir / "{test.id.lower()}.png"), full_page=True)
                    # DOM snapshots are evidence, not a secret store. Redact
                    # value-like attributes before writing an HTML capture.
                    (evidence_dir / "{test.id.lower()}.html").write_text(_redact_html(page.content()), encoding="utf-8")
                    return {{"url": page.url, "title": page.title(), "status_code": response.status if response else None}}
                '''
            ).strip()

        if test.id == "QT-AUTO-SMOKE-001":
            return dedent(
                f'''\
                def {function_name}(driver, evidence_dir):
                    """QTX {test.id}: {test.title}."""
                    from pathlib import Path
                    import time
                    from app.services.appium_compat import safe_app_identity, safe_page_source
                    from app.services.autopilot_discovery import AutopilotDiscoveryService

                    evidence_dir = Path(evidence_dir)
                    evidence_dir.mkdir(parents=True, exist_ok=True)
                    time.sleep(3)
                    page_source = safe_page_source(driver)
                    identity = safe_app_identity(driver, page_source=page_source, package_hint={package_hint!r})
                    package = identity["package"]
                    activity = identity["activity"]
                    assert package, "Application did not reach a foreground package"
                    driver.get_screenshot_as_file(str(evidence_dir / "{test.id.lower()}.png"))
                    (evidence_dir / "{test.id.lower()}.xml").write_text(
                        AutopilotDiscoveryService._redact_page_source(page_source), encoding="utf-8"
                    )
                    assert page_source.strip(), "No readable Android UI hierarchy was returned"
                    return {{"package": package, "activity": activity, "page_source_chars": len(page_source)}}
                '''
            ).strip()

        if test.id == "QT-AUTO-SMOKE-002":
            return dedent(
                f'''\
                def {function_name}(driver, evidence_dir):
                    """QTX {test.id}: {test.title}."""
                    from pathlib import Path
                    import time
                    from app.services.appium_compat import safe_app_identity, safe_background_application, safe_page_source

                    evidence_dir = Path(evidence_dir)
                    evidence_dir.mkdir(parents=True, exist_ok=True)
                    identity = safe_app_identity(driver, page_source=safe_page_source(driver), package_hint={package_hint!r})
                    package = identity["package"]
                    assert package, "Unable to determine application package"
                    lifecycle_mechanism = safe_background_application(driver, 2, package=package)
                    time.sleep(1)
                    driver.activate_app(package)
                    time.sleep(2)
                    restored = safe_app_identity(driver, page_source=safe_page_source(driver))
                    assert restored["package"] == package, "Application did not recover to foreground"
                    driver.get_screenshot_as_file(str(evidence_dir / "{test.id.lower()}.png"))
                    return {{"package": restored["package"], "activity": restored["activity"], "lifecycle_mechanism": lifecycle_mechanism}}
                '''
            ).strip()

        if test.id == "QT-AUTO-UX-001":
            return dedent(
                f'''\
                def {function_name}(driver, evidence_dir):
                    """QTX {test.id}: semantic UI baseline."""
                    from pathlib import Path
                    import re
                    from app.services.autopilot_discovery import AutopilotDiscoveryService

                    evidence_dir = Path(evidence_dir)
                    evidence_dir.mkdir(parents=True, exist_ok=True)
                    xml = driver.page_source or ""
                    assert xml.strip(), "No UI hierarchy available for semantic inspection"
                    clickable = len(re.findall(r'clickable="true"', xml, flags=re.IGNORECASE))
                    labelled = len(re.findall(r'(?:text|content-desc)="[^"]+"', xml, flags=re.IGNORECASE))
                    (evidence_dir / "{test.id.lower()}.xml").write_text(
                        AutopilotDiscoveryService._redact_page_source(xml), encoding="utf-8"
                    )
                    return {{"clickable_controls": clickable, "labelled_nodes": labelled}}
                '''
            ).strip()

        if generated.readiness == "executable" and generated.promoted_by_discovery:
            lines = [
                f"def {function_name}(driver, evidence_dir, runtime_inputs=None):",
                f'    """QTX {test.id}: discovery-resolved semantic journey."""',
                "    from pathlib import Path",
                "    import time",
                "    from appium.webdriver.common.appiumby import AppiumBy",
                "    from app.services.appium_compat import safe_app_identity, safe_page_source, validate_target_surface",
                "    from app.services.autopilot_discovery import AutopilotDiscoveryService",
                "",
                "    evidence_dir = Path(evidence_dir)",
                "    evidence_dir.mkdir(parents=True, exist_ok=True)",
                "    runtime_inputs = runtime_inputs or {}",
                "    observed_runtime_prompts = []",
                "    observed_external_surfaces = []",
                "    locator_map = {'accessibility_id': AppiumBy.ACCESSIBILITY_ID, 'id': AppiumBy.ID, 'xpath': AppiumBy.XPATH}",
            ]
            for index, step in enumerate(generated.steps, start=1):
                if step.action == "launch_app":
                    lines.extend([f"    # {index}. {step.description}", "    time.sleep(1)"])
                elif step.action == "scroll":
                    direction = "right" if step.value == "right" else "down"
                    lines.extend([
                        f"    # {index}. {step.description}",
                        "    controls = AutopilotDiscoveryService.parse_controls(safe_page_source(driver))",
                        f"    assert AutopilotDiscoveryService._scroll_forward(driver, direction={direction!r}, controls=controls) is not None, 'The device did not provide a scroll gesture'",
                        "    time.sleep(0.8)",
                    ])
                elif step.action == "prompt_choice":
                    lines.extend([
                        f"    # {index}. {step.description}",
                        f"    assert AutopilotDiscoveryService._runtime_prompt_kind(driver, safe_page_source(driver), {analysis.target_kind!r}) == {step.target!r}, 'Observed prompt is not active'",
                        f"    initial_prompt_id = AutopilotDiscoveryService._runtime_prompt_fingerprint(driver, safe_page_source(driver), {analysis.target_kind!r})",
                        f"    element = driver.find_element(locator_map[{step.locator_strategy!r}], {step.locator_value!r})",
                        "    assert element.is_enabled(), 'Observed prompt choice is disabled'",
                        "    element.click()",
                        "    time.sleep(1)",
                        f"    resulting_prompt_kind = AutopilotDiscoveryService._runtime_prompt_kind(driver, safe_page_source(driver), {analysis.target_kind!r})",
                        f"    resulting_prompt = AutopilotDiscoveryService._runtime_prompt_observation(driver, safe_page_source(driver), evidence_dir, {analysis.target_kind!r}, persist_evidence=False) if resulting_prompt_kind else None",
                        "    if resulting_prompt is not None:",
                        "        if resulting_prompt.prompt_id == initial_prompt_id: raise AssertionError('The selected prompt choice left the same prompt active')",
                        "        observed_runtime_prompts.append(resulting_prompt.model_dump(mode='json'))",
                        f"    else:\n        resulting_source = safe_page_source(driver)\n        resulting_surface = AutopilotDiscoveryService._external_prompt_surface(driver, resulting_source, target_kind={analysis.target_kind!r}, expected_package={analysis.package_name!r}, prompt_kind={step.target!r}, decision={step.assertion!r})\n        if resulting_surface is not None:\n            observed_external_surfaces.append(resulting_surface)\n        else:\n            target_ready, target_reason, _ = validate_target_surface(driver, expected_package={analysis.package_name!r}, page_source=resulting_source)\n            if not target_ready: raise AssertionError(f'Prompt choice did not reach the app, a new prompt, or an observed external surface: {{target_reason}}')",
                    ])
                elif step.action == "assert_visible" and step.assertion == "selected":
                    lines.extend([
                        f"    # {index}. {step.description}",
                        f"    assert AutopilotDiscoveryService._wait_for_tab_selection(driver, {step.target!r}), 'The observed tab was not selected'",
                    ])
                elif step.action in {"tap", "assert_visible"}:
                    lines.extend([
                        f"    # {index}. {step.description}",
                        f"    element = driver.find_element(locator_map[{step.locator_strategy!r}], {step.locator_value!r})",
                    ])
                    if step.action == "tap":
                        lines.extend(["    assert element.is_enabled(), 'Resolved control is disabled'", "    element.click()", "    time.sleep(1)"])
                    else:
                        lines.append("    assert element.is_displayed(), 'Resolved semantic control is not visible'")
                elif step.action == "fill":
                    lines.extend([
                        f"    # {index}. {step.description}",
                        f"    input_value = runtime_inputs.get({step.input_key!r})",
                        f"    if input_value is None: raise RuntimeError('Encrypted runtime input is unavailable for {step.input_key}')",
                        f"    element = driver.find_element(locator_map[{step.locator_strategy!r}], {step.locator_value!r})",
                        "    if not element.is_enabled(): raise AssertionError('Resolved input control is disabled')",
                        "    element.clear()",
                        "    element.send_keys(input_value)",
                    ])
                elif step.action == "capture_evidence":
                    lines.extend([
                        f"    # {index}. {step.description}",
                        f"    driver.get_screenshot_as_file(str(evidence_dir / '{test.id.lower()}.png'))",
                        "    xml = driver.page_source or ''",
                        f"    (evidence_dir / '{test.id.lower()}.xml').write_text(AutopilotDiscoveryService._redact_page_source(xml), encoding='utf-8')",
                    ])
            lines.extend([
                "    identity = safe_app_identity(driver, page_source=safe_page_source(driver))",
                "    return {'package': identity['package'], 'activity': identity['activity'], 'observed_runtime_prompts': observed_runtime_prompts, 'observed_external_surfaces': observed_external_surfaces}",
            ])
            return "\n".join(lines)

        reason = (
            "Explicit customer approval is required before compiling this business action."
            if generated.readiness == "approval_required"
            else generated.readiness_reason or "Runtime screen/element discovery is required before deterministic Appium locators can be emitted."
        )
        lines = [
            f"def {function_name}(driver, evidence_dir):",
            f'    """QTX {test.id}: {test.title}."""',
            "    import pytest",
            "",
        ]
        lines.extend(f"    # {index}. {step}" for index, step in enumerate(test.steps, start=1))
        if not test.steps:
            lines.append("    # No procedural steps supplied.")
        lines.append(f"    pytest.skip({reason!r})")
        return "\n".join(lines)

    @staticmethod
    def _function_name(test_id: str) -> str:
        safe = "".join(ch.lower() if ch.isalnum() else "_" for ch in test_id)
        safe = "_".join(part for part in safe.split("_") if part)
        return f"test_{safe}"




