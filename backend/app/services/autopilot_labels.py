"""Human-facing labels and bounded data-probe guidance for Autopilot.

Runtime identifiers are intentionally opaque and stable, but they are not
useful test-case names.  This module turns observed screen/activity/control
metadata into concise journey labels without treating a URL or a guessed
business capability as evidence.
"""
from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import parse_qsl, unquote, urlparse

from app.schemas.autopilot import DiscoveredControl, DiscoveredScreen
from app.services.autopilot_instructions import repeated_primary_tab_name


# Ordered from the most specific user journeys to broad navigation surfaces.
# A label is returned only when one of these terms is actually observed in a
# screen title, activity name or control label.
_JOURNEY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Authentication", ("sign in", "sign-in", "log in", "login", "password", "user id", "username", "otp", "mfa")),
    ("Send money", ("send money", "send funds", "beneficiary", "recipient", "transfer")),
    ("Investments", ("investment", "investments", "portfolio", "fund", "stocks", "shares", "trade")),
    ("Deposits", ("deposit", "deposits", "add money", "top up", "top-up", "cash in")),
    ("Accounts", ("account", "accounts", "balance", "statement")),
    ("Cards", ("card", "cards", "credit card", "debit card")),
    ("Profile", ("profile", "personal details", "my details", "preferences")),
    ("Registration", ("register", "registration", "sign up", "create account", "onboarding")),
    ("Search and browse", ("search", "filter", "sort", "catalog", "browse", "explore")),
    ("Notifications", ("notification", "notifications", "inbox", "alerts")),
    ("Settings", ("settings", "security", "privacy", "language")),
    ("Support", ("help", "support", "faq", "contact", "customer service")),
    ("Documents", ("document", "documents", "upload", "file")),
    ("Rewards", ("reward", "rewards", "offers", "benefits")),
    ("Home", ("home", "dashboard", "overview", "welcome")),
)

_HTML_TAGS = {"h1", "a", "button", "input", "select", "textarea", "div", "span", "li"}

# Names that developers give to the parts of a page, such as "main coordinator" or "dialog scrollview".
_LAYOUT_WORD = re.compile(
    r"\b(?:coordinator|(?:nested ?)?scroll ?view|(?:frame|linear|relative|constraint|drawer|app ?bar)? ?layout|holder|wrapper|"
    r"recycler(?: ?view)?|view ?(?:pager|group|holder)|app ?bar|container|parent ?panel|content ?(?:panel|frame)|compose ?view)\b"
)

_GENERIC_SCREEN_TOKENS = {
    "screen", "page", "view", "activity", "mainactivity", "launchscreen", "splash",
    "root", "container", "unknown", "untitled", "android", "ios",
}


def _clean(value: str | None, *, limit: int = 120) -> str:
    value = re.sub(r"\s+", " ", str(value or "")).strip()
    return value[:limit]


def _normalized(value: str | None) -> str:
    # Keep word boundaries meaningful while making generated IDs comparable.
    return re.sub(r"[_\-./:#]+", " ", _clean(value, limit=240)).casefold()


def _meaningful(value: str | None) -> bool:
    candidate = _clean(value)
    if not candidate or candidate.startswith(("http://", "https://")) or re.fullmatch(r"\S+@\S+", candidate):
        return False
    compact = re.sub(r"[^a-z0-9]+", "", candidate.casefold())
    # Ignore clipped two-letter fragments (for example, "EM" from an icon or
    # truncated UI label) as journey names. They are not useful evidence for a
    # user-facing screen title.
    return (
        len(compact) >= 3
        and bool(re.search(r"[a-zA-Z]", candidate))
        and compact not in _GENERIC_SCREEN_TOKENS
    )


# Set on a link that discovery left out because it had opened enough pages of the same kind.
SIMILAR_PAGE = "Leads to a page like others that were opened."
# Set on a second link to the same page, such as the picture of a product beside its name.
SAME_LINK = "Another link opens the same page."


