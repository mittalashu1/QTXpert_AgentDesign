"""Safe mobile and web runtime discovery for QTXpert Autopilot.

The discovery agent intentionally uses a conservative navigation policy. It
captures screen state, semantic controls and deterministic locator candidates,
then traverses only a narrow set of reversible/navigation controls. Transactional
or destructive actions are always blocked.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from contextlib import suppress
from typing import Any, Dict, Iterable, Mapping, Optional

from app.config import Settings
from app.schemas.autopilot import (
    AutopilotDiscoveryRequest,
    AutopilotDiscoveryResult,
    AutopilotInputRequest,
    DiscoveredControl,
    DiscoveredScreen,
    DiscoveredTransition,
    DiscoveryLocator,
    RuntimePromptBranchRef,
    RuntimePromptChoice,
    RuntimePromptObservation,
)
from app.services.autopilot_field_probes import requires_seeded_value, visible_copy_issue
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_stop import record_discovered_screens, stop_requested
from app.services.appium_compat import (
    AndroidDeviceDisconnected,
    activate_verified_target_surface,
    enter_observed_text,
    known_native_prompt_kind,
    native_prompt_fingerprint,
    observed_app_identity,
    safe_app_identity,
    safe_current_activity,
    safe_page_source,
    safe_navigate_back,
    safe_quit,
    validate_target_surface,
)
from app.services.local_autopilot import LocalAndroidTarget, LocalAutopilotTransport, LocalDeviceUnavailable
from app.services.autopilot_instructions import (
    SERVER_ADDRESS_PREFIX, auth_binding_key, field_identity, is_primary_tab, is_server_address, is_transit, matches_module,
    repeated_primary_tab_name, scope_allows_navigation,
)
from app.services.autopilot_main_jobs import opens_an_item_form
from app.services.autopilot_labels import input_probe_guidance, observed_journey_label, observed_page_label


_TRANSACTION_NAVIGATION_TERMS = {
    # Exact page/module labels only. Multi-step and submit buttons stay blocked.
    "pay", "payment", "payments", "transfer", "transfers", "send money", "send funds",
    "deposit", "deposits", "withdraw", "withdrawal", "withdrawals", "invest", "investment",
    "investments", "trade", "trading", "sell", "buy", "redeem", "beneficiary", "beneficiaries",
    "bill pay", "bill payments", "utilities", "aani", "applications",
    "top up", "top-up", "add money", "card payment", "cash transfer",
}
_BLOCKED_TERMS = {
    "pay", "payment", "payments", "transfer", "transfers", "send money", "send funds", "purchase", "buy",
    "checkout", "place order", "confirm order", "submit order", "delete", "remove",
    "close account", "terminate", "withdraw", "deposit", "invest", "trade", "sell",
    "redeem", "approve", "authorize", "otp", "one time password", "verify otp",
    "send otp", "notify customer", "submit", "confirm", "book now", "reserve now",
    "donate", "donation", "donations", "contribute", "sponsor", "tip jar", "leave a tip",
}
_SAFE_NAVIGATION_TERMS = {
    "menu", "more", "more options", "settings", "help", "about", "search", "skip", "back", "home",
    "dismiss", "scrim", "close", "got it",
    "login", "log in", "sign in", "register", "sign up", "forgot password",
    "continue", "next", "get started", "unlock", "authenticate",
    "forgot username", "privacy", "terms", "language", "profile",
    "explore", "explore as a guest", "learn more", "view details", "dashboard",
    "new note", "add note", "new checklist", "add checklist", "text note", "checklist",
    # Read-only module/section labels commonly used by banking, retail and
    # SaaS applications.  Risk is still checked for destructive action words
    # before a control is traversed; these labels only make navigation pages
    # discoverable when the product exposes them as standalone menu items.
    "accounts", "account overview", "cards", "loans", "portfolio", "investments",
    "transactions", "activity", "rewards", "offers", "benefits", "support", "bullion",
    "notifications", "documents", "services", "products", "overview",
    "insights", "security", "faq", "contact", "locations", "branches",
}
# First-run buttons that may be named on a page with input fields, such as "Set up your wallet".
_FIRST_RUN_TERMS = {"get started", "next", "continue", "skip", "skip for now"}
_SAFE_NAVIGATION_PATTERNS = (
    re.compile(r"^(?:view details|learn more|help|about|privacy|terms)$", re.I),
    re.compile(r"^(?:open|view|go to|show)\s+(?:account|accounts|cards|portfolio|investments|transactions|activity|rewards|offers|benefits|support|notifications|documents|services|products|overview|insights|security)$", re.I),
)
_TAB_POSITION = re.compile(r"\s+tab\s+\d+\s+of\s+\d+$", re.I)
_SESSION_EXPIRED = re.compile(r"^session (?:timeout|timed out|expired)\b|\bsession has (?:timed out|expired)\b")
_TRANSACTION_REVIEW_NAVIGATION = re.compile(
    r"^(?:view|review|preview)\s+(?:the\s+)?(?:transfer|transaction|payment|order|deposit|withdrawal)(?:\s+details)?$",
    re.I,
)
_SUBMISSION_LABEL = re.compile(
    r"^(?:send|share|invite|call|dial|submit|confirm|authori[sz]e|approve|"
    r"delete|remove|erase|reset|sign out|log\s*out)\b",
    re.I,
)
# Buttons that do something, unlike a tile or a row that opens a page.
_ACTION_LABEL = re.compile(
    r"\b(?:ok|okay|yes|no|cancel|close|done|finish|continue|proceed|next|skip|"
    r"accept|agree|allow|apply|save|update|upgrade|change|edit|create|add|generate|renew|activate|deactivate|enable|disable|"
    r"turn (?:on|off)|freeze|unfreeze|block|unblock|lock|unlock|suspend|report|dispute|link|unlink|connect|disconnect|"
    r"send|share|call|invite|switch|replace|set|stop|pause|start|join|leave|enrol|enroll|subscribe|unsubscribe|follow|like|rate|claim|convert|exchange|"
    r"request|order|repay|settle|topup|refund|clear|reset|refresh|sync|copy|print|download|export|upload|import|"
    r"install|uninstall|scan|record|capture|take (?:a )?(?:photo|picture)|chat|whatsapp|message|e-?mail|sms|"
    r"google|facebook|apple|uae ?pass|biometrics?|face ?id|touch ?id|finger ?print|sign ?out|log ?out|sign ?in|log ?in)\b",
    re.I,
)
# A verb can move money on its own, so these labels never count as a tile that only opens a page.
_TRANSACTION_VERBS = {"pay", "sell", "buy", "redeem", "withdraw", "trade", "invest", "transfer", "deposit"}
_SWITCH_CLASS = re.compile(r"(?:switch|checkbox|radiobutton|togglebutton|seekbar|checkedtextview|slider|picker)$", re.I)
# Balances, card numbers and dates start here. They are private and change between runs.
_ADDRESS_BUTTONS = {
    "health check", "check", "check connection", "test", "test connection", "connect", "verify", "verify connection", "save", "apply",
}
_CHANGING_VALUE = re.compile(r"[\d*\u2022\n]|\b(?:AED|USD|EUR|GBP|INR|SAR|xx+)\b", re.I)
_APP_ERROR = re.compile(
    r"\b(?:unexpected (?:technical )?error|technical error|system error|service (?:is )?(?:currently |temporarily )?unavailable|"
    r"network error|no internet connection|something went wrong|unable to (?:fetch|load|get|retrieve|connect|process)|"
    r"(?:could not|couldn't|failed to) (?:fetch|load|get|retrieve|connect|process)|(?:please )?try again later)\b", re.I,
)
_PASSWORD_CHANGE_FIELD = re.compile(
    r"\b(?:current|old|new|confirm|repeat|retype)\s+(?:new\s+)?password\b",
    re.I,
)
_AUTH_SUBMIT_TERMS = (
    "sign in", "sign-in", "log in", "login", "continue to account", "continue",
    "next", "unlock", "authenticate",
)
# Offers an app makes around sign-in. Declining them never cancels the sign-in,
# and accepting them would change the phone or the account.
_OPTIONAL_SIGN_IN_OFFER = re.compile(
    r"\b(?:biometrics?|finger ?print|face ?id|touch ?id|passkey|notifications?|save (?:your )?password|"
    r"remember (?:me|this device)|trust this device|rate (?:us|the app)|update (?:now|available))\b",
    re.I,
)
_PUBLIC_ENTRY_CONTROL = re.compile(
    r"\b(?:guest|demo|browse|explore|without (?:an account|signing in|logging in|sign[- ]?in|login))\b", re.I,
)
_INPUT_CLASSES = {
    "android.widget.EditText",
    "android.widget.AutoCompleteTextView",
    "XCUIElementTypeTextField",
    "XCUIElementTypeSecureTextField",
    "XCUIElementTypeTextView",
}
_ACTIONABLE_CLASSES = {
    "android.widget.Button", "android.widget.ImageButton", "android.widget.TextView",
    "android.view.View", "android.widget.CheckedTextView", "android.widget.Switch",
}
_SCROLLABLE_CLASSES = {
    "android.widget.ScrollView",
    "android.widget.HorizontalScrollView",
    "androidx.recyclerview.widget.RecyclerView",
    "androidx.viewpager.widget.ViewPager",
    "XCUIElementTypeScrollView",
    "XCUIElementTypeCollectionView",
    "XCUIElementTypeTable",
}
_GENERIC_INPUT_LABELS = {
    "edittext", "autocompletetextview", "textfield", "securetextfield",
    "searchfield", "textview", "control", "input",
}
_GENERIC_STATIC_LABELS = {
    "view", "imageview", "button", "control", "checkedtextview", "switch", "*",
    # Layout/container nodes are structural accessibility-tree noise, not
    # field labels. Keeping them out of the sibling-label window prevents an
    # unlabeled login field from being named after its parent container.
    "framelayout", "linearlayout", "relativelayout", "constraintlayout",
    "scrollview", "horizontalscrollview", "viewgroup", "container", "root",
}

# Android/iOS providers can return their own chrome, launcher, permission
# controller or help overlay when an app failed to launch.  Those nodes must
# never become product journeys or functional cases.
_SYSTEM_SURFACE_MARKERS = (
    "url bar",
    "address bar",
    "omnibox",
    "chrome",
    "pixel phone",
    "phone help center",
    "android system",
    "com.google.android.gms",
    "com.google.android.location.settings",
    "location settings checker activity",
    "navigationbarbackground",
    "statusbar",
    "notification shade",
    "springboard",
    "xctest",
    "appium settings",
    "com.google.android.apps.nexuslauncher",
    "com.android.launcher3",
    "com.sec.android.app.launcher",
    "com.miui.home",
    "search apps, web and more",
    "search on play store",
    "pixel launcher",
    "app suggestions",
)


class _UnexpectedTargetSurface(RuntimeError):
    """A safe navigation action left the uploaded application's surface."""


