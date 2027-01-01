"""Split numbered requirements into batches and check which ones got a test case."""
import re
from collections import Counter
from dataclasses import dataclass

# An ID such as REQ-01, FR_2.3 or US12 at the start of a line, after optional
# heading, list, table or bold marks.
_LINE_ID = re.compile(
    r"^[ \t]*(?:[#>*\-|+]+[ \t]*)*(?:\*\*|__|\[)?"
    r"(?P<id>(?P<prefix>[A-Z][A-Z0-9]{0,9}(?:[-_][A-Z]{2,10}){0,2})[-_ ]?(?P<number>\d{1,5}(?:\.\d{1,3}){0,3}))(?![\w.]*\w)",
    re.MULTILINE,
)
MIN_NUMBERED_REQUIREMENTS = 3
GROUP_SIZE = 3
MAX_GROUPS = 12


@dataclass(frozen=True)
class NumberedRequirement:
    id: str
    text: str

    @property
    def title(self) -> str:
        first_line = self.text.strip().splitlines()[0]
        return re.sub(r"[#*|_\s]+", " ", first_line).strip()[:160]

    @property
    def rule_count(self) -> int:
        return len(re.findall(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+\S", self.text, re.MULTILINE))


def split_numbered_requirements(text: str) -> tuple[str, list[NumberedRequirement]]:
    """Return the text before the first requirement, and each numbered requirement.

    Returns no requirements when the source is not clearly numbered, so callers
    keep treating it as plain text.
    """
    matches = list(_LINE_ID.finditer(text))
    if not matches:
        return text, []
    counts = Counter(root for root, _ in {(_root(match), normalize_id(match["id"])) for match in matches})
    kept: list[re.Match[str]] = []
    # The first family is the parent. A later family, such as NFR after FR, counts
    # only when it starts after it: acceptance criteria inside a requirement belong to it.
    for root in dict.fromkeys(map(_root, matches)):
        family = [match for match in matches if _root(match) == root]
        if counts[root] >= MIN_NUMBERED_REQUIREMENTS and (not kept or family[0].start() > kept[-1].start()):
            kept.extend(family)
    if not kept:
        return text, []
    matches = kept

    blocks: dict[str, NumberedRequirement] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        block = text[match.start():end].strip()
        key = normalize_id(match["id"])
        # A contents list or trace table can name the same ID again. Keep all of it.
        previous = blocks.get(key)
        blocks[key] = NumberedRequirement(
            id=previous.id if previous else match["id"],
            text=f"{previous.text}\n{block}" if previous else block,
        )
    return text[:matches[0].start()].strip(), list(blocks.values())


def _root(match: re.Match[str]) -> str:
    return re.split(r"[-_]", match["prefix"])[0]


def normalize_id(value: str) -> str:
    """REQ-01, req 1 and REQ_001 are the same requirement."""
    parts = re.findall(r"[a-z]+|\d+", value.lower())
    return "-".join(part.lstrip("0") or "0" if part.isdigit() else part for part in parts)


def group_requirements(requirements: list[NumberedRequirement]) -> list[list[NumberedRequirement]]:
    size = max(GROUP_SIZE, -(-len(requirements) // MAX_GROUPS))
    return [requirements[index:index + size] for index in range(0, len(requirements), size)]


def uncovered_requirements(
    requirements: list[NumberedRequirement], traceability: list[str | None],
) -> list[NumberedRequirement]:
    """Return the requirements that no saved test case names in its traceability."""
    traced: set[str] = set()
    prefixes = {re.sub(r"[\d.]+$", "", item.id) for item in requirements}
    for value in traceability:
        for prefix in prefixes:
            pattern = rf"(?<![A-Za-z0-9]){re.escape(prefix.rstrip('-_ '))}[-_ ]?\d+(?:\.\d+)*"
            traced.update(normalize_id(found) for found in re.findall(pattern, value or "", re.IGNORECASE))
    return [item for item in requirements if normalize_id(item.id) not in traced]


def case_fingerprint(case: object) -> str | None:
    """Identify a test case that repeats another one word for word."""
    if not isinstance(case, dict):
        return None
    steps = case.get("steps")
    text = " ".join([
        str(case.get("scenario") or ""),
        *(str(step.get("action") or step) if isinstance(step, dict) else str(step)
          for step in (steps if isinstance(steps, list) else [])),
        str(case.get("test_data") or ""),
    ])
    return " ".join(re.findall(r"\w+|-(?=\d)", text.lower())) or None