def page_family(address: str) -> str | None:
    """One key for pages made from one template, such as the products of a shop. None for a page of its own.

    Such an address ends in a number, as in /product/17, /books/olio_984/index.html, page-3.html or ?id=17.
    """
    parts = urlparse(address)
    path = re.sub(r"/(?:index\.\w+)?$", "", unquote(parts.path))
    folder, _, page = path.rpartition("/")
    numbered = re.sub(r"\.\w{2,5}$", "", page)
    values = parse_qsl(parts.query)
    if any(value.isdigit() for _, value in values):
        # Two keys with the same names stand for the same kind of page.
        return f"{parts.netloc}{path}?{'&'.join(sorted(name for name, _ in values))}"
    if re.fullmatch(r"(?:.*[^a-z0-9])?\d+", numbered, re.I):
        return f"{parts.netloc}{folder}/#"
    return None


def is_technical_label(value: str | None) -> bool:
    """Whether a name was written for developers, so that no person would call the control that."""
    shown = _clean(value)
    if re.fullmatch(r"(?:[\w.]+:)?id/\w+", shown):
        return True
    # A name from the code has no capital at the start. "Shipping container" is text that people read.
    return bool(shown) and shown == shown.casefold() and bool(_LAYOUT_WORD.search(_normalized(shown)))


def _web_page_evidence(screen: DiscoveredScreen) -> list[str]:
    """Describe the page itself, not where its menu can lead.

    Most websites repeat links such as "Log in" on every page. Such a link
    does not make the page a sign-in page; a credential field does.
    """
    headings = [control.semantic_label for control in screen.controls if control.class_name == "h1"]
    fields = [
        control.semantic_label for control in screen.controls
        if control.input_capable and control.input_kind == "credential"
    ]
    # The name of a product or an article can hold any word, such as "Triangular Trade". Short names tell the page.
    names = [name for name in (screen.title or "", *headings) if len(name.split()) <= 4]
    return [*names, *fields]


def _is_web_page(screen: DiscoveredScreen) -> bool:
    return bool(screen.url and any(control.class_name in _HTML_TAGS for control in screen.controls))


def field_label_from_name(name: str, input_type: str = "") -> str:
    """Turn a field's technical name, such as ``loginusername``, into words."""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", _clean(name))
    words = re.sub(r"[_\-.\[\]]+", " ", words).strip()
    compact = words.replace(" ", "").casefold()
    if input_type == "password" and "password" in compact and " " not in words:
        return "Password"
    if re.fullmatch(r"(?:log|login|sign|signin|signup|auth)user(?:name|id)?", compact):
        return "Username"
    return words[:1].upper() + words[1:]


def distinct_page_title(headings: Iterable[str], url: str, taken: Iterable[str]) -> str | None:
    """Name one of several pages that share a title: its heading, else its address."""
    used = {_normalized(item) for item in taken}
    for heading in headings:
        if _meaningful(heading) and _normalized(heading) not in used:
            return _clean(heading, limit=80)
    parts = urlparse(url)
    words = re.sub(r"\.[a-z]{2,5}$", "", unquote(parts.path).rstrip("/").rsplit("/", 1)[-1], flags=re.I)
    words = _clean(re.sub(r"[_\-+.]+", " ", words), limit=60)
    if not words or words.casefold() == "index":
        return None
    # A short value, such as a product number, tells two pages of one kind apart.
    values = [value for _, value in parse_qsl(parts.query) if re.fullmatch(r"[A-Za-z0-9 ]{1,12}", value)]
    for name in (words, " ".join([words, *values[:2]])):
        name = name[:1].upper() + name[1:]
        if _meaningful(name) and _normalized(name) not in used:
            return name
    return None


_GREETING = re.compile(r"^(?:hi|hello|hey|welcome(?: back)?|good (?:morning|afternoon|evening))\b[\s,!]*(.*)$", re.I)


