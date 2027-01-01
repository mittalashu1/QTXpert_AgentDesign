"""Bounded, read-only website runtime discovery for Autopilot.

The website adapter deliberately uses Playwright only for navigation, DOM
inspection and evidence capture. It may submit an explicitly identified,
approved sign-in form after the user supplies non-production credentials, but
never clicks payment, transfer, deletion or other irreversible controls.
Authenticated journeys remain setup-gated until those values are approved.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Iterable, Mapping, Optional
from urllib.parse import urldefrag, urljoin, urlparse
from uuid import uuid4

from app.config import Settings
from app.schemas.autopilot import (
    AutopilotDiscoveryRequest,
    AutopilotDiscoveryResult,
    AutopilotSuiteRequest,
    AutopilotSuiteResult,
    AutopilotSuiteTestResult,
    DiscoveredControl,
    DiscoveredScreen,
    DiscoveredTransition,
    DiscoveryLocator,
    QTXTestIR,
    UnopenedLink,
    WebJourney,
)
from app.services.autopilot_field_probes import visible_copy_issue
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_quick_check import ended_on_time
from app.services.memory_limit import is_small_server, memory_used_share, release_unused_memory
from app.services.child_processes import Process, end_leftovers, with_descendants
from app.services.autopilot_stop import record_discovered_screens, stop_requested
from app.services.appium_compat import ProviderLifecycleUnavailable
from app.services.autopilot_instructions import is_transit, matches_module, route_path, scope_allows_navigation
from app.services.autopilot_web_transactions import WebTransactionExplorer
from app.services.autopilot_labels import (
    SAME_LINK, SIMILAR_PAGE, page_family, distinct_page_title, field_label_from_name, observed_journey_label, observed_page_label,
)

logger = logging.getLogger(__name__)

_BLOCKED_TERMS = (
    "logout", "log out", "delete", "remove", "payment", "payments", "pay", "transfer", "transfers", "send money",
    "purchase", "buy", "checkout", "submit", "confirm", "otp", "password", "reset",
)
_AUTH_SUBMIT_TERMS = (
    "sign in", "sign-in", "log in", "login", "continue to account", "continue",
    "next", "unlock", "authenticate",
)
_SAFE_INTERACTIVE_TERMS = (
    "menu", "more", "settings", "help", "about", "search", "filter", "sort",
    "back", "home", "privacy", "terms", "language", "profile", "dashboard",
    "explore", "learn", "view", "detail", "contact", "tab", "accordion", "expand", "collapse",
    "previous", "next", "open",
)
_PROMPT_CHOICE_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:yes|no|allow|deny|accept|decline|cancel|not now|no thanks)(?![a-z0-9])"
)


_AUTOMATION_REFUSED = (
    "The website refused QTXpert's automated browser (HTTP {status}). Ask the website's owner to allow automated "
    "testing from QTXpert, or use a test address that allows it, then run discovery again. "
    "No cases were run and no defects were logged."
)
# One page at a time needs no extra processes. This about halves the browser's memory.
_BROWSER_ARGUMENTS = [
    "--renderer-process-limit=1",
    "--in-process-gpu",
    "--no-zygote",
    "--num-raster-threads=1",
    "--js-flags=--max-old-space-size=192",
    "--disable-site-isolation-trials",
    "--disable-back-forward-cache",
    "--disable-features=IsolateOrigins,site-per-process,SpareRendererForSitePerProcess,BackForwardCache,"
    "Translate,MediaRouter,OptimizationHints",
]
# The system ends the whole server at its limit, for every user. End the crawl first.
_MEMORY_LIMIT_SHARE = 0.9
_CRAWL_LOW_MEMORY = (
    "Discovery paused because the server was low on memory. The pages found so far were saved."
)
# Above this share a fresh browser is started, before a page has to be interrupted.
_BROWSER_RESTART_SHARE = 0.8
_TRANSACTION_START_SHARE = 0.6
_MEMORY_LOOK_SECONDS = 0.1
_MAX_UNOPENED_LINKS = 500
# Each restart opens at least one more page, and the crawl has a time limit as well.
_MAX_BROWSER_RESTARTS = 60
_NOT_OPENED_LOW_MEMORY = (
    "QTXpert's server was low on memory, so the website could not be opened. "
    "Wait a minute, then run discovery again. This is not a fault in the website."
)
_INDEX_PAGE = re.compile(r"/index\.(?:html?|php)$", re.I)
_CRAWL_TIME_LIMIT = "The website stopped responding, so discovery ended at its time limit."
_PAGE_INSPECTION_SECONDS = 90
_TRANSACTION_SECONDS = 300
_CASE_SECONDS = 240
_CASE_LOW_MEMORY = "The server was low on memory, so this case was not checked. Run it again on its own."
_BROWSER_LOST = "QTXpert's browser stopped while this case ran, so the case was not checked. This is not a fault in the website."
_PAGE_NOT_LOADED = "The page did not finish loading in time, twice, so this case was not checked."
_TOO_SLOW = (
    "QTXpert's server was short of memory and too slow for this step, so this case was not checked. "
    "This is not a fault in the website."
)
_MAYBE_SENT = (
    "The QTXpert server restarted while this transaction was being sent, so it was not sent a second time. "
    "Check in the website whether it arrived."
)
# After this many cases in a row that the server had no room for, the run rests
# with its browser closed. After this many rests without a checked case, it ends.
_REST_AFTER_CASES = 3
_MAX_RESTS = 3
_REST_SECONDS = 60
_BROWSER_CALL_SECONDS = 20
_SETTLE_SECONDS = 6
_SAVE_RESULTS_SECONDS = 20
_HOST_CHECK_SECONDS = 60
# How long the crawl may take to end by itself before it is ended.
_STOP_GRACE_SECONDS = 5
_DEADLINE_GRACE_SECONDS = 15


async def _finish_by(work: Coroutine[Any, Any, None], deadline: float) -> Optional[str]:
    """Run ``work``, but end it when a browser call ignores Stop or the deadline.

    Several browser calls have no timeout of their own and wait forever on a
    page whose script never yields. Returns why the work had to be ended.
    """
    if (memory_used_share() or 0) >= _MEMORY_LIMIT_SHARE:
        # A fast page would otherwise be opened and saved before the first look below.
        work.close()
        logger.warning("Autopilot did not start a crawl because the server was low on memory")
        return _CRAWL_LOW_MEMORY
    task = asyncio.ensure_future(work)
    stop_seen: Optional[float] = None
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=_MEMORY_LOOK_SECONDS)
            if done:
                await task
                return None
            if (memory_used_share() or 0) >= _MEMORY_LIMIT_SHARE:
                logger.warning("Autopilot ended a crawl because the server was low on memory")
                return _CRAWL_LOW_MEMORY
            now = time.perf_counter()
            if stop_seen is None and stop_requested():
                stop_seen = now
            stop_ignored = stop_seen is not None and now - stop_seen >= _STOP_GRACE_SECONDS
            if stop_ignored or now >= deadline + _DEADLINE_GRACE_SECONDS:
                return _CRAWL_TIME_LIMIT
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=_STOP_GRACE_SECONDS)


class _CaseGuard:
    """End a case that would exhaust the server's memory, hang, or outlast Stop.

    Closing the browser context makes the pending browser call fail at once.
    """

    def __init__(self) -> None:
        self.context: Any = None
        self.reason: Optional[str] = None
        self.short_of_memory = False
        self.highest_share = 0.0
        self._task = asyncio.ensure_future(self._watch())

    async def _watch(self) -> None:
        started = time.perf_counter()
        stop_seen: Optional[float] = None
        while True:
            now = time.perf_counter()
            if stop_seen is None and stop_requested():
                stop_seen = now
            used = memory_used_share() or 0
            self.highest_share = max(self.highest_share, used)
            self.short_of_memory = self.short_of_memory or used >= _BROWSER_RESTART_SHARE
            if used >= _MEMORY_LIMIT_SHARE:
                logger.warning("Autopilot ended a case because the server was low on memory")
                self.reason = _CASE_LOW_MEMORY
            elif stop_seen is not None and now - stop_seen >= _STOP_GRACE_SECONDS:
                self.reason = "The run was stopped before this case was checked."
            elif now - started >= _CASE_SECONDS:
                self.reason = "The page stopped responding, so this case was not checked."
            if self.reason is not None:
                break
            await asyncio.sleep(_MEMORY_LOOK_SECONDS)
        while self.context is None:
            await asyncio.sleep(0.05)
        await _close_quietly(self.context.close())

    async def finish(self) -> None:
        if self.reason is None or self.context is None:
            self._task.cancel()
        await asyncio.wait({self._task})


class _PageRequests:
    """The data requests of a page that are still open.

    Playwright's own network-idle state is reached once per page load, so it
    says nothing about a list that a click asks for.
    """

    def __init__(self, page: Any) -> None:
        self._open: dict[Any, float] = {}
        page.on("request", self._started)
        page.on("requestfinished", lambda request: self._open.pop(request, None))
        page.on("requestfailed", lambda request: self._open.pop(request, None))

    def _started(self, request: Any) -> None:
        if request.resource_type in {"fetch", "xhr", "script"}:
            self._open[request] = time.perf_counter()

    async def settle(self, timeout: float = _SETTLE_SECONDS) -> None:
        """Wait until the page has its data. A request that stays open for long is not waited for."""
        deadline = time.perf_counter() + timeout
        quiet = 0
        while quiet < 3 and time.perf_counter() < deadline and not stop_requested():
            await asyncio.sleep(0.1)
            oldest = time.perf_counter() - timeout
            quiet = 0 if any(started > oldest for started in self._open.values()) else quiet + 1


@dataclass
class _LookedAtPage:
    """A page that cases which only look at it can share."""

    key: tuple[str, str]
    context: Any
    page: Any
    response: Any


_LAYOUT_SIZES = {"desktop": (1366, 768), "phone": (390, 844)}
_CHECKED_ADDRESSES = 40
_SITE_CHECKS = frozenset({"check_layout", "check_pages", "check_links", "check_missing_page"})
# A link such as "Add to cart" does something, wherever it stands.
LINK_ACTS = re.compile(
    r"^(?:add|apply|book|cancel|claim|clear|donate|download|empty|follow|install|join|like|order|place|post|print|report"
    r"|reserve|save|send|share|start|subscribe|unsubscribe|update|upload|vote)\b", re.I,
)
_LOOKING_STEPS = frozenset({
    "launch_app", "inspect_ui", "capture_evidence", "wait_for_state", "assert_visible", "assert_text", "assert_url",
})


def _only_looks(test: QTXTestIR) -> bool:
    return (
        test.bucket != "security" and not test.requires_auth
        and all(step.action in _LOOKING_STEPS for step in test.steps)
    )


def _looks_together(tests: Iterable[QTXTestIR]) -> list[QTXTestIR]:
    """Put the cases that only look at one screen after each other."""
    groups: dict[Any, list[QTXTestIR]] = {}
    for position, test in enumerate(tests):
        screen = next((step.screen_id for step in test.steps if step.screen_id), None)
        groups.setdefault((screen, test.page_url) if _only_looks(test) else position, []).append(test)
    return [test for group in groups.values() for test in group]


# Pages made from one template, such as products, that discovery opens.
_PAGES_OF_A_KIND = 3


def _page_key(address: str) -> str:
    """One key for a folder and its index page, such as / and /index.html."""
    parts = urlparse(address.removesuffix("#"))
    return parts._replace(path=_INDEX_PAGE.sub("/", parts.path or "/")).geturl()


_ALERT_PREFIX = "Browser alert interrupted the journey."
_ALERT_REPORTS_FAULT = re.compile(
    r"\b(?:errors?|fail(?:ed|ure|s)?|exception|undefined|null|nan|unable|cannot|can't|could not|wrong|invalid|denied)\b", re.I,
)


def _answers_the_user(message: str) -> bool:
    """Whether an alert that followed a click only reports back, such as "Product added"."""
    return message.startswith(_ALERT_PREFIX) and not _ALERT_REPORTS_FAULT.search(message[len(_ALERT_PREFIX):])


async def _observed_element(page: Any, value: str) -> Any:
    """Find a control. Several copies of which one is visible, such as the Close
    button of each hidden dialog, are not ambiguous."""
    element = page.locator(value)
    if await asyncio.wait_for(element.count(), timeout=_BROWSER_CALL_SECONDS) > 1:
        visible = page.locator(f"{value} >> visible=true")
        if await asyncio.wait_for(visible.count(), timeout=_BROWSER_CALL_SECONDS) == 1:
            return visible
    return element


async def _page_headings(page: Any) -> tuple[list[str], list[str]]:
    """The visible headings of an open dialog, and those of the page."""
    dialog, main = await page.evaluate(
        """() => {
            const seen = el => el.checkVisibility() && el.getBoundingClientRect().height > 0;
            const read = nodes => Array.from(nodes).filter(seen).map(el => el.innerText.trim().slice(0, 120))
                .filter(Boolean).slice(0, 5);
            const dialogs = Array.from(document.querySelectorAll("dialog, [role=dialog], [aria-modal=true], .modal")).filter(seen);
            // A message box inside a dialog belongs to that dialog.
            const open = dialogs.filter(el => !dialogs.some(other => other !== el && other.contains(el))).at(-1);
            return [open ? read(open.querySelectorAll("h1, h2, h3, h4, h5, h6")) : [],
                read(document.querySelectorAll("h1, h2"))];
        }"""
    )
    return dialog, main


async def _blocking_dialog(page: Any) -> Any:
    """The open dialog that keeps clicks from the rest of the page, or null.

    A cookie banner can call itself a modal dialog and still leave the page
    usable, so try whether any control outside the dialog can be reached.
    """
    return await page.evaluate_handle(
        """() => {
            const seen = el => el.checkVisibility() && el.getBoundingClientRect().height > 0;
            const dialogs = Array.from(document.querySelectorAll("dialog, [role=dialog], [aria-modal=true], .modal")).filter(seen);
            const open = dialogs.filter(el => !dialogs.some(other => other !== el && other.contains(el))).at(-1);
            if (!open) return null;
            const reached = Array.from(document.querySelectorAll("a, button, input, select, textarea, [role=button]"))
                .filter(el => !open.contains(el) && seen(el)).map(el => {
                    const box = el.getBoundingClientRect();
                    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
                    return hit && (el.contains(hit) || hit.contains(el) && !hit.contains(open));
                }).filter(result => result !== null);
            if (reached.length) return reached.some(Boolean) ? null : open;
            return open.matches(":modal, [aria-modal=true]") ? open : null;
        }"""
    )


async def _close_quietly(closing: Awaitable[Any]) -> None:
    """Close a browser object without waiting forever for one that hangs."""
    try:
        await asyncio.wait_for(closing, timeout=10)
    except Exception as exc:
        logger.warning("Autopilot browser did not close cleanly: %s", type(exc).__name__)


def _automation_refusal(response: Any) -> Optional[str]:
    """Explain a response that turns automated visitors away, not an app fault."""
    if response is None:
        return None
    if response.status in {403, 429} or (getattr(response, "headers", None) or {}).get("cf-mitigated"):
        return _AUTOMATION_REFUSED.format(status=response.status)
    return None


def _same_origin(left: str, right: str) -> bool:
    a, b = urlparse(left), urlparse(right)
    return (a.scheme, a.netloc.lower()) == (b.scheme, b.netloc.lower())


def _module_route(url: str) -> str:
    return route_path(url).rstrip("/").rsplit("/", 1)[-1]


def _scope_allows_link(modules: list[str], base_url: str, href: str, label: str, *, inside: bool) -> bool:
    if not _same_origin(base_url, href):
        return False
    if not modules or matches_module(modules, label, _module_route(href)) or is_transit(label):
        return True
    base_path = route_path(base_url).rstrip("/")
    return bool(inside and base_path and route_path(href).startswith(base_path + "/"))


def _safe_css(value: str) -> str:
    # CSS.escape is not available outside the browser. IDs consisting of the
    # common HTML identifier characters are deterministic and unambiguous;
    # everything else falls back to a bounded attribute selector.
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", value or ""):
        return f"#{value}"
    escaped = (value or "").replace('\\', '\\\\').replace('"', '\\"')[:180]
    return f'[id="{escaped}"]'


def _blocked_label(label: str, href: str = "") -> tuple[str, str | None]:
    haystack = f"{label} {href}".lower()
    for term in _BLOCKED_TERMS:
        if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", haystack):
            return "blocked", f"Blocked business/destructive term matched: {term}"
    return "safe", None


def _redact_html(html: str) -> str:
    """Redact DOM value attributes before HTML evidence is persisted."""
    # Values are never needed to replay a locator.  Removing all value-like
    # attributes is deliberately broader than only password fields so a typed
    # username, search term or token cannot leak through a custom control.
    redacted = re.sub(
        r"(\s(?:value|aria-valuetext|data-value|data-input-value)\s*=\s*)([\"']).*?\2",
        r"\1\2\2",
        html or "",
        flags=re.I | re.S,
    )
    # Contenteditable controls keep their value as text between the opening
    # and closing tags instead of in a ``value`` attribute. Replace that text
    # as well so rich-text login/search widgets cannot leak typed input.
    redacted = re.sub(
        r"(<[^>]*\bcontenteditable\s*=\s*[\"']true[\"'][^>]*>).*?(</[^>]+>)",
        r"\1[REDACTED]\2",
        redacted,
        flags=re.I | re.S,
    )
    return redacted


_WAITING_PAGE = re.compile(r"^\s*(?:one|just a) moment\b", re.I)
_WAIT_WHEN_ASKED_SECONDS = 5
_ASKED_TO_WAIT = (
    "The website showed a waiting page instead of some of its pages, because it received many requests. "
    "Those pages are not in the map. Explore again later to add them."
)
# The entry is in single quotes when the name has a colon.
_NAMED_ROLE = re.compile(r"""^\s*-\s+'?[^\s']+\s+"(?:[^"\\]|\\.)+"(?=[\s:']|$)""")


