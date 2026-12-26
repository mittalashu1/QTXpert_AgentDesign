"""Complete a website's own transactions on a target its owner confirmed as a test system.

The ordinary crawl never submits anything. This explorer starts where the crawl
found an order, booking or form action, fills the visible fields with sample
data and follows the page's own next action until the website confirms the
result. Each recorded journey becomes a case that repeats the same steps in a
new browser session and checks the same confirmation.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any, Awaitable, Callable, Iterable, Optional
from urllib.parse import urldefrag, urlparse

from app.schemas.autopilot import DiscoveredControl, DiscoveredScreen, WebJourney, WebJourneyStep
from app.services.autopilot_field_probes import field_probe_value

MAX_JOURNEYS = 6
MAX_ACTIONS = 12
_CALL_SECONDS = 20

# These stay supervised on every target.
_NEVER = re.compile(
    r"\b(?:log ?out|sign ?out|delete|remove|erase|deactivate|close account|terminate|unsubscribe|"
    r"otp|one time password|verification code|mfa|password|reset|clear|empty)\b"
)
_ADD = re.compile(r"\badd (?:item |this )?to (?:my |your )?(?:cart|basket|bag|trolley|order)\b")
_CART = re.compile(r"\b(?:cart|basket|bag|trolley)\b")
_FORWARD = re.compile(r"\b(?:checkout|check out|proceed|continue|next|review order)\b")
_COMMIT = re.compile(
    r"\b(?:place (?:my |your |the )?order|purchase|pay|pay now|buy|buy now|order now|complete|finish|confirm|submit|"
    r"book|book now|reserve|transfer|send|donate)\b"
)
# A journey starts on a page that offers one of these.
_START = re.compile(
    rf"{_ADD.pattern}|\b(?:buy now|order now|book|book now|reserve|submit|send|send message|transfer|donate|pay|pay now)\b"
)
_UNRELATED = re.compile(r"\b(?:search|newsletter|subscribe|coupon|promo|voucher|gift card|share|continue shopping|friend)\b")
_CONFIRMED = re.compile(
    r"\b(?:thank you|thanks for|success(?:ful|fully)?|order (?:is |has been |was )?(?:placed|confirmed|received|complete)|"
    r"(?:is|are|has been|have been|was) (?:booked|confirmed|sent|submitted|received|placed|reserved)|"
    r"booking confirmed|payment (?:received|complete|accepted)|we (?:have )?received your)\b", re.I,
)
_REJECTED = re.compile(r"\b(?:error|failed|failure|invalid|not valid|incorrect|required|declined|please (?:enter|fill|select|choose))\b", re.I)

# Published sandbox values. No payment provider charges this card number.
_PAYMENT_FIELDS = (
    (re.compile(r"\b(?:cvv|cvc|security code|card code)\b"), "123"),
    (re.compile(r"\b(?:expiry|expiration|exp|valid thru)\b.*\bmonth\b|^month$|\bcard month\b"), "12"),
    (re.compile(r"\b(?:expiry|expiration|exp|valid thru)\b.*\byear\b|^year$|\bcard year\b"), "2030"),
    (re.compile(r"\b(?:expiry|expiration|exp date|valid thru|mm ?/? ?yy)\b"), "12/30"),
    (re.compile(r"\b(?:name on card|cardholder|card holder)\b"), "Taylor Reed"),
    (re.compile(r"\b(?:credit card|debit card|card number|card no|^card$|card)\b"), "4111111111111111"),
)


def _words(value: str | None) -> str:
    return re.sub(r"[^a-z0-9/]+", " ", str(value or "").casefold()).strip()


def _label(control: DiscoveredControl) -> str:
    return _words(control.semantic_label)


def is_transaction_start(control: DiscoveredControl) -> bool:
    label = _label(control)
    return bool(
        control.clickable and control.enabled and control.locators and len(label) <= 60
        and _START.search(label) and not _NEVER.search(label) and not _UNRELATED.search(label)
    )


def sample_value(control: DiscoveredControl) -> Optional[str]:
    label = _words(f"{control.semantic_label} {control.resource_id}")
    for pattern, value in _PAYMENT_FIELDS:
        if pattern.search(_label(control)) or pattern.search(label):
            return value
    return field_probe_value(control)


def choose_next(controls: Iterable[DiscoveredControl], taken: set[str], added: bool) -> Optional[DiscoveredControl]:
    """Pick the page's own next step towards a completed transaction."""
    best: tuple[int, int, DiscoveredControl] | None = None
    for position, control in enumerate(controls):
        label = _label(control)
        if (
            not control.clickable or not control.enabled or control.input_capable or not control.locators
            or control.control_id in taken or not label or len(label) > 60
            or _NEVER.search(label) or _UNRELATED.search(label)
        ):
            continue
        if _ADD.search(label):
            rank = None if added else 0
        elif _COMMIT.search(label):
            rank = 1
        elif _FORWARD.search(label):
            rank = 2
        elif _CART.search(label):
            rank = 3 if added else None
        else:
            rank = None
        # Of two equal actions, the later one on the page is usually in the
        # dialog or form that the previous step opened.
        if rank is not None and (best is None or (rank, -position) < best[:2]):
            best = (rank, -position, control)
    return best[2] if best else None


