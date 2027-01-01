"""The jobs of a notes app, performed on a small copy of its screens."""
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest

from app.config import Settings
from app.schemas.autopilot import AutopilotAnalysis, AutopilotDiscoveryResult, AutopilotSuiteRequest, DiscoveredScreen, DiscoveredTransition
from app.services.appium_compat import ProviderLifecycleUnavailable
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_discovery import AutopilotDiscoveryService
from app.services.autopilot_ir import AutopilotIRCompiler
from app.services.autopilot_main_jobs import opens_an_item_form
from app.services.autopilot_suite import AutopilotSuiteService

PACKAGE = "org.example.notes"


def _node(kind: str, text: str = "", *, tap: bool = False, desc: str = "", rid: str = "") -> str:
    return (
        f'<node package="{PACKAGE}" class="android.widget.{kind}" text={quoteattr(text)} content-desc={quoteattr(desc)} '
        f'resource-id="{rid}" clickable="{str(tap).lower()}" enabled="true" displayed="true" bounds="[0,0][100,100]" />'
    )


class _Element:
    def __init__(self, app, node):
        self.app, self.node, self.text = app, node, node.get("text") or ""

    def is_enabled(self):
        return True

    is_displayed = is_enabled

    def clear(self):
        self.app.typed = ""

    def send_keys(self, value):
        self.app.typed += value

    def get_attribute(self, name):
        return self.app.typed if name == "text" else self.node.get(name)

    def click(self):
        self.app.press(self.node.get("content-desc") or self.node.get("text"))


class NotesApp:
    """A notes app: the open note is a title and a body, its jobs are in a menu."""

    def __init__(self, *, saves=True, keeps=True, deletes=True, menu=("Rename note", "Delete note", "Delete all notes")):
        self.notes, self.view, self.typed = ["General note"], "note", ""
        self.saves, self.keeps, self.deletes, self.menu = saves, keeps, deletes, menu
        self.current_package, self.current_activity = PACKAGE, ".MainActivity"
        self.pressed: list[str] = []

    @property
    def page_source(self):
        ok = _node("Button", "OK", tap=True, rid="android:id/button1") + _node("Button", "Cancel", tap=True, rid="android:id/button2")
        parts = {
            "note": _node("TextView", self.notes[-1] if self.notes else "No notes") + _node("EditText", "", desc="Insert text here")
            + _node("Button", desc="Create new note", tap=True) + _node("ImageView", desc="More options", tap=True),
            "create": _node("TextView", "Create new note") + _node("EditText", self.typed, rid=f"{PACKAGE}:id/label") + ok,
            "menu": "".join(_node("TextView", item) for item in self.menu),
            "rename": _node("TextView", "Rename note") + _node("EditText", self.typed, rid=f"{PACKAGE}:id/label") + ok,
            "delete": _node("TextView", f"Delete {self.notes[-1]}?" if self.notes else "") + _node("Button", "Yes", tap=True)
            + _node("Button", "No", tap=True),
        }
        return f"<hierarchy>{parts[self.view]}</hierarchy>"

    def press(self, label):
        self.pressed.append(label)
        if self.view == "note":
            self.view = {"Create new note": "create", "More options": "menu"}.get(label, "note")
            self.typed = ""
        elif self.view == "menu":
            self.view = {"Rename note": "rename", "Delete note": "delete"}[label]
            self.typed = self.notes[-1]
        elif self.view in {"create", "rename"}:
            if label == "OK" and self.saves:
                self.notes = [*(self.notes if self.view == "create" else self.notes[:-1]), self.typed]
            if label in {"OK", "Cancel"}:
                self.view = "note"
        elif self.view == "delete":
            if label == "Yes" and self.deletes:
                self.notes.pop()
            self.view = "note"

    def find_element(self, by, value):
        attribute, wanted = {"accessibility id": ("content-desc", value), "id": ("resource-id", value)}.get(by, (None, None))
        for node in ET.fromstring(self.page_source).iter("node"):
            if attribute and node.get(attribute) == wanted:
                return _Element(self, node)
            if by == "xpath":
                if (match := re.search(r'contains\(@text, "(.+?)"\)', value)) and match.group(1) in node.get("text"):
                    if "EditText" in value and not node.get("class").endswith("EditText"):
                        continue
                    return _Element(self, node)
                if (match := re.search(r"@(text|content-desc)=\"(.+?)\"", value)) and node.get(match.group(1)) == match.group(2):
                    return _Element(self, node)
        raise LookupError(value)

    def back(self):
        self.view = "note"

    def hide_keyboard(self):
        pass

    def get_screenshot_as_file(self, path):
        Path(path).write_bytes(b"png")
        return True


def _analysis(**updates):
    return AutopilotAnalysis(job_id="j" * 36, filename="notes.apk", sha256="0" * 64, package_name=PACKAGE, tests=[], **updates)