# Rendering a very long page as one picture needs several hundred megabytes and
# can end the server. Above this height, the visible part is captured instead.
_FULL_PAGE_MAX_HEIGHT = 4000


async def _is_long_page(page: Any) -> bool:
    try:
        height = await asyncio.wait_for(
            page.evaluate("() => document.documentElement.scrollHeight"), timeout=_BROWSER_CALL_SECONDS,
        )
        return height > _FULL_PAGE_MAX_HEIGHT
    except Exception:
        return False


async def _capture_screenshot(page: Any, path: Path, *, whole_page: bool = True) -> tuple[str | None, str | None]:
    """Capture best-effort visual evidence without failing the web check.

    Full-page screenshots wait for every page font and may hang on public
    sites that keep a font request open. A screenshot is useful evidence, but
    it is not the assertion performed by a safe smoke or suite check. Keep a
    short deadline, fall back to the viewport, and report the limitation as
    evidence instead of turning a successful page load into a false failure.
    """
    # A picture of the whole page takes much more memory than one of the visible part.
    whole_page = whole_page and (memory_used_share() or 0) < _BROWSER_RESTART_SHARE and not await _is_long_page(page)
    try:
        await page.screenshot(path=str(path), full_page=whole_page, timeout=8000)
        return str(path), None
    except Exception as first_error:
        try:
            await page.screenshot(path=str(path), full_page=False, timeout=5000)
            return str(path), (
                "Full-page screenshot unavailable; viewport evidence captured "
                f"({type(first_error).__name__})."
            )
        except Exception as second_error:
            return None, f"Screenshot unavailable: {type(second_error).__name__}: {str(second_error)[:180]}"