class WebTransactionExplorer:
    def __init__(
        self, page: Any, read_controls: Callable[[Any], Awaitable[list[DiscoveredControl]]],
        same_site: Callable[[str], bool], dialogs: list[str], stop: Callable[[], bool],
        opening_path: Callable[[str], list[tuple[str, DiscoveredControl]]] = lambda _: [],
    ):
        self.opening_path = opening_path
        self.page = page
        self.read_controls = read_controls
        self.same_site = same_site
        self.dialogs = dialogs
        self.stop = stop

    async def explore(self, screens: list[DiscoveredScreen], journeys: list[WebJourney], *, timeout_ms: int) -> None:
        """Append each journey as it ends, so a run that is cut short keeps the finished ones."""
        for screen, control in self._starting_points(screens):
            if self.stop() or len(journeys) >= MAX_JOURNEYS:
                break
            journeys.append(await self._follow(screen, control, timeout_ms))

    @staticmethod
    def _starting_points(screens: list[DiscoveredScreen]) -> list[tuple[DiscoveredScreen, DiscoveredControl]]:
        """One start for each different action, so a catalogue is not bought item by item."""
        points, seen = [], set()
        for screen in screens:
            if not screen.url:
                continue
            for control in screen.controls:
                if not is_transaction_start(control):
                    continue
                label = _label(control)
                kind = "add" if _ADD.search(label) else f"{urlparse(screen.url).path}|{label}"
                if kind not in seen:
                    seen.add(kind)
                    points.append((screen, control))
        return points

    async def _follow(self, screen: DiscoveredScreen, start: DiscoveredControl, timeout_ms: int) -> WebJourney:
        steps: list[WebJourneyStep] = []
        taken: set[str] = set()
        confirmation = None
        reason = "The website did not show a confirmation."
        self.dialogs.clear()
        try:
            await self.page.goto(screen.url, wait_until="domcontentloaded", timeout=timeout_ms)
            await self._settle()
            for _, opener in self.opening_path(screen.screen_id):
                # The first step is in a dialog that a control on this page opens.
                locator = await self._locator(opener)
                if locator is None:
                    break
                await self.page.locator(locator).click(timeout=10_000)
                steps.append(WebJourneyStep(action="tap", target=opener.semantic_label, locator=locator))
                await self._settle()
            self.dialogs.clear()
            controls = await self._controls()
            before = await self._confirmation_text()
            target = next((item for item in controls if item.control_id == start.control_id), None)
            added = bool(_ADD.search(_label(start)))
            for _ in range(MAX_ACTIONS):
                if target is None:
                    reason = f"No next step was found after {steps[-1].target}." if steps else "The first step was no longer on the page."
                    break
                if self.stop():
                    reason = "The run was stopped."
                    break
                if not _ADD.search(_label(target)):
                    steps.extend(await self._fill(controls))
                locator = await self._locator(target)
                if locator is None:
                    reason = f"{target.semantic_label} could not be identified reliably."
                    break
                await self.page.locator(locator).click(timeout=10_000)
                taken.add(target.control_id)
                steps.append(WebJourneyStep(action="tap", target=target.semantic_label, locator=locator))
                await self._settle()
                if not self.same_site(self.page.url):
                    reason = "The journey continues on another website, which needs a supervised run."
                    break
                message = " ".join(self.dialogs)
                self.dialogs.clear()
                if message and _REJECTED.search(message):
                    reason = f"The website answered: {message[:200]}"
                    break
                shown = await self._confirmation_text()
                adding = bool(_ADD.search(_label(target)))
                if not adding:
                    if shown and shown != before:
                        confirmation = shown
                        break
                    if message and _CONFIRMED.search(message):
                        confirmation = message[:200]
                        break
                before = shown
                controls = await self._controls()
                target = choose_next(controls, taken, added)
            else:
                reason = f"The journey was not finished after {MAX_ACTIONS} actions."
        except Exception as exc:
            reason = f"The journey stopped after {steps[-1].target if steps else 'opening the page'} ({type(exc).__name__})."
        if confirmation is None:
            rejected = await self._visible_text(_REJECTED)
            if rejected:
                reason = f"{reason} The page shows: {rejected}"
        identity = f"{urldefrag(screen.url)[0]}|{'|'.join(step.target for step in steps) or start.semantic_label}"
        return WebJourney(
            journey_id=hashlib.sha256(identity.encode()).hexdigest()[:16],
            title=start.semantic_label, start_screen_id=screen.screen_id, start_url=screen.url,
            steps=steps, confirmation=confirmation, stopped_reason=None if confirmation else reason[:400],
        )

    async def _controls(self) -> list[DiscoveredControl]:
        return await asyncio.wait_for(self.read_controls(self.page), timeout=60)

    async def _settle(self) -> None:
        try:
            await self.page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:
            pass
        await asyncio.sleep(0.4)

    async def _locator(self, control: DiscoveredControl) -> Optional[str]:
        value = control.locators[0].value
        exact = (control.text or "").strip().replace("\\", "\\\\").replace('"', '\\"')[:120]
        options = [value, f"{value}:visible"]
        if exact:
            options.append(f'{control.class_name}:text-is("{exact}"):visible')
        for option in options:
            found = self.page.locator(option)
            if await asyncio.wait_for(found.count(), timeout=_CALL_SECONDS) == 1 and await asyncio.wait_for(
                found.is_visible(), timeout=_CALL_SECONDS,
            ):
                return option
        # Catalogue pages repeat the same button. The first one is as good as any.
        found = self.page.locator(f"{options[-1]} >> nth=0")
        return f"{options[-1]} >> nth=0" if await asyncio.wait_for(found.count(), timeout=_CALL_SECONDS) else None

    async def _fill(self, controls: list[DiscoveredControl]) -> list[WebJourneyStep]:
        """Fill the empty visible fields and accept the terms, if any."""
        steps = []
        for control in controls:
            label = _label(control)
            checkbox = control.class_name == "input" and control.input_type in {"checkbox", "radio"}
            if (
                not control.enabled or control.class_name not in {"input", "select", "textarea"}
                or not (control.input_capable or checkbox) or _UNRELATED.search(label) or control.input_kind == "credential"
            ):
                continue
            locator = await self._locator(control)
            if locator is None:
                continue
            field = self.page.locator(locator)
            state = await asyncio.wait_for(field.evaluate(
                "el => ({value: el.value || '', checked: el.checked === true, required: el.required === true,"
                " grouped: el.type === 'radio' && Boolean(el.name)"
                " && Boolean(document.querySelector(`input[name=\"${CSS.escape(el.name)}\"]:checked`)),"
                " options: el.tagName === 'SELECT' ? [...el.options].filter(o => !o.disabled && o.value.trim())"
                ".map(o => ({value: o.value, label: o.label})) : null})", timeout=5000,
            ), timeout=_CALL_SECONDS)
            if checkbox:
                agrees = re.search(r"\b(?:agree|accept|terms|consent)\b", label)
                if not state["checked"] and not state["grouped"] and (
                    state["required"] or agrees or control.input_type == "radio"
                ):
                    await field.check(timeout=5000)
                    steps.append(WebJourneyStep(action="check", target=control.semantic_label, locator=locator))
                continue
            if state["options"] is not None:
                if not state["value"].strip() and state["options"]:
                    wanted = sample_value(control)
                    chosen = next(
                        (item for item in state["options"] if wanted and wanted in (item["value"], item["label"])),
                        state["options"][-1] if re.search(r"\byear\b", label) else state["options"][0],
                    )
                    await field.select_option(value=chosen["value"], timeout=5000)
                    steps.append(WebJourneyStep(
                        action="select", target=control.semantic_label, locator=locator, value=chosen["value"],
                    ))
                continue
            value = None if state["value"].strip() else sample_value(control)
            if value:
                await field.fill(value, timeout=5000)
                steps.append(WebJourneyStep(action="fill", target=control.semantic_label, locator=locator, value=value))
        return steps

    async def _confirmation_text(self) -> Optional[str]:
        return await self._visible_text(_CONFIRMED)

    async def _visible_text(self, pattern: re.Pattern[str]) -> Optional[str]:
        try:
            text = await asyncio.wait_for(self.page.evaluate("() => document.body ? document.body.innerText : ''"), _CALL_SECONDS)
        except Exception:
            return None
        for line in text.splitlines():
            line = " ".join(line.split())
            if 4 <= len(line) <= 200 and pattern.search(line):
                return line
        return None


def stable_confirmation(confirmation: str) -> str:
    """The part of a confirmation that repeats: order numbers and dates change."""
    parts = [part.strip(" .:,#-") for part in re.split(r"\S*\d\S*", confirmation)]
    parts = [part for part in parts if _CONFIRMED.search(part)]
    return max(parts, key=len) if parts else confirmation
