"""Reproducible input probes grounded in controls observed on the target."""

import re
from decimal import Decimal, InvalidOperation

from app.schemas.autopilot import DiscoveredControl

_VALIDATION = re.compile(
    r"\b(?:invalid|required|error|incorrect|not valid|cannot be|must be|too (?:long|short)|out of range)\b", re.I
)
_PROTECTED_FIELD = re.compile(r"\b(?:password|passcode|secret|otp|one time|mfa|verification code|cvv|cvc)\b")
_EXTERNAL_REFERENCE = re.compile(
    r"\b(?:iban|(?:account|card|bill|biller|reference|membership|policy|national id)"
    r" (?:number|id|reference|code)|(?:api|server|backend|host) (?:url|address))\b"
)


def _field_name(label: str) -> str:
    name = re.sub(r"([a-z])([A-Z])", r"\1 \2", label)
    return re.sub(r"[^a-z0-9]+", " ", name.casefold()).strip()


def requires_seeded_value(label: str) -> bool:
    return bool(_EXTERNAL_REFERENCE.search(_field_name(label)))


def field_probe_value(control: DiscoveredControl, *, invalid: bool = False, upper: bool = False) -> str | None:
    name = _field_name(control.semantic_label)
    kind = (control.input_type or control.input_kind or "").casefold()
    if control.input_kind == "credential" or kind in {"password", "one-time-code", "select"} or _PROTECTED_FIELD.search(name):
        return None
    if _EXTERNAL_REFERENCE.search(name):
        length = max_text_length(control)
        return "1" * (length + 1) if invalid and length and length < 256 else None
    constraints = control.input_constraints
    if kind in {"number", "decimal", "amount"} or re.search(r"\b(?:amount|quantity|age|count)\b", name):
        try:
            low = Decimal(constraints["min"]) if "min" in constraints else None
            high = Decimal(constraints["max"]) if "max" in constraints else None
            step_value = constraints.get("step", "1")
            step = Decimal(step_value) if step_value != "any" else Decimal(1)
            if any(not item.is_finite() or abs(item) > 10**12 for item in (low, high, step) if item is not None):
                return None
            if step <= 0 or (low is not None and high is not None and low > high):
                return None
            if upper and high is None:
                return None
            if upper and invalid:
                result = high + step
            elif upper:
                base = low or Decimal(0)
                result = high - ((high - base) % step + step) % step if step_value != "any" else high
            elif invalid:
                result = low - step if low is not None else high + step if high is not None else None
            else:
                result = low if low is not None else min(Decimal(1), high) if high is not None else Decimal(1)
            return format(result.normalize(), "f") if result is not None else None
        except (InvalidOperation, ValueError):
            return None
    if upper:
        return None
    if invalid and control.class_name in {"input", "textarea"} and kind in {"", "text", "test_data", "tel", "search"} and (
        "pattern" not in constraints and max_text_length(control) is None and "minlength" not in constraints
    ):
        # A browser checks such a field only when its form is sent.
        return None
    if kind == "email" or re.search(r"\be ?mail\b", name):
        return "not-an-email" if invalid else "qa@example.test"
    if kind == "url" or re.search(r"\b(?:url|website)\b", name):
        return "not-a-url" if invalid else "https://example.test"
    if kind in {"phone", "tel"} or re.search(r"\b(?:phone|mobile|telephone)\b", name):
        return "letters" if invalid else "2025550100"
    if kind in {"date", "datetime-local", "month", "week", "time"} or re.search(r"\b(?:date|dob)\b", name):
        if invalid:
            return None
        return {
            "date": "2025-01-15", "datetime-local": "2025-01-15T12:00", "month": "2025-01",
            "week": "2025-W03", "time": "12:00",
        }.get(kind, "2025-01-15")
    if kind not in {"", "text", "test_data", "search", "textarea", "address"}:
        return None
    length = max_text_length(control)
    minimum = constraint_length(constraints.get("minlength"))
    if invalid:
        if length is not None and length < 256:
            return "A" * (length + 1)
        return "A" * (minimum - 1) if minimum and 1 < minimum <= 256 else None
    if minimum is not None and minimum > 256:
        return None
    sample = "QTXpert sample"
    for pattern, value in (
        (r"\b(?:first name|given name)\b", "Taylor"),
        (r"\b(?:last name|surname|family name)\b", "Reed"),
        (r"\bname\b", "Taylor Reed"),
        (r"\bstreet\b", "12 Example Street"),
        (r"\baddress\b", "12 Example Street, Dubai"),
        (r"\b(?:city|town)\b", "Dubai"),
        (r"\b(?:zip|postal)\b", "10001"),
        (r"\bcountry\b", "United Arab Emirates"),
    ):
        if re.search(pattern, name):
            sample = value
            break
    if minimum is not None and len(sample) < minimum:
        sample = sample.ljust(minimum, "a")
    return sample[:length] if length is not None else sample


def constraint_length(value: str | None) -> int | None:
    return int(value) if value and value.isascii() and value.isdigit() and len(value) <= 5 else None


def max_text_length(control: DiscoveredControl) -> int | None:
    return constraint_length(control.input_constraints.get("maxlength"))


def validation_messages(labels: list[str]) -> set[str]:
    return {text.strip().casefold() for text in labels if _VALIDATION.search(text)}


def visible_copy_issue(label: str) -> str | None:
    if "\ufffd" in label:
        return "Visible text contains an unreadable replacement character."
    if re.fullmatch(r"\{\{\s*[\w.-]+\s*\}\}|[A-Z][A-Z_]+\.[A-Z][A-Z_]+", label.strip()):
        return "A visible label appears to contain an unresolved message key."
    if re.search(r"\b(the|a|an|to|is|of|and)\s+\1\b", label, re.I):
        return "Visible copy repeats a connecting word. Review the captured label."
    return None