class AutopilotWebService:
    VIDEO_BUCKETS = frozenset({
        "functional",
        "functional_positive",
        "functional_negative",
        "uat",
    })

    def __init__(self, settings: Settings, prototype: AutopilotPrototypeService):
        self.settings = settings
        self.prototype = prototype
        self._checked_hosts: dict[tuple[str, str], tuple[float, asyncio.Future[bool]]] = {}

    @classmethod
    def _is_video_case(cls, test: QTXTestIR) -> bool:
        return test.bucket in cls.VIDEO_BUCKETS

    async def _browser(self, manager: Any, browser_name: str):
        browser_type = getattr(manager, browser_name, None)
        if browser_type is None:
            raise RuntimeError(f"Unsupported Playwright browser: {browser_name}")
        return await browser_type.launch(headless=True)

    async def _record_dialog(self, issues: list[str], protected_values: tuple[str, ...], dialog: Any) -> None:
        message = str(dialog.message or "")[:400]
        for value in protected_values:
            message = message.replace(value, "[redacted]")
        safe = self.prototype._redact_context(message)
        issues.append(f"Browser {dialog.type} interrupted the journey. {safe}".strip())
        await dialog.dismiss()

    @staticmethod
    def _protected_values(input_values: Mapping[str, str]) -> tuple[str, ...]:
        values = {value for key, value in input_values.items() if value and key != "__auth_approved"}
        return tuple(sorted(values, key=len, reverse=True))

    @staticmethod
    def _credential_hint(control: DiscoveredControl) -> str:
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        return AutopilotDiscoveryService._credential_hint(control)

    @classmethod
    def _credential_value(
        cls,
        screen_id: str,
        control: DiscoveredControl,
        input_values: Mapping[str, str],
    ) -> Optional[str]:
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        return AutopilotDiscoveryService._credential_value(screen_id, control, input_values)

    @classmethod
    def _auth_submit_control(
        cls, controls: Iterable[DiscoveredControl], *, include_disabled: bool = False,
    ) -> Optional[DiscoveredControl]:
        controls = list(controls)
        inputs = [
            control
            for control in controls
            if control.enabled and control.input_capable and control.locators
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
            if (not control.enabled and not include_disabled) or not control.clickable or control.input_capable or not control.locators:
                continue
            label = (control.semantic_label or "").strip().lower()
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
            # A generic two-field form is ambiguous (contact/newsletter/data
            # entry). Only a Submit button with a credential-labelled input is
            # an authentication signal; otherwise wait for an explicit
            # sign-in/login control instead of guessing.
            contextual_submit = label == "submit" and credentialish
            if generic_continue and not credentialish and (len(inputs) < 2 or non_auth_form):
                auth_label = False
            if (auth_label and control.risk != "blocked") or (contextual_submit and control.risk == "blocked"):
                candidates.append(control)
        candidates.sort(key=lambda item: (-max(locator.confidence for locator in item.locators), item.semantic_label.lower()))
        return candidates[0] if candidates else None

    @classmethod
    def _sign_in_fields(cls, controls: list[DiscoveredControl]) -> list[DiscoveredControl]:
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        fields = [control for control in controls
                  if control.enabled and control.input_capable and control.input_kind == "credential" and control.locators]
        if not fields or AutopilotDiscoveryService._is_password_change_form(fields):
            return []
        if cls._auth_submit_control(controls, include_disabled=True) or any(cls._credential_hint(field) == "otp" for field in fields):
            return fields
        return []

    @staticmethod
    def _is_generic_input_label(label: str, class_name: str) -> bool:
        normalized = re.sub(r"\s+", "", (label or "").strip().lower())
        class_short = (class_name or "").rsplit(".", 1)[-1].lower().replace(" ", "")
        return (
            not normalized
            or normalized in {"input", "textarea", "select", "textfield", "searchfield", "control", class_short}
            or bool(re.fullmatch(r"(?:field|input|text|control)[_-]?\d*", normalized))
        )

    @classmethod
    def _ensure_auth_input_semantics(
        cls,
        controls: list[DiscoveredControl],
    ) -> list[DiscoveredControl]:
        """Promote conventional but unlabeled web login fields to a checkpoint.

        Some SPA forms expose only ``<input>`` elements with generated names.
        When a safe sign-in/continue control is present, treating generic
        fields as User ID and Password gives the user an actionable first
        checkpoint instead of silently crawling past authentication. Search or
        other clearly non-auth fields are left unchanged unless the form has
        two generic inputs and a generic Continue/Next submit.
        """
        inputs = [
            control
            for control in controls
            if control.enabled and control.input_capable and control.locators
        ]
        submit = cls._auth_submit_control(controls, include_disabled=True)
        if not inputs or submit is None:
            return controls
        if submit.class_name == "a" and not any(control.input_type == "password" for control in inputs):
            # A "Log in" link in the menu does not submit the form next to it.
            return controls
        submit_label = re.sub(r"\s+", " ", (submit.semantic_label or "").strip().lower())
        explicit_auth_submit = any(
            re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", submit_label)
            for term in _AUTH_SUBMIT_TERMS
            if term not in {"continue", "next"}
        )
        labelled_auth_input = any(
            re.search(
                r"\b(?:user\s*(?:id|name)|uid|userid|username|email|password|passcode|otp|mfa|login)\b",
                (control.semantic_label or "").lower(),
            )
            for control in inputs
        )
        if not explicit_auth_submit and not labelled_auth_input and len(inputs) < 2:
            return controls

        updated: list[DiscoveredControl] = []
        input_ids = {control.control_id for control in inputs}
        credential_positions = {
            index for index, control in enumerate(inputs) if control.input_kind == "credential"
        }
        input_position = 0
        for control in controls:
            if control.control_id not in input_ids:
                updated.append(control)
                continue
            position = input_position
            input_position += 1
            if control.input_kind == "credential":
                updated.append(control)
                continue
            label = control.semantic_label or ""
            if re.search(r"\b(?:search|query|filter|newsletter|subscribe)\b", label.casefold()):
                updated.append(control)
                continue
            if cls._is_generic_input_label(label, control.class_name):
                if position == 0 and not credential_positions:
                    label = "User ID / email"
                elif position == 1 and (
                    not credential_positions or cls._credential_hint(inputs[0]) == "username"
                ):
                    label = "Password"
            updated.append(control.model_copy(update={"semantic_label": label, "input_kind": "credential"}))
        return updated

    @staticmethod
    def _safe_probe_control(control: DiscoveredControl, *, test_system: bool = False) -> bool:
        """Allow only reversible UI/navigation probes beyond ordinary links."""
        if not control.enabled or not control.clickable or control.input_capable or control.risk != "safe" or not control.locators:
            return False
        if test_system:
            # The owner confirmed that nothing here is real, so try every control
            # that is not marked as destructive.
            return True
        label = (control.semantic_label or "").strip().lower()
        return label in _AUTH_SUBMIT_TERMS or any(term in label for term in _SAFE_INTERACTIVE_TERMS) or bool(
            _PROMPT_CHOICE_PATTERN.search(label)
        )

    async def smoke(self, job_id: str, request) -> dict[str, Any]:
        """Run a single non-mutating page-load smoke and capture evidence."""
        job = await self.prototype.load_job(job_id)
        target_url = request.target_url or job.get("target_url")
        if not target_url:
            raise RuntimeError("Website target URL is missing")
        target_url = self.prototype.validate_web_url(
            str(target_url), allow_private=self.settings.APP_ENV == "local"
        )
        evidence_dir = self.prototype._job_dir(job_id) / "evidence" / "web-smoke"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        screenshot_path = evidence_dir / "launch.png"
        source_path = evidence_dir / "page-source.html"
        started = time.perf_counter()
        async with self._playwright_context() as (manager, browser):
            context = await browser.new_context(ignore_https_errors=False)
            await context.route("**/*", self._safe_route)
            page = await context.new_page()
            try:
                response = await page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=self.settings.AUTOPILOT_WEB_TIMEOUT_SECONDS * 1000,
                )
                try:
                    await page.wait_for_load_state("networkidle", timeout=3000)
                except Exception:
                    pass
                captured_screenshot, screenshot_warning = await _capture_screenshot(page, screenshot_path)
                html = await page.content()
                # Static smoke evidence must follow the same redaction policy
                # as discovered pages. A login/search widget can keep typed
                # values in value, aria-valuetext or contenteditable text.
                source_path.write_text(_redact_html(html), encoding="utf-8")
                status_code = response.status if response is not None else None
                title = await page.title()
                evidence = {
                    "url": page.url,
                    "title": title[:300],
                    "status_code": status_code,
                    "content_length": len(html),
                    "duration_seconds": round(time.perf_counter() - started, 2),
                    "provider": "playwright",
                    "read_only": True,
                }
                if screenshot_warning:
                    evidence["screenshot_warning"] = screenshot_warning
                return {
                    "status": "passed" if status_code is None or status_code < 400 else "failed",
                    "target_kind": "web",
                    "target_url": target_url,
                    "current_package": None,
                    "current_activity": None,
                    "screenshot_path": captured_screenshot,
                    "page_source_path": str(source_path),
                    "evidence": evidence,
                    "error": None if status_code is None or status_code < 400 else f"Website returned HTTP {status_code}",
                }
            finally:
                await context.close()

    async def discover(
        self,
        job_id: str,
        request: AutopilotDiscoveryRequest,
        input_values: Optional[Mapping[str, str]] = None,
        *,
        previous_discovery: Optional[AutopilotDiscoveryResult] = None,
    ) -> AutopilotDiscoveryResult:
        job = await self.prototype.load_job(job_id)
        target_url = request.target_url or job.get("target_url")
        if not target_url:
            raise RuntimeError("Website target URL is missing")
        target_url = self.prototype.validate_web_url(
            str(target_url), allow_private=self.settings.APP_ENV == "local"
        )
        started_at = datetime.now(timezone.utc)
        started = time.perf_counter()
        evidence_root = self.prototype._job_dir(job_id) / "evidence" / "web-discovery"
        evidence_root.mkdir(parents=True, exist_ok=True)
        screens = [screen.model_copy(deep=True) for screen in previous_discovery.screens] if previous_discovery else []
        previous_screen_count = len(screens)
        screen_limit = previous_screen_count + min(request.max_screens, self.settings.AUTOPILOT_WEB_MAX_PAGES)
        transitions = list(previous_discovery.transitions) if previous_discovery else []
        previous_transition_count = len(transitions)
        journeys: list[WebJourney] = list(previous_discovery.web_journeys) if previous_discovery else []
        target_host = urlparse(target_url).netloc
        complete_transactions = bool(
            request.full_uat_exploration and request.confirm_isolated_uat
            and self.settings.full_uat_target_is_allowed("web", target_host, target_host)
        )
        warnings = list(previous_discovery.warnings) if previous_discovery else []
        visited: set[str] = set()
        queue = list(dict.fromkeys([
            urldefrag(target_url)[0],
            *(urldefrag(screen.url)[0] for screen in screens if screen.url and _same_origin(target_url, screen.url)),
        ]))
        start_pages: dict[str, str] = {}

        def same_page(address: str) -> str:
            """Use one address for a folder and its index page, such as / and /index.html."""
            return start_pages.setdefault(_page_key(address), address)

        queue = list(dict.fromkeys(map(same_page, queue)))
        module_urls = {urldefrag(screen.url)[0] for screen in screens if screen.url and screen.in_requested_scope}
        # The site's menu is the same on every page, so each entry is tried once.
        tried_in_menu = {edge.control_id for edge in transitions if edge.action == "tap"}
        probed_controls = {f"{edge.from_screen_id}:{edge.control_id}" for edge in transitions if edge.action == "tap"}
        link_targets: dict[str, dict[str, str]] = {}
        # Links in a menu or a list of links that open a view on the same page.
        view_links: set[str] = set()
        observed_pages: dict[str, DiscoveredScreen] = {}
        pending_links: dict[str, list[tuple[str, DiscoveredControl]]] = {}
        families: dict[str, set[str]] = {}
        similar_left = 0
        for screen in screens:
            if screen.url and (family := page_family(screen.url)):
                families.setdefault(family, set()).add(urldefrag(screen.url)[0])
        # A view such as a category is not opened again, so its links come from the previous pass.
        known_controls = {(screen.screen_id, item.control_id): item for screen in screens for item in screen.controls}
        unopened: list[str] = []
        for link in previous_discovery.unopened_links if previous_discovery else []:
            if not _same_origin(target_url, link.address):
                continue
            if link.address not in unopened:
                unopened.append(link.address)
            if source := known_controls.get((link.screen_id, link.control_id)):
                pending_links.setdefault(link.address, []).append((link.screen_id, source))
        # New pages come before those that are only looked at again.
        queue = list(dict.fromkeys([*queue[:1], *unopened, *queue[1:]]))
        actions = 0
        authenticated = False
        stop_override: Optional[str] = None
        refusal: Optional[str] = None
        page_served = False
        modules = request.scope_modules
        input_values = dict(input_values or {})

        async with self._playwright_context() as (manager, browser):
            context = await browser.new_context(ignore_https_errors=False)
            await context.route("**/*", self._safe_route)
            dialogs: list[str] = []
            document_status: dict[str, int] = {}
            current_page_url: Optional[str] = None
            browser_restarts = 0
            interrupted: set[str] = set()
            requests: _PageRequests

            def observe_document_response(response):
                if response.request.is_navigation_request():
                    document_status[response.url] = response.status

            async def open_page():
                nonlocal requests
                opened = await context.new_page()
                requests = _PageRequests(opened)
                opened.on("dialog", partial(self._record_dialog, dialogs, self._protected_values(input_values)))
                opened.on("response", observe_document_response)
                return opened

            page = await open_page()

            async def restart_browser() -> bool:
                """Continue in a fresh browser, which gives back the memory of the pages so far."""
                nonlocal browser, browser_restarts, context, page
                browser_restarts += 1
                try:
                    session = await asyncio.wait_for(context.storage_state(), timeout=_BROWSER_CALL_SECONDS)
                except Exception:
                    session = None
                browser = await self._restart_browser(manager, browser)
                if (memory_used_share() or 0) >= _BROWSER_RESTART_SHARE:
                    return False
                context = await browser.new_context(ignore_https_errors=False, storage_state=session)
                await context.route("**/*", self._route_handler(images=not interrupted))
                page = await open_page()
                return True

            async def append_screen(**options):
                return await asyncio.wait_for(inspect_page(**options), timeout=_PAGE_INSPECTION_SECONDS)

            async def inspect_page(*, status_code: Optional[int] = None, persist_evidence: bool = True,
                                   within_module: bool = False, opened_by: Optional[str] = None):
                await requests.settle()
                html = await page.content()
                title = (await page.title())[:300]
                # A click on href="#" adds an empty fragment to the same page.
                page_url = page.url.removesuffix("#")
                in_scope = bool(modules and (
                    within_module or urldefrag(page.url)[0] in module_urls
                    or matches_module(modules, title, _module_route(page.url))
                ))
                issues = list(dict.fromkeys(dialogs))
                dialogs.clear()
                if status_code is not None and status_code >= 400:
                    issues.append(f"The app returned HTTP {status_code}.")
                # Normalize unlabeled/generated login fields before computing
                # the screen fingerprint. This makes authentication a
                # first-class, login-first checkpoint for web targets too.
                page_links: dict[str, str] = {}
                controls = self._ensure_auth_input_semantics(
                    await self._controls(page, modules, in_scope=in_scope, link_targets=page_links, view_links=view_links)
                )
                page_links.update({key: same_page(address) for key, address in page_links.items()})
                issues = list(dict.fromkeys([*issues, *(item for control in controls for item in control.ui_issues)]))
                fingerprint = hashlib.sha256(
                    f"{page_url}|{title}|{','.join(item.control_id for item in controls)}".encode("utf-8")
                ).hexdigest()
                existing = next((item for item in screens if item.fingerprint == fingerprint), None)
                if existing is not None:
                    link_targets[existing.screen_id] = page_links
                    existing.in_requested_scope = existing.in_requested_scope or in_scope
                    existing.observed_issues = list(dict.fromkeys([*existing.observed_issues, *issues]))
                    # The immediate post-auth capture is intentionally
                    # non-persistent so typed credentials never enter the
                    # repository.  Once the page is stable, persist the
                    # already-observed screen with the same redaction policy
                    # so its journey cases retain screenshot/DOM evidence.
                    if persist_evidence and not existing.screenshot_path and not existing.page_source_path:
                        screenshot_path = evidence_root / f"{existing.screen_id}.png"
                        source_path = evidence_root / f"{existing.screen_id}.html"
                        captured_screenshot, screenshot_warning = await _capture_screenshot(page, screenshot_path)
                        if screenshot_warning:
                            warnings.append(f"{existing.screen_id}: {screenshot_warning}")
                        source_path.write_text(_redact_html(html), encoding="utf-8")
                        existing.screenshot_path = captured_screenshot
                        existing.page_source_path = str(source_path)
                    return existing, True
                screen_id = f"screen-{len(screens) + 1:03d}"
                screenshot_path = evidence_root / f"{screen_id}.png"
                source_path = evidence_root / f"{screen_id}.html"
                captured_screenshot = None
                if persist_evidence:
                    captured_screenshot, screenshot_warning = await _capture_screenshot(page, screenshot_path)
                    if screenshot_warning:
                        warnings.append(f"{screen_id}: {screenshot_warning}")
                    # Remove typed value attributes before the HTML reaches the
                    # repository. The immediate post-auth screen is not saved at
                    # all, so user identifiers never become evidence.
                    source_path.write_text(_redact_html(html), encoding="utf-8")
                name = title
                sharing = [item for item in screens if item.url and (item.title or "") == title]
                if sharing:
                    # Many websites give every page the site's own title.
                    try:
                        dialog, headings = await asyncio.wait_for(_page_headings(page), timeout=5)
                    except Exception:
                        dialog, headings = [], []
                    address = urldefrag(page.url)[0]
                    others = [item.page_label or "" for item in screens if urldefrag(item.url or "")[0] != address]
                    if all(urldefrag(item.url)[0] != address for item in sharing):
                        name = distinct_page_title([*dialog, *headings], address, [title, *others]) or title
                    else:
                        # A dialog has its own heading. Another view, such as a
                        # category, is known by the control that opened it.
                        name = distinct_page_title(dialog or filter(None, [opened_by]), "", [title]) or title
                # The site's name, repeated as a heading, must not replace the page's own.
                described = DiscoveredScreen(
                    screen_id=screen_id, fingerprint=fingerprint, url=page.url, title=name or None,
                    controls=[item for item in controls if name == title or item.class_name != "h1"],
                )
                screen = DiscoveredScreen(
                    screen_id=screen_id,
                    in_requested_scope=in_scope,
                    observed_issues=issues,
                    fingerprint=fingerprint,
                    url=page_url,
                    title=title or None,
                    journey=observed_journey_label(described),
                    page_label=observed_page_label(described),
                    screenshot_path=captured_screenshot if persist_evidence else None,
                    page_source_path=str(source_path) if persist_evidence else None,
                    controls=controls,
                )
                screens.append(screen)
                record_discovered_screens(screens)
                link_targets[screen_id] = page_links
                return screen, False

            rejected_sign_ins: dict[str, str] = {}

            async def follow_sign_in(current: DiscoveredScreen) -> tuple[DiscoveredScreen, str | None]:
                nonlocal actions, authenticated
                for _ in range(3):
                    fields = self._sign_in_fields(current.controls)
                    if not fields:
                        return current, None
                    if current.fingerprint in rejected_sign_ins:
                        return current, rejected_sign_ins[current.fingerprint]
                    values = [self._credential_value(current.screen_id, field, input_values) for field in fields]
                    missing = [field.semantic_label for field, value in zip(fields, values) if value is None]
                    if missing:
                        labels = ", ".join(dict.fromkeys(missing))
                        return current, f"Authentication checkpoint detected. Provide the observed sign-in input needed to continue: {labels}."
                    if input_values.get("__auth_approved") != "1":
                        return current, "Authentication checkpoint detected. Approve the saved sign-in inputs."
                    if actions >= request.max_actions:
                        return current, f"Authentication values are ready, but max_actions={request.max_actions} was reached"
                    submit = self._auth_submit_control(current.controls, include_disabled=True)
                    if submit is None:
                        return current, "Credentials were supplied, but no safe sign-in control was found"
                    try:
                        for field, value in zip(fields, values):
                            locator = page.locator(field.locators[0].value)
                            if await locator.count() != 1 or not await locator.is_visible():
                                raise RuntimeError("An observed sign-in field is missing or hidden")
                            await locator.fill(value)
                            if self._credential_hint(field) == "otp":
                                from app.services.autopilot_discovery import AutopilotDiscoveryService
                                input_values.pop(AutopilotDiscoveryService.runtime_input_key(
                                    current.screen_id, field.control_id, field.input_kind or "credential",
                                ), None)
                        submit_locator = page.locator(submit.locators[0].value)
                        if await submit_locator.count() != 1 or not await submit_locator.is_visible():
                            raise RuntimeError("The observed sign-in control is missing or hidden")
                        await submit_locator.click(timeout=10_000)
                        actions += 1
                        try:
                            await page.wait_for_load_state("domcontentloaded", timeout=5000)
                        except Exception:
                            pass
                        if not _same_origin(target_url, page.url):
                            return current, "Sign-in redirected to another service and needs human input."
                        # Until the login form is gone, any typed values remain in memory.
                        status_code = document_status.get(page.url)
                        landed, duplicate = await append_screen(status_code=status_code, persist_evidence=False)
                        if status_code is not None and status_code >= 400:
                            reason = f"The app rejected the sign-in submission with HTTP {status_code}."
                            rejected_sign_ins[current.fingerprint] = reason
                            return landed, reason
                        if not duplicate and not any(item.input_kind == "credential" for item in landed.controls):
                            landed, _ = await append_screen(persist_evidence=True)
                            authenticated = True
                        transitions.append({
                            "from_screen_id": current.screen_id, "to_screen_id": landed.screen_id,
                            "control_id": submit.control_id, "control_label": submit.semantic_label,
                            "action": "tap", "duplicate_state": duplicate,
                        })
                        if landed.fingerprint == current.fingerprint:
                            reason = "Sign-in returned to the same page; credentials may be invalid or the flow needs supervision."
                            rejected_sign_ins[current.fingerprint] = reason
                            return current, reason
                        current = landed
                    except Exception as exc:
                        warnings.append(f"Could not safely submit the approved sign-in form: {type(exc).__name__}")
                        reason = "Authentication could not be completed safely; review the sign-in checkpoint"
                        rejected_sign_ins[current.fingerprint] = reason
                        return current, reason
                if self._sign_in_fields(current.controls):
                    return current, "Authentication has more than three sequential checkpoints; continue under supervision."
                return current, None

            def record_link(source_id: str, control: DiscoveredControl, destination: DiscoveredScreen) -> None:
                key = f"{source_id}:{control.control_id}"
                if key in probed_controls:
                    return
                probed_controls.add(key)
                transitions.append(DiscoveredTransition(
                    from_screen_id=source_id, to_screen_id=destination.screen_id, control_id=control.control_id,
                    control_label=control.semantic_label, duplicate_state=source_id == destination.screen_id,
                ))

            named_links: set[str] = set()

            def is_one_too_many(href: str) -> bool:
                """A few products stand for all of them. The rest would take hours and find nothing new."""
                nonlocal similar_left
                family = page_family(href)
                if family is None or href in visited or href in observed_pages:
                    return False
                opened = families.setdefault(family, set())
                if href in opened:
                    return False
                if len(opened) >= _PAGES_OF_A_KIND:
                    similar_left += 1
                    return True
                opened.add(href)
                return False

            def queue_links(current: DiscoveredScreen) -> None:
                nonlocal actions
                link_items: list[tuple[str, str]] = []
                targets = link_targets.get(current.screen_id, {})
                named_links.update(
                    targets[control.control_id] for control in current.controls
                    if targets.get(control.control_id) and any(locator.confidence >= 0.90 for locator in control.locators)
                )
                for control in current.controls:
                    href = targets.get(control.control_id)
                    if not href:
                        continue
                    label = control.semantic_label
                    if href in named_links and not any(locator.confidence >= 0.90 for locator in control.locators):
                        # A picture and a name often open one product. The name stands for both.
                        control.risk_reason = SAME_LINK
                        continue
                    if is_one_too_many(href):
                        control.risk_reason = SIMILAR_PAGE
                        continue
                    if modules and (matches_module(modules, label, _module_route(href)) or not is_transit(label)):
                        module_urls.add(href)
                    if any(locator.confidence >= 0.90 for locator in control.locators):
                        if href in observed_pages:
                            record_link(current.screen_id, control, observed_pages[href])
                        else:
                            pending_links.setdefault(href, []).append((current.screen_id, control))
                    if href not in visited and href not in queue:
                        link_items.append((href, label))
                # With sign-in details at hand, sign in before the rest of the
                # site. Without them, map what a guest can reach first.
                sign_in_first = input_values.get("__auth_approved") == "1"
                link_items.sort(key=lambda item: any(term in item[1].lower() for term in _AUTH_SUBMIT_TERMS) != sign_in_first)
                for href, _label in link_items:
                    if actions >= request.max_actions:
                        break
                    if href not in queue:
                        queue.append(href)
                        actions += 1

            window = self.settings.AUTOPILOT_DISCOVERY_TIMEOUT_SECONDS
            crawl_deadline = started + window - min(30, window / 4)

            async def crawl() -> None:
                nonlocal actions, current_page_url, page, page_served, refusal, stop_override
                opened_pages = 0
                while queue and len(screens) < screen_limit and time.perf_counter() < crawl_deadline and not stop_requested():
                    current_url = queue.pop(0)
                    current_url = urldefrag(urljoin(target_url, current_url))[0]
                    if current_url in visited or not _same_origin(target_url, current_url):
                        continue
                    if opened_pages and (memory_used_share() or 0) >= _BROWSER_RESTART_SHARE:
                        queue.insert(0, current_url)
                        return
                    opened_pages += 1
                    visited.add(current_url)
                    current_page_url = current_url
                    try:
                        response = await page.goto(
                            current_url,
                            wait_until="domcontentloaded",
                            timeout=self.settings.AUTOPILOT_WEB_TIMEOUT_SECONDS * 1000,
                        )
                        if not _same_origin(target_url, page.url):
                            warnings.append("Navigation left the selected website before a page could be inspected.")
                            continue
                        status_code = response.status if response is not None else None
                        refused = None if page_served else _automation_refusal(response)
                        if refused and not await asyncio.wait_for(
                            page.locator("input").count(), timeout=_BROWSER_CALL_SECONDS,
                        ):
                            refusal = refused
                            return
                        if _WAITING_PAGE.match(await page.title()):
                            # The website is slowing visitors down. This is not one of its pages.
                            if _ASKED_TO_WAIT not in warnings:
                                warnings.append(_ASKED_TO_WAIT)
                            await asyncio.sleep(_WAIT_WHEN_ASKED_SECONDS)
                            continue
                        page_served = page_served or status_code is None or status_code < 400
                        current, _ = await append_screen(status_code=status_code)
                        if (status_code is None or status_code < 400) and same_page(urldefrag(page.url)[0]) == current_url:
                            observed_pages[current_url] = current
                            for source_id, link in pending_links.pop(current_url, []):
                                record_link(source_id, link, current)
                        if status_code is not None and status_code >= 400:
                            warnings.append(f"{page.url} returned HTTP {status_code}")
                        if request.observe_only:
                            break

                        before_sign_in = current
                        current, auth_reason = await follow_sign_in(current)
                        if not request.skip_sign_in:
                            stop_override = stop_override or auth_reason
                        if not _same_origin(target_url, page.url):
                            continue
                        # Links already added to the queue counted against
                        # this batch's action budget. Finish visiting them.
                        queue_links(before_sign_in)
                        if current.screen_id != before_sign_in.screen_id:
                            queue_links(current)
                        auth_submit = self._auth_submit_control(current.controls, include_disabled=True) if auth_reason else None

                        # Links do not represent the whole UI. Probe every
                        # observed reversible menu, tab, filter and accordion
                        # until the request's safe action/page budget is met,
                        # then return to the original URL after each probe.
                        for control in current.controls:
                            if (
                                actions >= request.max_actions or len(screens) >= screen_limit
                                or time.perf_counter() >= crawl_deadline or stop_requested()
                            ):
                                break
                            if not self._safe_probe_control(
                                control, test_system=complete_transactions or control.control_id in view_links,
                            ):
                                continue
                            if control.control_id in link_targets.get(current.screen_id, {}):
                                continue
                            if auth_submit and control.control_id == auth_submit.control_id:
                                continue
                            probe_key = f"{current.screen_id}:{control.control_id}"
                            if probe_key in probed_controls:
                                continue
                            probed_controls.add(probe_key)
                            try:
                                locator = await _observed_element(page, control.locators[0].value)
                                if await asyncio.wait_for(locator.count(), timeout=_BROWSER_CALL_SECONDS) != 1 or not (
                                    await asyncio.wait_for(locator.is_visible(), timeout=_BROWSER_CALL_SECONDS)
                                ):
                                    continue
                                in_menu = await asyncio.wait_for(locator.evaluate(
                                    "element => Boolean(element.closest('header, nav, [role=navigation]'))"
                                ), timeout=_BROWSER_CALL_SECONDS)
                                if modules and not scope_allows_navigation(
                                    modules, control.semantic_label, inside=current.in_requested_scope,
                                    global_navigation=in_menu,
                                ):
                                    continue
                                if in_menu and control.control_id in tried_in_menu:
                                    continue
                                tried_in_menu.add(control.control_id)
                                base_url = page.url
                                await locator.click(timeout=10000)
                                actions += 1
                                try:
                                    await page.wait_for_load_state("domcontentloaded", timeout=3000)
                                except Exception:
                                    pass
                                dialogs[:] = [item for item in dialogs if not _answers_the_user(item)]
                                probe_screen, duplicate = await append_screen(opened_by=control.semantic_label, within_module=bool(
                                    modules and not is_transit(control.semantic_label) and (
                                        current.in_requested_scope or matches_module(modules, control.semantic_label)
                                    ),
                                ))
                                transitions.append(
                                    {
                                        "from_screen_id": current.screen_id,
                                        "to_screen_id": probe_screen.screen_id,
                                        "control_id": control.control_id,
                                        "control_label": control.semantic_label,
                                        "action": "tap",
                                        "duplicate_state": duplicate,
                                    }
                                )
                                if _same_origin(target_url, page.url) and self._sign_in_fields(probe_screen.controls):
                                    before_sign_in = probe_screen
                                    probe_screen, auth_reason = await follow_sign_in(probe_screen)
                                    if not request.skip_sign_in:
                                        stop_override = stop_override or auth_reason
                                    queue_links(before_sign_in)
                                    if probe_screen.screen_id != before_sign_in.screen_id:
                                        queue_links(probe_screen)
                                elif not duplicate and _same_origin(target_url, page.url):
                                    # A category or tab can list pages that no other view links to.
                                    queue_links(probe_screen)
                                if probe_screen.url and _same_origin(target_url, probe_screen.url):
                                    normalized_probe_url = same_page(urldefrag(probe_screen.url)[0])
                                    if normalized_probe_url not in visited and normalized_probe_url not in queue:
                                        queue.append(normalized_probe_url)
                                await page.goto(
                                    base_url,
                                    wait_until="domcontentloaded",
                                    timeout=self.settings.AUTOPILOT_WEB_TIMEOUT_SECONDS * 1000,
                                )
                            except asyncio.TimeoutError:
                                raise
                            except Exception as exc:
                                warnings.append(
                                    f"Could not safely probe {control.semantic_label}: {type(exc).__name__}: {str(exc)[:120]}"
                                )
                    except Exception as exc:
                        crashed = "crashed" in str(exc).lower()
                        if crashed or type(exc).__name__ == "TimeoutError":
                            # Raised by Playwright and by asyncio. A page whose
                            # script never yields blocks every later call, so
                            # continue in a new tab with the same session.
                            warnings.append(
                                f"{current_url} {'used too much memory' if crashed else 'stopped responding'}, "
                                "so discovery moved on to the next page."
                            )
                            await _close_quietly(page.close())
                            page = await open_page()
                            continue
                        if "ERR_NAME_NOT_RESOLVED" in str(exc):
                            warnings.append(f"The address of {current_url} could not be found. Check it for a typing mistake.")
                        else:
                            warnings.append(f"Could not inspect {current_url}: {type(exc).__name__}: {str(exc)[:180]}")

            async def follow_transactions() -> None:
                journey_page = await context.new_page()
                messages: list[str] = []
                journey_page.on("dialog", partial(self._accept_dialog, messages, self._protected_values(input_values)))
                await WebTransactionExplorer(
                    journey_page, self._controls, partial(_same_origin, target_url), messages, stop_requested,
                    partial(self._opening_path, self._dialog_openers(screens, transitions)),
                ).explore(screens, journeys, timeout_ms=self.settings.AUTOPILOT_WEB_TIMEOUT_SECONDS * 1000)

            try:
                while True:
                    ended = await _finish_by(crawl(), crawl_deadline)
                    if ended == _CRAWL_LOW_MEMORY and current_page_url:
                        if current_page_url in interrupted:
                            warnings.append(f"{current_page_url} needs more memory than the server has, so it was left out.")
                        else:
                            # Look at this page again, without its pictures.
                            interrupted.add(current_page_url)
                            visited.discard(current_page_url)
                            queue.insert(0, current_page_url)
                    memory_is_short = ended == _CRAWL_LOW_MEMORY or (
                        ended is None and not refusal and (memory_used_share() or 0) >= _BROWSER_RESTART_SHARE
                    )
                    if (
                        not memory_is_short or not queue or stop_requested() or request.observe_only and screens
                        or len(screens) >= screen_limit
                        or time.perf_counter() >= crawl_deadline or browser_restarts >= _MAX_BROWSER_RESTARTS
                    ):
                        break
                    if not await restart_browser():
                        ended = _CRAWL_LOW_MEMORY
                        break
                if ended and not stop_requested():
                    stop_override = ended
                if similar_left:
                    warnings[:] = [item for item in warnings if not item.startswith("Opened up to ")]
                    warnings.append(
                        f"Opened up to {_PAGES_OF_A_KIND} pages of each kind, such as products. "
                        "The links to more pages of the same kind were left out."
                    )
                reached_budget = bool(memory_is_short and queue) or ended == _CRAWL_LOW_MEMORY or len(screens) >= screen_limit or actions >= request.max_actions or time.perf_counter() >= crawl_deadline
                stop_reason = refusal or stop_override or (
                    "Observe-only discovery captured the initial page"
                    if request.observe_only
                    else f"Reached max_screens={request.max_screens}"
                    if len(screens) >= screen_limit
                    else f"Reached max_actions={request.max_actions}"
                    if actions >= request.max_actions
                    else "Reached the discovery time budget"
                    if time.perf_counter() >= crawl_deadline
                    else "No additional safe same-origin pages or controls were available"
                )
                if stop_override and stop_override not in warnings:
                    warnings.append(stop_override)
                if modules and not any(screen.in_requested_scope for screen in screens):
                    warnings.append("The requested module was not observed on a reachable screen.")
                # Wait for the last pass, so that the whole site is known first.
                more_pages = ended is not None or reached_budget and len(screens) > previous_screen_count
                if complete_transactions and screens and not journeys and not refusal and not more_pages and not stop_requested():
                    if (memory_used_share() or 0) >= _BROWSER_RESTART_SHARE:
                        await restart_browser()
                    unfinished = await _finish_by(follow_transactions(), time.perf_counter() + _TRANSACTION_SECONDS)
                    if unfinished:
                        warnings.append(
                            "Some transactions were not followed to the end because the server was low on memory."
                            if unfinished == _CRAWL_LOW_MEMORY
                            else "Some transactions were not followed to the end within the time limit."
                        )
            finally:
                await _close_quietly(context.close())
        finished_at = datetime.now(timezone.utc)
        if refusal:
            # A refusal page is not a page of the app. Keep it out of the map.
            screens, transitions, reached_budget = [], [], False
        not_opened = None if screens else refusal or (
            _NOT_OPENED_LOW_MEMORY if ended == _CRAWL_LOW_MEMORY else stop_override or next(iter(warnings[-1:]), None)
        )
        made_progress = len(screens) > previous_screen_count or len(transitions) > previous_transition_count
        can_continue = reached_budget and made_progress and not request.observe_only
        status_value = "blocked" if refusal else "completed" if screens and not warnings and not can_continue else "partial" if screens else "failed"
        cursor = (
            hashlib.sha256(
                f"{job_id}|{request.continuation_token or ''}|{len(screens)}|{actions}".encode()
            ).hexdigest()[:32]
            if can_continue
            else None
        )
        return AutopilotDiscoveryResult(
            job_id=job_id,
            target_kind="web",
            target_url=target_url,
            provider="playwright",
            status=status_value,
            started_at=started_at.isoformat(),
            finished_at=finished_at.isoformat(),
            duration_seconds=round(time.perf_counter() - started, 2),
            device_name="Chromium (headless)",
            observe_only=request.observe_only,
            full_uat_exploration=request.full_uat_exploration,
            web_journeys=journeys,
            screen_count=len(screens),
            control_count=sum(len(screen.controls) for screen in screens),
            safe_control_count=sum(sum(control.risk == "safe" for control in screen.controls) for screen in screens),
            blocked_control_count=sum(sum(control.risk == "blocked" for control in screen.controls) for screen in screens),
            actions_attempted=actions,
            stop_reason=stop_reason,
            target_ready=bool(screens),
            interactive_surface_ready=bool(screens),
            authenticated_surface_observed=authenticated,
            checkpoint_message=not_opened or (
                "The browser provider did not expose an interactive page. Check the selected website and browser session, then retry discovery."
                if not screens
                else None
            ),
            target_identity=urlparse(target_url).netloc if screens else None,
            target_identity_reason=not_opened or (
                None if screens else "The browser provider did not expose a readable page for the selected website."
            ),
            screens=screens,
            transitions=transitions,
            input_requests=self._runtime_input_requests(screens),
            warnings=warnings,
            error=not_opened or (None if screens else "No website page could be inspected."),
            exploration_cursor=cursor,
            can_continue=can_continue,
            visited_screen_count=len(screens),
            unvisited_edge_count=max(0, len(queue)),
            unopened_links=self._unopened_links(queue, pending_links, visited) if screens else [],
        )

    @staticmethod
    def _unopened_links(
        queue: Iterable[str], pending: Mapping[str, list[tuple[str, DiscoveredControl]]], visited: set[str],
    ) -> list[UnopenedLink]:
        links = [
            UnopenedLink(address=address, screen_id=screen_id, control_id=control.control_id)
            for address, sources in pending.items() if address not in visited for screen_id, control in sources
        ]
        return [*links, *(UnopenedLink(address=address) for address in queue if address not in pending)][:_MAX_UNOPENED_LINKS]

    async def _open_observed_case_page(
        self, page, start_url: str, destination: str, discovery: AutopilotDiscoveryResult,
        inputs: Mapping[str, str],
        *, destination_screen: DiscoveredScreen | None = None,
    ):
        """Reopen a grounded module page using the target's observed sign-in form."""
        settings_timeout = self.settings.AUTOPILOT_WEB_TIMEOUT_SECONDS * 1000
        screens = {screen.screen_id: screen for screen in discovery.screens}
        destination_fields = self._sign_in_fields(destination_screen.controls) if destination_screen else []
        otp_destination_fields = (
            {field.control_id for field in destination_fields}
            if any(self._credential_hint(field) == "otp" for field in destination_fields)
            else set()
        )
        opening_steps = {
            (screens[transition.from_screen_id].url, transition.control_id)
            for transition in discovery.transitions
            if transition.action == "tap" and transition.from_screen_id in screens and transition.to_screen_id in screens
            and not self._sign_in_fields(screens[transition.from_screen_id].controls)
            and self._sign_in_fields(screens[transition.to_screen_id].controls)
        }
        opened_sign_in = False
        for _ in range(4):
            if not _same_origin(start_url, page.url):
                raise ProviderLifecycleUnavailable("The web sign-in left the selected application.")
            live = self._ensure_auth_input_semantics(await self._controls(page))
            fields = self._sign_in_fields(live)
            field_ids = {field.control_id for field in fields}
            # A case that inspects the observed verification page has already
            # reached its starting state. A later protected page still needs
            # the code, and the live field identities must match at this URL.
            if (
                otp_destination_fields and field_ids == otp_destination_fields
                and urldefrag(page.url)[0] == urldefrag(destination)[0]
            ):
                return None
            if not fields:
                opener = next((item for item in live if (page.url, item.control_id) in opening_steps
                               and self._safe_probe_control(item)), None)
                if opener and not opened_sign_in:
                    await page.locator(opener.locators[0].value).click(timeout=10_000)
                    opened_sign_in = True
                    continue
                observed_sign_in_urls = {
                    screen.url for screen in screens.values()
                    if screen.url and screen.url != page.url and _same_origin(start_url, screen.url)
                    and self._sign_in_fields(screen.controls)
                }
                if not opened_sign_in and len(observed_sign_in_urls) == 1:
                    await page.goto(observed_sign_in_urls.pop(), wait_until="domcontentloaded", timeout=settings_timeout)
                    opened_sign_in = True
                    continue
                break
            opened_sign_in = True
            observed = next((screen for screen in discovery.screens
                if screen.url == page.url and field_ids.issubset({item.control_id for item in screen.controls})), None)
            if observed is None or inputs.get("__auth_approved") != "1":
                raise ProviderLifecycleUnavailable("The observed sign-in inputs need approval before this case can run.")
            values = [self._credential_value(observed.screen_id, field, inputs) for field in fields]
            if any(value is None for value in values):
                raise ProviderLifecycleUnavailable("A required input is missing from the observed sign-in form.")
            for field, value in zip(fields, values):
                await page.locator(field.locators[0].value).fill(value)
            submit = self._auth_submit_control(self._ensure_auth_input_semantics(await self._controls(page)))
            if submit is None:
                raise ProviderLifecycleUnavailable("The observed sign-in action is unavailable.")
            await page.locator(submit.locators[0].value).click(timeout=10_000)
            await page.wait_for_load_state("domcontentloaded", timeout=settings_timeout)
            live_after = self._ensure_auth_input_semantics(await self._controls(page))
            after = {item.control_id for item in self._sign_in_fields(live_after)}
            if after == field_ids:
                raise ProviderLifecycleUnavailable("The app stayed on the same sign-in form after one submission.")
        if not _same_origin(start_url, page.url):
            raise ProviderLifecycleUnavailable("The web sign-in left the selected application.")
        response = await page.goto(destination, wait_until="domcontentloaded", timeout=settings_timeout)
        if urldefrag(page.url)[0] != urldefrag(destination)[0]:
            raise ProviderLifecycleUnavailable("The application redirected away from the observed case page.")
        return response

    @staticmethod
    def _dialog_openers(
        observed: Iterable[DiscoveredScreen], transitions: Iterable[DiscoveredTransition | dict[str, Any]],
    ) -> dict[str, tuple[str, DiscoveredControl]]:
        """The control that opened each view which has no address of its own."""
        screens = {screen.screen_id: screen for screen in observed}
        openers: dict[str, tuple[str, DiscoveredControl]] = {}
        for edge in map(DiscoveredTransition.model_validate, transitions):
            source, opened = screens.get(edge.from_screen_id), screens.get(edge.to_screen_id)
            if (
                edge.action != "tap" or source is None or opened is None or source is opened
                or opened.screen_id in openers
                # The address of an earlier screen shows that page itself.
                or opened.screen_id < source.screen_id
                or urldefrag(source.url or "")[0] != urldefrag(opened.url or "")[0]
            ):
                continue
            control = next((item for item in source.controls if item.control_id == edge.control_id), None)
            if control is not None and control.locators:
                openers[opened.screen_id] = (source.screen_id, control)
        return openers

    @staticmethod
    def _opening_path(
        openers: Mapping[str, tuple[str, DiscoveredControl]], screen_id: str,
    ) -> list[tuple[str, DiscoveredControl]]:
        path: list[tuple[str, DiscoveredControl]] = []
        while screen_id in openers and len(path) < 5:
            source_id, control = openers[screen_id]
            path.append((screen_id, control))
            screen_id = source_id
        return path[::-1]

    async def safe_suite(
        self,
        job_id: str,
        request: AutopilotSuiteRequest,
        tests: list[QTXTestIR],
        input_values: Optional[Mapping[str, str]] = None,
        sensitive_input_keys: Optional[set[str]] = None,
        *,
        discovery: AutopilotDiscoveryResult | None = None,
        on_case_progress: Callable[[int], None] | None = None,
        on_rest: Callable[[bool], None] | None = None,
        on_results: Callable[[AutopilotSuiteResult], Awaitable[AutopilotSuiteResult | None]] | None = None,
        earlier: AutopilotSuiteResult | None = None,
        run_deadline: float | None = None,
    ) -> AutopilotSuiteResult:
        """Execute non-mutating web checks and retain per-case evidence."""
        job = await self.prototype.load_job(job_id)
        target_url = request.target_url or job.get("target_url")
        if not target_url:
            raise RuntimeError("Website target URL is missing")
        target_url = self.prototype.validate_web_url(
            str(target_url), allow_private=self.settings.APP_ENV == "local"
        )
        started_at = datetime.now(timezone.utc)
        started = time.perf_counter()
        results: list[AutopilotSuiteTestResult] = []
        input_values = input_values or {}
        sensitive_input_keys = sensitive_input_keys or set()
        scoped = bool((job.get("setup_profile") or {}).get("scope_modules"))
        eligible_pages = {
            screen.url for screen in discovery.screens if screen.url
            and _same_origin(target_url, screen.url) and (not scoped or screen.in_requested_scope)
        } if discovery else set()
        opened_pages = {
            screen.url for screen in discovery.screens if screen.url in eligible_pages
            and not any("returned HTTP" in issue for issue in screen.observed_issues)
        } if discovery else set()
        # A guest run of guest pages has no sign-in to replay and nothing private to hide.
        guest_run = bool(request.skip_sign_in and discovery and not discovery.authenticated_surface_observed)
        sign_in_observed = bool(discovery and not guest_run and any(
            self._sign_in_fields(screen.controls) for screen in discovery.screens
        ))
        screens = {screen.screen_id: screen for screen in discovery.screens} if discovery else {}
        openers = self._dialog_openers(discovery.screens, discovery.transitions) if discovery else {}
        signed_in_context = None
        signed_in_page = None
        sign_in_unavailable = False
        restarted_at = -1
        without_room = 0
        rests = 0
        postponed: set[str] = set()
        without_pictures = False
        paused: Optional[str] = None
        out_of_time = False
        videos = 0
        looked_at: _LookedAtPage | None = None
        if earlier is not None:
            # The server restarted during this run. Its finished cases are not repeated.
            planned = {test.test_id for test in tests}
            results.extend(result for result in earlier.tests if result.test_id in planned)
            started_at = datetime.fromisoformat(earlier.started_at)
            started -= earlier.duration_seconds
        finished_before = {result.test_id for result in results}
        saved_count, saved_at = len(results), time.perf_counter()
        if on_case_progress is not None and results:
            on_case_progress(len(results))

        def summary(sending: QTXTestIR | None = None) -> AutopilotSuiteResult:
            return summary_of(self._with_transaction_on_its_way(results, sending))

        def summary_of(results: list[AutopilotSuiteTestResult]) -> AutopilotSuiteResult:
            passed = sum(item.status == "passed" for item in results)
            failed = sum(item.status == "failed" for item in results)
            return AutopilotSuiteResult(
                job_id=job_id,
                target_kind="web",
                target_url=target_url,
                provider="playwright",
                status="passed" if results and passed == len(results)
                else "partial" if passed or failed and passed + failed < len(results) else "failed" if failed else "blocked",
                started_at=started_at.isoformat(),
                finished_at=datetime.now(timezone.utc).isoformat(),
                duration_seconds=round(time.perf_counter() - started, 2),
                device_name="Chromium (headless)",
                selected_count=len(tests),
                remaining_count=len(tests) - len(results),
                sign_in_required=sign_in_unavailable and not request.skip_sign_in,
                executed_count=passed + failed,
                passed_count=passed,
                failed_count=failed,
                skipped_count=len(results) - passed - failed,
                deferred_count=0,
                promoted_count=0,
                bucket_counts=self._bucket_counts(tests),
                error=paused,
                tests=list(results),
            )

        async def stop_looking() -> None:
            nonlocal looked_at
            if looked_at is not None:
                closing, looked_at = looked_at.context.close(), None
                await _close_quietly(closing)

        evidence_root = self.prototype._job_dir(job_id) / "evidence" / "web-suite" / uuid4().hex
        async with self._playwright_context() as (manager, browser):
            pending = deque(
                test for test in (tests if sign_in_observed else _looks_together(tests)) if test.test_id not in finished_before
            )
            retried: set[str] = set()

            async def fresh_browser() -> None:
                nonlocal browser, looked_at, restarted_at, signed_in_context, signed_in_page
                signed_in_context = signed_in_page = looked_at = None
                restarted_at = len(results)
                try:
                    browser = await self._restart_browser(manager, browser)
                except Exception:
                    logger.warning("Autopilot could not start its browser, so it tries once more", exc_info=True)
                    await asyncio.sleep(_STOP_GRACE_SECONDS)
                    browser = await self._restart_browser(manager, browser)

            while pending and paused is None:
                if on_results is not None and len(results) > saved_count and (
                    time.perf_counter() - saved_at >= _SAVE_RESULTS_SECONDS
                ):
                    if (memory_used_share() or 0) >= _BROWSER_RESTART_SHARE:
                        # Saving needs memory as well, and nothing interrupts it.
                        await fresh_browser()
                    saved = await on_results(summary())
                    if saved is not None and len(saved.tests) == len(results):
                        # The saved results point to stored evidence.
                        results = list(saved.tests)
                    saved = None
                    release_unused_memory()
                    saved_count, saved_at = len(results), time.perf_counter()
                test = pending.popleft()
                # A transaction cannot be tried twice, so it starts with more room.
                sends = any(step.action == "assert_confirmation" for step in test.steps)
                if len(results) > restarted_at and (
                    (memory_used_share() or 0) >= (_TRANSACTION_START_SHARE if sends else _BROWSER_RESTART_SHARE)
                ):
                    await fresh_browser()
                if sends and on_results is not None:
                    # If the server is lost now, nobody can tell whether the transaction was sent.
                    await on_results(summary(sending=test))
                if stop_requested() or (sign_in_unavailable and not request.skip_sign_in):
                    break
                if run_deadline is not None and results and time.perf_counter() >= run_deadline:
                    out_of_time = True
                    break
                test_started = time.perf_counter()
                status_value = "passed"
                error = None
                safe_test_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", test.test_id)[:100]
                evidence_dir = evidence_root / safe_test_id
                evidence_dir.mkdir(parents=True, exist_ok=True)
                actions: list[dict[str, Any]] = []
                evidence: dict[str, Any] = {
                    "provider": "playwright",
                    "target_url": target_url,
                    "read_only": True,
                    "evidence_dir": str(evidence_dir),
                    "actions": actions,
                }
                video_requested = self._is_video_case(test)
                # Keep recordings for non-sensitive synthetic probes.  A case
                # that needs a user-provided value (or authentication) is
                # still privacy-protected and will not persist a video.
                sensitive_case = bool(
                    test.requires_auth
                    or any(step.action == "fill" and not step.value for step in test.steps)
                )
                first_screen = next((screens[step.screen_id] for step in test.steps if step.screen_id in screens), None)
                start_url = first_screen.url if first_screen and first_screen.url else test.page_url
                destination = start_url if start_url in eligible_pages and start_url != target_url else None
                if destination and sign_in_observed:
                    sensitive_case = True
                # A case about the sign-in page starts signed out. Signing in first
                # would redirect it away from the page it checks.
                sign_in_page_fields = self._sign_in_fields(first_screen.controls) if first_screen else []
                if any(self._credential_hint(field) == "otp" for field in sign_in_page_fields):
                    sign_in_page_fields = []
                share_sign_in = bool(destination and sign_in_observed and not sign_in_page_fields and test.bucket not in {
                    "security", "installation", "permissions", "resilience", "integration", "sit", "uat",
                })
                if sensitive_case:
                    # Never start a recording for a journey that can contain a
                    # user-provided credential/OTP or other saved sensitive
                    # value. Functional evidence remains available for the
                    # non-sensitive continuation cases.
                    video_requested = False
                video_status: str | None = None
                if video_requested and is_small_server():
                    # A recording takes the memory that the page itself needs.
                    video_requested = False
                    evidence["video_status"] = "not_recorded_small_server"
                elif video_requested and videos >= self.settings.AUTOPILOT_VIDEO_MAX_ASSETS:
                    # The report keeps no more recordings than this.
                    video_requested = False
                    evidence["video_status"] = "not_persisted_limit"
                look_key = (
                    (urldefrag(destination or target_url)[0], first_screen.screen_id if first_screen else "")
                    if not sign_in_observed and _only_looks(test) else None
                )
                if looked_at is not None and (looked_at.key != look_key or looked_at.page.is_closed()):
                    await stop_looking()
                shared_page = looked_at
                view_opened = False
                context = None
                page = None
                dialogs: list[str] = []
                selected_options: dict[str, str] = {}
                journey_messages: list[str] = []
                follows_transaction = any(step.action == "assert_confirmation" for step in test.steps)
                evidence["read_only"] = not follows_transaction
                dialog_handler = (
                    partial(self._accept_dialog, journey_messages, self._protected_values(input_values))
                    if follows_transaction
                    else partial(self._record_dialog, dialogs, self._protected_values(input_values))
                )
                reused_context = share_sign_in and signed_in_context is not None
                replaying_sign_in = False
                page_loaded = shared_page is not None
                not_checked: Optional[str] = None
                guard = _CaseGuard()
                try:
                    context_options: dict[str, Any] = {"ignore_https_errors": False}
                    if video_requested:
                        video_dir = evidence_dir / "video"
                        video_dir.mkdir(parents=True, exist_ok=True)
                        context_options.update(
                            {
                                "record_video_dir": str(video_dir),
                                "record_video_size": {
                                    "width": min(1024, self.settings.AUTOPILOT_VIDEO_WIDTH),
                                    "height": min(768, self.settings.AUTOPILOT_VIDEO_HEIGHT),
                                },
                            }
                        )
                    if reused_context:
                        context = signed_in_context
                    elif shared_page is not None:
                        context = shared_page.context
                    else:
                        try:
                            context = await asyncio.wait_for(
                                browser.new_context(**context_options), timeout=_BROWSER_CALL_SECONDS,
                            )
                        except Exception:
                            if not video_requested:
                                raise
                            video_status = "unsupported"
                            context = await browser.new_context(ignore_https_errors=False)
                        await context.route("**/*", self._route_handler(images=not without_pictures))
                    guard.context = context
                    page = (
                        signed_in_page if reused_context else shared_page.page if shared_page is not None
                        else await context.new_page()
                    )
                    page.on("dialog", dialog_handler)
                    navigation_timeout = self.settings.AUTOPILOT_WEB_TIMEOUT_SECONDS * 1000
                    if shared_page is not None:
                        response = shared_page.response
                    else:
                        requests = _PageRequests(page) if look_key else None
                        response = await page.goto(
                            destination or target_url,
                            wait_until="domcontentloaded",
                            timeout=navigation_timeout,
                        )
                        page_loaded = True
                        if requests is not None:
                            await requests.settle()
                    if discovery and destination and sign_in_observed:
                        redirected = urldefrag(page.url)[0] != urldefrag(destination)[0]
                        denied = response is not None and response.status in {401, 403}
                        live_fields = self._sign_in_fields(self._ensure_auth_input_semantics(await self._controls(page)))
                        on_login = bool(live_fields)
                        at_sign_in_page = bool(sign_in_page_fields) and not redirected and not denied and (
                            {field.control_id for field in live_fields}
                            == {field.control_id for field in sign_in_page_fields}
                        )
                        if (redirected or denied or on_login) and not at_sign_in_page:
                            if sign_in_unavailable:
                                raise ProviderLifecycleUnavailable(
                                    "An earlier case could not restore sign-in. Review the sign-in status or Test Data."
                                )
                            replaying_sign_in = True
                            await page.goto(target_url, wait_until="domcontentloaded", timeout=navigation_timeout)
                            response = await self._open_observed_case_page(
                                page, target_url, destination, discovery, input_values, destination_screen=first_screen,
                            )
                            evidence["sign_in_replayed"] = True
                            replaying_sign_in = False
                        elif reused_context:
                            evidence["authenticated_session_reused"] = True
                    if destination and urldefrag(page.url)[0] != urldefrag(destination)[0]:
                        raise ProviderLifecycleUnavailable("The application redirected away from the observed case page.")
                    status_code = response.status if response is not None else None
                    evidence.update({"status_code": status_code, "url": page.url, "title": (await page.title())[:300]})
                    if not _same_origin(target_url, page.url):
                        raise ProviderLifecycleUnavailable("The application redirected away from the selected website.")
                    if dialogs:
                        raise AssertionError(dialogs[0])
                    if status_code == 429 or status_code == 403 and (destination or target_url) == target_url:
                        raise ProviderLifecycleUnavailable(
                            f"The website refused QTXpert's automated browser (HTTP {status_code}), so this case was not checked."
                        )
                    if status_code is not None and status_code >= 400:
                        raise AssertionError(f"Website returned HTTP {status_code}")
                    actions.append({"action": "navigate", "screen_id": first_screen.screen_id if first_screen else None})
                    opening = self._opening_path(openers, first_screen.screen_id if first_screen else "")
                    for opened_id, opener in opening if shared_page is None else []:
                        # The screen is a dialog or view that a control opens on this page.
                        element = page.locator(f"{opener.locators[0].value} >> visible=true").first
                        try:
                            await element.click(timeout=10_000)
                        except Exception:
                            raise ProviderLifecycleUnavailable(
                                f"{opener.semantic_label} did not open the view that this case checks."
                            ) from None
                        dialogs[:] = [item for item in dialogs if not _answers_the_user(item)]
                        actions.append({"action": "open", "target": opener.semantic_label, "screen_id": opened_id})
                    view_opened = not dialogs
                    if share_sign_in:
                        signed_in_context = context
                        signed_in_page = page
                    for step in test.steps:
                        if step.action in {"launch_app", "inspect_ui", "capture_evidence"}:
                            continue
                        action = {"action": step.action, "target": step.target, "screen_id": step.screen_id}
                        if step.action in _SITE_CHECKS:
                            actions.append(action)
                            await self._check_site(page, step.action, target_url, opened_pages, evidence, evidence_dir)
                            continue
                        if step.action == "wait_for_state":
                            await page.wait_for_load_state(
                                "domcontentloaded",
                                timeout=min(120000, int(step.timeout_ms or 1000)),
                            )
                            actions.append(action)
                            continue
                        if step.action == "assert_business_text":
                            try:
                                await page.get_by_text(step.assertion or "", exact=True).first.wait_for(
                                    state="visible", timeout=5000,
                                )
                            except Exception:
                                raise AssertionError("The business-confirmed text was not visible.") from None
                            evidence["business_confirmation_visible"] = True
                            actions.append(action)
                            continue
                        if step.action == "assert_confirmation":
                            if not await self._confirmation_appeared(page, step.assertion or "", journey_messages):
                                raise AssertionError(
                                    f"The website did not confirm the transaction with \"{step.assertion}\"."
                                )
                            evidence["transaction_confirmed"] = True
                            actions.append(action)
                            continue
                        if step.action not in {
                            "check",
                            "tap",
                            "click",
                            "assert_visible",
                            "assert_text",
                            "assert_url",
                            "assert_value",
                            "assert_hidden",
                            "fill",
                            "clear",
                            "select",
                            "assert_validation_feedback",
                        }:
                            raise AssertionError(f"Website runner cannot validate action: {step.action}")
                        if step.action == "assert_validation_feedback":
                            if step.locator_strategy == "css" and step.locator_value:
                                field = page.locator(step.locator_value)
                                if await field.count() != 1 or not await field.is_visible():
                                    raise AssertionError(f"The validation field is missing or ambiguous: {step.target}")
                                if await field.evaluate(
                                    "el => el.getAttribute('aria-invalid') === 'true' || Boolean(el.validationMessage)"
                                ):
                                    evidence["field_validation_observed"] = True
                                    actions.append(action)
                                    continue
                                if step.assertion and step.assertion.startswith("maxlength:"):
                                    limit = int(step.assertion.partition(":")[2])
                                    if len(await field.input_value()) == limit:
                                        evidence["field_validation_observed"] = True
                                        actions.append(action)
                                        continue
                                raise AssertionError(f"No field-level validation feedback was observed for {step.target}.")
                            # Look for an explicit validation affordance rather
                            # than treating a successful DOM interaction as a
                            # pass.  Missing feedback is a useful, actionable
                            # failure for the product team.
                            validation = page.locator(
                                ':is([aria-invalid="true"], [role="alert"], .error, .invalid, '
                                '[data-testid*="error" i], [class*="error" i]):visible'
                            )
                            if await validation.count() == 0:
                                body_text = (await page.locator("body").inner_text()).lower()
                                markers = ("invalid", "error", "required", "warning", "incorrect", "not valid", "must ")
                                if not any(marker in body_text for marker in markers):
                                    raise AssertionError(
                                        f"No validation feedback was visible after exercising {step.target or 'the field'}"
                                    )
                            evidence["field_validation_observed"] = True
                            actions.append(action)
                            continue
                        if step.locator_strategy != "css" or not step.locator_value:
                            raise AssertionError("A deterministic CSS locator is required for this journey")
                        if step.action == "assert_hidden":
                            try:
                                await page.locator(f"{step.locator_value} >> visible=true").first.wait_for(
                                    state="hidden", timeout=8000,
                                )
                            except Exception:
                                raise AssertionError(f"The view stayed open after {step.target} was pressed.") from None
                            actions.append(action)
                            continue
                        if not follows_transaction:
                            # Many pages draw their content after they have loaded.
                            try:
                                await page.locator(f"{step.locator_value} >> visible=true").first.wait_for(
                                    state="visible", timeout=8000,
                                )
                            except Exception:
                                pass
                        element = await _observed_element(page, step.locator_value)
                        if follows_transaction:
                            # The previous step may still be opening a dialog or page.
                            try:
                                await element.first.wait_for(state="visible", timeout=10_000)
                            except Exception:
                                raise AssertionError(f"The transaction did not reach {step.target}.") from None
                        if await element.count() != 1:
                            raise AssertionError(f"Journey control is missing or ambiguous: {step.target}")
                        if not await element.is_visible():
                            raise AssertionError(f"Journey control is not visible: {step.target}")
                        if step.action in {"tap", "click"}:
                            await element.click(timeout=10000)
                            if follows_transaction:
                                try:
                                    await page.wait_for_load_state("networkidle", timeout=3000)
                                except Exception:
                                    pass
                            if not _same_origin(target_url, page.url):
                                raise AssertionError("Journey navigated outside the selected website")
                            expected_screen = screens.get(step.expected_resulting_screen_id or "")
                            if expected_screen and expected_screen.url and _page_key(page.url) != _page_key(expected_screen.url):
                                try:
                                    await page.wait_for_url(
                                        lambda url: _page_key(url) == _page_key(expected_screen.url), wait_until="domcontentloaded", timeout=5000,
                                    )
                                except Exception:
                                    raise AssertionError(f"{step.target} did not open its observed destination.") from None
                        elif step.action == "fill":
                            value = step.value or input_values.get(step.input_key or "")
                            if value is None or not str(value).strip():
                                raise AssertionError(
                                    f"No approved value is available for {step.target or 'the field'}"
                                )
                            options = await element.evaluate(
                                "el => el.tagName === 'SELECT' ? [...el.options]"
                                ".filter(o => !o.disabled && o.value.trim())"
                                ".map(o => ({value: o.value, label: o.label})) : null"
                            )
                            if options is None:
                                await element.fill(str(value))
                            else:
                                match = next((o["value"] for o in options if value in (o["value"], o["label"])), None)
                                if match is None and test.synthetic_data_strategy == "valid_field_probe" and options:
                                    # Sample text is never an option, so use a real one.
                                    match = options[0]["value"]
                                if match is None:
                                    raise AssertionError(f"The saved value is not an option in {step.target or 'the list'}")
                                await element.select_option(value=match, timeout=10_000)
                                selected_options[step.locator_value] = match
                            # Trigger client-side blur/validation without
                            # submitting the form or changing server state.
                            await element.evaluate("el => el.blur()")
                        elif step.action == "clear":
                            await element.fill("")
                        elif step.action == "check":
                            await element.check(timeout=10_000)
                        elif step.action == "assert_value":
                            value = selected_options.get(
                                step.locator_value, step.value or input_values.get(step.input_key or ""),
                            )
                            observed = await element.evaluate(
                                "el => ({value: el.isContentEditable ? el.innerText : el.value, "
                                "invalid: el.getAttribute('aria-invalid') === 'true' || el.validity?.valid === false})"
                            )
                            if value is None or observed["value"] != value or observed["invalid"]:
                                raise AssertionError(f"{step.target} did not retain the test input in a valid state.")
                            evidence["field_validation_observed"] = True
                        elif step.action == "select":
                            option = str(step.value or "").strip()
                            if not option:
                                raise AssertionError(f"No safe option was supplied for {step.target or 'the select'}")
                            await element.select_option(option)
                        elif step.action == "assert_text":
                            expected_text = str(step.assertion or step.value or step.description or "").strip()
                            actual_text = await element.inner_text()
                            if expected_text and expected_text.casefold() not in actual_text.casefold():
                                raise AssertionError(f"Expected text was not visible for {step.target or 'the control'}")
                        elif step.action == "assert_url":
                            expected_url = str(step.assertion or step.value or "").strip()
                            if expected_url and expected_url not in page.url:
                                raise AssertionError("The observed URL did not match the grounded expectation")
                        actions.append(action)
                        if step.action in {"tap", "click"}:
                            answers = [item for item in dialogs if _answers_the_user(item)]
                            if answers:
                                evidence.setdefault("app_messages", []).extend(
                                    item.removeprefix(_ALERT_PREFIX).strip() for item in answers
                                )
                                dialogs[:] = [item for item in dialogs if item not in answers]
                        if dialogs:
                            raise AssertionError(dialogs[0])
                    # Every executed web case gets its own screenshot and HTML
                    # snapshot.  The API replaces these temporary paths with
                    # repository asset IDs before returning the result.
                    # A journey that typed a password, OTP or another saved
                    # sensitive value is still executed, but its post-input
                    # screenshot/DOM/video are deliberately suppressed.
                    touched_sensitive = any(
                        step.action == "fill" and step.input_key in sensitive_input_keys
                        for step in test.steps
                    )
                    if touched_sensitive or (destination and sign_in_observed):
                        evidence["sensitive_input_evidence_suppressed"] = True
                    else:
                        screenshot_path = evidence_dir / "screenshot.png"
                        page_source_path = evidence_dir / "page-source.html"
                        captured_screenshot, screenshot_warning = await _capture_screenshot(page, screenshot_path)
                        if captured_screenshot:
                            evidence["screenshot_path"] = captured_screenshot
                        if screenshot_warning:
                            evidence["screenshot_warning"] = screenshot_warning
                        page_source_path.write_text(_redact_html(await page.content()), encoding="utf-8")
                        evidence["page_source_path"] = str(page_source_path)
                    if test.bucket == "accessibility":
                        # An earlier plan has a case for each control. Its last step names that control.
                        target_selector = next((
                            step.locator_value for step in reversed(test.steps)
                            if step.action == "assert_visible" and step.locator_strategy == "css" and step.locator_value
                        ), None) if not test.title.startswith("Everything on ") else None
                        elements = await page.locator(f"{target_selector} >> visible=true" if target_selector else
                            "a:visible,button:visible,input:visible,select:visible,textarea:visible,[role=button]:visible,[role=tab]:visible"
                        ).all()
                        unnamed = [
                            element for element in elements if not _NAMED_ROLE.match(await element.aria_snapshot(timeout=3000))
                        ]
                        evidence["unnamed_controls"] = len(unnamed)
                        if unnamed:
                            examples = [
                                _redact_html(await element.evaluate("el => el.cloneNode(false).outerHTML"))[:120] for element in unnamed[:3]
                            ]
                            raise AssertionError(
                                f"{len(unnamed)} interactive control(s) have no accessible name: {', '.join(examples)}"
                            )
                    if test.bucket == "security":
                        if response is None:
                            raise ProviderLifecycleUnavailable(
                                "No HTTP navigation response was available for the security-header check."
                            )
                        evidence["security_headers"] = {
                            key: response.headers.get(key)
                            for key in (
                                "strict-transport-security",
                                "content-security-policy",
                                "x-frame-options",
                                "x-content-type-options",
                                "referrer-policy",
                                "permissions-policy",
                            )
                        }
                except ProviderLifecycleUnavailable as exc:
                    status_value = "blocked"
                    error = str(exc)
                    sign_in_unavailable = sign_in_unavailable or replaying_sign_in
                except AssertionError as exc:
                    status_value, error = "failed", str(exc)[:1200]
                except Exception as exc:
                    status_value, error = "failed", f"{type(exc).__name__}: {str(exc)[:1200]}"
                    if guard.reason is None:
                        if "crashed" in str(exc).lower() or not await self._browser_answers(browser):
                            not_checked = _BROWSER_LOST
                        elif not page_loaded and type(exc).__name__ == "TimeoutError":
                            not_checked = _PAGE_NOT_LOADED
                        elif type(exc).__name__ == "TimeoutError" and (
                            guard.short_of_memory or test.test_id not in retried and not follows_transaction
                        ):
                            # A fault in the website shows again on a second try.
                            not_checked = _TOO_SLOW
                finally:
                    await guard.finish()
                    not_checked = guard.reason or not_checked
                    if guard.highest_share:
                        # Shows afterwards which case needed the most memory.
                        evidence["server_memory_percent"] = round(guard.highest_share * 100)
                    if not_checked:
                        status_value, error = "blocked", not_checked
                        if context is signed_in_context:
                            signed_in_context = signed_in_page = None
                    if status_value == "failed" and not evidence.get("screenshot_path"):
                        if sensitive_case:
                            evidence["screenshot_status"] = "suppressed_sensitive_input"
                        elif page is not None:
                            captured, warning = await _capture_screenshot(page, evidence_dir / "failure.png")
                            if captured:
                                evidence["screenshot_path"] = captured
                            else:
                                evidence["screenshot_status"] = "capture_unavailable"
                            if warning:
                                evidence["screenshot_warning"] = warning
                    if dialogs:
                        evidence["browser_dialogs"] = list(dict.fromkeys(dialogs))
                    if signed_in_context is not None and context is signed_in_context:
                        if page is not None:
                            page.remove_listener("dialog", dialog_handler)
                    elif look_key and view_opened and not dialogs and guard.reason is None:
                        page.remove_listener("dialog", dialog_handler)
                        looked_at = _LookedAtPage(look_key, context, page, response)
                    elif context is not None:
                        looked_at = None
                        # Playwright finalizes the WebM only when its
                        # context closes. Resolve the path afterwards.
                        await _close_quietly(context.close())
                    if video_requested and video_status != "unsupported":
                        if sensitive_case:
                            video_status = "suppressed_sensitive_input"
                        elif page is not None and getattr(page, "video", None) is not None:
                            try:
                                raw_path = await asyncio.wait_for(page.video.path(), timeout=_BROWSER_CALL_SECONDS)
                                video_path = Path(str(raw_path))
                                if video_path.is_file() and video_path.stat().st_size <= self.settings.AUTOPILOT_VIDEO_MAX_BYTES:
                                    evidence["video_path"] = str(video_path)
                                    video_status = "captured"
                                    videos += 1
                                else:
                                    try:
                                        video_path.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                                    video_status = "too_large"
                            except Exception:
                                video_status = video_status or "unavailable"
                    if video_requested and video_status:
                        evidence["video_status"] = video_status
                if not_checked in {_CASE_LOW_MEMORY, _BROWSER_LOST}:
                    without_pictures = True
                    without_room += 1
                elif not_checked is None:
                    without_room = rests = 0
                if not_checked in {_CASE_LOW_MEMORY, _BROWSER_LOST, _PAGE_NOT_LOADED, _TOO_SLOW} and not stop_requested():
                    # Try once more in a fresh browser. A transaction is never sent twice.
                    sent = follows_transaction and page_loaded
                    try_again = test.test_id not in retried and not sent
                    if try_again:
                        retried.add(test.test_id)
                        pending.appendleft(test)
                    elif not_checked in {_CASE_LOW_MEMORY, _BROWSER_LOST} and test.test_id not in postponed and not sent:
                        # The other cases come first. This one gets two more tries after them.
                        postponed.add(test.test_id)
                        retried.discard(test.test_id)
                        pending.append(test)
                        try_again = True
                    if without_room >= 2 * _REST_AFTER_CASES:
                        without_room = 0
                        rests += 1
                        if rests < _MAX_RESTS:
                            await _close_quietly(browser.close())
                            if on_rest is not None:
                                on_rest(True)
                            await self._wait_for_room()
                            if on_rest is not None:
                                on_rest(False)
                    try:
                        await fresh_browser()
                    except Exception:
                        logger.exception("Autopilot could not start its browser again")
                        rests = _MAX_RESTS
                    if rests >= _MAX_RESTS and pending:
                        paused = (
                            "The run paused because QTXpert's server ran out of memory. "
                            f"{len(pending)} of {len(tests)} cases were not checked. "
                            "The results so far are saved. This is not a fault in the website."
                        )
                    if try_again:
                        continue
                results.append(
                    AutopilotSuiteTestResult(
                        test_id=test.test_id,
                        title=test.title,
                        status=status_value,
                        bucket=test.bucket,
                        readiness=test.readiness,
                        dependency=test.dependency,
                        duration_seconds=round(time.perf_counter() - test_started, 2),
                        error=error,
                        evidence=evidence,
                        journey=test.journey,
                        page_label=test.page_label,
                        page_url=test.page_url,
                    )
                )
                if on_case_progress is not None:
                    on_case_progress(len(results))
            await stop_looking()
        if out_of_time:
            finished = summary()
            return ended_on_time(finished, finished.remaining_count, request.time_limit_minutes)
        return summary()

    async def _check_site(
        self, page: Any, check: str, target_url: str, known_pages: Iterable[str],
        evidence: dict[str, Any], evidence_dir: Path,
    ) -> None:
        """Carry out a general check of the website, which only reads pages."""
        if check == "check_layout":
            normal, too_wide = page.viewport_size, []
            for name, (width, height) in _LAYOUT_SIZES.items():
                await page.set_viewport_size({"width": width, "height": height})
                await asyncio.sleep(1)
                await _capture_screenshot(page, evidence_dir / f"{name}.png", whole_page=False)
                content = await page.evaluate("() => document.documentElement.scrollWidth")
                evidence.setdefault("page_width", {})[name] = {"screen": width, "page": content}
                if content > width + 10:
                    too_wide.append(f"{name} width ({width} px): the page is {content} px wide")
            if normal:
                await page.set_viewport_size(normal)
            if too_wide:
                raise AssertionError("The page scrolls sideways at " + "; ".join(too_wide) + ".")
            return
        if check == "check_missing_page":
            addresses = [urljoin(target_url, f"/qtxpert-missing-page-{uuid4().hex[:8]}")]
        elif check == "check_pages":
            addresses = [urldefrag(address)[0] for address in known_pages]
        else:
            links = await page.evaluate("() => Array.from(document.querySelectorAll('a[href]'), a => [a.href, a.innerText.trim()])")
            addresses = [
                urldefrag(address)[0] for address, label in links
                if _same_origin(target_url, address) and _blocked_label(label, address)[0] == "safe"
            ]
        responses: dict[str, Any] = {}
        for address in list(dict.fromkeys(addresses))[:_CHECKED_ADDRESSES]:
            try:
                # A redirect is an answer. Following it could leave the website.
                response = await page.request.get(address, timeout=15_000, max_redirects=0)
                responses[address] = response.status
                await response.dispose()
            except Exception as exc:
                responses[address] = "redirects" if "redirect" in str(exc).lower() else "no answer"
        evidence["checked_addresses"] = responses
        if not responses:
            raise ProviderLifecycleUnavailable("The start page has no link to another page of this website.")
        broken = [
            f"{address} ({'no answer' if answer == 'no answer' else f'HTTP {answer}'})" for address, answer in responses.items()
            if answer == "no answer" or isinstance(answer, int) and (
                answer >= 500 or check != "check_missing_page" and answer in {404, 410}
            )
        ]
        if broken:
            raise AssertionError(f"{len(broken)} of {len(responses)} addresses did not open: " + ", ".join(broken[:5]))

    @staticmethod
    def _with_transaction_on_its_way(
        results: list[AutopilotSuiteTestResult], test: QTXTestIR | None,
    ) -> list[AutopilotSuiteTestResult]:
        if test is None:
            return results
        return [*results, AutopilotSuiteTestResult(
            test_id=test.test_id, title=test.title, status="blocked", bucket=test.bucket, readiness=test.readiness,
            error=_MAYBE_SENT, journey=test.journey, page_label=test.page_label, page_url=test.page_url,
        )]

    @staticmethod
    async def _confirmation_appeared(page: Any, expected: str, messages: list[str]) -> bool:
        wanted = " ".join(expected.split()).casefold()
        for _ in range(20):
            shown = await page.evaluate("() => document.body ? document.body.innerText : ''")
            if any(wanted in " ".join(text.split()).casefold() for text in (shown, *messages)):
                return True
            await asyncio.sleep(0.5)
        return False

    async def _accept_dialog(self, messages: list[str], protected_values: tuple[str, ...], dialog: Any) -> None:
        """Answer a message like a person who wants to finish the transaction."""
        message = str(dialog.message or "")[:400]
        for value in protected_values:
            message = message.replace(value, "[redacted]")
        messages.append(self.prototype._redact_context(message).strip())
        await dialog.accept()

    async def _controls(
        self, page: Any, modules: list[str] | None = None, *, in_scope: bool = False,
        link_targets: dict[str, str] | None = None, view_links: set[str] | None = None,
    ) -> list[DiscoveredControl]:
        elements = await page.locator('h1,a,button,input,select,textarea,[role=button],[role=tab],[contenteditable="true"]').all()
        controls: list[DiscoveredControl] = []
        seen: set[str] = set()
        named_links: dict[str, str] = {}
        nameless_links: dict[str, str] = {}
        blocking_dialog = await _blocking_dialog(page)
        # Preserve the complete observed control inventory.  Execution remains
        # safe because only allow-listed, non-destructive controls are replayed;
        # truncating the inventory here would hide real journeys from the plan.
        for index, element in enumerate(elements):
            try:
                if not await element.is_visible():
                    continue
                observed = await element.evaluate(
                    r"""(el, dialog) => {
                        const references = (el.getAttribute("aria-labelledby") || "").trim().split(/\s+/);
                        const labelledBy = references.filter(Boolean).map(
                            id => el.ownerDocument.getElementById(id)?.textContent || ""
                        ).join(" ").trim();
                        // Two labels can name one field by mistake. The one next to it is right.
                        const labels = Array.from(el.labels || []);
                        const label = (labels.includes(el.previousElementSibling) ? [el.previousElementSibling] : labels)
                            .map(item => item.textContent || "").join(" ").trim();
                        const linksIn = node => Array.from(node?.children || []).filter(
                            item => item.matches("a") || item.matches("li") && item.querySelector("a")
                        ).length;
                        const style = getComputedStyle(el);
                        return {
                            tag: el.tagName.toLowerCase(),
                            aria: labelledBy || el.getAttribute("aria-label") || "",
                            label,
                            labelBefore: el.previousElementSibling?.tagName === "LABEL"
                                ? el.previousElementSibling.textContent.trim() : "",
                            attributes: Object.fromEntries(
                                ["id", "name", "title", "placeholder", "type", "autocomplete", "href", "role"]
                                    .map(key => [key, el.getAttribute(key) || ""])
                            ),
                            buttonValue: el.tagName === "INPUT" && ["button", "submit", "reset"].includes(el.type)
                                ? el.getAttribute("value") || "" : "",
                            text: ["INPUT", "SELECT", "TEXTAREA"].includes(el.tagName) || el.isContentEditable
                                ? "" : (el.innerText || "").slice(0, 200),
                            imageText: el.tagName === "A" ? el.querySelector("img[alt]")?.alt || "" : "",
                            sharesId: Boolean(el.id) && Array.from(el.getRootNode().querySelectorAll("[id]"))
                                .filter(other => other.id === el.id).length > 1,
                            linkUrl: el.tagName === "A" && el.hasAttribute("href") ? el.href : "",
                            editable: el.isContentEditable || false,
                            readOnly: el.readOnly === true,
                            constraints: Object.fromEntries(
                                ["min", "max", "step", "minlength", "maxlength", "required"]
                                    .filter(key => el.hasAttribute(key)).map(key => [key, el.getAttribute(key)])
                            ),
                            clipsText: style.textOverflow === "ellipsis" && el.clientWidth > 0
                                && el.scrollWidth > el.clientWidth,
                            opensView: el.tagName === "A" && /^#?$/.test(el.getAttribute("href") ?? "x") && (
                                Boolean(el.closest("nav, [role=navigation], [role=menu], [role=tablist]"))
                                || linksIn(el.parentElement) > 2
                                || el.parentElement?.tagName === "LI" && linksIn(el.parentElement.parentElement) > 2
                            ),
                            globalNavigation: Boolean(el.closest('header, nav, [role=navigation], [role=tablist], [role=tab]')),
                            behindDialog: Boolean(dialog) && !dialog.contains(el),
                        };
                    }""",
                    blocking_dialog,
                    timeout=5000,
                )
                tag = observed["tag"]
                attributes = observed["attributes"]
                element_id = attributes["id"]
                name = attributes["name"]
                aria = observed["aria"]
                title = attributes["title"]
                placeholder = attributes["placeholder"]
                input_type = attributes["type"].strip().lower()
                autocomplete = attributes["autocomplete"].split()
                one_time_code = "one-time-code" in autocomplete
                input_button = tag == "input" and input_type in {"button", "submit", "reset"}
                text_editable = tag == "input" and input_type in {
                    "", "text", "email", "password", "tel", "url", "search", "number",
                    "date", "datetime-local", "month", "time", "week",
                }
                input_capable = not observed["readOnly"] and (
                    text_editable or tag in {"select", "textarea"} or observed["editable"]
                )
                text = observed["buttonValue"][:200] if input_button else observed["text"]
                technical_name = name or element_id
                label = (
                    aria or observed["label"] or placeholder or text or title
                    or observed.get("imageText", "").strip()
                    or (input_capable and observed.get("labelBefore", "").rstrip(" :*"))
                    or (field_label_from_name(technical_name, input_type) if input_capable else technical_name)
                    or tag
                ).strip()[:160]
                if input_capable:
                    label = label.rstrip(" :") or tag
                # Password controls are often exposed without a visible label
                # (for example ``id=pass``). Promote the semantic label so the
                # checkpoint asks for a password instead of treating it as a
                # second username field. The actual DOM value is never read.
                if input_type == "password" and (
                    not label or label.strip().lower() in {"input", "password", "pass", "pwd", "passwd"}
                ):
                    label = "Password"
                elif input_type == "email" and label.strip().lower() in {"input", "email"}:
                    label = "User ID / email"
                href = attributes["href"]
                link_url = observed["linkUrl"]
                role = attributes["role"]
                clickable = tag in {"a", "button"} or input_button or role in {"button", "tab"}
                ui_issues = []
                copy_issue = visible_copy_issue(text)
                if copy_issue:
                    ui_issues.append(copy_issue)
                if observed.get("clipsText") and text.strip():
                    ui_issues.append("Visible text is clipped with an ellipsis. Review the layout at this viewport.")
                if (clickable or input_capable) and not (aria or observed["label"] or text or title):
                    try:
                        snapshot = await element.aria_snapshot(timeout=1500)
                        if snapshot and _NAMED_ROLE.match(snapshot) is None:
                            ui_issues.append("An interactive control has no accessible name.")
                    except Exception:
                        pass
                if modules and href:
                    if not _scope_allows_link(modules, page.url, link_url, label, inside=in_scope):
                        continue
                elif modules and clickable and observed["globalNavigation"]:
                    if not scope_allows_navigation(modules, label, inside=in_scope, global_navigation=True):
                        continue
                signature = f"{tag}|{element_id}|{name}|{aria or observed['label']}|{text}|{href}"
                control_id = hashlib.sha1(signature.encode("utf-8", errors="ignore")).hexdigest()[:16]
                if control_id in seen:
                    continue
                seen.add(control_id)
                risk, reason = _blocked_label(label, link_url or href)
                if element_id and not observed.get("sharesId"):
                    locator_value = _safe_css(element_id)
                    locator_confidence = 0.95
                elif name:
                    locator_value = f"{tag}[name=\"{name.replace(chr(34), '')[:120]}\"]"
                    locator_confidence = 0.88
                elif text and tag in {"button", "a", "h1"}:
                    # A text-scoped locator lets Runtime Discovery inspect
                    # iconless menus/tabs without treating every button on the
                    # page as the same control. Ambiguous matches are still
                    # rejected at interaction time.
                    escaped_text = text.replace("\\", "\\\\").replace('"', '\\"')[:120]
                    locator_value = f'{tag}:has-text("{escaped_text}")'
                    if len(text) <= 120 and await page.locator(locator_value).count() > 1:
                        # "Item 1" is also part of "Item 10".
                        exact = f'{tag}:text-is("{escaped_text}")'
                        if await page.locator(exact).count() == 1:
                            locator_value = exact
                    locator_confidence = 0.82
                elif tag == "a" and href:
                    escaped_href = href.replace("\\", "\\\\").replace('"', '\\"')
                    locator_value = f'a[href="{escaped_href}"]'
                    locator_confidence = 0.82
                else:
                    locator_value = f"{tag}"
                    locator_confidence = 0.55
                if locator_confidence == 0.82:
                    unique = await (await _observed_element(page, locator_value)).count() == 1
                    locator_confidence = 0.93 if unique else 0.82
                if link_url and not href.startswith("#") and risk == "safe":
                    absolute_url = urldefrag(link_url)[0]
                    if _same_origin(page.url, absolute_url) and (
                        not modules or _scope_allows_link(modules, page.url, absolute_url, label, inside=in_scope)
                    ):
                        if locator_confidence > 0.93 and await page.locator(locator_value).count() != 1:
                            locator_confidence = 0.82
                        if link_targets is not None:
                            link_targets[control_id] = absolute_url
                        if label == tag:
                            nameless_links[control_id] = absolute_url
                        else:
                            named_links.setdefault(absolute_url, control_id)
                if view_links is not None and observed["opensView"] and not LINK_ACTS.search(label):
                    view_links.add(control_id)
                if observed["behindDialog"] and clickable and risk == "safe":
                    # The same control is tested on the page without the dialog.
                    risk, reason = "review", "An open dialog covers this control."
                controls.append(
                    DiscoveredControl(
                        control_id=control_id,
                        semantic_label=label or f"{tag} control {index + 1}",
                        class_name=tag,
                        text=text,
                        content_description=aria,
                        resource_id=element_id,
                        clickable=clickable,
                        enabled=(await element.is_enabled(timeout=5000)),
                        input_capable=input_capable,
                        input_type="one-time-code" if one_time_code else input_type or None,
                        input_constraints={
                            key: str(value)[:32] for key, value in (observed.get("constraints") or {}).items()
                        } if input_capable else {},
                        ui_issues=ui_issues,
                        input_kind=(
                            "credential" if one_time_code else self._runtime_input_kind(
                                tag,
                                label,
                                name,
                                element_id,
                                aria,
                                placeholder,
                                input_type,
                            )
                            if input_capable
                            else None
                        ),
                        risk=risk,
                        risk_reason=reason,
                        locators=[DiscoveryLocator(strategy="css", value=locator_value, confidence=locator_confidence)],
                    )
                )
            except Exception:
                continue
        # A picture that links to the same page as a named link is not a second
        # function to test. Its missing name is still reported.
        by_id = {control.control_id: control for control in controls}
        for control_id, address in nameless_links.items():
            named = by_id.get(named_links.get(address, ""))
            if named is None:
                continue
            if by_id[control_id].ui_issues:
                named.ui_issues.append(f'A picture link to "{named.semantic_label}" has no accessible name.')
            controls.remove(by_id[control_id])
            if link_targets is not None:
                link_targets.pop(control_id, None)
        return controls

    @staticmethod
    def _runtime_input_kind(
        tag: str,
        label: str,
        name: str,
        element_id: str,
        aria: str,
        placeholder: str,
        input_type: str,
    ) -> str:
        # An email field is common on public newsletter/contact forms and is
        # not, by itself, proof of authentication.  Treat it as ordinary test
        # data until the surrounding controls (for example a Sign in button or
        # a paired password field) provide concrete login evidence.  The
        # auth-semantic pass below promotes it when that evidence is present.
        auth_signal = " ".join([label, name, element_id, aria, placeholder]).casefold()
        if input_type.strip().lower() == "email" or input_type != "password" and re.search(r"e-?mail", auth_signal):
            if not any(
                token in auth_signal
                for token in ("user", "username", "user id", "login", "sign in", "password")
            ):
                return "test_data"
        # Import lazily to keep the web adapter's import graph lightweight and
        # to share exactly the same credential/test-data classification as
        # mobile discovery.
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        return AutopilotDiscoveryService._input_kind(
            {
                "class": tag,
                "name": name,
                "id": element_id,
                "resource-id": element_id,
                "aria-label": aria,
                "content-desc": aria,
                "hint": placeholder,
                "type": input_type,
            },
            label,
        )

    @staticmethod
    def _runtime_input_requests(screens: Iterable[DiscoveredScreen]):
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        return AutopilotDiscoveryService.runtime_input_requests(screens)

    def _route_handler(self, *, images: bool):
        # Playwright counts a handler's parameters to choose what it passes.
        async def handle(route: Any) -> None:
            await self._filter_request(route, images)

        return handle

    async def _safe_route(self, route: Any) -> None:
        await self._filter_request(route, True)

    async def _filter_request(self, route: Any, images: bool) -> None:
        """Abort navigation/resource requests to private hosts.

        Playwright follows redirects and page JavaScript can request arbitrary
        URLs. The same URL policy used by the HTTP analyzer is therefore also
        applied at the browser network boundary.
        """
        kind = getattr(route.request, "resource_type", None)
        if kind == "media" or kind == "image" and not images:
            # Videos need a lot of memory and no check uses them.
            await route.abort("blockedbyclient")
            return
        request_url = str(route.request.url)
        if request_url.startswith(("http://", "https://")) and not await self._host_is_allowed(request_url):
            await route.abort("blockedbyclient")
            return
        await route.continue_()

    async def _host_is_allowed(self, url: str) -> bool:
        """Apply the URL policy without holding up the server while a name resolves."""

        def allowed() -> bool:
            try:
                self.prototype.validate_web_url(url, allow_private=self.settings.APP_ENV == "local")
            except ValueError:
                return False
            return True

        parts = urlparse(url)
        host = (parts.scheme, parts.netloc)
        now = time.monotonic()
        checked = self._checked_hosts.get(host)
        if checked is None or now - checked[0] >= _HOST_CHECK_SECONDS or checked[1].cancelled():
            checked = (now, asyncio.ensure_future(asyncio.to_thread(allowed)))
            self._checked_hosts[host] = checked
        return await asyncio.shield(checked[1])

    @staticmethod
    def _bucket_counts(tests: Iterable[QTXTestIR]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for test in tests:
            counts[test.bucket] = counts.get(test.bucket, 0) + 1
        return counts

    @staticmethod
    async def _wait_for_room() -> None:
        """Leave the server time to finish its other work, such as saving results or showing pages."""
        until = time.perf_counter() + _REST_SECONDS
        while time.perf_counter() < until and not stop_requested():
            release_unused_memory()
            if (memory_used_share() or 0) < _TRANSACTION_START_SHARE:
                return
            await asyncio.sleep(2)

    @staticmethod
    async def _browser_answers(browser: Any) -> bool:
        try:
            context = await asyncio.wait_for(browser.new_context(), timeout=_BROWSER_CALL_SECONDS)
        except Exception:
            return False
        await _close_quietly(context.close())
        return True

    @staticmethod
    async def _restart_browser(manager: Any, browser: Any) -> Any:
        """Replace the browser and the program that drives it, which can die or grow as well."""
        if browser.is_connected():
            await _close_quietly(browser.close())
        await manager.restart()
        release_unused_memory()
        return await manager.chromium.launch(headless=True, args=_BROWSER_ARGUMENTS)

    class _Driver:
        """The program that drives the browsers, in a form that can be started again."""

        def __init__(self) -> None:
            self._playwright: Any = None

        def __getattr__(self, name: str) -> Any:
            return getattr(self._playwright, name)

        async def restart(self) -> None:
            from playwright.async_api import async_playwright

            await self.stop()
            self._playwright = await async_playwright().start()

        async def stop(self) -> None:
            if self._playwright is not None:
                started = self._processes()
                stopping, self._playwright = self._playwright.stop(), None
                await _close_quietly(stopping)
                # A browser that did not close in time would keep its memory until the next deploy.
                if left := end_leftovers(started):
                    logger.warning("Autopilot ended %s browser processes that did not close", left)

        def _processes(self) -> list[Process]:
            try:
                return with_descendants(self._playwright._impl_obj._connection._transport._proc.pid)
            except AttributeError:
                return []

    class _playwright_context:
        def __init__(self):
            self.manager = None
            self.browser = None

        async def __aenter__(self):
            release_unused_memory()
            self.manager = AutopilotWebService._Driver()
            await self.manager.restart()
            self.browser = await self.manager.chromium.launch(headless=True, args=_BROWSER_ARGUMENTS)
            return self.manager, self.browser

        async def __aexit__(self, exc_type, exc, tb):
            if self.browser is not None and self.browser.is_connected():
                await _close_quietly(self.browser.close())
            if self.manager is not None:
                await self.manager.stop()
            release_unused_memory()