class AutopilotDiscoveryService:
    def __init__(self, settings: Settings, prototype: AutopilotPrototypeService):
        self.settings = settings
        self.prototype = prototype

    @staticmethod
    def _normalize(value: str) -> str:
        return re.sub(r"\s+", " ", (value or "").strip()).lower()

    @classmethod
    def _navigation_label(cls, label: str) -> str:
        normalized = _TAB_POSITION.sub("", cls._normalize(label)).strip()
        return repeated_primary_tab_name(normalized) or normalized

    @classmethod
    def _single_dismissal_alert(cls, root: ET.Element) -> Optional[ET.Element]:
        for dialog in root.iter():
            role = (dialog.get("class") or dialog.get("type") or dialog.tag).casefold()
            if (
                role not in {"android.app.alertdialog", "android.app.dialog", "xcuielementtypealert"}
                and dialog.get("role") not in {"alert", "alertdialog"}
                and dialog.get("resource-id") != "android:id/parentPanel"
            ):
                continue
            actions = [
                item for item in dialog.iter() if item is not dialog and (
                    item.get("clickable") == "true"
                    or (item.get("class") or item.get("type") or item.tag).casefold().endswith("button")
                )
            ]
            if len(actions) != 1:
                continue
            label = cls._normalize(cls._semantic_label(actions[0].attrib))
            if label in {"close", "dismiss", "got it"} or (
                label in {"ok", "okay"} and cls._auth_feedback_code(ET.tostring(dialog, encoding="unicode"))
                in {"credential_rejected", "account_locked", "service_unavailable"}
            ):
                return dialog
        return None

    @classmethod
    def _prompt_message(cls, root: Optional[ET.Element], choices: list[RuntimePromptChoice]) -> Optional[str]:
        """Return the visible question around the observed choices."""
        labels = {cls._normalize(choice.label) for choice in choices}
        if root is None or not labels:
            return None
        scope = None
        for node in root.iter():
            # Document order visits an outer container before the dialog in it.
            found = {cls._normalize(cls._semantic_label(item.attrib)) for item in node.iter()}
            if labels <= found and any(cls._prompt_copy(item) not in {"", *labels} for item in node.iter()):
                scope = node
        if scope is None:
            return None
        parts = list(dict.fromkeys(
            text for item in scope.iter() if (text := cls._prompt_copy(item, raw=True)) and cls._normalize(text) not in labels
        ))
        return cls._without_personal_data(" ".join(parts))[:300] or None

    @staticmethod
    def _asked_question(
        prompts: list[RuntimePromptObservation], path: list[RuntimePromptBranchRef],
    ) -> Optional[RuntimePromptObservation]:
        """The app's own question among the prompts that were answered on the way."""
        return next((
            prompt for prompt in prompts for step in path
            if prompt.prompt_id == step.prompt_id and prompt.kind == "app_confirmation"
        ), None)

    @staticmethod
    def _agreed(question: RuntimePromptObservation, path: list[RuntimePromptBranchRef]) -> bool:
        return any(
            choice.decision == "allow" and step.prompt_id == question.prompt_id and step.choice_key == choice.key
            for choice in question.choices for step in path
        )

    @classmethod
    def _save_form_after_question(
        cls, driver: Any, screen: DiscoveredScreen, fields: list[DiscoveredControl],
        question: RuntimePromptObservation, evidence_dir: Path, warnings: list[str], appium_by: Any,
    ) -> None:
        """Show what the app did with the answer. Typed values are removed from the form first."""
        try:
            for field in fields:
                cls._find_discovered_element(driver, field, appium_by).clear()
            root = ET.fromstring(cls._redact_page_source(safe_page_source(driver)))
            texts = list(dict.fromkeys(
                text for node in root.iter() if (text := cls._prompt_copy(node, raw=True))
            ))
            shown = cls._without_personal_data(" | ".join(texts))[:300]
            note = f'After "{question.message or question.title}" was answered, the sign-in form showed: {shown or "no text"}'
            if note not in warnings:
                warnings.append(note)
            path = evidence_dir / f"{screen.screen_id}-after-question.png"
            driver.get_screenshot_as_file(str(path))
            if path.exists():
                screen.screenshot_path = str(path)
        except AndroidDeviceDisconnected:
            raise
        except Exception as exc:
            warnings.append(f"The form after the app's question could not be saved: {type(exc).__name__}")

    @staticmethod
    def _without_personal_data(text: str) -> str:
        text = re.sub(r"\S+@\S+", "[email]", " ".join(text.split()))
        return re.sub(r"\+?\d(?:[\s-]?\d){3,}", "[number]", text)

    @classmethod
    def _prompt_copy(cls, node: ET.Element, *, raw: bool = False) -> str:
        class_name = str(node.get("class") or node.get("type") or node.tag)
        if class_name in _INPUT_CLASSES or class_name.startswith("XCUIElementTypeText"):
            return ""
        text = next((
            value for key in ("text", "content-desc", "label", "name") if (value := (node.get(key) or "").strip())
        ), "")
        return text if raw else cls._normalize(text)

    @classmethod
    def _runtime_prompt_kind(
        cls, driver: Any, page_source: str, target_kind: str = "android", *, observed_activity: Optional[str] = None,
    ) -> Optional[str]:
        """Recognize native prompts and explicit yes/no checkpoints on mobile."""
        platform = str(target_kind or "").casefold()
        if platform not in {"android", "ios"}:
            return None
        kind = known_native_prompt_kind(driver, page_source, target_kind, observed_activity=observed_activity)
        if kind:
            return kind
        try:
            root = ET.fromstring(page_source or "")
        except ET.ParseError:
            return None
        if cls._single_dismissal_alert(root) is not None:
            return "app_confirmation"
        if cls._is_android_form_dialog(root):
            return None
        decisions: set[str] = set()
        for node in root.iter():
            attrs = {str(key): str(value) for key, value in node.attrib.items()}
            class_name = str(attrs.get("class") or attrs.get("type") or node.tag).casefold()
            actionable = (
                attrs.get("clickable", "false").casefold() == "true"
                or class_name.endswith("button")
            )
            label = cls._normalize(cls._semantic_label(attrs))
            if actionable and label:
                decision = cls._prompt_choice_decision(label, exact=True)
                if decision:
                    decisions.add(decision)
        # An explicit affirmative and negative choice is itself a branch
        # checkpoint, even when a cross-platform UI toolkit omits dialog roles
        # from its accessibility hierarchy.
        return "app_confirmation" if {"allow", "deny"}.issubset(decisions) else None

    @staticmethod
    def _is_android_form_dialog(root: ET.Element) -> bool:
        """An Android dialog that asks for text is a form with OK and Cancel, not a question."""
        nodes = list(root.iter())
        return (
            any(node.get("resource-id") == "android:id/button1" for node in nodes)
            and any((node.get("class") or "").endswith("EditText") and node.get("password") != "true" for node in nodes)
            and not any(node.get("password") == "true" for node in nodes)
        )

    @classmethod
    def _runtime_prompt_fingerprint(
        cls,
        driver: Any,
        page_source: str,
        target_kind: str = "android",
    ) -> Optional[str]:
        """Return a stable opaque identity for native and app confirmation prompts."""
        kind = cls._runtime_prompt_kind(driver, page_source, target_kind)
        if not kind:
            return None
        native_id = native_prompt_fingerprint(driver, page_source, target_kind)
        if native_id:
            return native_id
        choice_keys: list[str] = []
        visible_context: list[str] = []
        try:
            root = ET.fromstring(page_source or "")
            dismissal = cls._single_dismissal_alert(root)
            if dismissal is not None:
                root = dismissal
            for node in root.iter():
                attrs = {str(key): str(value) for key, value in node.attrib.items()}
                label = cls._normalize(cls._semantic_label(attrs))
                class_name = str(attrs.get("class") or attrs.get("type") or node.tag).casefold()
                actionable = (
                    attrs.get("clickable", "false").casefold() == "true"
                    or class_name.endswith("button")
                )
                decision = None
                if actionable and label and node is not dismissal:
                    decision = "deny" if dismissal is not None else cls._prompt_choice_decision(label, exact=True)
                key = re.sub(r"[^a-z0-9]+", "-", label).strip("-") if decision else ""
                if key and key not in choice_keys:
                    choice_keys.append(key[:48])
                elif label and not decision:
                    # Hash the visible prompt copy so separate yes/no dialogs
                    # in the same activity remain distinct without persisting
                    # their text in the discovery graph.
                    visible_context.append(label[:160])
        except ET.ParseError:
            pass
        return hashlib.sha1(
            f"{kind}|{safe_current_activity(driver)}|{'|'.join(choice_keys)}|{'|'.join(sorted(set(visible_context)))}".encode(
                "utf-8", errors="ignore"
            )
        ).hexdigest()[:16]

    @staticmethod
    def _external_prompt_surface(
        driver: Any,
        page_source: str,
        *,
        target_kind: str,
        expected_package: Optional[str],
        prompt_kind: Optional[str],
        decision: Optional[str],
    ) -> Optional[dict[str, str]]:
        """Recognize a prompt branch that intentionally opens another surface."""
        platform = str(target_kind or "").casefold()
        if platform == "ios":
            try:
                root = ET.fromstring(page_source or "")
            except ET.ParseError:
                return None
            active_app_name = None
            for node in root.iter():
                attrs = {str(key).casefold(): str(value) for key, value in node.attrib.items()}
                element_type = attrs.get("type", attrs.get("class", "")).casefold()
                if "xcuielementtypeapplication" in element_type:
                    active_app_name = attrs.get("name") or attrs.get("label")
                    break
            context = " ".join([str(active_app_name or ""), page_source or ""]).casefold()
            if active_app_name and "settings" in active_app_name.casefold() and "location" in context:
                return {
                    "kind": "system_settings",
                    "label": "iOS Location settings",
                    "package": active_app_name,
                    "activity": safe_current_activity(driver),
                }
            return None
        if platform != "android":
            return None
        identity = observed_app_identity(driver, page_source=page_source)
        expected = str(expected_package or "").casefold()
        system_packages = {
            "android",
            "com.android.systemui",
            "com.android.permissioncontroller",
            "com.google.android.permissioncontroller",
            "com.android.packageinstaller",
            "com.android.intentresolver",
            "com.google.android.gms",
            "io.appium.settings",
            "io.appium.uiautomator2.server",
            "io.appium.uiautomator2.server.test",
            "com.google.android.apps.nexuslauncher",
            "com.android.launcher3",
            "com.sec.android.app.launcher",
            "com.miui.home",
        }
        packages = [str(item or "").strip() for item in identity.get("hierarchy_packages", [])]
        actual_package = next(
            (
                item for item in packages
                if item and (not expected or item.casefold() != expected)
                and item.casefold() not in system_packages
            ),
            None,
        )
        if not actual_package:
            return None
        activity = safe_current_activity(driver)
        context = " ".join([actual_package, activity, page_source or ""]).casefold()
        if ("settings" in actual_package.casefold() or "settings" in activity.casefold()) and "location" in context:
            return {
                "kind": "system_settings",
                "label": "Android Location settings",
                "package": actual_package,
                "activity": activity,
            }
        if prompt_kind == "app_confirmation" and decision == "allow":
            return {
                "kind": "external_app",
                "label": f"External app {actual_package}",
                "package": actual_package,
                "activity": activity,
            }
        return None

    @classmethod
    def _runtime_prompt_observation(
        cls,
        driver: Any,
        page_source: str,
        evidence_dir: Path,
        target_kind: str = "android",
        *,
        persist_evidence: bool = True,
        observed_activity: Optional[str] = None,
    ) -> Optional[RuntimePromptObservation]:
        """Capture a native or explicit mobile yes/no prompt as a branch artifact.

        Prompt controls bypass parse_controls so system UI is never mistaken
        for product navigation. Keep only observed option labels and locators.
        """
        kind = cls._runtime_prompt_kind(driver, page_source, target_kind, observed_activity=observed_activity)
        if not kind:
            return None
        try:
            root = ET.fromstring(page_source)
        except ET.ParseError:
            root = None

        choices: list[RuntimePromptChoice] = []
        seen: set[str] = set()
        if root is not None:
            dismissal = cls._single_dismissal_alert(root) if kind == "app_confirmation" else None
            if dismissal is not None:
                root = dismissal
            for node in root.iter():
                attrs = {str(key): str(value) for key, value in node.attrib.items()}
                class_name = str(attrs.get("class") or attrs.get("type") or node.tag)
                actionable = (
                    attrs.get("clickable", "false").casefold() == "true"
                    or class_name.casefold() in {"android.widget.button", "xcuielementtypebutton"}
                )
                label = cls._semantic_label(attrs)
                normalized = cls._normalize(label)
                if node is dismissal or not actionable or not normalized or normalized in seen:
                    continue
                decision = "deny" if dismissal is not None else cls._prompt_choice_decision(
                    normalized, exact=kind == "app_confirmation",
                )
                if decision is None:
                    continue
                locators = cls._locators(attrs)
                if not locators:
                    continue
                seen.add(normalized)
                key = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")[:48] or "choice"
                choices.append(
                    RuntimePromptChoice(
                        key=key,
                        label=label[:120],
                        decision=decision,
                        locators=locators,
                    )
                )

        message = cls._prompt_message(root, choices) if kind == "app_confirmation" else None
        prompt_id = cls._runtime_prompt_fingerprint(driver, page_source, target_kind) or hashlib.sha1(
            f"{kind}|{safe_current_activity(driver)}|{'|'.join(choice.key for choice in choices)}".encode(
                "utf-8", errors="ignore"
            )
        ).hexdigest()[:16]
        screenshot_path = evidence_dir / f"prompt-{prompt_id}.png" if persist_evidence else None
        source_path = evidence_dir / f"prompt-{prompt_id}.xml" if persist_evidence else None
        if persist_evidence:
            try:
                driver.get_screenshot_as_file(str(screenshot_path))
            except Exception:
                screenshot_path = None
            try:
                source_path.write_text(cls._redact_page_source(page_source), encoding="utf-8")
            except Exception:
                source_path = None
        return RuntimePromptObservation(
            prompt_id=prompt_id,
            kind=kind,
            surface=(
                "ios_system" if target_kind == "ios" and kind == "runtime_permission"
                else "application" if kind == "app_confirmation" or target_kind == "ios"
                else "android_system"
            ),
            title={
                "location_settings": "Location settings prompt",
                "runtime_permission": f"{'iOS' if target_kind == 'ios' else 'Android'} permission prompt",
                "app_confirmation": "Application confirmation prompt",
            }.get(kind, "Android system prompt"),
            message=message,
            screenshot_path=str(screenshot_path) if screenshot_path and screenshot_path.exists() else None,
            page_source_path=str(source_path) if source_path else None,
            choices=choices,
            observation_ref=f"runtime-prompt:{prompt_id}",
        )

    @classmethod
    def _prompt_choice_decision(cls, normalized_label: str, *, exact: bool = False) -> Optional[str]:
        allow = (
            "allow", "yes", "ok", "okay", "turn on", "enable", "while using", "only this time",
            "always allow", "proceed",
        )
        deny = (
            "deny", "no", "not now", "no thanks", "don't allow", "don’t allow", "do not allow",
            "never allow", "cancel", "decline", "do not proceed", "not proceed",
        )
        if exact:
            label = normalized_label.strip(" .!?…").replace("’", "'")
            if label in deny:
                return "deny"
            return "allow" if label in allow else None
        # Decline labels can contain an allow token ("Don't allow"). Test
        # them first so a denial is never generated as a grant branch.
        if any(re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", normalized_label) for token in deny):
            return "deny"
        if any(re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", normalized_label) for token in allow):
            return "allow"
        return None

    @classmethod
    def _confirms_sign_in(
        cls, prompt: RuntimePromptObservation, screen: Optional[DiscoveredScreen], control: Optional[DiscoveredControl],
    ) -> bool:
        """Recognize a question the app asks to finish an approved sign-in.

        Declining it cancels the sign-in that the person asked for, for example
        "You are signed in on another device. Proceed / Cancel".
        """
        if prompt.kind != "app_confirmation" or screen is None or control is None:
            return False
        label = cls._normalize(control.semantic_label)
        if not cls._credential_controls(screen) or not (cls._is_auth_entry_control(label) or label in _AUTH_SUBMIT_TERMS):
            return False
        return not cls._is_optional_offer(prompt)

    @classmethod
    def _is_optional_offer(cls, prompt: RuntimePromptObservation) -> bool:
        return bool(_OPTIONAL_SIGN_IN_OFFER.search(prompt.message or "")) or any(
            cls._normalize(choice.label).strip(" .!?…") in {"not now", "no thanks"} for choice in prompt.choices
        )

    @staticmethod
    def _ordered_system_prompt_choices(
        choices: list[RuntimePromptChoice],
        prompt_kind: Optional[str],
        allow_app_confirmation: bool,
    ) -> list[RuntimePromptChoice]:
        try_allow = prompt_kind == "runtime_permission" or (
            prompt_kind == "app_confirmation" and allow_app_confirmation
        )
        eligible = [
            choice for choice in choices
            if choice.decision == "deny" or (try_allow and choice.decision == "allow")
        ]
        return sorted(eligible, key=lambda choice: try_allow and choice.decision != "allow")

    @classmethod
    def _choose_system_prompt_branch(
        cls,
        driver: Any,
        choices: list[RuntimePromptChoice],
        appium_by: Any,
        *,
        prompt_kind: Optional[str] = None,
        allow_app_confirmation: bool = False,
    ) -> tuple[Optional[str], bool]:
        """Choose a discovery branch that reveals the next useful app checkpoint.

        Grant an observed Android runtime permission first so any follow-up
        location-settings checkpoint can be discovered. App confirmations use
        the affirmative route only for a server-verified isolated UAT crawl;
        generated cases retain every observed allow and deny option.
        """
        options = cls._ordered_system_prompt_choices(
            choices, str(prompt_kind or "").casefold(), allow_app_confirmation,
        )
        locator_map = {
            "accessibility_id": appium_by.ACCESSIBILITY_ID,
            "id": appium_by.ID,
            "xpath": appium_by.XPATH,
        }
        for choice in options:
            for locator in sorted(choice.locators, key=lambda item: -item.confidence):
                by = locator_map.get(locator.strategy)
                if by is None:
                    continue
                try:
                    element = driver.find_element(by, locator.value)
                    if not element.is_enabled():
                        continue
                    element.click()
                    return choice.key, True
                except AndroidDeviceDisconnected:
                    raise
                except Exception:
                    continue
        return (options[0].key if options else None), False

    @classmethod
    def _semantic_label(cls, attrs: Dict[str, str]) -> str:
        # Hints/labels identify an input without copying a value typed into it.
        # Text remains a fallback for buttons and static controls.
        input_like = (attrs.get("class") or "") in _INPUT_CLASSES or (attrs.get("class") or "").startswith("XCUIElementTypeText")
        input_text = (attrs.get("text") or "").strip()
        input_label_words = (
            "user", "username", "email", "password", "passcode", "search", "query", "account",
            "amount", "address", "date", "code", "reference", "phone", "otp",
        )
        looks_like_label = (
            input_like
            and 1 < len(input_text) <= 80
            and not any(char in input_text for char in ("@", "=", "\n", "\r"))
            and any(re.search(rf"\b{re.escape(word)}\b", input_text.lower()) for word in input_label_words)
        )
        keys = (
            ("content-desc", "hint", "label", "name", "text", "resource-id", "identifier")
            if input_like and looks_like_label
            else ("content-desc", "hint", "label", "name", "resource-id", "identifier")
            if input_like
            else ("content-desc", "text", "label", "name", "resource-id", "identifier")
        )
        for key in keys:
            value = (attrs.get(key) or "").strip()
            if value:
                if key in {"resource-id", "identifier"}:
                    value = value.rsplit("/", 1)[-1].replace("_", " ").replace("-", " ")
                return re.sub(r"\s+", " ", value).strip()[:160]
        class_name = (attrs.get("class") or "control").rsplit(".", 1)[-1]
        return class_name[:160]

    @classmethod
    def _input_context_label(cls, labels: Iterable[str]) -> Optional[str]:
        """Return the nearest meaningful label rendered before an input.

        Android and iOS accessibility trees commonly render a field label as a
        sibling node rather than exposing it as the input's hint.  Keeping a
        short, local label window lets us classify ``User ID``/``Password``
        fields without reading or storing the field value.
        """
        for value in reversed(list(labels)[-8:]):
            candidate = re.sub(r"\s+", " ", (value or "").strip())
            normalized = cls._normalize(candidate).replace(" ", "")
            if not candidate or normalized in _GENERIC_STATIC_LABELS or not re.search(r"[a-zA-Z]", candidate):
                continue
            return candidate[:160]
        return None

    @classmethod
    def _is_generic_input_label(cls, label: str, class_name: str) -> bool:
        normalized = cls._normalize(label).replace(" ", "")
        class_short = (class_name or "").rsplit(".", 1)[-1].lower().replace(" ", "")
        return (
            normalized in _GENERIC_INPUT_LABELS
            or normalized == class_short
            or bool(re.fullmatch(r"(?:field|input|text|control)[_-]?\d*", normalized))
        )

    @classmethod
    def _is_system_control(cls, attrs: Mapping[str, str], label: str) -> bool:
        """Return true for provider/system UI, never for a product control."""
        haystack = " ".join(
            [
                label,
                attrs.get("text", ""),
                attrs.get("content-desc", ""),
                attrs.get("resource-id", ""),
                attrs.get("package", ""),
                attrs.get("class", ""),
                attrs.get("name", ""),
            ]
        ).casefold().replace("_", " ").replace("-", " ")
        return any(marker in haystack for marker in _SYSTEM_SURFACE_MARKERS)

    @classmethod
    def _input_kind(cls, attrs: Dict[str, str], label: str) -> str:
        """Classify an input by purpose without inspecting its value."""
        input_type = " ".join(
            [str(attrs.get("type") or ""), str(attrs.get("inputType") or "")]
        ).lower()
        if "email" in input_type:
            # Public newsletter/contact forms commonly contain a lone email
            # field. Email syntax alone is not authentication evidence; a
            # nearby password/user label or an auth submit control will promote
            # it during the contextual form pass.
            auth_signal = " ".join(
                [label, attrs.get("hint", ""), attrs.get("resource-id", ""), attrs.get("content-desc", ""), attrs.get("identifier", "")]
            ).casefold()
            if not any(
                token in auth_signal
                for token in ("user", "username", "user id", "login", "sign in", "password")
            ):
                return "test_data"
        haystack = " ".join(
            [
                label,
                attrs.get("hint", ""),
                attrs.get("resource-id", ""),
                attrs.get("content-desc", ""),
                attrs.get("identifier", ""),
                attrs.get("inputType", ""),
                attrs.get("type", ""),
                attrs.get("class", ""),
            ]
        ).lower().replace("_", " ").replace("-", " ")
        if re.search(r"\b(?:user\s*(?:id|name)|uid|userid)\b", haystack) or any(term in haystack for term in ("password", "passcode", "secret", "securetextfield", "passwordtext", "username", "user name", "user id", "userid", "email", "login", "otp", "one time", "mfa")):
            return "credential"
        if any(term in haystack for term in ("search", "query", "account", "customer", "amount", "address", "date", "code", "reference", "id")):
            return "test_data"
        return "text"

    @classmethod
    def _input_hint(cls, attrs: Dict[str, str], label: str) -> str:
        """Provide a UI hint without changing the conservative input kind."""
        haystack = " ".join(
            [label, attrs.get("hint", ""), attrs.get("resource-id", ""), attrs.get("content-desc", ""), attrs.get("identifier", "")]
        ).lower().replace("_", " ").replace("-", " ")
        if any(term in haystack for term in ("password", "passcode", "secret", "securetextfield", "passwordtext")):
            return "password"
        if any(term in haystack for term in ("otp", "one time", "mfa", "verification code")):
            return "otp"
        if re.search(r"\b(?:user\s*(?:id|name)|uid|userid)\b", haystack) or any(term in haystack for term in ("username", "user name", "user id", "userid", "email", "login")):
            return "username"
        return "text"

    @classmethod
    def runtime_input_key(cls, screen_id: str, control_id: str, field_type: str) -> str:
        """Return the stable, non-secret key for one discovered input.

        The key is deliberately derived from the screen/control identity and
        field kind rather than the value typed by a user.  The checkpoint,
        compiler and runner all use this helper so a saved encrypted value is
        mapped to the same field after a refresh or a resumed discovery.
        """
        raw_key = f"{screen_id}:{control_id}:{field_type or 'text'}"
        return f"runtime_{hashlib.sha1(raw_key.encode('utf-8', errors='ignore')).hexdigest()[:14]}"

    @classmethod
    def runtime_input_requests(cls, screens: Iterable[DiscoveredScreen]) -> list[AutopilotInputRequest]:
        """Build field-level checkpoint questions from discovered UI.

        Runtime discovery never fills a field or returns its value. Ordinary
        non-sensitive fields are marked as bounded synthetic candidates so the
        first pass can continue autonomously; the user can still override,
        save an encrypted non-production value, generate a different value,
        or skip the dependent case. Credentials and OTPs remain pending.
        """
        requests: list[AutopilotInputRequest] = []
        seen: set[str] = set()
        for screen in screens:
            separate_form = cls._is_password_change_form(screen.controls) or (
                not screen.url and not cls._credential_controls(screen)
                and any(
                    control.enabled and control.clickable
                    and cls._normalize(control.semantic_label) in {"proceed", "update", "save", "reset password"}
                    for control in screen.controls
                )
            )
            for control in screen.controls:
                if not control.input_capable:
                    continue
                field_type = control.input_kind or "text"
                key = cls.runtime_input_key(screen.screen_id, control.control_id, field_type)
                if key in seen:
                    continue
                seen.add(key)
                sensitive = field_type == "credential"
                credential = sensitive and not separate_form
                category = "credential" if credential else "test_data"
                display_label = control.semantic_label or f"{field_type} field"
                seeded = not sensitive and requires_seeded_value(display_label)
                input_hint = cls._input_hint({}, display_label)
                normalized_label = re.sub(r"[_-]+", " ", display_label).strip()
                normalized_label = re.sub(r"\s+", " ", normalized_label)
                if credential and input_hint == "username":
                    # Keep the stable "username" wording in the human label
                    # for API/client compatibility while making the requested
                    # value explicit for non-technical users.
                    friendly_label = "Username · User ID / email"
                elif credential and input_hint == "password":
                    friendly_label = "Password"
                elif credential and input_hint == "otp":
                    friendly_label = "One-time verification code"
                else:
                    friendly_label = normalized_label[:120].title() or "Text field"
                label = (
                    f"Sign-in · {friendly_label}"
                    if credential
                    else f"Test data · {friendly_label}"
                )[:240]
                lower_label = friendly_label.lower()
                if credential and input_hint == "username":
                    question = "What UAT user ID or email should Autopilot enter?"
                    placeholder = "e.g., qa.investor@example.test"
                elif credential and input_hint == "password":
                    question = "What password belongs to this UAT account?"
                    placeholder = "Enter the non-production account password"
                elif credential and input_hint == "otp":
                    question = "What approved non-production one-time code should be used?"
                    placeholder = "e.g., 123456 (only when your test flow permits OTP)"
                elif sensitive:
                    question = f"What dedicated UAT value should this test use for {friendly_label}?"
                    placeholder = "Enter a dedicated value for this test journey"
                elif seeded:
                    question = f"What seeded UAT value should the test use for {friendly_label}?"
                    placeholder = "Enter the known test reference"
                elif any(term in lower_label for term in ("address", "street", "city", "country", "postal", "zip")):
                    question = f"What synthetic {friendly_label.lower()} should the test enter?"
                    placeholder = "e.g., 12 Example Street, Dubai"
                elif any(term in lower_label for term in ("email", "phone", "mobile")):
                    question = f"What synthetic {friendly_label.lower()} should the test enter?"
                    placeholder = "e.g., qtxpert+test@example.test"
                elif any(term in lower_label for term in ("amount", "number", "quantity", "code", "reference", "date")):
                    question = f"What synthetic {friendly_label.lower()} should the test enter?"
                    placeholder = "Use the expected non-production format for this field"
                else:
                    question = f"What synthetic value should the test enter in the {friendly_label.lower()} field?"
                    placeholder = "Enter a non-production value, or choose Generate random"
                reason = (
                    "This live sign-in field may require a non-production credential. Enter it for this run, save it encrypted for reuse, or skip it. "
                    "Autopilot never returns the value or writes it to logs."
                    if credential
                    else "This sensitive field belongs to a separate test journey and needs its own dedicated UAT value."
                    if sensitive
                    else "Autopilot will use a bounded synthetic value for this non-sensitive field by default. Override it with a non-production value, save one encrypted for reuse, generate a different value, or skip the dependent check."
                )
                format_hint = (
                    "Password values are encrypted immediately and never included in context, reports or logs."
                    if sensitive
                    else "The first pass uses a deterministic, non-secret synthetic value matching this field. Any override is encrypted before persistence."
                )
                locator = control.locators[0].value if control.locators else None
                # Public, non-sensitive fields should not turn the first pass
                # into a questionnaire.  The compiler has a bounded,
                # deterministic synthetic-data strategy for these controls,
                # so mark them as an automatic random candidate.  Credentials
                # and OTPs remain pending and are the only fields that can
                # pause the first authenticated journey.
                if seeded:
                    reason = "Valid lookup needs a known UAT record for this field."
                    format_hint = "Use the reference from the seeded test account or fixture."
                autonomous_status = "pending" if sensitive or seeded else "random"
                requests.append(
                    AutopilotInputRequest(
                        key=key,
                        label=label,
                        category=category,
                        reason=reason,
                        required_for=[f"{screen.screen_id}: {display_label}"],
                        sensitive=sensitive,
                        requires_seeded_value=seeded,
                        status=autonomous_status,
                        reference_present=not sensitive and not seeded,
                        source="runtime",
                        screen_id=screen.screen_id,
                        control_id=control.control_id,
                        field_type=field_type,
                        input_hint=input_hint,  # type: ignore[arg-type]
                        locator=locator,
                        question=question,
                        placeholder=placeholder,
                        format_hint=format_hint,
                        journey=screen.journey or observed_journey_label(screen),
                        page_label=screen.page_label or observed_page_label(screen),
                        page_url=screen.url,
                        field_label=normalized_label[:120].title() or "Text field",
                        screenshot_asset_id=screen.screenshot_asset_id,
                        page_source_asset_id=screen.page_source_asset_id,
                        probe_guidance=input_probe_guidance(normalized_label, field_type),
                    )
                )
        return requests

    @staticmethod
    def _startup_surface_diagnostic(driver: Any, expected_package: Optional[str]) -> Optional[str]:
        """Return a coarse launch diagnosis without persisting raw device logs."""
        package = str(expected_package or "").strip().casefold()
        if not package:
            return None
        try:
            entries = driver.get_log("logcat")
        except Exception:
            # Device providers may disable log access; splash classification
            # remains valid without optional diagnostics.
            return None

        app_messages: list[str] = []
        for entry in (entries or [])[-400:]:
            if not isinstance(entry, Mapping):
                continue
            message = str(entry.get("message") or "")
            if package in message.casefold():
                app_messages.append(message.casefold())
        joined = " ".join(app_messages)
        if not joined:
            return None
        if re.search(r"(?:fatal exception|fatal signal|uncaught exception|process\s+.+?\s+has died)", joined):
            return "Startup diagnostics: the target app reported a launch crash."
        if re.search(
            r"(?:unknownhostexception|sockettimeoutexception|connection refused|sslhandshakeexception|"
            r"handshakeexception|connection reset|failed to connect)",
            joined,
        ):
            return "Startup diagnostics: the target app could not reach a required service."
        if re.search(r"(?:missingpluginexception|fluttererror|flutter initialization)", joined):
            return "Startup diagnostics: Flutter reported an initialization error."
        return None

    @classmethod
    def _has_blocking_connectivity_dialog(cls, screen: DiscoveredScreen) -> bool:
        labels = {cls._normalize(control.semantic_label) for control in screen.controls}
        reports_offline = "no internet connection" in labels or (
            "connection error" in labels and any(
                "trouble connecting to the internet" in label or "check your connection" in label
                for label in labels
            )
        )
        actions = [
            control for control in screen.controls
            if control.enabled and (
                control.clickable or control.input_capable
                or control.class_name in {"android.widget.Button", "XCUIElementTypeButton"}
            )
        ]
        return (
            reports_offline and bool(actions)
            and all(
                not control.input_capable
                and cls._normalize(control.semantic_label) in {"ok", "okay", "dismiss", "retry", "try again"}
                for control in actions
            )
        )

    @classmethod
    def _looks_like_loading_screen(cls, screen: DiscoveredScreen) -> bool:
        """Identify splash/blank or sparse initial surfaces without a safe entry point."""
        # Appium may report the launcher alias as the activity even after the
        # app renders its home controls. Classify the observed UI.
        marker_text = " ".join(
            [
                screen.title or "",
                *(control.semantic_label for control in screen.controls),
                *(control.class_name for control in screen.controls),
            ]
        ).lower()
        if any(
            term in marker_text
            for term in ("splash", "loading", "progressbar", "launchscreen", "please wait", "skeleton", "shimmer")
        ):
            return True
        generic_labels = {
            "view", "imageview", "textview", "unknown", "layout", "framelayout",
            "linearlayout", "relativelayout", "constraintlayout", "scrollview",
            "horizontalscrollview", "scrollable content", "viewgroup", "flutterview",
            "fluttertextureview", "surfaceview",
        }
        generic_root_classes = generic_labels | {"decorview", "fluttercontainer"}

        def has_meaningful_entry(control: DiscoveredControl) -> bool:
            label = re.sub(r"[\s_-]+", " ", str(control.semantic_label or "").lower()).strip()
            class_short = str(control.class_name or "").rsplit(".", 1)[-1].casefold()
            safe_auth_entry = cls._is_auth_entry_control(label) and control.risk == "safe"
            # Flutter/Appium may tag a splash root as an enabled or even
            # input-capable View. That implementation flag is not evidence
            # of an end-user field; generic container nodes never open a path.
            is_generic_container = (
                label in generic_labels
                or not label and class_short in generic_root_classes
            ) and not safe_auth_entry
            if not control.enabled:
                return False
            if is_generic_container:
                # Flutter/Appium can mark a splash root as scrollable and
                # provide a locator. A generic root is not a journey; only
                # a real input, safe action, or meaningful labeled content counts.
                return False
            real_input = control.input_capable
            # A clearly labeled Flutter login entry can be actionable even when
            # Appium omits clickable=true on its text node. Its observed,
            # deterministic locator keeps this exception narrowly scoped.
            safe_action = (control.clickable or safe_auth_entry) and bool(control.locators) and control.risk == "safe"
            scroll_surface = control.scrollable and bool(control.locators)
            meaningful_semantic_content = bool(
                label and label not in generic_labels and class_short in generic_root_classes
            )
            return real_input or safe_action or scroll_surface or meaningful_semantic_content

        # Do not label a sparse, ungrounded splash/landing surface as a
        # completed crawl just because its root View has a locator or an
        # Appium interaction flag. Credential fields, safe actions, and
        # scrollable content remain valid evidence-backed entry points.
        return not any(
            has_meaningful_entry(control) for control in screen.controls
        )

    @classmethod
    def select_entry_screen(cls, screens: Iterable[DiscoveredScreen]) -> DiscoveredScreen | None:
        """Choose the first settled, interactive screen as the journey root.

        An expired session can greet the person before the app itself. It is not
        a step of any journey, because the next launch may not show it.
        """
        candidates = list(screens or [])
        settled = [screen for screen in candidates if not cls._looks_like_loading_screen(screen)]
        return next(
            (screen for screen in settled if not cls._is_session_timeout(screen)),
            next(iter(settled or candidates), None),
        )

    @classmethod
    def _risk(cls, label: str, attrs: Dict[str, str]) -> tuple[str, Optional[str]]:
        haystack = " ".join(
            [label, attrs.get("text", ""), attrs.get("label", ""), attrs.get("name", ""), attrs.get("content-desc", ""), attrs.get("resource-id", ""), attrs.get("identifier", "")]
        ).lower().replace("_", " ").replace("-", " ")
        normalized = cls._navigation_label(label)
        # Section tabs such as Investments remain ordinary read-only navigation.
        # Exact transaction entry labels are review-only and traversed only when
        # the user asks Autopilot to map transaction journeys.
        # "Create new note" opens an empty form. Nothing is kept until the form is saved.
        if opens_an_item_form(normalized):
            return "safe", None
        if normalized in _SAFE_NAVIGATION_TERMS or any(pattern.search(normalized) for pattern in _SAFE_NAVIGATION_PATTERNS):
            return "safe", None
        if cls._is_transaction_navigation_entry(normalized):
            return "review", "Transaction module entry; map this screen only, never submit a transaction."
        if _TRANSACTION_REVIEW_NAVIGATION.fullmatch(normalized):
            return "review", "Transaction review can be mapped on a verified isolated UAT target."
        for term in _BLOCKED_TERMS:
            if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", haystack):
                return "blocked", f"Blocked business/destructive action matched: {term}"
        return "review", "Control requires semantic review before autonomous interaction"

    @classmethod
    def _locators(cls, attrs: Dict[str, str]) -> list[DiscoveryLocator]:
        locators: list[DiscoveryLocator] = []
        content_desc = (attrs.get("content-desc") or "").strip()
        resource_id = (attrs.get("resource-id") or "").strip()
        ios_accessibility = (attrs.get("identifier") or attrs.get("name") or attrs.get("label") or "").strip()
        text = (attrs.get("text") or attrs.get("label") or "").strip()
        if content_desc:
            locators.append(DiscoveryLocator(strategy="accessibility_id", value=content_desc[:500], confidence=0.99))
        elif ios_accessibility:
            locators.append(DiscoveryLocator(strategy="accessibility_id", value=ios_accessibility[:500], confidence=0.96))
        if resource_id:
            locators.append(DiscoveryLocator(strategy="id", value=resource_id[:500], confidence=0.97))
        if text and len(text) <= 120:
            escaped = text.replace('"', '\\"')
            locators.append(DiscoveryLocator(strategy="xpath", value=f'//*[@text="{escaped}"]', confidence=0.82))
        return locators

    @classmethod
    def _is_server_address(cls, control: DiscoveredControl) -> bool:
        """The address of the customer's own server often stands next to Login. It is not a credential."""
        return is_server_address(" ".join(
            [control.semantic_label or "", control.content_description or "", (control.resource_id or "").rsplit("/", 1)[-1]]
        ))

    @classmethod
    def supply_server_address(
        cls, driver: Any, controls: list[DiscoveredControl], input_values: Mapping[str, str], appium_by: Any,
        target_kind: str = "android",
    ) -> bool:
        """Enter the supplied server address, without which the app cannot sign in. True if the screen changed."""
        supplied = {
            key.removeprefix(SERVER_ADDRESS_PREFIX): value
            for key, value in input_values.items() if key.startswith(SERVER_ADDRESS_PREFIX) and value
        }
        fields = [
            item for item in controls
            if item.enabled and item.input_capable and item.locators and cls._is_server_address(item)
        ]
        if not supplied or len(fields) != 1:
            return False
        value = supplied.get(field_identity(fields[0].semantic_label))
        if value is None and len(set(supplied.values())) == 1:
            value = next(iter(supplied.values()))
        if value is None:
            return False
        try:
            element = cls._find_discovered_element(driver, fields[0], appium_by)
            if str(element.get_attribute("text") or "") == value:
                return False
            enter_observed_text(driver, element, value, target_kind=target_kind, verify_text=True)
            buttons = [
                item for item in controls
                if item.enabled and item.clickable and not item.input_capable and item.locators
                and cls._normalize(item.semantic_label) in _ADDRESS_BUTTONS
            ]
            for _attempt in range(3 if len(buttons) == 1 else 0):
                time.sleep(1)  # The keyboard is moving and can cover or shift the button.
                with suppress(Exception):
                    driver.hide_keyboard()
                try:
                    time.sleep(1)
                    cls._find_discovered_element(driver, buttons[0], appium_by).click()
                    break
                except AndroidDeviceDisconnected:
                    raise
                except Exception as exc:
                    logging.getLogger(__name__).info("autopilot_stage=server_address_check outcome=%s", type(exc).__name__)
            time.sleep(2)
            return True
        except AndroidDeviceDisconnected:
            raise
        except Exception as exc:
            logging.getLogger(__name__).info("autopilot_stage=server_address outcome=%s", type(exc).__name__)
            return False

    @classmethod
    def _ensure_auth_input_semantics(
        cls,
        controls: list[DiscoveredControl],
    ) -> list[DiscoveredControl]:
        """Infer username/password semantics for a conventional sign-in form.

        Native hierarchies are not required to expose a hint or content
        description for every EditText.  When a screen has a safe sign-in
        control and at least two enabled inputs, treating the first unknown
        field as the user ID and the second as the password is a bounded,
        explainable fallback.  We never inspect the current value and never
        apply this heuristic without a sign-in submit control.
        """
        inputs = [
            control
            for control in controls
            if control.enabled and control.input_capable and control.locators
            and not cls._is_server_address(control)
        ]
        # A staged login button is commonly disabled until a field is filled.
        # Its presence can ground field semantics, but it is not executable
        # until a fresh, post-fill hierarchy reports it as enabled.
        submit = cls._auth_submit_control(controls, include_disabled=True)
        if not inputs or submit is None or cls._is_password_change_form(inputs):
            return controls
        submit_label = cls._normalize(submit.semantic_label)
        explicit_auth_submit = any(
            re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", submit_label)
            for term in _AUTH_SUBMIT_TERMS
            if term not in {"continue", "next"}
        )
        input_haystack = " ".join(
            " ".join(
                [
                    control.semantic_label or "",
                    control.content_description or "",
                    control.resource_id or "",
                    control.class_name or "",
                ]
            )
            for control in inputs
        ).lower().replace("_", " ").replace("-", " ")
        labelled_auth_input = bool(
            re.search(r"\b(?:user\s*(?:id|name)|uid|userid|username|email|password|passcode|otp|mfa|login)\b", input_haystack)
        )
        # A generic Continue/Next is accepted as a login submit only when the
        # form exposes at least two fields. This prevents a search box with a
        # generic Continue CTA from being turned into a credential checkpoint.
        if not explicit_auth_submit and not labelled_auth_input and len(inputs) < 2:
            return controls
        input_positions = {control.control_id: index for index, control in enumerate(inputs)}
        updated: list[DiscoveredControl] = []
        for control in controls:
            if control.control_id not in input_positions:
                updated.append(control)
                continue
            if control.input_kind == "credential":
                position = input_positions[control.control_id]
                label = control.semantic_label or ""
                normalized = cls._normalize(label).replace(" ", "")
                if position == 0 and normalized in {"user", "userid", "uid", "username"}:
                    label = "User ID / email"
                elif position == 1 and normalized in {"password", "passcode", "pwd"}:
                    label = "Password"
                updated.append(control.model_copy(update={"semantic_label": label}))
                continue
            position = input_positions[control.control_id]
            label = control.semantic_label or ""
            # Preserve a meaningful product label; replace only generic class
            # names such as EditText/TextField so the checkpoint is readable.
            if cls._is_generic_input_label(label, control.class_name):
                label = "User ID / email" if position == 0 else "Password" if position == 1 else label
            elif position == 0 and cls._normalize(label).replace(" ", "") in {"user", "userid", "uid"}:
                # Resource IDs such as ``user``/``uid`` are implementation
                # names, not a useful end-user prompt label.
                label = "User ID / email"
            elif position == 1 and cls._normalize(label).replace(" ", "") in {"password", "passcode", "pwd"}:
                # Native resource IDs are commonly lower-case even though the
                # checkpoint is presented as a customer-facing question.
                label = "Password"
            updated.append(control.model_copy(update={"semantic_label": label, "input_kind": "credential"}))
        return updated

    @classmethod
    def parse_controls(cls, page_source: str) -> list[DiscoveredControl]:
        if not page_source.strip():
            return []
        try:
            root = ET.fromstring(page_source)
        except ET.ParseError:
            return []
        controls: list[DiscoveredControl] = []
        seen: set[str] = set()
        recent_static_labels: list[str] = []
        class_positions: dict[str, int] = {}
        clickable_android_labels = Counter(
            (node.get("package"), node.get("class"), node.get("text"))
            for node in root.iter() if node.get("clickable") == "true" and node.get("package") and node.get("text")
        )
        tiles = cls._tile_captions(root)
        clickable_ids = Counter(node.get("resource-id") for node in root.iter() if node.get("clickable") == "true")
        inside_labels = cls._labels_inside_inputs(root)
        for index, node in enumerate(root.iter()):
            attrs = {str(k): str(v) for k, v in node.attrib.items()}
            class_name = attrs.get("class", "")
            class_positions[class_name] = class_positions.get(class_name, 0) + 1
            ios_node = class_name.startswith("XCUIElementType") or "label" in attrs or "identifier" in attrs
            ios_actionable = class_name in {
                "XCUIElementTypeButton", "XCUIElementTypeCell", "XCUIElementTypeLink",
                "XCUIElementTypeTextField", "XCUIElementTypeSecureTextField", "XCUIElementTypeSearchField",
                "XCUIElementTypeSwitch", "XCUIElementTypeTab", "XCUIElementTypeImage",
            }
            clickable = attrs.get("clickable", "false").lower() == "true" or (ios_node and ios_actionable)
            enabled = attrs.get("enabled", "true").lower() not in {"false", "0"}
            scrollable = attrs.get("scrollable", "false").lower() in {"true", "1"} or class_name in _SCROLLABLE_CLASSES
            input_capable = class_name in _INPUT_CLASSES or class_name in {
                "XCUIElementTypeTextField", "XCUIElementTypeSecureTextField", "XCUIElementTypeSearchField",
            }
            actionable = clickable or input_capable or scrollable or class_name in _ACTIONABLE_CLASSES
            raw_label = cls._semantic_label(attrs)
            if cls._is_system_control(attrs, raw_label):
                continue
            # Field labels are often separate, non-clickable sibling nodes.
            # Retain only a short local window of meaningful labels; never
            # retain text from an input widget because it could be user data.
            if (
                not input_capable
                and not clickable
                and raw_label
                and cls._normalize(raw_label).replace(" ", "") not in _GENERIC_STATIC_LABELS
                and re.search(r"[a-zA-Z]", raw_label)
            ):
                recent_static_labels.append(raw_label)
                recent_static_labels = recent_static_labels[-8:]
            if not actionable:
                continue
            label = raw_label
            nearby_label = (
                inside_labels.get(node) or cls._input_context_label(recent_static_labels)
            ) if input_capable else None
            if input_capable and nearby_label and cls._is_generic_input_label(label, class_name):
                label = nearby_label
            if scrollable and (
                cls._is_generic_input_label(label, class_name)
                or cls._normalize(label).replace(" ", "") in {"content", "list", "recycler", "scroll"}
            ):
                label = "Scrollable content"
            kind_attrs = {**attrs}
            if nearby_label:
                kind_attrs["hint"] = " ".join(filter(None, [attrs.get("hint", ""), nearby_label]))
            input_kind = cls._input_kind(kind_attrs, " ".join(filter(None, [label, nearby_label or ""]))) if input_capable else None
            # Do not create a text XPath from a value in an input widget.
            locator_attrs = {**attrs, "text": ""} if input_capable else attrs
            locators = cls._locators(locator_attrs)
            caption = tiles.get(node)
            if caption:
                label, tile_locator = caption
                locators = [DiscoveryLocator(strategy="xpath", value=tile_locator, confidence=0.93)]
            risk, reason = cls._risk(label, attrs)
            row_name = None if caption or not clickable or input_capable else cls._row_name(node, attrs, clickable_ids)
            if row_name:
                # People read the words of a row, not its technical name.
                label = row_name
                named_risk, named_reason = cls._risk(label, attrs)
                if named_risk == "blocked":
                    risk, reason = named_risk, named_reason
            package = attrs.get("package", "")
            visible_text = attrs.get("text", "")
            quote = "'" if '"' in visible_text else '"'
            if (
                clickable and enabled and not input_capable and risk != "blocked"
                and len(locators) == 1 and locators[0].strategy == "xpath"
                and 0 < len(visible_text) <= 120 and quote not in visible_text
                and re.fullmatch(r"[A-Za-z0-9_.$]+", package)
                and re.fullmatch(r"[A-Za-z0-9_.$]+", class_name)
                and clickable_android_labels[(package, class_name, visible_text)] == 1
            ):
                # Text-only Android controls are replayable when the exact
                # label and class identify one clickable node in the AUT.
                # Require uniqueness again in the live hierarchy at replay.
                match = (
                    f'//*[@package="{package}" and @class="{class_name}" '
                    f'and @text={quote}{visible_text}{quote} and @clickable="true"]'
                )
                locators = [DiscoveryLocator(strategy="xpath", value=f"{match}[count({match})=1]", confidence=0.93)]
            if (input_capable or scrollable) and not locators and re.fullmatch(r"[A-Za-z0-9_.]+", class_name):
                locators = [DiscoveryLocator(
                    strategy="xpath", value=f'(//*[@class="{class_name}"])[{class_positions[class_name]}]', confidence=0.95,
                )]
            if not label and not locators:
                continue
            signature = "|".join([
                class_name,
                attrs.get("resource-id", ""),
                attrs.get("content-desc", ""),
                "" if input_capable else attrs.get("text", ""),
                attrs.get("bounds", ""),
            ])
            control_id = hashlib.sha1(signature.encode("utf-8", errors="ignore")).hexdigest()[:16]
            if control_id in seen:
                continue
            seen.add(control_id)
            ui_issues = []
            copy_issue = visible_copy_issue(visible_text) if not input_capable else None
            if copy_issue:
                ui_issues.append(copy_issue)
            if clickable and enabled and class_name in {"android.widget.ImageButton", "XCUIElementTypeButton"} and not (
                visible_text or attrs.get("content-desc") or attrs.get("label") or attrs.get("name")
            ):
                ui_issues.append("An interactive button has no visible or accessible name.")
            controls.append(
                DiscoveredControl(
                    control_id=control_id,
                    semantic_label=label or f"Control {index + 1}",
                    class_name=class_name,
                    # Input values are never returned as discovery metadata.
                    text="" if input_capable else caption[0] if caption else attrs.get("text", "")[:300],
                    content_description=attrs.get("content-desc", "")[:300],
                    resource_id=attrs.get("resource-id", "")[:500],
                    bounds=attrs.get("bounds", "")[:100],
                    clickable=clickable,
                    enabled=enabled,
                    selected=attrs.get("selected", "false").lower() in {"true", "1"},
                    scrollable=scrollable,
                    input_capable=input_capable,
                    input_kind=input_kind,
                    input_type=attrs.get("input-type") or None,
                    input_constraints={
                        "maxlength": attrs["max-text-length"]
                    } if input_capable and attrs.get("max-text-length", "").isdigit() else {},
                    ui_issues=ui_issues,
                    risk=risk,
                    risk_reason=reason,
                    locators=locators,
                )
            )
        return cls.mark_page_entries(cls._contact_emails_as_test_data(controls))

    @classmethod
    def _labels_inside_inputs(cls, root: ET.Element) -> dict[ET.Element, str]:
        """Find the label that is drawn inside the outline of a field.

        Jetpack Compose lists such a label after its field, so the text before the
        field belongs to the field above it or to the page.
        """
        def box(node: ET.Element) -> Optional[tuple[int, ...]]:
            found = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", node.get("bounds", ""))
            return tuple(map(int, found.groups())) if found else None

        nodes = list(root.iter())
        texts = []
        for node in nodes:
            text = re.sub(r"\s+", " ", node.get("text", "")).strip()
            place = box(node)
            if (
                place and node.get("class") == "android.widget.TextView" and node.get("clickable") != "true"
                and len(text) <= 80 and len(re.findall(r"[^\W\d_]", text)) >= 2 and not _CHANGING_VALUE.search(text)
            ):
                texts.append((place, text))
        labels: dict[ET.Element, str] = {}
        for node in nodes:
            area = box(node) if node.get("class", "") in _INPUT_CLASSES else None
            if area is None:
                continue
            inside = [
                (place[1], text) for place, text in texts
                if area[0] <= place[0] and area[1] <= place[1] and place[2] <= area[2] and place[3] <= area[3]
            ]
            if inside:
                labels[node] = min(inside, key=lambda item: item[0])[1]
        return labels

    @classmethod
    def _contact_emails_as_test_data(cls, controls: list[DiscoveredControl]) -> list[DiscoveredControl]:
        """An email address next to other details, such as a licence key, is not a sign-in."""
        inputs = [control for control in controls if control.input_capable]
        credentials = [control for control in inputs if control.input_kind == "credential"]
        others = [
            control for control in inputs
            if control.input_kind != "credential" and "search" not in control.semantic_label.casefold()
        ]

        def only_email(control: DiscoveredControl) -> bool:
            words = f"{control.semantic_label} {control.resource_id} {control.content_description}".casefold()
            return "email" in words.replace("-", "") and not re.search(r"user|login|log in|sign.?in|password|passcode|otp|code", words)

        if (
            not credentials or not others or not all(map(only_email, credentials))
            or cls._auth_submit_control(controls, include_disabled=True) is not None
        ):
            return controls
        return [
            control.model_copy(update={"input_kind": "test_data"}) if control.input_kind == "credential" else control
            for control in controls
        ]

    @classmethod
    def _row_name(cls, row: ET.Element, attrs: Mapping[str, str], clickable_ids: Mapping[Any, int]) -> Optional[str]:
        """The words in a row of a settings page that has only a technical name of its own."""
        # Rows of a list share one id, and their words are the person's data.
        if clickable_ids[attrs.get("resource-id")] != 1 or any(
            attrs.get(key, "").strip() for key in ("content-desc", "text", "hint", "label", "name")
        ):
            return None
        inside = [node for node in row.iter() if node is not row]
        if any(
            node.get("clickable") == "true" or node.get("scrollable") == "true"
            or node.get("class", "") in _INPUT_CLASSES or node.get("class", "") in _SCROLLABLE_CLASSES for node in inside
        ):
            return None
        words = next((text for node in inside if (text := (node.get("content-desc") or node.get("text") or "").strip())), "")
        if (
            len(words) > 80 or len(re.findall(r"[^\W\d_]", words)) < 3 or _CHANGING_VALUE.search(words)
            or cls._is_auth_entry_control(words)
        ):
            return None
        return re.sub(r"\s+", " ", words)

    @classmethod
    def _dialog_name(
        cls, trigger: Optional[DiscoveredControl], source: DiscoveredScreen, controls: list[DiscoveredControl],
    ) -> Optional[str]:
        """Name a window that opened over a page after the control that opened it.

        Android reports the activity of the page below, whose name can be that of
        the launcher icon.
        """
        if trigger is None:
            return None
        shown = {cls._normalize(item.semantic_label) for item in controls}
        below = {cls._normalize(item.semantic_label) for item in source.controls}
        if not shown or len(shown & below) * 2 >= len(shown):
            return None
        label = re.sub(r"\s+", " ", trigger.semantic_label).strip()
        technical = cls._normalize((trigger.resource_id or "").rsplit("/", 1)[-1].replace("_", " "))
        if (
            3 <= len(label) <= 40 and cls._normalize(label) != technical and re.search(r"[^\W\d_]{3}", label)
            and not _CHANGING_VALUE.search(label) and not _SUBMISSION_LABEL.match(cls._normalize(label))
            and cls._normalize(label) not in {"cancel", "close", "back", "allow", "grant permission", "view", "imageview"}
        ):
            return label
        return None

    @classmethod
    def _tile_captions(cls, root: ET.Element) -> dict[ET.Element, tuple[str, str]]:
        """Name tappable tiles and rows that have no label by the caption in or under them.

        Android apps often put the tap on an icon or a container and the words on a
        separate node that ignores taps. Returns the caption and a locator for each tile.
        """
        nodes = list(root.iter())
        parents = {child: parent for parent in nodes for child in parent}

        def words(node: ET.Element) -> str:
            return (node.get("content-desc") or node.get("text") or "").strip()

        def is_input(node: ET.Element) -> bool:
            return node.get("class", "") in _INPUT_CLASSES

        def box(node: ET.Element) -> Optional[tuple[int, int, int, int]]:
            found = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", node.get("bounds", ""))
            return tuple(map(int, found.groups())) if found else None

        # On a form a tap could send what was typed, so only first-run buttons are named there.
        has_form = any(
            is_input(node) and "search" not in cls._semantic_label(dict(node.attrib)).casefold() for node in nodes
        )
        counts = Counter(words(node) for node in nodes if words(node))
        # A title can repeat the words of a button. The button is still clear when one tile holds them.
        tile_counts = Counter(
            (tile.get("class", ""), text) for tile in nodes if tile.get("clickable") == "true"
            for text in {words(node) for node in tile.iter() if node is not tile and words(node)}
        )

        def is_caption(node: ET.Element, tile_class: str = "") -> bool:
            text = words(node)
            unique = counts[text] == 1 or bool(tile_class) and tile_counts[(tile_class, text)] == 1
            return (
                node.get("clickable") != "true" and not is_input(node) and unique and len(text) <= 80
                and '"' not in text and not _CHANGING_VALUE.search(text) and len(re.findall(r"[^\W\d_]", text)) >= 3
                and not cls._is_auth_entry_control(text)
            )

        def caption_path(node: ET.Element) -> str:
            attribute = "content-desc" if (node.get("content-desc") or "").strip() else "text"
            return f'@{attribute}="{node.get(attribute)}"'

        captions: dict[ET.Element, tuple[str, str]] = {}
        used: set[ET.Element] = set()
        data_rows = 0
        for tile in nodes:
            tile_class = tile.get("class", "")
            if (
                tile.get("clickable") != "true" or tile.get("enabled", "true") != "true"
                or words(tile) or tile.get("resource-id") or tile.get("hint")
                or not re.fullmatch(r"[A-Za-z0-9_.$]+", tile_class) or tile_class.startswith("XCUIElementType")
                or is_input(tile) or _SWITCH_CLASS.search(tile_class)
            ):
                continue
            inside = [node for node in tile.iter() if node is not tile]
            kind = f'@class="{tile_class}" and @clickable="true"'
            if any(words(node) for node in inside):
                # A row holds its own words. A page or a list that can be tapped is not a row.
                if any(
                    node.get("clickable") == "true" or node.get("scrollable") == "true"
                    or is_input(node) or node.get("class", "") in _SCROLLABLE_CLASSES
                    or _SWITCH_CLASS.search(node.get("class", "")) for node in inside
                ):
                    continue
                caption = next((node for node in inside if words(node)), None)
                if caption is None or not is_caption(caption, tile_class):
                    continue
                if has_form and cls._normalize(words(caption)) not in _FIRST_RUN_TERMS:
                    continue
                if any(_CHANGING_VALUE.search(words(node)) for node in inside):
                    data_rows += 1
                    if data_rows > 3:
                        continue
                captions[tile] = (
                    re.sub(r"\s+", " ", words(caption)), f"//*[{kind} and .//*[{caption_path(caption)}]]",
                )
                used.add(caption)
                continue
            if has_form:
                continue
            area = box(tile)
            parent = parents.get(tile)
            siblings = list(parent) if parent is not None else []
            if area is None or not siblings:
                continue
            left, top, right, bottom = area
            below = []
            for sibling in siblings:
                place = box(sibling)
                if (
                    place and sibling not in used and is_caption(sibling)
                    and left <= (place[0] + place[2]) / 2 <= right
                    and top < place[1] <= bottom + (bottom - top) / 2
                ):
                    below.append((place[1], sibling))
            if not below:
                continue
            caption = min(below, key=lambda item: item[0])[1]
            # Count from the parent. On a phone, a position on the preceding-sibling
            # axis was counted from the far end, which opened the wrong tile.
            position = sum(
                node.get("class") == tile_class and node.get("clickable") == "true"
                for node in siblings[:siblings.index(tile) + 1]
            )
            captions[tile] = (
                re.sub(r"\s+", " ", words(caption)), f"//*[*[{caption_path(caption)}]]/*[{kind}][{position}]",
            )
            used.add(caption)
        return captions

    @classmethod
    def mark_page_entries(cls, controls: list[DiscoveredControl]) -> list[DiscoveredControl]:
        """Let a crawl open the tiles and rows that lead to a page, and nothing that acts by itself.

        Only a page without a form qualifies: there, a tap cannot send what was typed.
        """
        if any(
            control.input_capable and "search" not in control.semantic_label.casefold() for control in controls
        ):
            return controls
        modules = {
            cls._navigation_label(control.semantic_label) for control in controls
            if cls._is_transaction_navigation_entry(control.semantic_label)
        }
        tappable = {cls._navigation_label(control.semantic_label) for control in controls if control.clickable}
        buttons = [control for control in controls if control.clickable and control.semantic_label and (control.content_description or control.text)]
        if len(buttons) <= 2 and any(_APP_ERROR.search(control.semantic_label) for control in controls):
            # Nothing is decided by leaving an error message.
            controls = [
                control.model_copy(update={"risk": "safe", "risk_reason": None})
                if control.clickable and cls._normalize(control.semantic_label) in {"ok", "okay", "cancel"} else control
                for control in controls
            ]
        marked: list[DiscoveredControl] = []
        rows = 0
        openers: set[str] = set()
        for control in controls:
            label = cls._navigation_label(control.semantic_label)
            described = control.content_description or control.text
            if (
                control.risk != "review" or not control.enabled or control.scrollable or control.input_capable
                or not described or control.class_name.startswith("XCUIElementType")
                or _SWITCH_CLASS.search(control.class_name)
            ):
                marked.append(control)
                continue
            if label in modules:
                # One "Payments" on its own can be a heading or the button of a bill.
                if (
                    len(modules) >= 2 and label not in _TRANSACTION_VERBS and control.locators
                    and (control.clickable or label not in tappable)
                ):
                    # Flutter reports clickable=false on the caption of a tile.
                    control = control.model_copy(update={"risk": "safe", "risk_reason": None, "clickable": True})
                marked.append(control)
                continue
            name = _CHANGING_VALUE.split(described, maxsplit=1)[0].strip(" ,.:;-\u2013|(")
            if (
                not control.clickable or _TRANSACTION_REVIEW_NAVIGATION.fullmatch(label)
                or _SUBMISSION_LABEL.match(label) or _ACTION_LABEL.search(label)
                or len(re.findall(r"[^\W\d_]", name)) < 3 or cls._normalize(name) in {"view", "image", "button", "icon"}
            ):
                marked.append(control)
                continue
            update: dict[str, Any] = {"risk": "safe", "risk_reason": None}
            if name != described.strip() or name.endswith(("?", "\u061f")):
                # Rows of data look alike, so a few of them stand for the list.
                if '"' in name or name in openers or rows >= 3:
                    marked.append(control)
                    continue
                rows += 1
                attribute = "content-desc" if control.content_description else "text"
                match = f'//*[@class="{control.class_name}" and starts-with(@{attribute}, "{name}") and @clickable="true"]'
                update.update({
                    "semantic_label": re.sub(r"\s+", " ", name),
                    "locators": [DiscoveryLocator(strategy="xpath", value=f"({match})[1]", confidence=0.93)],
                })
            elif not cls._safe_locator_confidence(control) if control.locators else True:
                marked.append(control)
                continue
            openers.add(name)
            marked.append(control.model_copy(update=update))
        return marked

    @classmethod
    def with_page_entries(cls, discovery: AutopilotDiscoveryResult) -> AutopilotDiscoveryResult:
        """Bring a map from before ``mark_page_entries`` up to date, so that the crawl goes on where it stopped."""
        if discovery.target_kind != "android":
            return discovery
        # These locators could open the tile next to the one they name.
        unsure = {
            (screen.screen_id, control.control_id) for screen in discovery.screens for control in screen.controls
            if any("-sibling::" in locator.value for locator in control.locators)
        }
        renamed = {
            edge.to_screen_id for edge in discovery.transitions
            if (edge.from_screen_id, edge.control_id) in unsure and edge.to_screen_id != edge.from_screen_id
        }
        if unsure:
            screens = []
            for screen in discovery.screens:
                update: dict[str, Any] = {"controls": [
                    control for control in screen.controls if (screen.screen_id, control.control_id) not in unsure
                ]}
                if screen.screen_id in renamed:
                    title = cls._page_title(screen.controls) or observed_page_label(screen.model_copy(update={"page_label": None}))
                    update |= {"page_label": title, "journey": title}
                screens.append(screen.model_copy(update=update))
            discovery = discovery.model_copy(update={
                "screens": screens, "can_continue": True,
                "unvisited_edge_count": discovery.unvisited_edge_count + len(unsure),
                "transitions": [
                    edge for edge in discovery.transitions if (edge.from_screen_id, edge.control_id) not in unsure
                ],
            })
        screens = []
        for screen in discovery.screens:
            tabs = cls._active_tab_labels(screen.controls)
            tab = repeated_primary_tab_name(tabs[0]) if len(tabs) == 1 else None
            screens.append(screen.model_copy(update={
                "controls": cls.mark_page_entries(screen.controls),
                **({"page_label": tab.title(), "journey": tab.title()} if tab else {}),
            }))
        added = sum(
            new.risk != old.risk
            for before, after in zip(discovery.screens, screens) for old, new in zip(before.controls, after.controls)
        )
        # A caption that ignored the tap may belong to a tile that an older crawl left out.
        led_nowhere = {
            (edge.from_screen_id, edge.control_id) for edge in discovery.transitions
            if edge.action == "tap" and edge.from_screen_id == edge.to_screen_id
        }
        added += sum(
            (screen.screen_id, control.control_id) in led_nowhere
            and cls._is_transaction_navigation_entry(control.semantic_label)
            and not control.class_name.endswith(("Button", "ImageView"))
            and not any(
                other.control_id != control.control_id and other.clickable
                and cls._navigation_label(other.semantic_label) == cls._navigation_label(control.semantic_label)
                for other in screen.controls
            )
            for screen in screens for control in screen.controls
        )
        if not added:
            return discovery.model_copy(update={"screens": screens})
        return discovery.model_copy(update={
            "screens": screens, "can_continue": True, "unvisited_edge_count": discovery.unvisited_edge_count + added,
        })

    @classmethod
    def _page_title(cls, controls: list[DiscoveredControl]) -> Optional[str]:
        """Return the title that a page shows at its top."""
        if any(is_primary_tab(control.semantic_label) for control in controls):
            return None
        boxes = {
            control.control_id: tuple(map(int, found.groups())) for control in controls
            if (found := re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", control.bounds or ""))
        }
        height = max((box[3] for box in boxes.values()), default=0)
        titles = sorted(
            (boxes[control.control_id][1], boxes[control.control_id][0], re.sub(r"\s+", " ", control.semantic_label).strip())
            for control in controls
            if control.control_id in boxes and boxes[control.control_id][1] < height * 0.15
            and not control.clickable and not control.input_capable and not control.scrollable
            and (control.content_description or control.text)
        )
        if not titles:
            return None
        title = titles[0][2]
        return title if (
            3 <= len(title) <= 40 and not _CHANGING_VALUE.search(title) and re.search(r"[^\W\d_]{3}", title)
            and not re.match(r"(?:hi|hello|hey|welcome|good (?:morning|afternoon|evening))\b", title, re.I)
        ) else None

    @classmethod
    def _page_name_from(cls, control: Optional[DiscoveredControl]) -> Optional[str]:
        """Name a page after the tab, tile or row that opened it."""
        if control is None or control.risk != "safe":
            return None
        label = re.sub(r"\s+", " ", control.semantic_label).strip()
        tab = repeated_primary_tab_name(label)
        if tab:
            return tab.title()
        if (
            is_transit(label) or cls._is_auth_entry_control(label)
            or _ACTION_LABEL.search(label) and not cls._is_transaction_navigation_entry(label)
            or cls._is_observed_tab_label(label) or not 3 <= len(label) <= 40
        ):
            return None
        return label

    @classmethod
    def _active_tab_labels(cls, controls: Iterable[DiscoveredControl]) -> tuple[str, ...]:
        labels = (cls._normalize(item.semantic_label) for item in controls if item.selected)
        return tuple(sorted(label for label in labels if cls._is_observed_tab_label(label)))

    @classmethod
    def _is_observed_tab_label(cls, label: str) -> bool:
        return bool(_TAB_POSITION.search(cls._normalize(label))) or repeated_primary_tab_name(label) is not None

    @classmethod
    def _wait_for_tab_selection(cls, driver: Any, label: str, *, timeout_seconds: float = 8.0) -> bool:
        expected = cls._normalize(label)
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            controls = cls.parse_controls(safe_page_source(driver))
            if expected in cls._active_tab_labels(controls):
                return True
            time.sleep(0.3)
        return False

    @classmethod
    def fingerprint(
        cls, package_name: Optional[str], activity_name: Optional[str], controls: Iterable[DiscoveredControl],
    ) -> str:
        controls = list(controls)
        semantic = sorted(
            f"{c.semantic_label.lower()}|{c.resource_id.lower()}|{c.class_name.lower()}"
            for c in controls
        )
        material = "\n".join([package_name or "", activity_name or "", *semantic, *cls._active_tab_labels(controls)])
        return hashlib.sha256(material.encode("utf-8", errors="ignore")).hexdigest()

    @classmethod
    def _screen_similarity(
        cls,
        left: DiscoveredScreen,
        right_package: Optional[str],
        right_activity: Optional[str],
        right_controls: Iterable[DiscoveredControl],
        *,
        require_matching_viewport: bool = False,
    ) -> float:
        """Compare two observed screens without trusting volatile text.

        Mobile providers often return a new fingerprint for the same login
        surface when a carousel, promotional number, or loading label changes.
        Treating that as a new page creates duplicate roots (for example
        ``screen-001`` and ``screen-002``) and makes the suite try to navigate
        backwards from the login form to an unreachable duplicate.  This
        comparison deliberately keeps package/activity and input shape as hard
        boundaries, while normalising numbers in labels so volatile copy does
        not split one screen into multiple replay roots.
        """
        if (left.package_name or "") != (right_package or ""):
            return 0.0
        right_controls = list(right_controls)
        # Android can name one page after the launcher icon or after its own class.
        # Then only the same page with nearly the same content counts.
        other_activity = (left.activity_name or "") != (right_activity or "")
        left_tabs = cls._active_tab_labels(left.controls)
        right_tabs = cls._active_tab_labels(right_controls)
        if left_tabs and right_tabs and left_tabs != right_tabs:
            return 0.0

        def signature(control: DiscoveredControl) -> tuple[str, str, str, str]:
            label = re.sub(r"\d+", "<n>", cls._normalize(control.semantic_label or ""))
            resource = re.sub(r"\d+", "<n>", cls._normalize(control.resource_id or ""))
            return (
                control.class_name or "",
                resource,
                label,
                control.input_kind or "",
            )

        left_items = {signature(item) for item in left.controls if item.enabled}
        right_items = {signature(item) for item in right_controls if item.enabled}
        if require_matching_viewport:
            left_targets = {
                signature(item) for item in left.controls if item.enabled and (item.clickable or item.input_capable)
            }
            right_targets = {
                signature(item) for item in right_controls if item.enabled and (item.clickable or item.input_capable)
            }
            if left_targets != right_targets:
                return 0.0
        if not left_items or not right_items:
            return 0.0
        left_inputs = sorted(item[3] for item in left_items if item[3])
        right_inputs = sorted(item[3] for item in right_items if item[3])
        # Never collapse a public landing surface into a credential form (or
        # two different credential steps) merely because the surrounding copy
        # looks alike.
        if left_inputs != right_inputs:
            return 0.0
        similarity = len(left_items & right_items) / len(left_items | right_items)
        if other_activity and (similarity < 0.9 or len(left_items & right_items) < 5):
            return 0.0
        return similarity

    @classmethod
    def _merge_screen_controls(
        cls,
        existing: DiscoveredScreen,
        controls: Iterable[DiscoveredControl],
    ) -> None:
        """Keep the richer control set when a near-duplicate is observed."""
        merged: dict[tuple[str, str, str], DiscoveredControl] = {}
        for control in [*existing.controls, *list(controls)]:
            key = (
                control.class_name or "",
                re.sub(r"\d+", "<n>", cls._normalize(control.resource_id or "")),
                re.sub(r"\d+", "<n>", cls._normalize(control.semantic_label or "")),
            )
            prior = merged.get(key)
            if prior is None:
                merged[key] = control
            else:
                # Enabled/clickable state belongs to the latest frame. Keeping
                # the old frame with equally good locators freezes Continue
                # as disabled even after valid input has enabled it.
                merged[key] = control.model_copy(update={
                    "control_id": prior.control_id,
                    "locators": control.locators or prior.locators,
                })
        existing.controls = list(merged.values())

    @staticmethod
    def _is_auth_entry_control(label: str) -> bool:
        normalized = re.sub(r"[\s_-]+", " ", str(label or "").lower()).strip()
        return bool(re.search(r"\b(?:log in|login|sign in|authenticate)\b", normalized))

    @classmethod
    def _is_session_timeout(cls, screen: DiscoveredScreen) -> bool:
        return cls._is_session_timeout_controls(screen.controls)

    @classmethod
    def _is_session_timeout_controls(cls, controls: list[DiscoveredControl]) -> bool:
        return (
            any(_SESSION_EXPIRED.search(cls._normalize(control.semantic_label)) for control in controls)
            and not cls._active_tab_labels(controls)
            and bool(cls._auth_entry_buttons(controls))
        )

    @classmethod
    def _auth_entry_buttons(cls, controls: Iterable[DiscoveredControl]) -> list[DiscoveredControl]:
        """Return the enabled Login buttons. Flutter can report its own buttons as not clickable."""
        return [
            control for control in controls
            if control.enabled and cls._is_auth_entry_control(control.semantic_label)
            and (control.clickable or control.class_name in {"android.widget.Button", "XCUIElementTypeButton"})
        ]

    @classmethod
    def mark_scope(cls, discovery: AutopilotDiscoveryResult, modules: list[str]) -> AutopilotDiscoveryResult:
        """Mark which screens of a saved map belong to the requested modules."""
        marked = discovery.model_copy(deep=True)
        screens = {screen.screen_id: screen for screen in marked.screens}
        tabs = {key: cls._active_tab_labels(screen.controls) for key, screen in screens.items()}
        for key, screen in screens.items():
            screen.in_requested_scope = bool(modules) and matches_module(
                # People choose a module by the name that the map shows for its screens.
                modules, *tabs[key], screen.page_label, screen.title, screen.journey,
            )
        pending = [edge for edge in marked.transitions if modules and edge.from_screen_id != edge.to_screen_id]
        changed = True
        while changed:
            changed = False
            for edge in pending:
                source, destination = screens.get(edge.from_screen_id), screens.get(edge.to_screen_id)
                if source is None or destination is None or destination.in_requested_scope or tabs[edge.to_screen_id]:
                    continue
                if matches_module(modules, edge.control_label) or (
                    source.in_requested_scope and not is_transit(edge.control_label)
                    and not cls._credential_controls(destination) and not cls._is_session_timeout(destination)
                ):
                    destination.in_requested_scope = changed = True
        return marked

    @classmethod
    def _is_transaction_navigation_entry(cls, label: str) -> bool:
        return cls._navigation_label(label) in _TRANSACTION_NAVIGATION_TERMS

    @classmethod
    def _is_transaction_progress_control(cls, label: str) -> bool:
        # Discovery can map a transaction form but never advance a pre-filled
        # form into a commit/review step. Such steps belong to explicit UAT run.
        normalized = cls._normalize(label)
        return normalized in {"continue", "next", "get started", "proceed", "done", "finish"}

    @classmethod
    def _is_named_uat_navigation_control(cls, control: DiscoveredControl) -> bool:
        label = cls._normalize(control.semantic_label)
        return (
            control.risk == "review"
            and bool(label)
            and label not in {"view", "image", "imageview", "button", "icon", "container"}
            and not _SUBMISSION_LABEL.match(label)
            and any(locator.confidence >= 0.90 for locator in control.locators)
        )

    @classmethod
    def _eligible_navigation_controls(
        cls,
        controls: list[DiscoveredControl],
        visited: set[str],
        *,
        include_transaction_journeys: bool = False,
        transaction_context: bool = False,
        explore_named_uat_controls: bool = False,
    ) -> list[DiscoveredControl]:
        return [
            control for control in controls
            if control.enabled
            and (control.clickable or cls._is_auth_entry_control(control.semantic_label))
            and not control.input_capable
            and (
                control.risk == "safe" and (
                    include_transaction_journeys or explore_named_uat_controls
                    or not cls._is_transaction_navigation_entry(control.semantic_label)
                    or cls._risk(control.semantic_label, {})[0] == "safe"
                )
                or include_transaction_journeys
                and control.risk == "review"
                and cls._is_transaction_navigation_entry(control.semantic_label)
                or explore_named_uat_controls
                and cls._is_named_uat_navigation_control(control)
            )
            and not (transaction_context and cls._is_transaction_progress_control(control.semantic_label))
            and control.locators and control.control_id not in visited
            and cls._safe_locator_confidence(control)
        ]

    @classmethod
    def _select_safe_control(
        cls,
        controls: list[DiscoveredControl],
        visited: set[str],
        *,
        include_transaction_journeys: bool = False,
        transaction_context: bool = False,
        explore_named_uat_controls: bool = False,
        observed_tabs: Iterable[str] = (),
        previously_visited_controls: Iterable[str] = (),
    ) -> Optional[DiscoveredControl]:
        candidates = cls._eligible_navigation_controls(
            controls, visited, include_transaction_journeys=include_transaction_journeys,
            transaction_context=transaction_context, explore_named_uat_controls=explore_named_uat_controls,
        )
        if not candidates:
            return None
        visited_tabs = set(observed_tabs)
        visited_controls = set(previously_visited_controls)

        def navigation_priority(control: DiscoveredControl) -> int:
            if not explore_named_uat_controls:
                return 0
            label = cls._normalize(control.semantic_label)
            if include_transaction_journeys and cls._is_transaction_navigation_entry(label):
                return 0
            if cls._is_observed_tab_label(label):
                return 3 if control.selected or label in visited_tabs else 1
            return 2

        # At the app entry screen, observe a real sign-in gate before any
        # guest/demo route; confidence remains the tie-breaker within each group.
        candidates.sort(key=lambda item: (
            0 if cls._is_auth_entry_control(item.semantic_label) else 1,
            0 if cls._normalize(item.semantic_label) == "scrim" else 1,
            # Look at a page before closing it.
            cls._normalize(item.semantic_label) in {"close", "got it", "ok", "okay", "cancel"},
            # Try controls revealed by this viewport before leaving it through
            # an unchanged tab already exercised on another screen.
            item.control_id in visited_controls,
            navigation_priority(item),
            1 if explore_named_uat_controls and item.risk != "safe" else 0,
            -max(locator.confidence for locator in item.locators),
            item.semantic_label.lower(),
        ))
        # Tour overlays can expose the underlying tabs in the hierarchy.
        # Open the app by choosing the observed Skip/Next pair's Skip action.
        first = candidates[0]
        if (
            not cls._is_auth_entry_control(first.semantic_label)
            and cls._normalize(first.semantic_label) != "scrim"
            and any(cls._normalize(control.semantic_label) == "next" for control in candidates)
        ):
            skip = next(
                (control for control in candidates if cls._normalize(control.semantic_label) == "skip"),
                None,
            )
            if skip is not None:
                return skip
        return first

    @classmethod
    def _safe_locator_confidence(cls, control: DiscoveredControl) -> bool:
        """Allow explicit login navigation to be reached with a text locator.

        A native login CTA often exposes only visible text, which produces a
        deliberately lower-confidence XPath locator than an accessibility ID
        or resource ID.  Requiring the normal ``0.90`` threshold in that case
        leaves discovery parked on the landing screen and never lets it
        observe the actual username/password fields.  Lower the threshold only
        for an explicit authentication entry point; generic ``Continue`` and
        ordinary product links still require the stronger locator.
        """
        confidence = max(locator.confidence for locator in control.locators)
        if confidence >= 0.90:
            return True
        if confidence < 0.80:
            return False
        label = cls._normalize(control.semantic_label).replace("-", " ")
        return bool(re.fullmatch(r"(?:login|log\s+in|sign\s+in|unlock|authenticate|continue\s+to\s+account)", label))

    @staticmethod
    def _scroll_directions(screen: DiscoveredScreen) -> list[str]:
        """Return bounded forward directions for scrollable controls on a screen.

        Keep the historical vertical probe for screens whose accessibility
        tree does not expose a scroll container. When a native horizontal
        container is observed, explore it explicitly instead of sending a
        vertical gesture that cannot reveal its content.
        """
        scrollable = [control for control in screen.controls if control.scrollable]
        if not scrollable:
            return ["down"]

        directions: list[str] = []
        if any("horizontal" not in control.class_name.lower() for control in scrollable):
            directions.append("down")
        if any("horizontal" in control.class_name.lower() for control in scrollable):
            directions.append("right")
        return directions or ["down"]

    @classmethod
    def _scroll_forward(
        cls,
        driver: Any,
        direction: str = "down",
        *,
        controls: Iterable[DiscoveredControl] = (),
    ) -> bool | None:
        """Scroll the current native surface using provider-safe gestures.

        Appium providers differ on which mobile extension they expose. Try the
        Android UiAutomator2 scroll gesture first, then the portable swipe
        extension and finally the legacy client method. An unsupported method
        returns None. False means the gesture ran and reached the end of
        the scrollable area.
        """
        direction = "right" if direction in {"right", "horizontal"} else "down"
        swipe_direction = "left" if direction == "right" else "up"
        width, height = 1080, 1920
        try:
            size = driver.get_window_size()
            width = max(320, int(size.get("width") or width))
            height = max(480, int(size.get("height") or height))
        except Exception:
            pass
        rectangles = []
        for control in controls:
            horizontal = "horizontal" in control.class_name.lower()
            if not control.scrollable or horizontal != (direction == "right"):
                continue
            match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", control.bounds)
            if match is None:
                continue
            left, top, right, bottom = map(int, match.groups())
            right, bottom = min(width, right), min(height, bottom)
            if right - left >= 32 and bottom - top >= 32:
                rectangles.append((left, top, right - left, bottom - top, control))
        execute_script = getattr(driver, "execute_script", None)
        if callable(execute_script):
            if rectangles:
                left, top, area_width, area_height, container = max(rectangles, key=lambda rect: rect[2] * rect[3])
                gesture_bounds = {"left": left, "top": top, "width": area_width, "height": area_height}
                if container.locators and container.class_name.startswith("android."):
                    from appium.webdriver.common.appiumby import AppiumBy

                    try:
                        element = cls._find_discovered_element(driver, container, AppiumBy)
                        if element.id:
                            # Some Android devices ignore a coordinate gesture
                            # even inside the correct ScrollView bounds.
                            result = execute_script("mobile: scrollGesture", {
                                "elementId": element.id, "direction": direction, "percent": 0.75,
                            })
                            return result is not False
                    except Exception:
                        pass
            elif direction == "right":
                gesture_bounds = {
                    "left": max(0, int(width * 0.12)),
                    "top": 0,
                    "width": max(200, int(width * 0.78)),
                    "height": height,
                }
            else:
                gesture_bounds = {
                    "left": 0,
                    "top": max(0, int(height * 0.12)),
                    "width": width,
                    "height": max(200, int(height * 0.78)),
                }
            for command, arguments in (
                (
                    "mobile: scrollGesture",
                    {**gesture_bounds, "direction": direction, "percent": 0.75},
                ),
                ("mobile: swipe", {"direction": swipe_direction, "percent": 0.75}),
            ):
                try:
                    result = execute_script(command, arguments)
                    return result is not False
                except Exception:
                    continue
        swipe = getattr(driver, "swipe", None)
        if callable(swipe):
            if direction == "right":
                start_x, end_x = int(width * 0.82), int(width * 0.22)
                start_y = end_y = int(height * 0.5)
            else:
                start_x = end_x = int(width * 0.5)
                start_y, end_y = int(height * 0.82), int(height * 0.22)
            try:
                swipe(start_x, start_y, end_x, end_y, duration=700)
                return True
            except TypeError:
                try:
                    swipe(start_x, start_y, end_x, end_y, 700)
                    return True
                except Exception:
                    pass
            except Exception:
                pass
        return None

    @classmethod
    def _credential_hint(cls, control: DiscoveredControl) -> str:
        """Classify a credential control without reading its current value."""
        haystack = " ".join(
            [control.semantic_label, control.content_description, control.resource_id, control.class_name, control.input_type or ""]
        ).lower().replace("_", " ").replace("-", " ")
        if any(term in haystack for term in ("otp", "one time", "mfa", "verification code", "passcode")):
            return "otp"
        if any(term in haystack for term in ("password", "secret", "pin", "securetextfield", "passwordtext", "passwd", "pwd")) or re.search(r"\bpass\b", haystack):
            return "password"
        return "username"

    @classmethod
    def _credential_controls(cls, screen: DiscoveredScreen) -> list[DiscoveredControl]:
        controls = [
            control
            for control in screen.controls
            if control.enabled and control.input_capable and control.input_kind == "credential"
        ]
        if cls._is_password_change_form(controls):
            return []
        # A credential-shaped field can also occur on a recovery, profile,
        # or transaction form. Only a sign-in submit or an observed OTP
        # checkpoint makes it part of the authentication handoff.
        if controls and (
            any(cls._credential_hint(control) == "otp" for control in controls)
            or cls._auth_submit_control(screen.controls, include_disabled=True) is not None
        ):
            return controls
        return []

    @classmethod
    def _leave_failed_sign_in(cls, screen: DiscoveredScreen, visited_edges: set[tuple[str, str]]) -> bool:
        """Keep only the public way out of a sign-in form that already failed.

        Everything else on the form is closed, so the crawl can neither send the
        same sign-in again nor start a password reset or registration from it.
        """
        public = {
            control.control_id for control in screen.controls
            if _PUBLIC_ENTRY_CONTROL.search(control.semantic_label or "")
            and not cls._is_auth_entry_control(control.semantic_label)
            and (screen.screen_id, control.control_id) not in visited_edges
            and cls._eligible_navigation_controls([control], set())
        }
        if not public:
            return False
        visited_edges.update(
            (screen.screen_id, control.control_id) for control in screen.controls if control.control_id not in public
        )
        return True

    @classmethod
    def _has_signed_in_account_evidence(cls, screen: DiscoveredScreen) -> bool:
        labels = [control.semantic_label for control in screen.controls if control.enabled]
        normalized = [cls._normalize(label) for label in labels]
        if any(label in {"sign out", "log out", "logout", "log off"} for label in normalized):
            return True
        return (
            any(re.search(r"[*•]{2,}\s*\d{4}\b", label) for label in labels)
            and any("available balance" in label or "account balance" in label for label in normalized)
            and any(re.search(r"\b(?:home|profile|send money|activity|transactions)\b", label) for label in normalized)
        )

    @classmethod
    def _is_password_change_form(cls, controls: Iterable[DiscoveredControl]) -> bool:
        for control in controls:
            for label in (control.semantic_label, control.content_description, control.resource_id):
                words = re.sub(r"([a-z])([A-Z])", r"\1 \2", label or "")
                if _PASSWORD_CHANGE_FIELD.search(re.sub(r"[_-]+", " ", words)):
                    return True
        return False

    @classmethod
    def _is_distinct_password_step(cls, before: DiscoveredScreen, after: DiscoveredScreen) -> bool:
        """Recognize a fresh sign-in prompt after a dedicated password step."""
        previous_labels = {
            cls._normalize(item.semantic_label) for item in before.controls if not item.input_capable
        }
        current_labels = {
            cls._normalize(item.semantic_label) for item in after.controls if not item.input_capable
        }
        previous_prompt = {
            label for label in previous_labels
            if re.fullmatch(r"enter (?:your )?password to (?:continue|sign in|log in)[.!]?", label)
        }
        has_new_prompt = any(
            re.match(r"^(?:welcome back\b|unlock your account\b|verify your password\b|re[- ]?enter your password\b)", label)
            for label in current_labels - previous_labels
        )
        return bool(previous_prompt and has_new_prompt and previous_prompt.isdisjoint(current_labels))

    @classmethod
    def _authentication_checkpoint_reason(
        cls,
        screen: DiscoveredScreen,
        input_values: Mapping[str, str],
    ) -> Optional[str]:
        """Return the user-facing gate reason when an observed form needs input."""
        credential_controls = cls._credential_controls(screen)
        if not credential_controls:
            return None
        approved = str(input_values.get("__auth_approved") or "") == "1"
        missing_controls = [
            control
            for control in credential_controls
            if cls._credential_hint(control) != "otp"
            and cls._credential_value(screen.screen_id, control, input_values) is None
        ]
        missing_otp = any(
            cls._credential_hint(control) == "otp"
            and cls._credential_value(screen.screen_id, control, input_values) is None
            for control in credential_controls
        )
        if approved and not missing_controls and not missing_otp:
            return None
        if missing_otp and not missing_controls:
            return (
                "OTP checkpoint detected. This sign-in branch needs a user-provided verification code; "
                "Autopilot will leave this branch incomplete and continue other reachable journeys."
            )
        missing = ", ".join(dict.fromkeys(control.semantic_label for control in missing_controls))
        return (
            f"Authentication checkpoint detected. Provide the observed sign-in input needed to continue: {missing}."
            if missing else "Authentication checkpoint detected. Approve use of the saved sign-in inputs to continue."
        )

    @classmethod
    def _credential_value(
        cls,
        screen_id: str,
        control: DiscoveredControl,
        input_values: Mapping[str, str],
    ) -> Optional[str]:
        field_type = control.input_kind or "credential"
        key = cls.runtime_input_key(screen_id, control.control_id, field_type)
        value = input_values.get(key)
        if value is not None and str(value).strip():
            return str(value)
        hint = cls._credential_hint(control)
        if hint == "otp":
            # A challenge code belongs to the observed field on this job.
            return None
        identity = field_identity(control.semantic_label)
        value = input_values.get(auth_binding_key(control.semantic_label))
        if value is not None and str(value).strip():
            return str(value)
        if identity not in {hint, "", "secure text field", "secure textfield"}:
            return None
        value = input_values.get(f"__{hint}")
        return str(value) if value is not None and str(value).strip() else None

    @classmethod
    def _auth_submit_control(
        cls, controls: Iterable[DiscoveredControl], *, include_disabled: bool = False,
    ) -> Optional[DiscoveredControl]:
        controls = list(controls)
        inputs = [
            control
            for control in controls
            if control.input_capable and control.locators
            and (control.enabled or control.input_kind == "credential")
        ]
        credentialish = any(
            control.input_kind == "credential"
            or re.search(
                r"\b(?:user\s*(?:id|name)|uid|userid|username|password|passcode|otp|mfa|login)\b",
                " ".join(
                    [
                        control.semantic_label or "",
                        control.content_description or "",
                        control.resource_id or "",
                        control.class_name or "",
                    ]
                ).lower(),
            )
            for control in inputs
        )
        candidates: list[DiscoveredControl] = []
        for control in controls:
            # Flutter can expose an enabled semantic button with clickable=false.
            # Accept the button role only when the surrounding observed form and
            # label identify authentication.
            semantic_button = control.class_name in {"android.widget.Button", "XCUIElementTypeButton"}
            if (
                (not control.enabled and not include_disabled)
                or (not control.clickable and not semantic_button)
                or control.input_capable or not control.locators
            ):
                continue
            label = cls._normalize(control.semantic_label)
            generic_continue = label in {"continue", "next"}
            non_auth_form = any(
                any(term in " ".join(
                    [
                        item.semantic_label or "",
                        item.content_description or "",
                        item.resource_id or "",
                    ]
                ).casefold() for term in ("search", "query", "filter", "newsletter", "subscribe"))
                for item in inputs
            )
            auth_label = any(
                re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", label)
                for term in _AUTH_SUBMIT_TERMS
            )
            # Some native forms expose a literal ``Submit`` button instead of
            # ``Sign in``. Treat that exact label as authentication only when
            # a surrounding input carries a credential signal. A generic
            # two-field form is ambiguous (contact/newsletter/data entry), so
            # it must not become a guessed login checkpoint.
            contextual_submit = label == "submit" and credentialish
            if generic_continue and not credentialish and (len(inputs) < 2 or non_auth_form):
                auth_label = False
            if (auth_label and control.risk != "blocked") or (contextual_submit and control.risk == "blocked"):
                candidates.append(control)
        def submit_priority(item: DiscoveredControl) -> tuple[Any, ...]:
            class_name = str(item.class_name or "").casefold()
            native_button = class_name in {"android.widget.button", "xcuielementtypebutton"}
            # Prefer an explicit native button role over a text/view node sharing
            # the same label. Among same-role candidates, prefer observed native
            # clickability, then enabled state, before locator confidence.
            return (
                -int(native_button),
                -int(item.clickable),
                -int(item.enabled),
                -max(locator.confidence for locator in item.locators),
            )

        candidates.sort(key=lambda item: (*submit_priority(item), item.semantic_label.casefold(), item.control_id))
        if len(candidates) > 1:
            first, second = candidates[:2]
            if (
                cls._normalize(first.semantic_label) == cls._normalize(second.semantic_label)
                and submit_priority(first) == submit_priority(second)
            ):
                return None
        return candidates[0] if candidates else None

    @classmethod
    def _refresh_auth_submit(
        cls, driver: Any, screen: DiscoveredScreen,
        package_hint: Optional[str], activity_hint: Optional[str],
    ) -> Optional[DiscoveredControl]:
        """Observe a newly enabled login submit without recording filled fields.

        Flutter and native staged forms re-render/enable Continue after entry.
        The pre-fill snapshot cannot decide whether submission is possible.
        Keyboard dismissal is best-effort; never use Back, which may leave the
        form. Every retry is grounded in the uploaded app's fresh hierarchy.
        """
        try:
            driver.hide_keyboard()
        except Exception:
            pass
        for attempt in range(21):
            source = safe_page_source(driver)
            controls = cls.parse_controls(cls._redact_page_source(source))
            # Flutter may expose the empty field's label only as ``text``.
            # Redacting the post-fill value then removes that label too. Carry
            # forward only the already-observed credential purpose through an
            # unchanged deterministic locator; never infer it from typed text.
            for control in controls:
                if not control.input_capable:
                    continue
                current_locators = {(item.strategy, item.value) for item in control.locators}
                prior = [
                    item for item in screen.controls
                    if item.input_capable and item.input_kind == "credential"
                    and item.class_name == control.class_name
                    and current_locators.intersection((loc.strategy, loc.value) for loc in item.locators)
                ]
                if len(prior) == 1:
                    control.input_kind = "credential"
                    control.semantic_label = prior[0].semantic_label
            controls = cls._ensure_auth_input_semantics(controls)
            target_ok, reason, _ = validate_target_surface(
                driver, expected_package=package_hint, expected_activity=activity_hint,
                page_source=source, control_labels=[control.semantic_label for control in controls],
            )
            if not target_ok:
                raise _UnexpectedTargetSurface(reason)
            screen.controls = controls
            submit = cls._auth_submit_control(controls)
            if submit is not None:
                return submit
            if attempt < 20:
                time.sleep(0.5)
        return None

    @staticmethod
    def _submit_observed_auth(
        driver: Any, control: DiscoveredControl, element: Any, target_kind: str, *, password_follow_up: bool = False,
    ) -> bool:
        """Activate the current enabled semantic button even when native clickability is absent."""
        element_id = getattr(element, "id", None)
        bounds = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", control.bounds)
        if (
            target_kind == "android" and control.class_name == "android.widget.Button"
            and control.enabled and not control.clickable and (bounds or password_follow_up and element_id)
        ):
            gesture = {"elementId": element_id}
            if bounds:
                left, top, right, bottom = map(int, bounds.groups())
                if right > left and bottom > top:
                    gesture = {"x": (left + right) // 2, "y": (top + bottom) // 2}
            if not any(gesture.values()):
                element.click()
                return False
            try:
                driver.execute_script("mobile: clickGesture", gesture)
            except AndroidDeviceDisconnected:
                raise
            except Exception as exc:
                if not any(marker in str(exc).casefold() for marker in (
                    "unknown mobile command", "unknown command", "unknown method", "unsupported command", "not implemented",
                )):
                    raise
                # A definite unsupported command has not sent a touch.
            else:
                logging.getLogger(__name__).info("autopilot_auth_activation method=android_gesture")
                return True
        element.click()
        return False

    @staticmethod
    def _find_discovered_element(driver: Any, control: DiscoveredControl, appium_by: Any) -> Any:
        """Resolve one observed control without confusing duplicate labels.

        Flutter/native views can expose the same label for a heading and an
        action while reporting clickable=False on the semantic action. Prefer
        an observed actionable native match for actions; if the locator remains
        ambiguous, try the next observed locator rather than guessing.
        """
        locator_map = {
            "accessibility_id": appium_by.ACCESSIBILITY_ID,
            "id": appium_by.ID,
            "xpath": appium_by.XPATH,
        }
        candidates = sorted(control.locators, key=lambda locator: -locator.confidence)
        last_error: Optional[Exception] = None

        def attribute(element: Any, name: str) -> str:
            try:
                return str(element.get_attribute(name) or "").strip()
            except Exception:
                return ""

        for locator in candidates[:3]:
            strategy = locator_map.get(locator.strategy)
            if strategy is None:
                continue
            try:
                find_elements = getattr(driver, "find_elements", None)
                if callable(find_elements):
                    matches = list(find_elements(strategy, locator.value) or [])
                    if len(matches) > 1:
                        expected_class = str(control.class_name or "").strip()
                        expected_resource = str(control.resource_id or "").strip()

                        if expected_class:
                            exact_class = [
                                element for element in matches
                                if attribute(element, "class") == expected_class
                                or attribute(element, "type") == expected_class
                            ]
                            if exact_class:
                                matches = exact_class

                        if expected_resource:
                            exact_resource = [
                                element for element in matches
                                if attribute(element, "resource-id") == expected_resource
                                or attribute(element, "resourceId") == expected_resource
                            ]
                            if exact_resource:
                                matches = exact_resource

                        if control.enabled:
                            enabled = [
                                element for element in matches
                                if attribute(element, "enabled").casefold() == "true"
                            ]
                            if enabled:
                                matches = enabled

                        # The semantic map can under-report Flutter actionability.
                        # For non-input controls, use the native clickable flag to
                        # distinguish the actual action from a duplicate heading.
                        if control.clickable or not control.input_capable:
                            clickable = [
                                element for element in matches
                                if attribute(element, "clickable").casefold() == "true"
                            ]
                            if clickable:
                                matches = clickable

                        if len(matches) > 1 and control.bounds:
                            same_bounds = [element for element in matches if attribute(element, "bounds") == control.bounds]
                            if len(same_bounds) == 1:
                                matches = same_bounds

                        if len(matches) == 1:
                            return matches[0]
                        last_error = LookupError(
                            f"Observed locator is ambiguous for {control.semantic_label}"
                        )
                        continue
                    if len(matches) == 1:
                        match = matches[0]
                        if locator.value.startswith("//*[*[@"):
                            # Never tap the neighbour of the tile that was meant.
                            found, wanted = (
                                re.findall(r"-?\d+", value)[::2] for value in (attribute(match, "bounds"), control.bounds or "")
                            )
                            if found and wanted and found != wanted:
                                last_error = LookupError(f"Another tile answered for {control.semantic_label}")
                                continue
                        expected_class = str(control.class_name or "").strip()
                        actual_class = attribute(match, "class") or attribute(match, "type")
                        if expected_class and actual_class and actual_class != expected_class:
                            last_error = LookupError(
                                f"Observed locator resolved to the wrong control type for {control.semantic_label}"
                            )
                            continue
                        return match
                return driver.find_element(strategy, locator.value)
            except Exception as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise LookupError(f"No supported observed locator exists for {control.semantic_label}")

    @staticmethod
    def _redact_page_source(page_source: str) -> str:
        """Remove values from persisted mobile XML while retaining UI evidence."""
        try:
            root = ET.fromstring(page_source)
            for node in root.iter():
                class_name = str(node.attrib.get("class") or node.attrib.get("type") or node.tag)
                if class_name in _INPUT_CLASSES or class_name in {
                    "XCUIElementTypeTextField", "XCUIElementTypeSecureTextField", "XCUIElementTypeSearchField",
                }:
                    for key in ("text", "value", "valueText", "password", "accessibilityValue"):
                        if key in node.attrib:
                            node.attrib[key] = ""
            return ET.tostring(root, encoding="unicode")
        except ET.ParseError:
            # A malformed provider hierarchy is not allowed to block discovery;
            # avoid copying the raw source when it cannot be safely redacted.
            return "<hierarchy><node class=\"redacted\" /></hierarchy>"

    @classmethod
    def _auth_feedback_code(cls, page_source: str) -> Optional[str]:
        """Classify sign-in feedback without retaining UI copy or credentials.

        Validation text is usually a non-clickable Flutter sibling, so it is
        absent from ``parse_controls`` and from the screen fingerprint. Only a
        fixed category leaves this method; the raw hierarchy is discarded.
        """
        try:
            root = ET.fromstring(cls._redact_page_source(page_source))
        except ET.ParseError:
            return None
        labels = []
        for node in root.iter():
            if node.attrib.get("class") in _INPUT_CLASSES or node.attrib.get("class") in {
                "XCUIElementTypeTextField", "XCUIElementTypeSecureTextField", "XCUIElementTypeSearchField",
            }:
                continue
            labels.extend(str(node.attrib.get(key) or "").casefold() for key in (
                "text", "content-desc", "label", "name", "value",
            ))
        text = " ".join(labels)
        if re.search(r"\b(?:locked|too many (?:login |sign[ -]?in )?(?:attempts|tries)|temporarily suspended|temporarily blocked)\b", text):
            return "account_locked"
        if re.search(r"\b(?:incorrect|invalid|wrong|unrecognized|not recognised|not recognized)\b", text) and re.search(
            r"\b(?:password|credential|user|account|login|sign.?in|email)\b", text,
        ):
            return "credential_rejected"
        if re.search(r"\b(?:otp|one.time password|verification code|captcha|two.factor|mfa)\b", text):
            return "additional_verification"
        if re.search(
            r"\b(?:network error|connection error|server error|service unavailable|timed out|timeout"
            r"|unexpected technical error|no internet connection)\b",
            text,
        ):
            return "service_unavailable"
        return None

    @staticmethod
    def _auth_feedback_reason(code: str) -> str:
        return {
            "account_locked": "The app reports that the UAT account is locked; no further sign-in was attempted.",
            "credential_rejected": "The app rejected the saved UAT sign-in details; no further sign-in was attempted.",
            "additional_verification": "The app requested another verification step; Autopilot did not guess or bypass it.",
            "service_unavailable": "The app reported a network or service error after sign-in; no further sign-in was attempted.",
        }[code]

    @classmethod
    def _can_reopen_observed_control(
        cls, control: Optional[DiscoveredControl], *, verified_uat: bool = False,
        include_transaction_journeys: bool = False,
    ) -> bool:
        if control is None or not control.clickable or cls._is_auth_entry_control(control.semantic_label):
            return False
        label = control.semantic_label
        transaction_entry = include_transaction_journeys and cls._is_transaction_navigation_entry(label)
        if _SUBMISSION_LABEL.match(cls._normalize(label)) and not transaction_entry:
            return False
        return bool(cls._eligible_navigation_controls(
            [control], set(), transaction_context=True,
            include_transaction_journeys=include_transaction_journeys or verified_uat,
            explore_named_uat_controls=verified_uat,
        ))

    @staticmethod
    def observed_back_destination(discovery: AutopilotDiscoveryResult, screen_id: str, control_id: str) -> Optional[str]:
        destinations = {
            edge.to_screen_id for edge in discovery.transitions
            if edge.from_screen_id == screen_id and edge.to_screen_id != screen_id
            and (edge.action == "back" or edge.action == "tap" and edge.control_id == control_id)
            and not edge.prompt_path
        }
        if not destinations:
            destinations = {
                edge.from_screen_id for edge in discovery.transitions
                if edge.to_screen_id == screen_id and edge.from_screen_id != screen_id
                and edge.action == "tap" and not edge.prompt_path
            }
        return next(iter(destinations)) if len(destinations) == 1 else None

    @classmethod
    def _saved_navigation_routes(
        cls,
        screens: Mapping[str, DiscoveredScreen],
        transitions: Iterable[DiscoveredTransition],
        *,
        verified_uat: bool = False,
        include_transaction_journeys: bool = False,
    ) -> dict[str, list[DiscoveredTransition]]:
        """Find recorded navigation that can be used to reach unfinished screens."""
        routes: dict[str, list[DiscoveredTransition]] = defaultdict(list)
        destinations: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        for edge in transitions:
            destinations[(edge.from_screen_id, edge.action, edge.control_id)].add(edge.to_screen_id)
        for edge in transitions:
            source = screens.get(edge.from_screen_id)
            destination = screens.get(edge.to_screen_id)
            if (
                source is None or destination is None or source.screen_id == destination.screen_id
                or edge.prompt_path or cls._credential_controls(source) or cls._credential_controls(destination)
                or cls._is_session_timeout(source) or cls._is_session_timeout(destination)
            ):
                continue
            if len(destinations[(edge.from_screen_id, edge.action, edge.control_id)]) != 1:
                continue
            if edge.action == "tap":
                control = next((item for item in source.controls if item.control_id == edge.control_id), None)
                if not cls._can_reopen_observed_control(
                    control, verified_uat=verified_uat, include_transaction_journeys=include_transaction_journeys,
                ):
                    continue
            routes[source.screen_id].append(edge)
        return routes

    async def run(
        self,
        job_id: str,
        request: AutopilotDiscoveryRequest,
        input_values: Optional[Mapping[str, str]] = None,
        *,
        previous_discovery: Optional[AutopilotDiscoveryResult] = None,
        known_screens: Optional[list[DiscoveredScreen]] = None,
        local_target: Optional[LocalAndroidTarget] = None,
    ) -> AutopilotDiscoveryResult:
        job = await self.prototype.load_job(job_id)
        analysis = await self.prototype.load_analysis(job_id)
        target_kind = str(job.get("target_kind") or getattr(analysis, "target_kind", None) or "android")
        if request.target_kind != target_kind:
            # Direct API clients and older saved requests may still carry the
            # Android-shaped default. The durable job is the source of truth so
            # an IPA always gets XCUITest capabilities.
            request = request.model_copy(update={"target_kind": target_kind})
        apk_path = Path(job.get("apk_path") or "")
        if not apk_path.is_file() and not request.appium_app:
            raise RuntimeError("Uploaded APK artifact is unavailable for runtime discovery")

        started = datetime.now(timezone.utc)
        perf = time.perf_counter()
        app_reference = request.appium_app or str(apk_path)
        browserstack_options: Dict[str, Any] | None = None
        device_farm_service = None
        device_farm_session = None
        checkpoint_message: Optional[str] = None
        transport = None
        local_session_interrupted = False
        try:
            if request.provider == "local_runner":
                if local_target is None:
                    raise LocalDeviceUnavailable("Select a paired Android runner and repository APK.")
                transport = await LocalAutopilotTransport.open(self.settings, local_target)
                appium_url = transport
                app_reference = ""
            elif request.provider == "browserstack":
                # Keep the upload/provider handshake inside the guarded
                # discovery path. A provider quota or credential failure is
                # an actionable blocked run, not an unhandled 500/network
                # error, and the UI can then tell the user how to proceed.
                app_reference = await self.prototype._browserstack_app_url(job_id, apk_path, analysis.sha256)
                appium_url = self.settings.BROWSERSTACK_HUB_URL
                browserstack_options = {
                    "userName": self.settings.BROWSERSTACK_USERNAME,
                    "accessKey": self.settings.BROWSERSTACK_ACCESS_KEY,
                    "projectName": self.settings.BROWSERSTACK_PROJECT_NAME,
                    "buildName": f"Autopilot Discovery {analysis.app_name or analysis.package_name or job['filename']}",
                    "sessionName": f"Safe Discovery {job_id[:8]}",
                    "debug": True,
                    "networkLogs": True,
                }
            elif request.provider == "devicefarm":
                device_farm_service, device_farm_session = await self.prototype._start_device_farm_session(
                    job_id,
                    request,
                    apk_path,
                    analysis.sha256,
                    session_name=f"QTXpert Discovery {job_id[:8]}",
                )
                appium_url = device_farm_session.appium_url
                app_reference = device_farm_session.app_arn
            else:
                # BrowserStack uses its own configured hub. Custom-Appium
                # validation must not run for that provider.
                appium_url = self.prototype.resolve_appium_url(request)
            payload = await asyncio.wait_for(
                asyncio.to_thread(
                    self._run_sync,
                    job_id,
                    appium_url,
                    app_reference,
                    request,
                    analysis.package_name,
                    analysis.main_activity,
                    browserstack_options,
                    self.settings.AUTOPILOT_APPIUM_INSTALL_TIMEOUT_SECONDS * 1000,
                    self.settings.AUTOPILOT_APPIUM_SERVER_LAUNCH_TIMEOUT_SECONDS * 1000,
                    self.settings.AUTOPILOT_APPIUM_ADB_EXEC_TIMEOUT_SECONDS * 1000,
                    input_values or {},
                    **({"previous_discovery": previous_discovery} if previous_discovery is not None else {}),
                    **({"known_screens": known_screens} if known_screens else {}),
                ),
                timeout=self.settings.AUTOPILOT_DISCOVERY_TIMEOUT_SECONDS,
            )
            checkpoint_stop = bool(payload.get("authentication_blocked")) or str(payload.get("stop_reason") or "").lower().startswith(
                (
                    "authentication", "sign-in", "credentials", "saved credentials",
                    "the observed sign-in", "the app rejected", "the app reports",
                    "the app reported", "otp checkpoint",
                )
            )
            target_ready = payload.get("target_ready")
            if (
                previous_discovery is not None
                and previous_discovery.job_id == job_id
                and previous_discovery.authenticated_surface_observed is True
                and request.continuation_token
                and request.continuation_token == previous_discovery.exploration_cursor
                and target_ready is True
                and not checkpoint_stop
                and not request.skip_sign_in
            ):
                # A continuation keeps the observed map and its verified
                # sign-in, even if it opens no new route on this pass.
                payload["authenticated_surface_observed"] = True
            interactive_surface_ready = payload.get("interactive_surface_ready")
            launch_wait_exhausted = interactive_surface_ready is False and target_ready is not False
            checkpoint_message = payload.get("checkpoint_message")
            if launch_wait_exhausted and not checkpoint_message:
                checkpoint_message = (
                    "The expected app was verified, but only a non-interactive launch or sparse screen appeared after bounded waits. "
                    "Check whether the UAT build finished starting or is waiting on an app/device setup step. "
                    "Resolve the startup state, then retry discovery. "
                    "No functional journeys were inferred."
                )
            provider_interruption = payload.get("provider_interruption")
            local_session_interrupted = request.provider == "local_runner" and bool(provider_interruption)
            navigation_interrupted = str(payload.get("stop_reason") or "").startswith(("Stopped ", "Discovery stopped "))
            status = (
                "blocked"
                if target_ready is False
                else "partial" if provider_interruption or checkpoint_stop or launch_wait_exhausted or navigation_interrupted
                else "completed" if payload["screens"]
                else "partial"
            )
            error = provider_interruption or (payload.get("target_identity_reason") if target_ready is False else None)
        except Exception as exc:
            # Device messages are written for the person, so show them as they are.
            reason = str(exc) if isinstance(exc, LocalDeviceUnavailable) else f"{type(exc).__name__}: {exc}"
            payload = {
                "screens": [], "transitions": [], "actions_attempted": 0,
                "stop_reason": "Discovery could not start or complete", "warnings": [],
                "target_ready": False,
                "interactive_surface_ready": False,
                "target_identity_reason": reason[:1200],
            }
            status = "blocked" if isinstance(exc, LocalDeviceUnavailable) or self.prototype._looks_like_connector_problem(exc) else "failed"
            error = payload["target_identity_reason"]
            local_session_interrupted = request.provider == "local_runner" and isinstance(exc, LocalDeviceUnavailable)
        finally:
            if transport is not None:
                await transport.close()
            await self.prototype._stop_device_farm_session(device_farm_service, device_farm_session)

        finished = datetime.now(timezone.utc)
        screens: list[DiscoveredScreen] = payload["screens"]
        controls = [control for screen in screens for control in screen.controls]
        bounded = str(payload.get("stop_reason") or "").lower()
        reached_budget = any(token in bounded for token in ("max_screens", "max_actions", "bounds reached", "discovery time budget"))
        can_continue = reached_budget
        if target_kind in {"android", "ios"}:
            remaining = int(payload.get("unvisited_edge_count") or 0)
            routes_ran_out = bool(payload.get("frontier_unreachable"))
            retryable_frontier = routes_ran_out and remaining > 0 and (
                previous_discovery is None
                or len(screens) > previous_discovery.screen_count
                or remaining < previous_discovery.unvisited_edge_count
            )
            can_continue = bool(
                not request.observe_only and screens and payload.get("target_ready") is True
                and (reached_budget or payload.get("provider_interruption") or retryable_frontier)
            )
            if (can_continue or routes_ran_out) and status == "completed":
                status = "partial"
        cursor = (
            hashlib.sha256(
                f"{job_id}|{finished.isoformat()}|{request.continuation_token or ''}".encode()
            ).hexdigest()[:32]
            if can_continue
            else None
        )
        transitions = payload["transitions"]
        verified_otp_fields = payload.get("verified_otp_fields") or []
        if previous_discovery is not None:
            unique_transitions = {}
            for edge in transitions:
                key = (
                    edge.from_screen_id, edge.to_screen_id, edge.action, edge.control_id,
                    tuple((branch.prompt_id, branch.choice_key) for branch in edge.prompt_path),
                )
                unique_transitions.setdefault(key, edge)
            transitions = list(unique_transitions.values())
        return AutopilotDiscoveryResult(
            job_id=job_id,
            status=status,
            target_kind=target_kind,
            target_url=job.get("target_url"),
            provider=request.provider,
            local_runner_id=request.local_runner_id,
            verified_otp_fields=verified_otp_fields,
            started_at=started.isoformat(),
            finished_at=finished.isoformat(),
            duration_seconds=round(time.perf_counter() - perf, 2),
            device_name=request.device_name,
            observe_only=request.observe_only,
            full_uat_exploration=bool(payload.get("full_uat_exploration")),
            screen_count=len(screens),
            control_count=len(controls),
            safe_control_count=sum(control.risk == "safe" for control in controls),
            blocked_control_count=sum(control.risk == "blocked" for control in controls),
            actions_attempted=int(payload["actions_attempted"]),
            stop_reason=str(payload["stop_reason"]),
            target_ready=payload.get("target_ready"),
            interactive_surface_ready=payload.get("interactive_surface_ready"),
            authenticated_surface_observed=payload.get("authenticated_surface_observed"),
            local_session_interrupted=local_session_interrupted,
            checkpoint_message=checkpoint_message,
            target_identity=payload.get("target_identity"),
            target_activity=payload.get("target_activity"),
            target_identity_reason=payload.get("target_identity_reason"),
            screens=screens,
            transitions=transitions,
            runtime_prompts=payload.get("runtime_prompts") or [],
            entry_prompt_path=payload.get("entry_prompt_path") or [],
            input_requests=[
                item for item in self.runtime_input_requests(screens)
                if item.key not in verified_otp_fields
            ],
            warnings=payload["warnings"],
            error=error,
            exploration_cursor=cursor,
            can_continue=can_continue,
            visited_screen_count=len(screens),
            unvisited_edge_count=int(payload.get("unvisited_edge_count", 0)),
        )

    def _run_sync(
        self,
        job_id: str,
        appium_url: str | LocalAutopilotTransport,
        app_reference: str,
        request: AutopilotDiscoveryRequest,
        package_hint: Optional[str],
        activity_hint: Optional[str],
        browserstack_options: Dict[str, Any] | None,
        install_timeout_ms: int,
        server_launch_timeout_ms: int,
        adb_exec_timeout_ms: int,
        input_values: Optional[Mapping[str, str]] = None,
        *,
        previous_discovery: Optional[AutopilotDiscoveryResult] = None,
        known_screens: Optional[list[DiscoveredScreen]] = None,
    ) -> Dict[str, Any]:
        from appium import webdriver
        from appium.webdriver.client_config import AppiumClientConfig
        from appium.webdriver.common.appiumby import AppiumBy

        is_ios = request.target_kind == "ios"
        is_device_farm = request.provider == "devicefarm"
        timeout_seconds = getattr(self.settings, "AUTOPILOT_DISCOVERY_TIMEOUT_SECONDS", None)
        # Leave time to close the driver and return the saved map before the
        # outer request timeout. The walker stops at an action boundary.
        crawl_deadline = (
            time.monotonic() + max(1, timeout_seconds - 30)
            if timeout_seconds else float("inf")
        )
        capabilities: Dict[str, Any] = {
            "platformName": "iOS" if is_ios else "Android",
            "appium:automationName": "XCUITest" if is_ios else "UiAutomator2",
            "appium:deviceName": request.device_name,
            "appium:noReset": request.no_reset or bool(
                request.provider == "local_runner" and previous_discovery
                and previous_discovery.target_ready is True
            ),
            "appium:newCommandTimeout": 180,
        }
        if request.provider == "local_runner" and not request.observe_only:
            # Retain the live app between crawl passes while the paired runner
            # releases its Appium connection for other project work.
            capabilities["appium:dontStopAppOnReset"] = True
        # AWS installs the APK when opening its remote-access session. Its
        # upload ARN is not a valid appium:app URL; retain the installed app.
        if not is_device_farm:
            capabilities["appium:app"] = app_reference
        if package_hint:
            # Supplying recovered manifest identity makes cloud launch
            # deterministic and gives target validation a stable expectation.
            capabilities["appium:appPackage"] = package_hint
        if activity_hint:
            capabilities["appium:appActivity"] = activity_hint
        if is_ios:
            capabilities.update(
                {
                    "appium:wdaLaunchTimeout": server_launch_timeout_ms,
                    "appium:wdaConnectionTimeout": adb_exec_timeout_ms,
                    "appium:useNewWDA": False,
                }
            )
        elif is_device_farm:
            # Discovery must observe permission dialogs as branch points.
            capabilities["appium:autoGrantPermissions"] = False
        else:
            capabilities.update(
                {
                    "appium:autoGrantPermissions": False,
                    "appium:androidInstallTimeout": install_timeout_ms,
                    "appium:uiautomator2ServerInstallTimeout": install_timeout_ms,
                    "appium:uiautomator2ServerLaunchTimeout": server_launch_timeout_ms,
                    "appium:adbExecTimeout": adb_exec_timeout_ms,
                    "appium:appWaitDuration": adb_exec_timeout_ms,
                }
            )
        if request.platform_version and not is_device_farm:
            capabilities["appium:platformVersion"] = request.platform_version
        if browserstack_options:
            capabilities["bstack:options"] = browserstack_options

        evidence_dir = self.prototype._job_dir(job_id) / "evidence" / "discovery"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        if is_ios:
            from appium.options.ios import XCUITestOptions

            options = XCUITestOptions().load_capabilities(capabilities)
        else:
            from appium.options.android import UiAutomator2Options

            options = UiAutomator2Options().load_capabilities(capabilities)
        local_connection = appium_url.connection() if isinstance(appium_url, LocalAutopilotTransport) else None
        client_config = AppiumClientConfig(remote_server_addr=appium_url) if local_connection is None else None
        # Bound each HTTP request so a stale Device Farm session cannot hold
        # the discovery worker indefinitely. This complements server-side
        # appium:newCommandTimeout.
        if client_config is not None:
            client_config.timeout = max(30, min(180, int(adb_exec_timeout_ms / 1000)))
        appium_started = time.monotonic()
        try:
            driver = webdriver.Remote(
                local_connection or appium_url,
                options=options,
                client_config=client_config,
            )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "autopilot_stage=appium_session_create outcome=error flow=discovery elapsed_ms=%s error_type=%s",
                max(0, round((time.monotonic() - appium_started) * 1000)),
                type(exc).__name__[:80],
            )
            raise
        logging.getLogger(__name__).info(
            "autopilot_stage=appium_session_create outcome=success flow=discovery elapsed_ms=%s",
            max(0, round((time.monotonic() - appium_started) * 1000)),
        )
        screens = [screen.model_copy(deep=True) for screen in previous_discovery.screens] if previous_discovery else []
        saved_screens = {screen.screen_id: screen for screen in screens}
        saved_transitions = previous_discovery.transitions if previous_discovery else []
        transitions = list(saved_transitions)
        seen_fingerprints = {screen.fingerprint: screen.screen_id for screen in screens}
        runtime_prompts = [prompt.model_copy(deep=True) for prompt in previous_discovery.runtime_prompts] if previous_discovery else []
        entry_prompt_path = list(previous_discovery.entry_prompt_path) if previous_discovery else []
        last_capture_prompt_path: list[RuntimePromptBranchRef] = []
        last_capture_auth_feedback: Optional[str] = None
        pending_prompt_outcomes: list[tuple[RuntimePromptObservation, str]] = []
        pending_prompt_links: list[tuple[RuntimePromptObservation, str]] = []
        visited_edges = set()
        renewed_backtracks: set[tuple[str, str]] = set()
        transaction_screen_ids: set[str] = set()
        scroll_rounds: dict[tuple[str, str], int] = {}
        unavailable_routes: set[tuple[str, str, str]] = set()
        for edge in saved_transitions:
            source = saved_screens.get(edge.from_screen_id)
            destination = saved_screens.get(edge.to_screen_id)
            if source is None or destination is None:
                continue
            if edge.action == "tap" and not (
                self._is_auth_entry_control(edge.control_label) and self._credential_controls(destination)
            ):
                visited_edges.add((source.screen_id, edge.control_id))
            if edge.action == "scroll":
                direction = "right" if edge.control_label.casefold() == "scroll right" else "down"
                scroll_rounds[(source.screen_id, direction)] = 3
            if edge.action in {"tap", "scroll"} and (
                source.screen_id in transaction_screen_ids
                or edge.action == "tap" and request.include_transaction_journeys
                and self._is_transaction_navigation_entry(edge.control_label)
            ):
                transaction_screen_ids.add(destination.screen_id)
        warnings: list[str] = []
        actions_attempted = 0
        verified_otp_fields = set(previous_discovery.verified_otp_fields) if previous_discovery else set()
        next_screen_number = 1 + max(
            (int(screen_id.removeprefix("screen-"))
             for screen_id in (*saved_screens, *(screen.screen_id for screen in known_screens or []))
             if screen_id.removeprefix("screen-").isdigit()),
            default=0,
        )
        screen_limit = len(saved_screens) + request.max_screens
        stop_reason = "Discovery bounds reached"
        frontier_unreachable = False
        launch_surface_incomplete = False
        authenticated_surface_observed = False
        explore_named_uat_controls = False
        target_ready: Optional[bool] = None
        target_identity: Optional[str] = None
        target_activity: Optional[str] = None
        target_identity_reason: Optional[str] = None
        recovered_auth_surfaces: set[tuple[str, str]] = set()

        def read_discovery_source() -> str:
            return safe_page_source(driver, detect_android_disconnect=request.provider in {"appium", "local_runner"} and not is_ios)

        def discard_startup_observations(keep: Optional[DiscoveredScreen] = None) -> None:
            screens[:] = list(saved_screens.values())
            if keep is not None and keep.screen_id not in saved_screens:
                screens.append(keep)
            seen_fingerprints.clear()
            seen_fingerprints.update({screen.fingerprint: screen.screen_id for screen in screens})

        def known_screen_id(
            package_name: Optional[str], activity_name: Optional[str], controls: list[DiscoveredControl],
        ) -> Optional[str]:
            """Give a screen of an earlier crawl its earlier id, so that its cases keep their ids too."""
            used = {screen.screen_id for screen in screens}
            scores = [
                (self._screen_similarity(known, package_name, activity_name, controls), known.screen_id)
                for known in known_screens or [] if known.screen_id not in used
            ]
            best = max(scores, key=lambda item: item[0], default=(0.0, None))
            return best[1] if best[0] >= 0.78 else None

        def scoped_controls(screen: DiscoveredScreen) -> list[DiscoveredControl]:
            if not request.scope_modules:
                return screen.controls
            return [control for control in screen.controls if scope_allows_navigation(
                request.scope_modules, control.semantic_label, inside=screen.in_requested_scope,
            )]

        def pending_controls(screen: DiscoveredScreen, visited: set[str]) -> list[DiscoveredControl]:
            # Sign-in submits belong to the authentication flow. A refreshed
            # button can have a different control ID once the keyboard closes.
            # Do not count that as unvisited navigation after handling login.
            if self._credential_controls(screen):
                submit = self._auth_submit_control(screen.controls, include_disabled=True)
                if submit:
                    visited = visited | {submit.control_id}
            return self._eligible_navigation_controls(
                scoped_controls(screen), visited,
                include_transaction_journeys=request.include_transaction_journeys,
                transaction_context=screen.screen_id in transaction_screen_ids,
                explore_named_uat_controls=explore_named_uat_controls,
            )

        def next_saved_hop(origin: DiscoveredScreen) -> Optional[DiscoveredTransition]:
            route_screens = {screen.screen_id: screen for screen in screens}
            routes = self._saved_navigation_routes(
                route_screens, transitions, verified_uat=explore_named_uat_controls,
                include_transaction_journeys=request.include_transaction_journeys,
            )
            visited_by_screen: dict[str, set[str]] = defaultdict(set)
            for screen_id, control_id in visited_edges:
                visited_by_screen[screen_id].add(control_id)
            queue: deque[tuple[str, Optional[DiscoveredTransition]]] = deque([(origin.screen_id, None)])
            seen = {origin.screen_id}
            while queue:
                screen_id, first_hop = queue.popleft()
                for edge in routes.get(screen_id, []):
                    key = (edge.from_screen_id, edge.control_id, edge.to_screen_id)
                    if key in unavailable_routes or edge.to_screen_id in seen:
                        continue
                    destination = route_screens[edge.to_screen_id]
                    hop = first_hop or edge
                    if pending_controls(destination, visited_by_screen[edge.to_screen_id]) or any(
                        scroll_rounds.get((edge.to_screen_id, direction), 0) < 3
                        for direction in self._scroll_directions(destination)
                    ):
                        return hop
                    seen.add(edge.to_screen_id)
                    queue.append((edge.to_screen_id, hop))
            return None

        def remaining_control_count() -> int:
            visited_by_screen: dict[str, set[str]] = defaultdict(set)
            for screen_id, control_id in visited_edges:
                visited_by_screen[screen_id].add(control_id)
            for transition in transitions:
                if transition.action == "tap":
                    visited_by_screen[transition.from_screen_id].add(transition.control_id)
            return sum(len(pending_controls(screen, visited_by_screen[screen.screen_id])) for screen in screens)

        def capture(
            *,
            persist_evidence: bool = True,
            require_target: bool = False,
            source_screen: Optional[DiscoveredScreen] = None,
            trigger_control: Optional[DiscoveredControl] = None,
            trigger_control_id: Optional[str] = None,
            check_auth_feedback: bool = False,
        ) -> tuple[DiscoveredScreen, bool]:
            nonlocal actions_attempted, last_capture_prompt_path, last_capture_auth_feedback, next_screen_number
            last_capture_prompt_path = []
            last_capture_auth_feedback = None
            first_prompt_in_capture = True
            attempted_prompt_choices: dict[str, set[str]] = defaultdict(set)
            prompt_source_screen_id = source_screen.screen_id if source_screen else None
            prompt_trigger_control_id = (
                trigger_control.control_id if trigger_control else trigger_control_id
            )
            page_source = read_discovery_source()
            observed_activity = safe_current_activity(driver) if not is_ios else None
            for _prompt_index in range(8):
                if check_auth_feedback and not last_capture_auth_feedback:
                    last_capture_auth_feedback = self._auth_feedback_code(page_source)
                prompt = self._runtime_prompt_observation(
                    driver,
                    page_source,
                    evidence_dir,
                    request.target_kind,
                    persist_evidence=persist_evidence,
                    observed_activity=observed_activity,
                )
                if prompt is None:
                    break
                # A prompt choice may change the activity before the next read.
                observed_activity = None
                if first_prompt_in_capture and (prompt_source_screen_id or prompt_trigger_control_id):
                    prompt = prompt.model_copy(update={
                        "source_screen_id": prompt_source_screen_id,
                        "trigger_control_id": prompt_trigger_control_id,
                    })
                initial_prompt_id = prompt.prompt_id
                existing_prompt_index = next(
                    (i for i, item in enumerate(runtime_prompts) if item.prompt_id == prompt.prompt_id),
                    None,
                )
                if existing_prompt_index is None:
                    runtime_prompts.append(prompt)
                else:
                    prompt = runtime_prompts[existing_prompt_index]
                    if first_prompt_in_capture and not prompt.source_screen_id and prompt_source_screen_id:
                        prompt.source_screen_id = prompt_source_screen_id
                        prompt.trigger_control_id = prompt_trigger_control_id
                first_prompt_in_capture = False
                if pending_prompt_links:
                    for source_prompt, choice_key in pending_prompt_links:
                        source_prompt.choices = [
                            choice.model_copy(update={"resulting_prompt_id": prompt.prompt_id})
                            if choice.key == choice_key and choice.outcome_status == "observed"
                            else choice
                            for choice in source_prompt.choices
                        ]
                    pending_prompt_links.clear()
                if request.observe_only:
                    break
                from_sign_in = self._confirms_sign_in(prompt, source_screen, trigger_control)
                allow_app_confirmation = from_sign_in or (
                    request.full_uat_exploration
                    and request.confirm_isolated_uat
                    and self.settings.full_uat_target_is_allowed(request.target_kind, target_identity, package_hint)
                    and (source_screen is None or source_screen.screen_id not in transaction_screen_ids)
                    and not self._is_optional_offer(prompt)
                )
                attempted = attempted_prompt_choices[prompt.prompt_id]
                remaining = [choice for choice in prompt.choices if choice.key not in attempted]
                selected_key, clicked = self._choose_system_prompt_branch(
                    driver,
                    remaining,
                    AppiumBy,
                    prompt_kind=prompt.kind,
                    allow_app_confirmation=allow_app_confirmation,
                )
                if selected_key:
                    attempted.add(selected_key)
                if selected_key and clicked:
                    actions_attempted += 1
                elif prompt.choices:
                    warnings.append(
                        f"Could not activate an observed choice for the {prompt.kind.replace('_', ' ')} prompt; "
                        "the prompt was retained for branch execution."
                    )
                try:
                    # Use Back only when no observed branch choice was available;
                    # recovery is not reported as an observed prompt outcome.
                    if not (selected_key and clicked):
                        driver.back()
                except Exception:
                    pass
                prompt_deadline = time.monotonic() + 8.0
                decline_returned_to_app = False
                same_prompt_visible = False
                followup_prompt_kind: Optional[str] = None
                while time.monotonic() < prompt_deadline:
                    page_source = read_discovery_source()
                    active_prompt_kind = self._runtime_prompt_kind(driver, page_source, request.target_kind)
                    same_prompt_visible = False
                    if active_prompt_kind:
                        active_prompt_id = self._runtime_prompt_fingerprint(
                            driver,
                            page_source,
                            request.target_kind,
                        )
                        same_prompt_visible = (
                            active_prompt_kind == prompt.kind and active_prompt_id == initial_prompt_id
                        )
                        if active_prompt_kind != prompt.kind or (
                            active_prompt_id and initial_prompt_id and active_prompt_id != initial_prompt_id
                        ):
                            followup_prompt_kind = active_prompt_kind
                            break
                    else:
                        decline_returned_to_app, _, _ = validate_target_surface(
                            driver,
                            expected_package=package_hint,
                            expected_activity=activity_hint,
                            page_source=page_source,
                        )
                        if decline_returned_to_app:
                            break
                    time.sleep(0.25)
                if selected_key:
                    advanced = clicked and bool(decline_returned_to_app or followup_prompt_kind)
                    prompt.choices = [
                        choice.model_copy(update={"outcome_status": "observed" if advanced else "unavailable"})
                        if choice.key == selected_key and (advanced or choice.outcome_status != "observed")
                        else choice
                        for choice in prompt.choices
                    ]
                    if clicked and decline_returned_to_app:
                        pending_prompt_outcomes.append((prompt, selected_key))
                        last_capture_prompt_path.append(
                            RuntimePromptBranchRef(prompt_id=prompt.prompt_id, choice_key=selected_key)
                        )
                    elif clicked and followup_prompt_kind:
                        pending_prompt_links.append((prompt, selected_key))
                        last_capture_prompt_path.append(
                            RuntimePromptBranchRef(prompt_id=prompt.prompt_id, choice_key=selected_key)
                        )
                if followup_prompt_kind:
                    # A different observed native prompt is a valid outcome of
                    # this branch. Capture it on the next loop iteration and
                    # continue through its own safe decline branch.
                    page_source = safe_page_source(driver)
                    prompt_source_screen_id = None
                    prompt_trigger_control_id = None
                    continue
                returned_to_app = decline_returned_to_app
                if clicked and same_prompt_visible and self._ordered_system_prompt_choices(
                    [choice for choice in remaining if choice.key not in attempted],
                    prompt.kind,
                    allow_app_confirmation,
                ):
                    warnings.append(
                        f"The {prompt.kind.replace('_', ' ')} prompt stayed open after a choice. "
                        "Discovery is trying another observed option."
                    )
                    continue
                if not returned_to_app:
                    # A native prompt can remain foreground after a choice.
                    # Dismiss only a recognized Android system prompt, then
                    # verify the uploaded app before resuming; recovery is not
                    # evidence of the selected branch's outcome.
                    prompt_kind = self._runtime_prompt_kind(
                        driver,
                        safe_page_source(driver),
                        request.target_kind,
                    )
                    if prompt_kind and str(request.target_kind or "").casefold() == "android":
                        try:
                            safe_navigate_back(driver, target_kind="android")
                        except Exception:
                            pass
                        else:
                            recovery_deadline = time.monotonic() + 5.0
                            while time.monotonic() < recovery_deadline:
                                recovery_source = safe_page_source(driver)
                                if self._runtime_prompt_kind(
                                    driver,
                                    recovery_source,
                                    request.target_kind,
                                ) is None:
                                    returned_to_app, _, _ = validate_target_surface(
                                        driver,
                                        expected_package=package_hint,
                                        expected_activity=activity_hint,
                                        page_source=recovery_source,
                                    )
                                    if returned_to_app:
                                        break
                                time.sleep(0.25)
                    if not returned_to_app:
                        try:
                            returned_to_app, _, _ = activate_verified_target_surface(
                                driver,
                                package_hint,
                                expected_activity=activity_hint,
                                timeout_seconds=10.0,
                                poll_interval=0.5,
                                page_source=safe_page_source(driver),
                            )
                        except Exception:
                            returned_to_app = False
                    if not returned_to_app:
                        warnings.append(
                            f"The {prompt.kind.replace('_', ' ')} prompt did not return to the uploaded app after safe recovery."
                        )
                        break
                page_source = safe_page_source(driver)
            controls = self._ensure_auth_input_semantics(self.parse_controls(page_source))
            if require_target:
                target_ok, reason, _ = validate_target_surface(
                    driver,
                    expected_package=package_hint,
                    expected_activity=activity_hint,
                    page_source=page_source,
                    control_labels=[control.semantic_label for control in controls],
                    observed_activity=observed_activity,
                )
                if (
                    not target_ok and not is_ios and package_hint
                    and "Google Play Services UI is active." in reason
                    and source_screen and trigger_control and self._credential_controls(source_screen)
                ):
                    recovery_key = (source_screen.screen_id, trigger_control.control_id)
                    if recovery_key not in recovered_auth_surfaces:
                        recovered_auth_surfaces.add(recovery_key)
                        restored, _, _ = activate_verified_target_surface(
                            driver, package_hint, timeout_seconds=5.0, page_source=page_source,
                        )
                        if restored:
                            page_source = read_discovery_source()
                            controls = self._ensure_auth_input_semantics(self.parse_controls(page_source))
                            target_ok, reason, _ = validate_target_surface(
                                driver, expected_package=package_hint, expected_activity=activity_hint,
                                page_source=page_source, control_labels=[control.semantic_label for control in controls],
                            )
                            if target_ok:
                                warnings.append("Autopilot restored the uploaded app after a Google Play Services interruption.")
                if not target_ok:
                    raise _UnexpectedTargetSurface(reason)
            if check_auth_feedback and not last_capture_auth_feedback:
                last_capture_auth_feedback = self._auth_feedback_code(page_source)
            identity = safe_app_identity(
                driver,
                page_source=page_source,
                package_hint=package_hint,
                activity_hint=activity_hint,
            )
            package_name = identity["package"]
            activity_name = identity["activity"]
            active_tabs = self._active_tab_labels(controls)
            heading = next((
                control.semantic_label for control in controls
                if not control.clickable and not control.input_capable and control.semantic_label
                and control.class_name in {"android.widget.TextView", "XCUIElementTypeStaticText"}
            ), "") if request.scope_modules and not active_tabs else ""
            heading_module = next((module for module in request.scope_modules if matches_module([module], heading)), None)
            failure = next((
                control.semantic_label for control in controls
                if not control.input_capable and _APP_ERROR.search(control.semantic_label)
            ), None)
            issue = f"The app showed an error: {self._without_personal_data(failure)[:240]}" if failure else None
            scoped_from_parent = bool(
                source_screen and source_screen.in_requested_scope and not active_tabs
                and (trigger_control is None or not is_transit(trigger_control.semantic_label))
            )
            fp = self.fingerprint(package_name, activity_name, controls)
            scoped_from_entry = bool(
                source_screen and trigger_control and fp != source_screen.fingerprint
                and matches_module(request.scope_modules, trigger_control.semantic_label)
            )
            in_scope = bool(request.scope_modules and (
                matches_module(request.scope_modules, *active_tabs) if active_tabs
                else bool(heading_module) or scoped_from_parent or scoped_from_entry
            ))
            duplicate_screen_id = seen_fingerprints.get(fp)
            tapped_tab = repeated_primary_tab_name(trigger_control.semantic_label) if (
                trigger_control is not None and source_screen is not None and fp != source_screen.fingerprint
            ) else None
            if duplicate_screen_id is None:
                near_duplicate = next(
                    (
                        existing
                        for existing in screens
                        # The tab that was tapped cannot lead to the page of another tab.
                        if not (tapped_tab and (existing_tabs := self._active_tab_labels(existing.controls)) and not any(
                            (repeated_primary_tab_name(label) or label) == tapped_tab for label in existing_tabs
                        ))
                        and self._screen_similarity(
                            existing,
                            package_name,
                            activity_name,
                            controls,
                            require_matching_viewport=bool(
                                trigger_control_id and trigger_control_id.startswith("__scroll__")
                            ),
                        ) >= 0.78
                    ),
                    None,
                )
                duplicate_screen_id = near_duplicate.screen_id if near_duplicate else None
            duplicate = duplicate_screen_id is not None
            opened_as = self._page_name_from(trigger_control) if not active_tabs and (
                source_screen is not None and fp != source_screen.fingerprint
            ) else None
            if opened_as and opened_as.endswith(("?", "\u061f")):
                # The answer to a question belongs to the page that lists it.
                opened_as = source_screen.page_label
            title = self._page_title(controls) if source_screen is not None and not is_ios else None
            if title:
                # A page's own title says more than the tile that opened it. Tabs in a page share one title.
                taken = any(item.page_label == title and item.fingerprint != fp for item in screens)
                opened_as = (
                    f"{title} \u00b7 {opened_as}" if taken and opened_as and opened_as.casefold() != title.casefold()
                    and not opened_as.startswith(title) else title
                )
            dialog = self._dialog_name(trigger_control, source_screen, controls) if (
                not opened_as and not active_tabs and not is_ios and source_screen is not None
                and fp != source_screen.fingerprint and (activity_name or "") == (source_screen.activity_name or "")
            ) else None
            screen_number = next_screen_number
            screen_id = duplicate_screen_id or known_screen_id(package_name, activity_name, controls) or f"screen-{screen_number:03d}"
            if duplicate:
                existing = next(screen for screen in screens if screen.screen_id == screen_id)
                existing.in_requested_scope = existing.in_requested_scope or in_scope
                if heading_module:
                    existing.page_label, existing.journey = heading, heading_module
                elif (
                    opened_as and tapped_tab and existing.screen_id != source_screen.screen_id
                    and not self._active_tab_labels(existing.controls)
                ):
                    existing.page_label = existing.journey = opened_as
                if issue and issue not in existing.observed_issues:
                    existing.observed_issues.append(issue)
                existing.observed_issues = list(dict.fromkeys([
                    *existing.observed_issues, *(item for control in controls for item in control.ui_issues),
                ]))
                # Keep one canonical replay root for a volatile-but-equivalent
                # state while retaining the union of safe controls observed on
                # both provider frames.
                self._merge_screen_controls(existing, controls)
                # The post-login capture is intentionally non-persistent to
                # avoid writing typed credentials into evidence. Once the
                # credentials have been submitted, persist the resulting
                # authenticated screen (and any later duplicate) with the
                # same redaction policy so journey cases have usable proof.
                if pending_prompt_outcomes:
                    for prompt, choice_key in pending_prompt_outcomes:
                        prompt.choices = [
                            choice.model_copy(update={"resulting_screen_id": screen_id})
                            if choice.key == choice_key and choice.outcome_status == "observed"
                            else choice
                            for choice in prompt.choices
                        ]
                    pending_prompt_outcomes.clear()
                if persist_evidence and not (
                    existing.screenshot_path or existing.page_source_path
                    or existing.screenshot_asset_id or existing.page_source_asset_id
                ):
                    screenshot_path = evidence_dir / f"{screen_id}.png"
                    source_path = evidence_dir / f"{screen_id}.xml"
                    try:
                        driver.get_screenshot_as_file(str(screenshot_path))
                    except Exception as exc:
                        warnings.append(f"Screenshot capture failed on {screen_id}: {type(exc).__name__}")
                    source_path.write_text(self._redact_page_source(page_source), encoding="utf-8")
                    existing.screenshot_path = str(screenshot_path) if screenshot_path.exists() else None
                    existing.page_source_path = str(source_path)
                return existing, True
            if screen_id == f"screen-{screen_number:03d}":
                next_screen_number += 1
            screenshot_path = evidence_dir / f"{screen_id}.png"
            source_path = evidence_dir / f"{screen_id}.xml"
            if persist_evidence:
                try:
                    driver.get_screenshot_as_file(str(screenshot_path))
                except Exception as exc:
                    warnings.append(f"Screenshot capture failed on {screen_id}: {type(exc).__name__}")
                source_path.write_text(self._redact_page_source(page_source), encoding="utf-8")
            screen = DiscoveredScreen(
                screen_id=screen_id,
                in_requested_scope=in_scope,
                observed_issues=list(dict.fromkeys([
                    *([issue] if issue else []), *(item for control in controls for item in control.ui_issues),
                ])),
                fingerprint=fp,
                package_name=package_name,
                activity_name=activity_name,
                journey=heading_module or opened_as or (source_screen.journey if dialog else None) or observed_journey_label(
                    DiscoveredScreen(
                        screen_id=screen_id,
                        fingerprint=fp,
                        package_name=package_name,
                        activity_name=activity_name,
                        controls=controls,
                    ),
                    screen_number,
                ),
                page_label=(heading if heading_module else None) or opened_as or dialog or observed_page_label(
                    DiscoveredScreen(
                        screen_id=screen_id,
                        fingerprint=fp,
                        package_name=package_name,
                        activity_name=activity_name,
                        controls=controls,
                    ),
                    screen_number,
                ),
                screenshot_path=str(screenshot_path) if persist_evidence and screenshot_path.exists() else None,
                page_source_path=str(source_path) if persist_evidence else None,
                controls=controls,
            )
            if request.scope_modules and not active_tabs:
                screen.in_requested_scope = in_scope or matches_module(
                    request.scope_modules, screen.page_label, screen.title, screen.journey,
                )
            screens.append(screen)
            record_discovered_screens(screens)
            seen_fingerprints[fp] = screen_id
            if pending_prompt_outcomes:
                for prompt, choice_key in pending_prompt_outcomes:
                    prompt.choices = [
                        choice.model_copy(update={"resulting_screen_id": screen_id})
                        if choice.key == choice_key and choice.outcome_status == "observed"
                        else choice
                        for choice in prompt.choices
                    ]
                pending_prompt_outcomes.clear()
            return screen, False

        try:
            # Appium sessions can report the launch/splash hierarchy before
            # the first real screen is ready. Settle it with a bounded retry
            # instead of treating the splash as the complete app map.
            initial_wait = max(1, min(5, int(getattr(self.settings, "AUTOPILOT_DISCOVERY_SETTLE_SECONDS", 15))))
            retry_wait = max(1, int(getattr(self.settings, "AUTOPILOT_DISCOVERY_SETTLE_SECONDS", 15)))
            retry_limit = max(0, int(getattr(self.settings, "AUTOPILOT_DISCOVERY_SETTLE_RETRIES", 6)))
            max_settle_seconds = initial_wait + retry_wait * retry_limit
            logging.getLogger(__name__).info(
                "autopilot_stage=app_launch_settle_config initial_wait_seconds=%s "
                "retry_wait_seconds=%s retry_limit=%s max_wait_seconds=%s",
                initial_wait,
                retry_wait,
                retry_limit,
                max_settle_seconds,
            )
            time.sleep(initial_wait)
            # Keep launch/splash surfaces in memory until target identity has
            # been checked. If the provider left Android Home foreground, it
            # must never be persisted as an InvestNation product screen.
            current, _ = capture(persist_evidence=False)
            entry_prompt_path = list(last_capture_prompt_path)
            retries = 0
            while self._looks_like_loading_screen(current) and retries < retry_limit:
                retries += 1
                time.sleep(retry_wait)
                candidate, duplicate = capture(persist_evidence=False)
                if last_capture_prompt_path:
                    entry_prompt_path = list(last_capture_prompt_path)
                current_score = sum(1 for item in current.controls if item.enabled and (item.clickable or item.input_capable))
                candidate_score = sum(1 for item in candidate.controls if item.enabled and (item.clickable or item.input_capable))
                if not duplicate or candidate_score >= current_score:
                    current = candidate
            if self._looks_like_loading_screen(current):
                launch_surface_incomplete = True
                warnings.append(
                    f"Initial app screen remained non-interactive after {retries} bounded settle attempt(s), with no safe entry point; "
                    "the launch state was retained as evidence and no controls were auto-clicked."
                )
                stop_reason = (
                    "App remained on a non-interactive launch screen or sparse surface after bounded settling; "
                    "no safe entry point was available, so login and workflows were not inferred."
                )
            elif not saved_screens and current is not screens[0]:
                # The replay root must be the settled app, not its splash.
                screens.remove(current)
                screens.insert(0, current)
            # A successful WebDriver handshake does not prove that the
            # uploaded application is foreground.  Validate the observed
            # package/surface before interpreting any controls as product UI.
            # This catches the exact degraded state where BrowserStack returns
            # only ``navigationBarBackground`` and prevents a false completed
            # discovery with zero functional journeys.
            target_ready, target_identity_reason, identity = validate_target_surface(
                driver,
                expected_package=package_hint,
                expected_activity=activity_hint,
                page_source=read_discovery_source(),
                control_labels=[control.semantic_label for control in current.controls],
            )
            target_identity = identity.get("package")
            target_activity = identity.get("activity")
            if not target_ready and package_hint:
                # A hosted Appium command may report that an activity launch
                # succeeded while leaving the launcher/system app foreground.
                # Try the observed activity and package activation in order,
                # verifying the actual UI package after each attempt.
                try:
                    discard_startup_observations()
                    retry_ready, retry_reason, retry_identity = activate_verified_target_surface(
                        driver,
                        package_hint,
                        expected_activity=activity_hint,
                        timeout_seconds=15.0,
                        poll_interval=0.5,
                        page_source=read_discovery_source(),
                    )
                    if retry_ready:
                        candidate, _ = capture(persist_evidence=False)
                        candidate_ready, candidate_reason, candidate_identity = validate_target_surface(
                            driver,
                            expected_package=package_hint,
                            expected_activity=activity_hint,
                            page_source=read_discovery_source(),
                            control_labels=[control.semantic_label for control in candidate.controls],
                        )
                        if candidate_ready:
                            current = candidate
                            target_ready = True
                            target_identity_reason = candidate_reason or retry_reason
                            target_identity = candidate_identity.get("package") or retry_identity.get("package")
                            target_activity = candidate_identity.get("activity") or retry_identity.get("activity")
                            if launch_surface_incomplete and not self._looks_like_loading_screen(candidate):
                                # Recovery reached an interactive, verified app
                                # screen. Do not leave the earlier splash/system
                                # surface flag gating the entire crawl.
                                launch_surface_incomplete = False
                                stop_reason = "Discovery bounds reached"
                                warnings = [
                                    warning for warning in warnings
                                    if not warning.startswith("Initial app screen remained non-interactive")
                                ]
                                warnings.append(
                                    "The verified app moved past its startup surface during recovery; discovery resumed."
                                )
                        else:
                            target_identity_reason = candidate_reason
                            discard_startup_observations()
                    else:
                        target_identity_reason = retry_reason
                        target_identity = retry_identity.get("package")
                        target_activity = retry_identity.get("activity")
                        discard_startup_observations()
                except AndroidDeviceDisconnected:
                    raise
                except Exception as exc:
                    discard_startup_observations()
                    warnings.append(
                        f"Explicit target activation retry was unavailable: {type(exc).__name__}"
                    )
            if not target_ready:
                warnings.append(target_identity_reason)
                return {
                    "screens": [],
                    "transitions": [],
                    "runtime_prompts": runtime_prompts,
                    "entry_prompt_path": entry_prompt_path,
                    "actions_attempted": actions_attempted,
                    "stop_reason": target_identity_reason,
                    "warnings": warnings,
                    "target_ready": False,
                    "interactive_surface_ready": False,
                    "target_identity": target_identity,
                    "target_activity": target_activity,
                    "target_identity_reason": target_identity_reason,
                }
            explore_named_uat_controls = (
                request.full_uat_exploration
                and request.confirm_isolated_uat
                and self.settings.full_uat_target_is_allowed(request.target_kind, target_identity, package_hint)
            )
            # Persist only the now-verified target root. This also upgrades an
            # identical in-memory candidate if the session needed activation.
            current, _ = capture(persist_evidence=True, require_target=True)
            if launch_surface_incomplete and not self._looks_like_loading_screen(current):
                # The final package-verified capture can observe controls that
                # appeared just after the last bounded settle sample. Recheck
                # that exact frame before returning the earlier splash result;
                # otherwise a slow Flutter start can leave a usable login or
                # dashboard surface stranded behind a stale partial status.
                launch_surface_incomplete = False
                stop_reason = "Discovery recovered from startup surface"
                warnings = [
                    warning for warning in warnings
                    if not warning.startswith("Initial app screen remained non-interactive")
                ]
                warnings.append(
                    "The verified app became interactive in the final startup capture; discovery resumed."
                )
                discard_startup_observations(current)
            connectivity_blocked = self._has_blocking_connectivity_dialog(current)
            if launch_surface_incomplete or connectivity_blocked:
                if connectivity_blocked:
                    stop_reason = "The app reported a connection error before it opened an interactive surface."
                    checkpoint_message = (
                        "The app reported a connection error. Check the test device's internet connection "
                        "and access to the app's UAT services, then retry discovery."
                    )
                else:
                    diagnostic = self._startup_surface_diagnostic(driver, package_hint)
                    if diagnostic:
                        warnings.append(diagnostic)
                        stop_reason = f"{stop_reason} {diagnostic}"
                    checkpoint_message = (
                        "The expected app was verified, but only a non-interactive launch or sparse screen appeared after bounded waits. "
                        "Check whether the UAT build finished starting or is waiting on an app/device setup step. "
                        "Resolve the startup state, then retry discovery. "
                        "No functional journeys were inferred."
                    )
                # Keep the launch-state diagnosis authoritative. A verified package with no readable controls is not a completed app crawl.
                return {
                    "screens": screens,
                    "transitions": [],
                    "runtime_prompts": runtime_prompts,
                    "entry_prompt_path": entry_prompt_path,
                    "actions_attempted": actions_attempted,
                    "stop_reason": stop_reason,
                    "warnings": warnings,
                    "authentication_blocked": False,
                    "target_ready": target_ready,
                    "interactive_surface_ready": False,
                    "checkpoint_message": checkpoint_message,
                    "target_identity": target_identity,
                    "target_activity": target_activity,
                    "target_identity_reason": target_identity_reason,
                }
            if request.observe_only:
                stop_reason = (
                    "Observe-only discovery captured an incomplete launch screen; no login or workflows were inferred"
                    if launch_surface_incomplete
                    else "Observe-only discovery captured the current screen"
                )
                return {
                    "screens": screens,
                    "transitions": transitions,
                    "runtime_prompts": runtime_prompts,
                    "entry_prompt_path": entry_prompt_path,
                    "actions_attempted": actions_attempted,
                    "stop_reason": stop_reason,
                    "warnings": warnings,
                    "target_ready": target_ready,
                    "interactive_surface_ready": not launch_surface_incomplete,
                    "target_identity": target_identity,
                    "target_activity": target_activity,
                    "target_identity_reason": target_identity_reason,
                }

            # Authentication is the first user checkpoint.  Never walk past a
            # login hierarchy or fabricate a credential; when the caller has
            # already supplied approved, decrypted values we fill them only in
            # the live session and suppress the immediate evidence snapshot.
            input_values = input_values or {}
            authentication_blocked = False
            successful_authentications = 0
            timeout_recovery_epochs: dict[str, int] = {}
            stack: list[DiscoveredScreen] = []
            unresolved_authentication: dict[str, str] = {}
            used_otp_fields: set[str] = set()
            auth_budget_reason = "Reached the discovery time budget while observing sign-in."
            auth_wait_reason = (
                "Sign-in did not reach a usable post-login screen after bounded settling; "
                "the authenticated journey remains incomplete."
            )
            auth_loading_warning = (
                "Sign-in was submitted, but the app remained on a generic loading/skeleton surface "
                "after bounded settling. No authenticated landing or tabs were verified."
            )
            pending_auth_landings: dict[str, tuple[DiscoveredControl, list[RuntimePromptBranchRef]]] = {}

            def process_authentication(
                screen: DiscoveredScreen,
            ) -> tuple[DiscoveredScreen, bool, Optional[str]]:
                nonlocal actions_attempted, authenticated_surface_observed, successful_authentications
                auth_rounds = 0
                password_step_followed = False
                question_answered = False
                # The question's path, while its form is being sent a second time.
                answered_path: list[RuntimePromptBranchRef] = []
                if (
                    screen is not None and not stop_requested() and not request.observe_only
                    and actions_attempted < request.max_actions and time.monotonic() < crawl_deadline
                    and self.supply_server_address(
                        driver, screen.controls, input_values, AppiumBy, "ios" if is_ios else "android",
                    )
                ):
                    actions_attempted += 1
                    screen, _ = capture(require_target=True)
                while screen is not None and not stop_requested():
                    credential_controls = self._credential_controls(screen)
                    if not credential_controls:
                        has_dismissal = any(
                            control.enabled and control.clickable
                            and self._normalize(control.semantic_label) in {"ok", "okay", "dismiss", "close"}
                            for control in screen.controls
                        )
                        if has_dismissal and self._auth_feedback_code(read_discovery_source()) == "credential_rejected":
                            reason = self._auth_feedback_reason("credential_rejected")
                            if reason not in screen.observed_issues:
                                screen.observed_issues.append(reason)
                            return screen, True, reason
                        return screen, False, None
                    if time.monotonic() >= crawl_deadline:
                        return screen, True, auth_budget_reason
                    otp_keys = {
                        self.runtime_input_key(screen.screen_id, item.control_id, item.input_kind or "credential")
                        for item in credential_controls if self._credential_hint(item) == "otp"
                    }
                    if otp_keys & used_otp_fields:
                        return screen, True, "OTP checkpoint detected. Request a new code for this challenge."
                    checkpoint_reason = self._authentication_checkpoint_reason(screen, input_values)
                    if checkpoint_reason:
                        return screen, True, checkpoint_reason
                    auth_rounds += 1
                    if auth_rounds > 6:
                        return screen, True, "Authentication exceeded six observed steps and needs review."
                    if actions_attempted >= request.max_actions:
                        return (
                            screen,
                            True,
                            f"Authentication values are ready, but max_actions={request.max_actions} was reached",
                        )
                    try:
                        entry_confirmations: list[bool] = []
                        for control in credential_controls:
                            value = self._credential_value(screen.screen_id, control, input_values)
                            if value is None:
                                continue
                            hint = self._credential_hint(control)
                            element = self._find_discovered_element(driver, control, AppiumBy)
                            confirmed = enter_observed_text(
                                driver, element, value,
                                target_kind="ios" if is_ios else "android",
                                verify_text=hint == "username",
                                # Secure Flutter fields cannot be read back.
                                # Target the observed element first: Android's
                                # generic keyboard extension may silently
                                # alter punctuation while still enabling Login.
                                prefer_element_entry=hint in {"password", "otp"},
                                verify_masked_length=hint == "password" and not is_ios,
                            )
                            if confirmed is not None:
                                entry_confirmations.append(confirmed)
                        if False in entry_confirmations:
                            return screen, True, (
                                "The device did not confirm delivery of the saved sign-in input. "
                                "No sign-in request was sent."
                            )
                        submit = self._refresh_auth_submit(driver, screen, package_hint, activity_hint)
                        if submit is None and not is_ios:
                            # Secure fields intentionally cannot be read back.
                            # If the observed submit remains disabled, retry
                            # only the same password field through ordinary
                            # element entry; this does not submit a login or
                            # expose its value in evidence/diagnostics.
                            password_control = next(
                                (item for item in credential_controls if self._credential_hint(item) == "password"),
                                None,
                            )
                            if password_control is not None:
                                password_value = self._credential_value(
                                    screen.screen_id, password_control, input_values,
                                )
                                if password_value is not None:
                                    password_element = self._find_discovered_element(
                                        driver, password_control, AppiumBy,
                                    )
                                    enter_observed_text(
                                        driver, password_element, password_value,
                                        target_kind="android", verify_text=False,
                                        # The element path did not enable the
                                        # observed submit. Retry the alternate
                                        # keyboard path exactly once, replacing
                                        # the same field rather than appending.
                                        prefer_element_entry=False,
                                    )
                                    submit = self._refresh_auth_submit(
                                        driver, screen, package_hint, activity_hint,
                                    )
                        if submit is None:
                            observed_submit = self._auth_submit_control(screen.controls, include_disabled=True)
                            submit_buttons = [
                                item for item in screen.controls
                                if item.class_name in {"android.widget.Button", "XCUIElementTypeButton"}
                                and self._normalize(item.semantic_label) in _AUTH_SUBMIT_TERMS
                            ]
                            warnings.append(
                                "Sign-in diagnostics: "
                                f"observed_fields={len(credential_controls)}, "
                                f"user_id_entry_confirmed={all(entry_confirmations) if entry_confirmations else 'unavailable'}, "
                                f"submit_buttons={len(submit_buttons)}, "
                                f"submit_enabled={sum(item.enabled for item in submit_buttons)}, "
                                f"submit_clickable={sum(item.clickable for item in submit_buttons)}. "
                                "No input values were recorded."
                            )
                            logging.getLogger(__name__).info("%s", warnings[-1])
                            return screen, True, (
                                "The observed sign-in button did not become enabled after entering the saved credentials. "
                                "Authentication was not submitted; review the app's sign-in field validation."
                                if observed_submit is not None and not observed_submit.enabled
                                else "Saved credentials were entered, but no enabled observed sign-in action was available."
                            )
                        if actions_attempted >= request.max_actions:
                            return (
                                screen,
                                True,
                                f"Authentication values are ready, but max_actions={request.max_actions} was reached",
                            )
                        submit_element = self._find_discovered_element(driver, submit, AppiumBy)
                        pre_submit_source = safe_page_source(driver)
                        if time.monotonic() >= crawl_deadline:
                            return screen, True, auth_budget_reason
                        used_otp_fields.update(otp_keys)
                        pre_submit_feedback = self._auth_feedback_code(pre_submit_source)
                        gesture_attempted = self._submit_observed_auth(
                            driver, submit, submit_element, request.target_kind, password_follow_up=password_step_followed,
                        )
                        actions_attempted += 1
                        transition_prompt_path: list[RuntimePromptBranchRef] = []
                        transient_loading_screen_ids: set[str] = set()
                        prior_hints = {self._credential_hint(item) for item in credential_controls}
                        password_stage = "password" in prior_hints
                        same_stage_screen_changed = False

                        def observed_auth_feedback(code: Optional[str], response: DiscoveredScreen) -> bool:
                            if (
                                code == "additional_verification" and response.screen_id != screen.screen_id
                                and any(self._credential_hint(item) == "otp" for item in self._credential_controls(response))
                            ):
                                return False
                            return bool(code and (
                                code != pre_submit_feedback
                                or code in {"credential_rejected", "account_locked", "service_unavailable"}
                            ))

                        def observe_sign_in_response() -> tuple[DiscoveredScreen, bool]:
                            nonlocal same_stage_screen_changed, transition_prompt_path
                            candidate, duplicate_candidate = screen, True
                            for observation in range(18 if password_stage else 8):
                                if time.monotonic() >= crawl_deadline:
                                    break
                                time.sleep(1.0 if observation else 1.5)
                                candidate, duplicate_candidate = capture(
                                    persist_evidence=False,
                                    require_target=True,
                                    source_screen=screen,
                                    trigger_control=submit,
                                    check_auth_feedback=True,
                                )
                                if last_capture_prompt_path:
                                    transition_prompt_path = list(last_capture_prompt_path)
                                if observed_auth_feedback(last_capture_auth_feedback, candidate):
                                    break
                                if self._looks_like_loading_screen(candidate):
                                    transient_loading_screen_ids.add(candidate.screen_id)
                                elif candidate.screen_id != screen.screen_id:
                                    next_hints = {
                                        self._credential_hint(item) for item in self._credential_controls(candidate)
                                    }
                                    if next_hints != prior_hints:
                                        break
                                    # A redraw alone does not identify the next step.
                                    same_stage_screen_changed = True
                                    if (
                                        not password_step_followed and prior_hints == {"password"}
                                        and self._is_distinct_password_step(screen, candidate)
                                    ):
                                        break
                            return candidate, duplicate_candidate

                        next_screen, duplicate = observe_sign_in_response()
                        # A validation message is often static text and does
                        # not change the actionable-control fingerprint. Never
                        # turn an explicit rejection into a second login tap.
                        out_of_time = time.monotonic() >= crawl_deadline
                        post_native_source = safe_page_source(driver) if not out_of_time else ""
                        feedback_code = (
                            last_capture_auth_feedback if observed_auth_feedback(last_capture_auth_feedback, next_screen)
                            else self._auth_feedback_code(post_native_source)
                        )
                        if feedback_code and observed_auth_feedback(feedback_code, next_screen):
                            warnings.append(f"Sign-in feedback category: {feedback_code}. No credential values were recorded.")
                            return screen, True, self._auth_feedback_reason(feedback_code)
                        same_form = next_screen.screen_id == screen.screen_id
                        # Flutter/Android can ignore WebDriver's native click
                        # even when the semantic button advertises clickable.
                        # Retry once if the same actionable form remains after
                        # the bounded wait. Unrelated hierarchy changes such as
                        # rotating promotional copy do not identify a new form.
                        username_stage = "username" in prior_hints
                        current_submit = self._auth_submit_control(next_screen.controls) if same_form else None
                        if (
                            same_form and not same_stage_screen_changed
                            and not gesture_attempted
                            and not out_of_time
                            and not otp_keys and (username_stage or password_stage)
                            and not feedback_code
                            # A question from the app proves that Login was sent.
                            and not transition_prompt_path and not question_answered
                            and not self._runtime_prompt_kind(driver, post_native_source, request.target_kind)
                            and submit.enabled and not is_ios
                            and current_submit is not None
                            and current_submit.control_id == submit.control_id
                            and current_submit.enabled
                            and actions_attempted < request.max_actions
                        ):
                            try:
                                refreshed_element = self._find_discovered_element(driver, current_submit, AppiumBy)
                                if not getattr(refreshed_element, "id", None):
                                    raise LookupError("No observed element identifier for gesture")
                                gesture_attempted = True
                                driver.execute_script("mobile: clickGesture", {"elementId": refreshed_element.id})
                                actions_attempted += 1
                                next_screen, duplicate = observe_sign_in_response()
                                feedback_code = last_capture_auth_feedback
                                if feedback_code and observed_auth_feedback(feedback_code, next_screen):
                                    warnings.append(
                                        f"Sign-in feedback category: {feedback_code}. No credential values were recorded."
                                    )
                                    return screen, True, self._auth_feedback_reason(feedback_code)
                            except Exception as gesture_error:
                                warnings.append(
                                    "Observed sign-in gesture was unavailable: "
                                    f"{type(gesture_error).__name__}. No credential values were recorded."
                                )
                        # After the rapid poll, reuse the app-launch settle
                        # budget for slow authenticated shells. This covers
                        # apps that replace the login form with a generic
                        # ImageView/HorizontalScrollView skeleton first.
                        if self._looks_like_loading_screen(next_screen):
                            for _settle_retry in range(retry_limit):
                                if time.monotonic() >= crawl_deadline:
                                    break
                                time.sleep(retry_wait)
                                candidate, candidate_duplicate = capture(
                                    persist_evidence=False,
                                    require_target=True,
                                    source_screen=screen,
                                    trigger_control=submit,
                                )
                                if last_capture_prompt_path:
                                    transition_prompt_path = list(last_capture_prompt_path)
                                next_screen = candidate
                                duplicate = candidate_duplicate
                                if self._looks_like_loading_screen(candidate):
                                    transient_loading_screen_ids.add(candidate.screen_id)
                                    continue
                                break
                            out_of_time = time.monotonic() >= crawl_deadline
                            if not out_of_time:
                                post_native_source = safe_page_source(driver)
                            feedback_code = self._auth_feedback_code(post_native_source) if not out_of_time else None
                            if feedback_code and observed_auth_feedback(feedback_code, next_screen):
                                warnings.append(
                                    f"Sign-in feedback category: {feedback_code}. No credential values were recorded."
                                )
                                return screen, True, self._auth_feedback_reason(feedback_code)
                        out_of_time = time.monotonic() >= crawl_deadline
                        if self._looks_like_loading_screen(next_screen):
                            # Exclude placeholders from the product map and
                            # generated functional cases while retaining the
                            # observed failure in the discovery warnings.
                            transient_loading_screen_ids.add(next_screen.screen_id)
                            for transient_id in transient_loading_screen_ids:
                                if transient_id in saved_screens:
                                    continue
                                transient_screen = next(
                                    (item for item in screens if item.screen_id == transient_id),
                                    None,
                                )
                                if transient_screen is not None and self._looks_like_loading_screen(transient_screen):
                                    screens.remove(transient_screen)
                                    if seen_fingerprints.get(transient_screen.fingerprint) == transient_id:
                                        seen_fingerprints.pop(transient_screen.fingerprint, None)
                            warnings.append(auth_loading_warning)
                            if password_stage and not otp_keys and not out_of_time:
                                pending_auth_landings[screen.screen_id] = (submit, transition_prompt_path)
                            return screen, True, auth_budget_reason if out_of_time else auth_wait_reason
                        if same_stage_screen_changed and prior_hints == {
                            self._credential_hint(item) for item in self._credential_controls(next_screen)
                        }:
                            if (
                                password_step_followed or prior_hints != {"password"}
                                or not self._is_distinct_password_step(screen, next_screen)
                            ):
                                warnings.append(
                                    "Sign-in UI changed but still requested the same credential stage. "
                                    "No credential values or page text were recorded."
                                )
                                return screen, True, (
                                    "The app changed its sign-in display but still requests the same credentials. "
                                    "Review the app's visible validation or service response before retrying."
                                )
                            password_step_followed = True
                            logging.getLogger(__name__).info("autopilot_auth_continuation stage=password")
                        next_has_sensitive_inputs = bool(self._credential_controls(next_screen))
                        question = self._asked_question(runtime_prompts, transition_prompt_path)
                        sent_before = question_answered
                        question_answered = question_answered or question is not None
                        if question is not None and next_screen.screen_id == screen.screen_id and not out_of_time:
                            self._save_form_after_question(
                                driver, screen, credential_controls, question, evidence_dir, warnings, AppiumBy,
                            )
                            if (
                                not sent_before and not otp_keys
                                and self._agreed(question, transition_prompt_path)
                                and not self._auth_feedback_code(safe_page_source(driver))
                                and actions_attempted < request.max_actions
                            ):
                                # Agreeing can end the other session and leave this
                                # form open. Sign in once more, and never a third time.
                                answered_path = transition_prompt_path
                                logging.getLogger(__name__).info("autopilot_auth_continuation stage=question_answered")
                                continue
                        transition_prompt_path = transition_prompt_path or answered_path
                        answered_path = []
                        evidence_interruption = None
                        if not duplicate and not next_has_sensitive_inputs:
                            try:
                                next_screen, _ = capture(
                                    persist_evidence=True,
                                    require_target=True,
                                    source_screen=screen,
                                    trigger_control=submit,
                                )
                                if last_capture_prompt_path:
                                    transition_prompt_path = list(last_capture_prompt_path)
                            except _UnexpectedTargetSurface as exc:
                                # The first verified target observation still
                                # proves the landing. Retain it and report the
                                # foreground interruption separately.
                                evidence_interruption = str(exc)
                        for transient_id in transient_loading_screen_ids:
                            if transient_id == next_screen.screen_id or transient_id in saved_screens:
                                continue
                            transient_screen = next(
                                (item for item in screens if item.screen_id == transient_id),
                                None,
                            )
                            if transient_screen is not None and self._looks_like_loading_screen(transient_screen):
                                screens.remove(transient_screen)
                                if seen_fingerprints.get(transient_screen.fingerprint) == transient_id:
                                    seen_fingerprints.pop(transient_screen.fingerprint, None)
                        transitions.append(
                            DiscoveredTransition(
                                from_screen_id=screen.screen_id,
                                to_screen_id=next_screen.screen_id,
                                control_id=submit.control_id,
                                control_label=submit.semantic_label,
                                duplicate_state=duplicate,
                                prompt_path=transition_prompt_path,
                            )
                        )
                        if self._is_session_timeout(next_screen):
                            return next_screen, True, "The app expired the session immediately after sign-in."
                        same_form = next_screen.screen_id == screen.screen_id
                        if not same_form and not next_has_sensitive_inputs and not self._looks_like_loading_screen(next_screen):
                            verified_otp_fields.update(otp_keys)
                            authenticated_surface_observed = True
                            successful_authentications += 1
                            logging.getLogger(__name__).info("autopilot_auth_result outcome=authenticated")
                        if evidence_interruption:
                            return next_screen, True, f"Sign-in reached the app, then its foreground was interrupted: {evidence_interruption}"
                        back_at_sign_in = (
                            sent_before and password_stage and next_has_sensitive_inputs
                            and "otp" not in {self._credential_hint(item) for item in self._credential_controls(next_screen)}
                        )
                        if same_form or back_at_sign_in:
                            if out_of_time:
                                return screen, True, auth_budget_reason
                            final_source = safe_page_source(driver)
                            feedback_code = self._auth_feedback_code(final_source)
                            if feedback_code and observed_auth_feedback(feedback_code, screen):
                                warnings.append(f"Sign-in feedback category: {feedback_code}. No credential values were recorded.")
                                return screen, True, self._auth_feedback_reason(feedback_code)
                            warnings.append(
                                "Sign-in interaction diagnostics: "
                                f"stage={'password' if password_stage else 'username'}, "
                                f"semantic_clickable={submit.clickable}, "
                                f"native_source_changed={post_native_source != pre_submit_source}, "
                                f"gesture_attempted={gesture_attempted}, "
                                f"final_source_changed={final_source != pre_submit_source}. "
                                "No credential values or page text were recorded."
                            )
                            logging.getLogger(__name__).info("%s", warnings[-1])
                            question = self._asked_question(runtime_prompts, transition_prompt_path)
                            if question is not None:
                                answers = ", ".join(
                                    choice.label for choice in question.choices for step in transition_prompt_path
                                    if step.prompt_id == question.prompt_id and step.choice_key == choice.key
                                )
                                return screen, True, (
                                    f"After Login the app asked: \"{question.message or question.title}\". "
                                    f"Autopilot answered {answers or 'it'}, and the app returned to its sign-in form"
                                    f"{', also after a second sign-in' if sent_before else ''}. "
                                    "Check this account in the app before retrying."
                                )
                            return (
                                screen,
                                True,
                                "The observed sign-in form stayed unchanged after bounded submission, with no recognized validation message. "
                                "Whether the cause is the input, app service, or device interaction remains unverified.",
                            )
                        screen = next_screen
                    except AndroidDeviceDisconnected:
                        raise
                    except _UnexpectedTargetSurface as exc:
                        return (
                            screen,
                            True,
                            f"Sign-in left the uploaded app surface and was stopped safely: {exc}",
                        )
                    except Exception as exc:
                        warnings.append(
                            f"Could not safely submit the approved sign-in form: {type(exc).__name__}"
                        )
                        return (
                            screen,
                            True,
                            "Authentication could not be completed safely; review the sign-in checkpoint",
                        )
                return screen, False, None

            def recover_from_authentication_checkpoint(
                screen: DiscoveredScreen,
                blocked: bool,
                reason: Optional[str],
            ) -> tuple[DiscoveredScreen, bool, Optional[str], bool]:
                """Return from an unresolved authentication branch to a known parent."""
                nonlocal authenticated_surface_observed, successful_authentications, stop_reason
                reason_text = str(reason or "").casefold()
                otp_checkpoint = reason_text.startswith("otp checkpoint")
                if not blocked or not reason:
                    return screen, blocked, reason, False
                if reason == auth_budget_reason:
                    return screen, blocked, reason, False
                unresolved_authentication[screen.screen_id] = reason
                pending_landing = pending_auth_landings.pop(screen.screen_id, None)
                for control in self._credential_controls(screen):
                    if self._credential_hint(control) == "otp":
                        verified_otp_fields.discard(self.runtime_input_key(
                            screen.screen_id, control.control_id, control.input_kind or "credential",
                        ))
                # Missing sign-in values are asked for first. A sign-in that was
                # sent and failed must not hold back what needs no account.
                sign_in_failed = "max_actions=" not in reason_text and not reason_text.startswith((
                    "authentication checkpoint", "otp checkpoint",
                ))
                if sign_in_failed and self._leave_failed_sign_in(screen, visited_edges):
                    warnings.append("Sign-in did not finish. Discovery continued with the part of the app that needs no sign-in.")
                    return screen, False, reason, True
                if (not stack and pending_landing is None) or "max_actions=" in reason_text:
                    return screen, blocked, reason, False
                if reason_text.startswith("authentication checkpoint") and not any(
                    pending_controls(
                        ancestor, {control_id for screen_id, control_id in visited_edges if screen_id == ancestor.screen_id},
                    )
                    for ancestor in stack
                ):
                    return screen, blocked, reason, False
                ancestor_ids = [item.screen_id for item in stack]
                for attempt in range(min(6, max(1, len(screens) + 1))):
                    if stop_requested() or time.monotonic() >= crawl_deadline:
                        break
                    try:
                        # A submitted password can finish rendering while
                        # discovery is preparing to go back to a parent.
                        if attempt or pending_landing is None:
                            safe_navigate_back(driver, target_kind=request.target_kind)
                        time.sleep(0.6)
                        recovered, duplicate = capture(persist_evidence=False, require_target=True)
                    except AndroidDeviceDisconnected:
                        raise
                    except Exception as exc:
                        warnings.append(
                            f"Authentication branch recovery could not return to an observed app screen: {type(exc).__name__}."
                        )
                        break
                    if pending_landing is not None and self._looks_like_loading_screen(recovered):
                        if not duplicate and recovered.screen_id not in saved_screens:
                            screens.remove(recovered)
                            seen_fingerprints.pop(recovered.fingerprint, None)
                            record_discovered_screens(screens)
                        continue
                    if (
                        pending_landing is not None and recovered.screen_id not in ancestor_ids
                        and recovered.screen_id != screen.screen_id
                        and not self._credential_controls(recovered)
                        and not self._is_session_timeout(recovered)
                        and self._has_signed_in_account_evidence(recovered)
                    ):
                        submit, prompt_path = pending_landing
                        try:
                            capture(
                                persist_evidence=True, require_target=True, source_screen=screen, trigger_control=submit,
                            )
                        except _UnexpectedTargetSurface:
                            warnings.append("The authenticated landing was observed before the app lost focus.")
                        transitions.append(DiscoveredTransition(
                            from_screen_id=screen.screen_id, to_screen_id=recovered.screen_id,
                            control_id=submit.control_id, control_label=submit.semantic_label,
                            duplicate_state=duplicate, prompt_path=prompt_path,
                        ))
                        unresolved_authentication.pop(screen.screen_id, None)
                        warnings.remove(auth_loading_warning)
                        authenticated_surface_observed = True
                        successful_authentications += 1
                        if stop_reason == reason:
                            stop_reason = "Discovery bounds reached"
                        logging.getLogger(__name__).info("autopilot_auth_result outcome=authenticated_after_settling")
                        return recovered, False, None, True
                    if recovered.screen_id in ancestor_ids:
                        ancestor_index = ancestor_ids.index(recovered.screen_id)
                        stack[:] = stack[:ancestor_index]
                        if otp_checkpoint:
                            warnings.append(
                                "The observed sign-in path requested an OTP. That branch remains incomplete; "
                                "discovery returned to an observed parent screen and continued other app journeys."
                            )
                        else:
                            warnings.append(
                                "A sign-in branch needs input or review. Discovery returned to an observed parent "
                                "and continued other safe journeys."
                            )
                        return recovered, False, reason, True
                # Back can close the app from its sign-in form. Open it again and
                # carry on from the public screen it starts on.
                if (
                    package_hint and not is_ios and pending_landing is None
                    and not stop_requested() and time.monotonic() < crawl_deadline
                ):
                    try:
                        reopened, _, _ = activate_verified_target_surface(
                            driver, package_hint, expected_activity=activity_hint,
                            force_launch=True, preserve_known_system_prompt=True,
                        )
                        if reopened:
                            recovered, _ = capture(persist_evidence=False, require_target=True)
                            settle_deadline = min(crawl_deadline, time.monotonic() + 12)
                            while self._looks_like_loading_screen(recovered) and time.monotonic() < settle_deadline:
                                time.sleep(0.8)
                                recovered, _ = capture(persist_evidence=False, require_target=True)
                            if recovered.screen_id in ancestor_ids:
                                stack[:] = stack[:ancestor_ids.index(recovered.screen_id)]
                                warnings.append(
                                    "A sign-in branch needs input or review. Discovery reopened the app "
                                    "and continued other safe journeys."
                                )
                                return recovered, False, reason, True
                    except AndroidDeviceDisconnected:
                        raise
                    except Exception as exc:
                        warnings.append(f"Could not reopen the uploaded app after sign-in: {type(exc).__name__}.")
                warnings.append(
                    "The authentication branch was not retried because no previously observed parent screen could be restored."
                )
                return screen, True, reason, False

            current, authentication_blocked, authentication_reason = process_authentication(current)
            current, authentication_blocked, authentication_reason, _ = recover_from_authentication_checkpoint(
                current, authentication_blocked, authentication_reason,
            )
            if authentication_reason:
                stop_reason = authentication_reason

            frontier_restart_attempted = False
            # A bounded depth-first traversal explores sibling navigation controls
            # instead of following one path and stopping at the first leaf. Every
            # edge is attempted at most once per observed screen; all backtracking
            # is reversible and destructive controls remain excluded by risk.
            if not authentication_blocked and current is not None and not launch_surface_incomplete:
                while (
                    len(screens) < screen_limit and actions_attempted < request.max_actions
                    and time.monotonic() < crawl_deadline and not stop_requested()
                ):
                    visited_for_screen = {
                        control_id for screen_id, control_id in visited_edges if screen_id == current.screen_id
                    }
                    expired_session = self._is_session_timeout(current)
                    if expired_session and successful_authentications > timeout_recovery_epochs.get(current.screen_id, 0):
                        # A new successful session makes the same observed Login
                        # entry usable again when that session subsequently expires.
                        visited_for_screen.difference_update(
                            control.control_id for control in current.controls
                            if self._is_auth_entry_control(control.semantic_label)
                        )
                    control = self._select_safe_control(
                        scoped_controls(current),
                        visited_for_screen,
                        include_transaction_journeys=request.include_transaction_journeys,
                        transaction_context=current.screen_id in transaction_screen_ids,
                        explore_named_uat_controls=explore_named_uat_controls,
                        observed_tabs={label for screen in screens for label in self._active_tab_labels(screen.controls)},
                        previously_visited_controls={control_id for _, control_id in visited_edges},
                    )
                    if control is None:
                        # A large portion of mobile navigation is hidden below
                        # the first viewport. Give each observed screen a
                        # bounded opportunity to reveal additional controls
                        # before backtracking to its parent. The scroll itself
                        # is recorded in the graph so generated cases replay
                        # the same route.
                        direction = next(
                            (
                                candidate
                                for candidate in self._scroll_directions(current)
                                if scroll_rounds.get((current.screen_id, candidate), 0) < 3
                            ),
                            None,
                        )
                        if direction is not None and actions_attempted < request.max_actions:
                            round_key = (current.screen_id, direction)
                            rounds = scroll_rounds.get(round_key, 0)
                            can_scroll_more = self._scroll_forward(driver, direction=direction, controls=current.controls)
                            if can_scroll_more is None:
                                scroll_rounds[round_key] = 3
                                continue
                            scroll_rounds[round_key] = rounds + 1 if can_scroll_more else 3
                            actions_attempted += 1
                            try:
                                next_screen, duplicate = capture(
                                    require_target=True,
                                    source_screen=current,
                                    trigger_control_id=f"__scroll__{direction}__{rounds + 1}",
                                )
                            except _UnexpectedTargetSurface as exc:
                                warnings.append(
                                    f"Stopped before counting a screen outside the uploaded app after scrolling: {exc}"
                                )
                                stop_reason = "Discovery stopped at the uploaded-app boundary."
                                break
                            if current.screen_id in transaction_screen_ids:
                                transaction_screen_ids.add(next_screen.screen_id)
                            transitions.append(
                                DiscoveredTransition(
                                    from_screen_id=current.screen_id,
                                    to_screen_id=next_screen.screen_id,
                                    control_id=f"__scroll__{direction}__{rounds + 1}",
                                    control_label=f"Scroll {direction}",
                                    action="scroll",
                                    duplicate_state=duplicate,
                                    prompt_path=list(last_capture_prompt_path),
                                )
                            )
                            if not can_scroll_more:
                                scroll_rounds[(next_screen.screen_id, direction)] = 3
                            current = next_screen
                            continue
                        if not stack:
                            saved_hop = next_saved_hop(current) if not is_ios else None
                            if saved_hop is None:
                                unvisited = remaining_control_count()
                                terminator = getattr(driver, "terminate_app", None)
                                if (
                                    unvisited and package_hint and not is_ios
                                    and request.provider in {"appium", "local_runner"}
                                    and not frontier_restart_attempted and callable(terminator)
                                    and not self._active_tab_labels(current.controls)
                                    and not self._credential_controls(current) and not expired_session
                                    and self._auth_feedback_code(read_discovery_source()) == "service_unavailable"
                                ):
                                    # A service-error leaf can swallow Back. Restart the same
                                    # app once, keeping the map, visited edges and app data.
                                    frontier_restart_attempted = True
                                    actions_attempted += 1
                                    try:
                                        terminator(package_hint)
                                        time.sleep(0.5)
                                        reopened, reason, _ = activate_verified_target_surface(
                                            driver, package_hint, expected_activity=activity_hint,
                                            force_launch=True, preserve_known_system_prompt=True,
                                        )
                                        if not reopened:
                                            raise _UnexpectedTargetSurface(reason)
                                        recovered, _ = capture(persist_evidence=False, require_target=True)
                                        settle_deadline = min(crawl_deadline, time.monotonic() + 12)
                                        while self._looks_like_loading_screen(recovered) and time.monotonic() < settle_deadline:
                                            time.sleep(0.8)
                                            recovered, _ = capture(persist_evidence=False, require_target=True)
                                        if self._looks_like_loading_screen(recovered) or recovered.screen_id == current.screen_id:
                                            raise _UnexpectedTargetSurface("No interactive recovery screen was observed.")
                                        recovered, _ = capture(require_target=True)
                                    except AndroidDeviceDisconnected:
                                        raise
                                    except Exception as exc:
                                        warnings.append(f"Could not reopen the uploaded app after its service error ({type(exc).__name__}).")
                                    else:
                                        warnings.append("Reopened the uploaded app after its service error and resumed discovery.")
                                        current, authentication_blocked, authentication_reason = process_authentication(recovered)
                                        if authentication_blocked:
                                            stop_reason = authentication_reason or "Stopped at the authentication checkpoint after reopening the app."
                                            break
                                        continue
                                if not is_ios and unvisited:
                                    frontier_unreachable = True
                                    stop_reason = f"Discovery stopped with {unvisited} controls beyond the routes it could reopen."
                                else:
                                    stop_reason = "No additional safe navigation controls were available"
                                break
                            route_key = (saved_hop.from_screen_id, saved_hop.control_id, saved_hop.to_screen_id)
                            actions_before_replay = actions_attempted
                            try:
                                route_control = None
                                if saved_hop.action == "tap":
                                    route_control = next(item for item in current.controls if item.control_id == saved_hop.control_id)
                                    if not self._can_reopen_observed_control(
                                        route_control, verified_uat=explore_named_uat_controls,
                                        include_transaction_journeys=request.include_transaction_journeys,
                                    ):
                                        raise LookupError("The observed route control is unavailable.")
                                    route_element = self._find_discovered_element(driver, route_control, AppiumBy)
                                    actions_attempted += 1
                                    route_element.click()
                                    if self._is_observed_tab_label(route_control.semantic_label) and self._active_tab_labels(current.controls):
                                        self._wait_for_tab_selection(driver, route_control.semantic_label)
                                    else:
                                        time.sleep(1.2)
                                elif saved_hop.action == "scroll":
                                    direction = "right" if saved_hop.control_label.casefold() == "scroll right" else "down"
                                    actions_attempted += 1
                                    if self._scroll_forward(driver, direction=direction, controls=current.controls) is None:
                                        raise LookupError("The recorded scroll gesture is unavailable.")
                                else:
                                    actions_attempted += 1
                                    safe_navigate_back(driver, target_kind=request.target_kind)
                                    time.sleep(0.8)
                                reached, duplicate = capture(
                                    require_target=True,
                                    source_screen=current,
                                    trigger_control=route_control,
                                    trigger_control_id=saved_hop.control_id,
                                )
                            except AndroidDeviceDisconnected:
                                raise
                            except _UnexpectedTargetSurface:
                                stop_reason = "Discovery stopped because replaying a recorded route left the uploaded app."
                                break
                            except Exception as exc:
                                unavailable_routes.add(route_key)
                                warnings.append(f"Could not reopen a recorded route ({type(exc).__name__}).")
                                if actions_attempted > actions_before_replay:
                                    stop_reason = "Discovery stopped because the next app screen could not be verified after navigation."
                                    break
                                continue
                            if reached.screen_id != saved_hop.to_screen_id or last_capture_prompt_path:
                                unavailable_routes.add(route_key)
                                transitions.append(saved_hop.model_copy(update={
                                    "to_screen_id": reached.screen_id,
                                    "duplicate_state": duplicate,
                                    "prompt_path": list(last_capture_prompt_path),
                                }))
                            current, authentication_blocked, authentication_reason = process_authentication(reached)
                            if authentication_blocked:
                                stop_reason = authentication_reason or "Stopped at an authentication checkpoint on a recorded route."
                                break
                            continue
                        parent = stack.pop()
                        try:
                            safe_navigate_back(driver, target_kind=request.target_kind)
                            time.sleep(0.8)
                            recovered, recovered_duplicate = capture(
                                persist_evidence=False,
                                require_target=True,
                            )
                            transitions.append(
                                DiscoveredTransition(
                                    from_screen_id=current.screen_id,
                                    to_screen_id=recovered.screen_id,
                                    control_id="__back__",
                                    control_label="Back",
                                    action="back",
                                    duplicate_state=recovered_duplicate,
                                )
                            )
                            current = recovered
                        except AndroidDeviceDisconnected:
                            raise
                        except Exception as exc:
                            warnings.append(f"Could not backtrack safely: {type(exc).__name__}: {str(exc)[:180]}")
                            recovery_path = (current.screen_id, parent.screen_id)
                            if recovery_path in renewed_backtracks:
                                stop_reason = "Stopped because safe backtracking was unavailable"
                                break
                            renewed_backtracks.add(recovery_path)
                            try:
                                reopened, reason, _ = activate_verified_target_surface(
                                    driver,
                                    package_hint,
                                    expected_activity=activity_hint,
                                    page_source=read_discovery_source(),
                                    force_launch=True,
                                    preserve_known_system_prompt=True,
                                )
                                if not reopened:
                                    raise _UnexpectedTargetSurface(reason)
                                recovered, _ = capture(require_target=True)
                            except AndroidDeviceDisconnected:
                                raise
                            except Exception as recovery_error:
                                warnings.append(f"Could not reopen the uploaded app: {type(recovery_error).__name__}.")
                                stop_reason = "Stopped because safe backtracking was unavailable"
                                break
                            stack.clear()
                            warnings.append("Reopened the uploaded app after backtracking and resumed discovery.")
                            current, authentication_blocked, authentication_reason = process_authentication(recovered)
                            if authentication_blocked:
                                stop_reason = authentication_reason or "Stopped at the authentication checkpoint after reopening the app"
                                break
                        continue
                    visited_edges.add((current.screen_id, control.control_id))
                    if expired_session and self._is_auth_entry_control(control.semantic_label):
                        timeout_recovery_epochs[current.screen_id] = successful_authentications
                    try:
                        element = self._find_discovered_element(driver, control, AppiumBy)
                        element.click()
                        actions_attempted += 1
                        if self._is_observed_tab_label(control.semantic_label) and self._active_tab_labels(current.controls):
                            self._wait_for_tab_selection(driver, control.semantic_label)
                        else:
                            time.sleep(1.2)
                        next_screen, duplicate = capture(
                            require_target=True,
                            source_screen=current,
                            trigger_control=control,
                        )
                        if (
                            current.screen_id in transaction_screen_ids
                            or request.include_transaction_journeys
                            and self._is_transaction_navigation_entry(control.semantic_label)
                        ):
                            transaction_screen_ids.add(next_screen.screen_id)
                        transitions.append(
                            DiscoveredTransition(
                                from_screen_id=current.screen_id,
                                to_screen_id=next_screen.screen_id,
                                control_id=control.control_id,
                                control_label=control.semantic_label,
                                duplicate_state=duplicate,
                                prompt_path=list(last_capture_prompt_path),
                            )
                        )
                        if duplicate and (
                            current.screen_id == next_screen.screen_id
                            or not self._credential_controls(next_screen)
                        ):
                            # Stay on the observed screen after a duplicate tap.
                            # An Android Back action can leave the tab or app
                            # before the remaining sibling controls are tried.
                            current = next_screen
                            continue
                        stack.append(current)
                        current = next_screen
                        # Login may be behind a public landing screen. Treat
                        # that newly observed form as the checkpoint before
                        # the walker attempts any other screen action.
                        if self._credential_controls(current):
                            auth_screen_id = current.screen_id
                            current, authentication_blocked, authentication_reason = process_authentication(current)
                            if authentication_reason:
                                stop_reason = authentication_reason
                            current, authentication_blocked, authentication_reason, checkpoint_resumed = recover_from_authentication_checkpoint(
                                current, authentication_blocked, authentication_reason,
                            )
                            if authentication_blocked:
                                break
                            if checkpoint_resumed:
                                continue
                            # Keep the observed parent stack so public sibling
                            # journeys remain crawlable after authentication.
                            # The login edge is already visited, so returning
                            # to that parent will not submit the same form again.
                            if current.screen_id != auth_screen_id:
                                continue
                    except _UnexpectedTargetSurface as exc:
                        warnings.append(
                            f"Navigation control {control.semantic_label!r} left the uploaded app; its destination was not recorded: {exc}"
                        )
                        reviewed_controls = [
                            item.model_copy(
                                update={
                                    "risk": "review",
                                    "risk_reason": "This action left the uploaded application; the external surface was excluded.",
                                }
                            )
                            if item.control_id == control.control_id
                            else item
                            for item in current.controls
                        ]
                        current = current.model_copy(update={"controls": reviewed_controls})
                        for screen_index, item in enumerate(screens):
                            if item.screen_id == current.screen_id:
                                screens[screen_index] = current
                                break
                        try:
                            if package_hint:
                                driver.activate_app(package_hint)
                            else:
                                safe_navigate_back(driver, target_kind=request.target_kind)
                            time.sleep(1.2)
                            recovered, _ = capture(
                                persist_evidence=False,
                                require_target=True,
                            )
                            if recovered.screen_id != current.screen_id:
                                stack.clear()
                            current, authentication_blocked, authentication_reason = process_authentication(recovered)
                            if authentication_blocked:
                                stop_reason = authentication_reason or "Stopped at the authentication checkpoint after reopening the app"
                                break
                            continue
                        except AndroidDeviceDisconnected:
                            raise
                        except Exception as recovery_exc:
                            warnings.append(
                                f"Could not restore the uploaded app after leaving its boundary: {type(recovery_exc).__name__}"
                            )
                            stop_reason = "Discovery stopped because the uploaded app could not be safely restored."
                            break
                    except AndroidDeviceDisconnected:
                        raise
                    except Exception as exc:
                        warnings.append(
                            f"Could not safely interact with {control.semantic_label}: {type(exc).__name__}: {str(exc)[:180]}"
                        )
                        if not explore_named_uat_controls and len(warnings) >= 5:
                            stop_reason = "Stopped after repeated safe-navigation interaction failures"
                            break
                else:
                    if len(screens) >= screen_limit:
                        stop_reason = f"Reached max_screens={request.max_screens}"
                    elif actions_attempted >= request.max_actions:
                        stop_reason = f"Reached max_actions={request.max_actions}"
                    elif time.monotonic() >= crawl_deadline:
                        stop_reason = "Reached the discovery time budget"

            if unresolved_authentication:
                crawl_stop_reason = stop_reason
                checkpoint_note = " ".join(dict.fromkeys(unresolved_authentication.values()))
                stop_reason = (
                    f"{checkpoint_note} Sibling journeys were explored where reachable. "
                    f"Crawl ended: {crawl_stop_reason}"
                )
            if request.scope_modules and not any(screen.in_requested_scope for screen in screens):
                warnings.append("The requested module was not observed on a reachable screen.")

            return {
                "screens": screens,
                "transitions": transitions,
                "runtime_prompts": runtime_prompts,
                "entry_prompt_path": entry_prompt_path,
                "actions_attempted": actions_attempted,
                "unvisited_edge_count": remaining_control_count(),
                "frontier_unreachable": frontier_unreachable,
                "stop_reason": stop_reason,
                "warnings": warnings,
                "authentication_blocked": authentication_blocked,
                "verified_otp_fields": sorted(verified_otp_fields),
                "authenticated_surface_observed": authenticated_surface_observed,
                "full_uat_exploration": explore_named_uat_controls,
                "target_ready": target_ready,
                "interactive_surface_ready": not launch_surface_incomplete,
                "target_identity": target_identity,
                "target_activity": target_activity,
                "target_identity_reason": target_identity_reason,
            }
        except AndroidDeviceDisconnected as exc:
            reason = str(exc)
            return {
                "screens": screens if target_ready else [],
                "transitions": transitions if target_ready else [],
                "runtime_prompts": runtime_prompts,
                "entry_prompt_path": entry_prompt_path,
                "actions_attempted": actions_attempted,
                "stop_reason": reason,
                "warnings": warnings,
                "provider_interruption": reason,
                "verified_otp_fields": sorted(verified_otp_fields),
                "checkpoint_message": reason,
                "unvisited_edge_count": remaining_control_count() if target_ready else 0,
                "target_ready": target_ready is True,
                "interactive_surface_ready": bool(target_ready and screens and not launch_surface_incomplete),
                "authenticated_surface_observed": authenticated_surface_observed,
                "full_uat_exploration": explore_named_uat_controls or bool(
                    previous_discovery and previous_discovery.full_uat_exploration
                ),
                "target_identity": target_identity,
                "target_activity": target_activity,
                "target_identity_reason": target_identity_reason,
            }
        finally:
            safe_quit(driver)




