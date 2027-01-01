"""The main jobs of an app that keeps things: create, reopen, change and delete one.

The cases come from a form that the explorer really opened. The add control leads to it
and a save button ends it. What follows the save, such as the menu that holds Rename or
Delete, is looked up on the live screen, and only ever for the item that the case created.
"""
from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any, Callable, Mapping, Optional

from app.schemas.autopilot import AutopilotDiscoveryResult, DiscoveredControl, DiscoveredScreen
from app.services.autopilot_field_probes import field_probe_value, max_text_length, requires_seeded_value

MAIN_JOB_PREFIX = "QT-RUNTIME-JOB-"
# The time of the run follows this name, so that no two runs create the same item.
SAMPLE_NAME = "QTXpert"
_ENTRY = re.compile(r"^(?:create|add|new|compose|write)(?: an?)?(?: new)?(?: (?P<thing>[a-z][a-z -]{1,30}))?$")
# What a person writes for themselves. Anything that reaches another person, moves money or
# touches the phone's own files stays out.
_THING = re.compile(
    r"^(?:text |quick |my )?(?:notes?|tasks?|to ?dos?|to ?do lists?|reminders?|events?|(?:shopping |check)?lists?|items?|entry|"
    r"entries|habits?|recipes?|bookmarks?|labels?|tags?|category|categories|journals?|journal entry|memos?|"
    r"documents?|boards?|goals?|timers?|alarms?|ideas?|topics?|subjects?|courses?|workouts?|notebooks?)$"
)
_SAVE = re.compile(r"^(?:ok|okay|save|done|create|add)$")
_SEARCH_FIELD = re.compile(r"\b(?:search|find|filter)\b", re.I)
_NAME_FIELD = re.compile(r"\b(?:title|name|label|subject|text|note|task)\b", re.I)
_MENU = re.compile(r"^(?:more options|more|menu|options|overflow|more actions|show menu)$")
_CONFIRM = re.compile(r"^(?:yes|ok|okay|delete|remove|confirm|delete .{1,40}|move to (?:trash|bin))$")


def words(label: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(label or "").casefold().replace("-", " ").replace("_", " ")).split())


def singular(thing: str) -> str:
    return re.sub(r"ies$", "y", thing) if thing.endswith("ies") else re.sub(r"(?<!s)s$", "", thing)


def opens_an_item_form(label: str | None) -> Optional[str]:
    """The thing that a control such as "Create new note" adds, or None."""
    match = _ENTRY.fullmatch(words(label))
    thing = match.group("thing") if match else None
    return singular(thing) if thing and _THING.fullmatch(thing) else None


class ItemForm:
    """A form that the explorer opened, with the control that led to it."""

    def __init__(
        self, source: DiscoveredScreen, entry: DiscoveredControl, form: DiscoveredScreen,
        field: DiscoveredControl, save: DiscoveredControl, thing: str,
    ):
        self.source, self.entry, self.form, self.field, self.save, self.thing = source, entry, form, field, save, thing


def form_controls(form: DiscoveredScreen, thing: str) -> Optional[tuple[DiscoveredControl, DiscoveredControl]]:
    """The field that takes the name of the item, and the button that saves it."""
    fields = [
        item for item in form.controls
        if item.input_capable and item.enabled and item.locators and item.input_kind != "credential"
        and not _SEARCH_FIELD.search(item.semantic_label) and not requires_seeded_value(item.semantic_label)
        # Only a field that takes free text can show the name of the item.
        and (item.input_type or item.input_kind or "text").casefold() in {"text", "test_data", "textarea"}
        and field_probe_value(item) is not None
        and (max_text_length(item) or 100) >= 20
    ]
    fields.sort(key=lambda item: not _NAME_FIELD.search(item.semantic_label))
    save = next((
        item for item in form.controls
        if item.clickable and not item.input_capable and item.locators and item.risk != "blocked"
        and (_SAVE.fullmatch(words(item.semantic_label)) or words(item.semantic_label) in {f"save {thing}", f"create {thing}", f"add {thing}"})
    ), None)
    return (fields[0], save) if fields and save else None


def item_form(discovery: AutopilotDiscoveryResult, reachable: Mapping[str, Any]) -> Optional[ItemForm]:
    """The first form of an Android app that adds something the person keeps."""
    if discovery.target_kind != "android":
        return None
    screens = {screen.screen_id: screen for screen in discovery.screens}
    for edge in discovery.transitions:
        source, form = screens.get(edge.from_screen_id), screens.get(edge.to_screen_id)
        if edge.action != "tap" or source is None or form is None or source is form or source.screen_id not in reachable:
            continue
        entry = next((item for item in source.controls if item.control_id == edge.control_id), None)
        thing = opens_an_item_form(entry.semantic_label) if entry and not entry.input_capable else None
        if not thing or not entry.locators or entry.risk == "blocked":
            continue
        found = form_controls(form, thing)
        if found:
            return ItemForm(source, entry, form, *found, thing)
    return None