def observed_personal_labels(screens: Iterable[DiscoveredScreen]) -> set[str]:
    """Return the names an app greets its customer with, wherever they appear."""
    names = set()
    for screen in screens:
        # A picture without a name can stand between the greeting and the customer's name.
        texts = [
            (_clean(control.semantic_label), control.clickable) for control in screen.controls
            if not control.input_capable and control.semantic_label != control.class_name.rsplit(".", 1)[-1]
        ]
        for index, (label, _) in enumerate(texts):
            greeting = _GREETING.match(label)
            if not greeting:
                continue
            # The name follows in the same text, or in the next one.
            name = greeting.group(1) or next((text for text, taps in texts[index + 1:index + 2] if not taps), "")
            name = name.strip(" ,!.")
            if (
                re.fullmatch(r"[^\W\d_][^\d_]{1,60}", name) and len(name.split()) <= 5
                and not re.match(r"(?:to|back)\b", name, re.I)
                and not repeated_primary_tab_name(name)
                and not any(_normalized(name) in {_normalized(rule), *terms} for rule, terms in _JOURNEY_RULES)
            ):
                names.add(_normalized(name))
    return names


def is_personal_label(label: str, names: set[str]) -> bool:
    shown = _normalized(label)
    return any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", shown) for name in names)


def observed_journey_label(screen: DiscoveredScreen, index: int = 1) -> str:
    """Return a concise journey name supported by observed UI metadata."""

    active_tabs = [
        match.group(1) for control in screen.controls if control.selected
        and (match := re.fullmatch(r"(.+?)\s+tab\s+\d+\s+of\s+\d+", _clean(control.semantic_label), re.I))
    ] or [
        name.title() for control in screen.controls if control.selected
        and (name := repeated_primary_tab_name(control.semantic_label))
    ]
    if len(active_tabs) == 1:
        return active_tabs[0]

    if _is_web_page(screen):
        evidence = _web_page_evidence(screen)
        heading = next((
            _clean(control.semantic_label) for control in screen.controls
            if control.class_name == "h1" and _meaningful(control.semantic_label)
        ), None)
    else:
        heading = None
        evidence = [screen.title or "", screen.activity_name or ""]
        evidence.extend(control.semantic_label for control in screen.controls[:24])
    combined = _normalized(" ".join(evidence))
    for label, terms in _JOURNEY_RULES:
        if any(re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", combined) for term in terms):
            return label

    if heading:
        return heading[:80]
    title = _clean(screen.title)
    if _meaningful(title):
        # Strip common product suffixes while retaining the page's own name.
        title = re.sub(r"\s*[|·—-]\s*(?:qtxpert|investnation|app|website)\s*$", "", title, flags=re.I)
        if _meaningful(title):
            return title[:80]

    activity = _clean(screen.activity_name)
    if _meaningful(activity):
        short = activity.rsplit(".", 1)[-1]
        short = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", short).replace("_", " ").replace("-", " ")
        short = _clean(short).title()
        if _meaningful(short):
            return short[:80]

    # A first meaningful control is a better explanation than an opaque URL or
    # screen hash. It remains an observation, not a product capability claim.
    for control in screen.controls[:24]:
        label = _clean(control.semantic_label)
        if _meaningful(label) and not is_technical_label(label):
            return label[:80]
    return f"Observed journey {max(1, index)}"


def _without_site_name(title: str, url: str | None) -> str:
    """Websites put their own name in every title, such as "Book Shop - Contact us"."""
    host = (urlparse(url or "").hostname or "").removeprefix("www.").split(".")[0].replace("-", "")
    parts = re.split(r"\s+[|·—–-]\s+", title)
    kept = [part for part in parts if re.sub(r"[\W_]+", "", part).casefold() != host]
    return " - ".join(kept) if host and kept and len(kept) < len(parts) else title


def observed_page_label(screen: DiscoveredScreen, index: int = 1) -> str:
    """Return the best observed page/screen label without exposing an URL."""

    title = _without_site_name(_clean(screen.title), screen.url)
    if _meaningful(title):
        title = re.sub(r"\s*[|·—-]\s*(?:qtxpert|investnation|app|website)\s*$", "", title, flags=re.I)
        if _meaningful(title):
            # A product-level document title (for example, ``InvestNation``)
            # is not a useful page name when the observed controls expose a
            # concrete journey. Keep known page terms such as Login or
            # Dashboard, but prefer the evidence-derived journey for an
            # otherwise opaque one-word product title.
            normalized_title = _normalized(title)
            title_is_journey = any(
                re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", normalized_title)
                for _, terms in _JOURNEY_RULES
                for term in terms
            )
            journey = observed_journey_label(screen, index)
            if title_is_journey or journey == title or len(screen.controls) == 0:
                return title[:100]
            if journey and not journey.startswith("Observed journey "):
                return journey[:100]
            return title[:100]
    journey = observed_journey_label(screen, index)
    return journey


def input_probe_guidance(label: str, field_type: str | None = None) -> list[dict[str, str]]:
    """Describe deterministic positive/negative/boundary probes for a field.

    These are strategy descriptions, never secret values.  The runner keeps
    using its own bounded synthetic values; the UI can show this guidance so a
    user understands exactly what a deferred field means.
    """

    lower = _normalized(label)
    credential_type = (field_type or "").strip().casefold()
    is_credential = credential_type in {"credential", "password", "otp", "secret"} or any(
        term in lower for term in ("username", "user name", "password", "passcode", "otp", "one time code", "credential")
    )
    if is_credential:
        positive = "Use the approved non-production user ID or credential supplied for sign-in"
        negative = "Do not submit guessed invalid credentials; avoid account lockout"
        boundary = "Do not probe password, OTP or lockout boundaries without an explicit safe test policy"
    elif any(term in lower for term in ("name", "first", "last", "surname")):
        positive = "Alphabetic name, for example Alex Morgan"
        negative = "Numbers, symbols-only or an overlong name"
        boundary = "Minimum and maximum accepted name length"
    elif any(term in lower for term in ("email", "e mail")):
        positive = "A syntactically valid non-production email"
        negative = "Missing @, malformed domain or blank value"
        boundary = "Shortest accepted local part and maximum length"
    elif any(term in lower for term in ("phone", "mobile", "telephone")):
        positive = "A non-production phone number in the expected country format"
        negative = "Letters, invalid prefix or too few digits"
        boundary = "Minimum and maximum digit count"
    elif any(term in lower for term in ("amount", "number", "quantity", "count", "price")):
        positive = "A safe in-range numeric value"
        negative = "Letters, negative value or invalid decimal format"
        boundary = "Zero, minimum, maximum and precision limits"
    elif any(term in lower for term in ("date", "dob", "birth")):
        positive = "A valid non-production date in the expected format"
        negative = "Invalid date, impossible date or wrong format"
        boundary = "Earliest/latest permitted date"
    elif any(term in lower for term in ("address", "street", "city", "country", "postal", "zip")):
        positive = "A realistic synthetic address value"
        negative = "Unsupported characters, blank or malformed postal value"
        boundary = "Required fields and maximum address length"
    elif field_type == "text":
        positive = "A short, ordinary non-production text value"
        negative = "Blank, unsupported characters or an invalid format"
        boundary = "Minimum and maximum accepted length"
    else:
        positive = "A valid value matching the observed field format"
        negative = "Wrong type, malformed format or blank value"
        boundary = "Observed minimum/maximum or required-field boundary"
    return [
        {"kind": "positive", "label": "Positive", "guidance": positive},
        {"kind": "negative", "label": "Negative", "guidance": negative},
        {"kind": "boundary", "label": "Boundary", "guidance": boundary},
    ]


def journey_for_title(title: str) -> str | None:
    """Extract the journey prefix used by generated runtime titles."""

    prefix = _clean((title or "").split(" — ", 1)[0], limit=100)
    return prefix or None