def _discovery(**updates):
    app = NotesApp()
    home = app.page_source
    app.view = "create"
    screens = [
        DiscoveredScreen(screen_id=name, fingerprint=name[0] * 64, controls=AutopilotDiscoveryService.parse_controls(source))
        for name, source in (("home", home), ("form", app.page_source))
    ]
    entry = next(item for item in screens[0].controls if item.semantic_label == "Create new note")
    assert entry.risk == "safe"
    return AutopilotDiscoveryResult(**{
        "job_id": "j" * 36, "status": "completed", "provider": "appium", "started_at": "2027-01-01T00:00:00+00:00",
        "finished_at": "2027-01-01T00:01:00+00:00", "duration_seconds": 60, "device_name": "Phone", "target_ready": True,
        "screens": screens, "transitions": [DiscoveredTransition(
            from_screen_id="home", to_screen_id="form", control_id=entry.control_id, control_label=entry.semantic_label,
        )], **updates,
    })


def _jobs(discovery):
    plan = AutopilotPrototypeService.expand_discovered_coverage(_analysis(), discovery)
    bundle = AutopilotIRCompiler().compile_bundle(plan, discovery)
    return {test.title: test for test in bundle.tests if test.test_id.startswith("QT-RUNTIME-JOB-")}


def _perform(app, title, tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    service = AutopilotSuiteService(Settings(), prototype=object())

    def relaunch(*_, **__):
        app.view = "note"
        if not app.keeps:
            app.notes = ["General note"]

    monkeypatch.setattr(service, "_reset_to_application", relaunch)
    discovery = _discovery()
    return service._execute_test(app, _jobs(discovery)[title], tmp_path, PACKAGE, discovery=discovery)


@pytest.mark.parametrize(("label", "thing"), [
    ("Create new note", "note"), ("New task", "task"), ("Add an event", "event"), ("Add shopping list", "shopping list"),
    ("New categories", "category"), ("Add contact", None), ("New payment", None), ("Create account", None),
    ("New message", None), ("Add beneficiary", None), ("Add to cart", None), ("Create", None), ("Notes", None),
])
def test_only_things_that_a_person_keeps_for_themselves_are_added(label, thing):
    assert opens_an_item_form(label) == thing


def test_the_main_jobs_come_first_and_can_run():
    plan = AutopilotPrototypeService.expand_discovered_coverage(_analysis(), _discovery())

    assert [test.title for test in plan.tests[:4]] == [
        "Create a note", "A saved note is still there after reopening the app", "Change a note", "Delete a note",
    ]
    assert all(test.readiness == "executable" for test in _jobs(_discovery()).values())


@pytest.mark.parametrize("title", [
    "Create a note", "A saved note is still there after reopening the app", "Change a note", "Delete a note",
])
def test_a_working_app_passes_each_job_and_is_left_as_it_was(title, tmp_path, monkeypatch):
    app = NotesApp()

    outcome = _perform(app, title, tmp_path, monkeypatch)

    assert app.notes == ["General note"]
    assert "Delete all notes" not in app.pressed
    assert outcome["unfinished_assertions"] == 0


@pytest.mark.parametrize(("fault", "title", "message"), [
    ({"saves": False}, "Create a note", "is not shown"),
    ({"keeps": False}, "A saved note is still there after reopening the app", "is not shown"),
    ({"deletes": False}, "Delete a note", "still shown"),
])
def test_a_broken_job_fails(fault, title, message, tmp_path, monkeypatch):
    with pytest.raises(AssertionError, match=message):
        _perform(NotesApp(**fault), title, tmp_path, monkeypatch)


def test_a_job_without_a_control_is_blocked_and_presses_nothing_else(tmp_path, monkeypatch):
    app = NotesApp(menu=("Share", "Delete all notes"))

    with pytest.raises(ProviderLifecycleUnavailable, match="no button or menu entry to delete the note"):
        _perform(app, "Delete a note", tmp_path, monkeypatch)
    assert not {"Share", "Delete all notes"} & set(app.pressed)


def test_keep_app_data_leaves_out_the_jobs():
    test = _jobs(_discovery())["Delete a note"]
    request = AutopilotSuiteRequest(provider="local_runner", device_name="Phone", no_reset=True)

    assert "Keep app data" in AutopilotSuiteService._keeping_app_data(test, request).readiness_reason
    assert AutopilotSuiteService._keeping_app_data(test, request.model_copy(update={"no_reset": False})) is test


def test_a_dialog_that_asks_for_text_is_a_form_and_a_question_is_not():
    app = NotesApp()
    app.view = "create"
    assert AutopilotDiscoveryService._runtime_prompt_kind(app, app.page_source) is None
    app.view = "delete"
    assert AutopilotDiscoveryService._runtime_prompt_kind(app, app.page_source) == "app_confirmation"