def main_job_cases(job: ItemForm, way: list[str]) -> list[dict[str, Any]]:
    """The cases, in the order in which a person would do the jobs."""
    thing, entry, save = job.thing, job.entry.semantic_label, job.save.semantic_label
    create = [
        "Launch application", *way, f"Tap {entry}", f"Name the new {thing}", f"Save it with {save}",
        f"Check that the new {thing} is shown",
    ]
    tidy = f"Remove the sample {thing}"
    article = "an" if thing[0] in "aeiou" else "a"
    return [
        {
            "key": "CREATE", "title": f"Create {article} {thing}", "priority": "critical",
            "objective": f"A person can add {article} {thing} and see it in the app.",
            "steps": [*create, tidy], "expected": [f"The new {thing} is shown with its name"],
        },
        {
            "key": "KEEP", "title": f"A saved {thing} is still there after reopening the app", "priority": "critical",
            "objective": f"{thing.capitalize()} data is kept when the app is closed.",
            "steps": [*create, "Close and reopen the application", f"Check that the new {thing} is shown", tidy],
            "expected": [f"The {thing} is shown after the app is closed and opened again"],
        },
        {
            "key": "CHANGE", "title": f"Change {article} {thing}", "priority": "critical",
            "objective": f"A person can change {article} {thing} that they saved.",
            "steps": [
                *create, f"Change the name of the {thing}", f"Check that the new {thing} is shown",
                f"Check that the old name of the {thing} is gone", tidy,
            ],
            "expected": [f"The {thing} shows its new name", "The old name is gone"],
        },
        {
            "key": "DELETE", "title": f"Delete {article} {thing}", "priority": "critical",
            "objective": f"A person can remove {article} {thing} that they no longer need.",
            "steps": [*create, f"Delete the {thing} and confirm", f"Check that the {thing} is gone"],
            "expected": [f"The {thing} is no longer shown"],
        },
    ]


# Plain sentence -> what the runner does.
_OPERATIONS = (
    (re.compile(r"^Name the new ", re.I), "name"),
    (re.compile(r"^Save it with ", re.I), "save"),
    (re.compile(r"^Check that the new .+ is shown$", re.I), "expect"),
    (re.compile(r"^Check that the old name .+ is gone$", re.I), "expect_old_gone"),
    (re.compile(r"^Check that the .+ is gone$", re.I), "expect_gone"),
    (re.compile(r"^Close and reopen the application$", re.I), "reopen"),
    (re.compile(r"^Change the name of the ", re.I), "change"),
    (re.compile(r"^Delete the .+ and confirm$", re.I), "delete"),
    (re.compile(r"^Remove the sample ", re.I), "tidy"),
)


def main_job_operation(step: str) -> Optional[str]:
    return next((name for pattern, name in _OPERATIONS if pattern.match(step.strip())), None)


def is_main_job(test_id: str | None) -> bool:
    return str(test_id or "").startswith(MAIN_JOB_PREFIX)


class MainJobUnavailable(RuntimeError):
    """The app shows no control for this job, which says nothing about whether the job works."""


class MainJobRunner:
    """Performs one main job on the live screen, for the one item that it created itself."""

    def __init__(
        self, driver: Any, *, thing: str, relaunch: Callable[[], None], enter: Callable[[Any, str], Any],
        pause: Callable[[float], None] = time.sleep, stamp: str | None = None,
    ):
        self.driver, self.thing = driver, thing
        self._relaunch, self._enter, self._pause = relaunch, enter, pause
        self.name = f"{SAMPLE_NAME} {stamp or datetime.now().strftime('%H%M%S')}"
        self.old_name: str | None = None

    # -- reading the screen -------------------------------------------------
    def _nodes(self) -> list[ET.Element]:
        try:
            root = ET.fromstring(str(self.driver.page_source or ""))
        except ET.ParseError:
            return []
        return [node for node in root.iter() if node.get("displayed") != "false"]

    @staticmethod
    def _texts(nodes: list[ET.Element]) -> list[str]:
        return [" ".join(value.split()) for node in nodes for key in ("text", "content-desc") if (value := node.get(key))]

    @staticmethod
    def _is_field(node: ET.Element) -> bool:
        return (node.get("class") or "").endswith(("EditText", "AutoCompleteTextView"))

    def shows(self, name: str, *, exactly: bool = False) -> bool:
        def found(nodes: list[ET.Element]) -> bool:
            return any(name == text if exactly else name in text for text in self._texts(nodes))

        nodes = self._nodes()
        if found([node for node in nodes if not self._is_field(node)]):
            return True
        # A name that stands only in a field is saved once the form with its save button is closed.
        return found(nodes) and self._matching(_SAVE, pressable=True) is None

    def _wait(self, condition: Callable[[], bool], seconds: float = 6.0) -> bool:
        waited = 0.0
        while not condition():
            if waited >= seconds:
                return False
            self._pause(0.5)
            waited += 0.5
        return True

    def _matching(self, pattern: re.Pattern[str], *, pressable: bool = False) -> Optional[str]:
        """The XPath of the one control with such a name. Two of them leave open which is meant."""
        found: dict[str, None] = {}
        for node in self._nodes():
            if self._is_field(node) or node.get("enabled") == "false":
                continue
            if pressable and node.get("clickable") != "true" and not (node.get("class") or "").endswith("Button"):
                continue
            for key in ("content-desc", "text"):
                value = node.get(key) or ""
                if pattern.fullmatch(words(value)):
                    quote = "'" if '"' in value else '"'
                    path = f"//*[@{key}={quote}{value}{quote}]"
                    if path in found:
                        return None
                    found[path] = None
                    break
        return next(iter(found)) if len(found) == 1 else None

    def _press(self, path: str) -> None:
        self.driver.find_element("xpath", path).click()
        self._pause(1.0)

    def _hide_keyboard(self) -> None:
        try:
            self.driver.hide_keyboard()
        except Exception:
            pass

    # -- finding the control for a job --------------------------------------
    def _open(self, pattern: re.Pattern[str], job: str) -> None:
        """Press the control for a job: on this screen, in its menu, or after opening the item."""
        if not self.shows(self.name):
            # Without the sample on the screen, the control would act on something else.
            raise MainJobUnavailable(f"The sample {self.thing} is not on the screen, so QTXpert did not try to {job} anything.")
        for opened_item in (False, True):
            if opened_item and not self._open_item():
                break
            control = self._matching(pattern)
            if control is None and (menu := self._matching(_MENU)):
                self._press(menu)
                control = self._matching(pattern)
                if control is None:
                    self._scroll_menu()
                    control = self._matching(pattern)
                if control is None:
                    self.driver.back()
                    self._pause(0.8)
            if control is not None:
                self._press(control)
                return
        raise MainJobUnavailable(
            f"The app shows no button or menu entry to {job} the {self.thing} that QTXpert could recognise."
        )

    def _open_item(self) -> bool:
        try:
            self.driver.find_element("xpath", f'//*[contains(@text, "{self.name}")]').click()
        except Exception:
            return False
        self._pause(1.0)
        return self.shows(self.name)

    def _scroll_menu(self) -> None:
        try:
            size = self.driver.get_window_size()
            x, height = int(size["width"] * 0.75), size["height"]
            self.driver.swipe(x, int(height * 0.7), x, int(height * 0.35), 400)
            self._pause(0.6)
        except Exception:
            pass

    # -- the jobs -----------------------------------------------------------
    def expect(self) -> None:
        if not self._wait(lambda: self.shows(self.name)):
            raise AssertionError(f"The {self.thing} \"{self.name}\" is not shown.")

    def expect_gone(self, name: str | None = None) -> None:
        gone = name or self.name
        if not self._wait(lambda: bool(self._nodes()) and not self.shows(gone)):
            raise AssertionError(f"The {self.thing} \"{gone}\" is still shown.")

    def fill(self, field: Any) -> None:
        self._enter(field, self.name)
        self._hide_keyboard()

    def reopen(self) -> None:
        self._relaunch()
        self._pause(1.0)

    def change(self) -> None:
        name = re.escape(self.thing)
        self._open(re.compile(rf"(?:rename|edit)(?: the| this)?(?: {name})?(?: name| title)?"), "change")
        new_name = f"{self.name} changed"
        target = None
        if any(self._is_field(node) and self.name in (node.get("text") or "") for node in self._nodes()):
            target = self.driver.find_element(
                "xpath", f'//*[contains(@text, "{self.name}") and contains(@class, "EditText")]',
            )
        if target is None:
            raise MainJobUnavailable(f"The form to change the {self.thing} did not show its current name.")
        self._enter(target, new_name)
        self._hide_keyboard()
        save = self._matching(_SAVE, pressable=True) or self._matching(
            re.compile(rf"(?:save|update|rename)(?: {name})?"), pressable=True,
        )
        if save is None:
            raise MainJobUnavailable(f"The form to change the {self.thing} has no save button that QTXpert could recognise.")
        self._press(save)
        self.old_name, self.name = self.name, new_name

    def expect_old_gone(self) -> None:
        # The new name contains the old one, so look for the old name on its own.
        old = self.old_name or ""
        if not self._wait(lambda: bool(self._nodes()) and not self.shows(old, exactly=True)):
            raise AssertionError(f"The old name \"{old}\" is still shown.")

    def delete(self) -> None:
        name = re.escape(self.thing)
        self._open(
            re.compile(rf"(?:delete|remove)(?: the| this)?(?: {name})?|move to (?:trash|bin)"), "delete",
        )
        if confirm := self._confirmation():
            self._press(confirm)

    def _confirmation(self) -> Optional[str]:
        # A question has a way out. Without one this is an ordinary screen, and nothing is left to confirm.
        if self._matching(re.compile(r"no|cancel|keep|not now"), pressable=True) is None:
            return None
        return self._matching(_CONFIRM, pressable=True)

    def tidy(self) -> bool:
        """Remove the sample again. It is not part of what the case checks."""
        try:
            if not self.shows(self.name):
                return False
            self.delete()
            return not self.shows(self.name)
        except Exception:
            return False
