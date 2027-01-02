import pytest
from pathlib import Path
from pydantic import ValidationError
from types import SimpleNamespace

from app.schemas.autopilot import (
    AutopilotDiscoveryRequest,
    AutopilotDiscoveryResult,
    DiscoveredControl,
    DiscoveredScreen,
    DiscoveredTransition,
    DiscoveryLocator,
    RuntimePromptChoice,
)
from app.services.autopilot_discovery import AutopilotDiscoveryService


def test_mobile_discovery_defaults_allow_a_bounded_large_app_cold_start():
    from app.config import Settings

    assert Settings.model_fields["AUTOPILOT_DISCOVERY_SETTLE_SECONDS"].default == 15
    assert Settings.model_fields["AUTOPILOT_DISCOVERY_SETTLE_RETRIES"].default == 6


SAMPLE_XML = '''
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" clickable="false" enabled="true">
    <node index="0" text="Sign in" resource-id="com.qtx:id/login" class="android.widget.Button" clickable="true" enabled="true" bounds="[10,10][200,80]" />
    <node index="1" text="Transfer money" resource-id="com.qtx:id/transfer" class="android.widget.Button" clickable="true" enabled="true" bounds="[10,90][200,160]" />
    <node index="2" text="" content-desc="Settings" resource-id="com.qtx:id/settings" class="android.widget.ImageButton" clickable="true" enabled="true" bounds="[210,10][260,60]" />
    <node index="3" text="Username" resource-id="com.qtx:id/username" class="android.widget.EditText" clickable="true" enabled="true" bounds="[10,180][300,240]" />
  </node>
</hierarchy>
'''

def test_runtime_prompt_parser_captures_observed_location_choices(tmp_path):
    class Driver:
        current_activity = "com.google.android.location.settings.LocationSettingsCheckerActivity"

        def get_screenshot_as_file(self, path):
            from pathlib import Path

            Path(path).write_bytes(b"png")
            return True

    source = (
        '<hierarchy><node package="com.google.android.gms" text="Location settings" '
        'class="android.widget.FrameLayout">'
        '<node package="com.google.android.gms" text="Turn on" '
        'resource-id="com.google.android.gms:id/positive_button" '
        'class="android.widget.Button" clickable="true" enabled="true" />'
        '<node package="com.google.android.gms" text="No thanks" '
        'resource-id="com.google.android.gms:id/negative_button" '
        'class="android.widget.Button" clickable="true" enabled="true" />'
        '</node></hierarchy>'
    )

    prompt = AutopilotDiscoveryService._runtime_prompt_observation(
        Driver(), source, tmp_path, "android"
    )

    assert prompt is not None
    assert prompt.kind == "location_settings"
    assert [(choice.label, choice.decision) for choice in prompt.choices] == [
        ("Turn on", "allow"),
        ("No thanks", "deny"),
    ]
    assert all(choice.locators for choice in prompt.choices)
    assert prompt.screenshot_path
    assert prompt.page_source_path


def test_runtime_prompt_parser_captures_yes_no_app_confirmation_dialog(tmp_path):
    class Driver:
        current_activity = "com.qtx.demo.MainActivity"

        def get_screenshot_as_file(self, path):
            from pathlib import Path

            Path(path).write_bytes(b"png")
            return True

    source = (
        '<hierarchy><node package="com.qtx.demo" class="android.widget.FrameLayout">'
        '<node package="com.qtx.demo" class="android.view.ViewGroup">'
        '<node package="com.qtx.demo" text="Continue with location?" class="android.widget.TextView" />'
        '<node package="com.qtx.demo" text="Yes" resource-id="com.qtx.demo:id/yes" '
        'class="android.widget.Button" clickable="true" enabled="true" />'
        '<node package="com.qtx.demo" text="No" resource-id="com.qtx.demo:id/no" '
        'class="android.widget.Button" clickable="true" enabled="true" />'
        '</node></node></hierarchy>'
    )

    prompt = AutopilotDiscoveryService._runtime_prompt_observation(
        Driver(), source, tmp_path, "android"
    )

    assert prompt is not None
    assert prompt.kind == "app_confirmation"
    assert prompt.surface == "application"
    assert [(choice.label, choice.decision) for choice in prompt.choices] == [
        ("Yes", "allow"),
        ("No", "deny"),
    ]
    separate_prompt = AutopilotDiscoveryService._runtime_prompt_observation(
        Driver(),
        source.replace("Continue with location?", "Continue with camera?"),
        tmp_path,
        "android",
    )
    assert separate_prompt is not None
    assert separate_prompt.prompt_id != prompt.prompt_id


def test_runtime_prompt_parser_recognizes_proceed_cancel_confirmation(tmp_path):
    class Driver:
        current_activity = "com.fhc.InvestNation.uat.LoginActivity"

        def get_screenshot_as_file(self, path):
            Path(path).write_bytes(b"png")
            return True

    source = (
        '<hierarchy><node package="com.fhc.InvestNation.uat" class="android.widget.FrameLayout">'
        '<node text="Verify this session" class="android.widget.TextView" />'
        '<node text="Proceed" resource-id="com.fhc.InvestNation.uat:id/proceed" '
        'class="android.widget.Button" clickable="true" enabled="true" />'
        '<node text="Cancel" resource-id="com.fhc.InvestNation.uat:id/cancel" '
        'class="android.widget.Button" clickable="true" enabled="true" />'
        '</node></hierarchy>'
    )

    prompt = AutopilotDiscoveryService._runtime_prompt_observation(Driver(), source, tmp_path, "android")

    assert prompt is not None
    assert [(choice.label, choice.decision) for choice in prompt.choices] == [
        ("Proceed", "allow"),
        ("Cancel", "deny"),
    ]


def test_actionable_notification_copy_is_not_a_confirmation_prompt():
    source = (
        '<hierarchy><node text="Notifications" clickable="true" />'
        '<node text="Card Control Enabled. Online payments are enabled." clickable="true" />'
        '</hierarchy>'
    )

    assert AutopilotDiscoveryService._runtime_prompt_kind(SimpleNamespace(), source) is None


def test_password_change_fields_are_not_login_checkpoints():
    source = (
        '<hierarchy><node text="Change Password" class="android.widget.TextView" />'
        '<node text="Current Password" class="android.widget.EditText" password="true" bounds="[10,40][80,60]" />'
        '<node text="New Password" class="android.widget.EditText" password="true" bounds="[10,70][80,90]" />'
        '<node text="Confirm New Password" class="android.widget.EditText" password="true" bounds="[10,100][80,120]" />'
        '<node text="Update" class="android.widget.Button" clickable="true" />'
        '</hierarchy>'
    )
    controls = AutopilotDiscoveryService.parse_controls(source)
    screen = DiscoveredScreen(screen_id="change-password", fingerprint="change-password", controls=controls)

    assert sum(control.input_kind == "credential" for control in screen.controls) == 3
    assert AutopilotDiscoveryService._credential_controls(screen) == []
    assert AutopilotDiscoveryService._authentication_checkpoint_reason(screen, {}) is None
    requests = AutopilotDiscoveryService.runtime_input_requests([screen])
    assert [request.category for request in requests] == ["test_data"] * 3
    assert all(request.sensitive and request.status == "pending" for request in requests)


def test_email_recovery_form_keeps_its_input_separate_from_sign_in():
    source = (
        '<hierarchy><node text="Enter Email Address" class="android.widget.TextView" />'
        '<node text="Email Address" class="android.widget.EditText" />'
        '<node text="Proceed" class="android.widget.Button" clickable="true" />'
        '</hierarchy>'
    )
    screen = DiscoveredScreen(
        screen_id="forgot-password", fingerprint="forgot-password",
        controls=AutopilotDiscoveryService.parse_controls(source),
    )

    assert AutopilotDiscoveryService._credential_controls(screen) == []
    [request] = AutopilotDiscoveryService.runtime_input_requests([screen])
    assert request.category == "test_data"
    assert request.sensitive


def test_auth_checkpoint_marks_missing_otp_without_requiring_saved_credentials_again():
    otp = DiscoveredControl(
        control_id="verification-code",
        semantic_label="Verification code",
        class_name="android.widget.EditText",
        input_capable=True,
        input_kind="credential",
        enabled=True,
        locators=[DiscoveryLocator(strategy="id", value="com.example:id/otp", confidence=0.99)],
    )
    screen = DiscoveredScreen(
        screen_id="otp-checkpoint",
        fingerprint="otp-checkpoint",
        controls=[otp],
    )

    reason = AutopilotDiscoveryService._authentication_checkpoint_reason(
        screen,
        {"__auth_approved": "1"},
    )

    assert reason is not None
    assert reason.startswith("OTP checkpoint detected")


def test_ios_yes_no_app_checkpoint_does_not_require_an_alert_role(tmp_path):
    class Driver:
        current_activity = ""

        def get_screenshot_as_file(self, path):
            from pathlib import Path

            Path(path).write_bytes(b"png")
            return True

    source = (
        '<AppiumAUT><XCUIElementTypeOther name="Location choice">'
        '<XCUIElementTypeButton name="Yes" label="Yes" />'
        '<XCUIElementTypeButton name="No" label="No" />'
        '</XCUIElementTypeOther></AppiumAUT>'
    )
    prompt = AutopilotDiscoveryService._runtime_prompt_observation(
        Driver(), source, tmp_path, "ios"
    )

    assert prompt is not None
    assert prompt.kind == "app_confirmation"
    assert prompt.surface == "application"
    assert [(choice.label, choice.decision) for choice in prompt.choices] == [
        ("Yes", "allow"),
        ("No", "deny"),
    ]


@pytest.mark.parametrize(("role", "message", "label", "detected"), [
    ("android.app.AlertDialog", "Connection error", "OK", True),
    ("android.app.AlertDialog", "Welcome", "Got it", True),
    ("android.app.AlertDialog", "Confirm transfer", "OK", False),
    ("android.widget.FrameLayout", "Welcome", "Close", False),
])
def test_single_dismissal_requires_an_observed_app_alert(tmp_path, role, message, label, detected):
    driver = SimpleNamespace(current_activity="com.qtx.demo.MainActivity")
    source = (
        '<hierarchy><node package="com.qtx.demo" class="android.widget.FrameLayout">'
        '<node package="com.qtx.demo" class="android.widget.Button" text="Login" clickable="true" />'
        f'<node package="com.qtx.demo" class="{role}">'
        f'<node package="com.qtx.demo" class="android.widget.TextView" text="{message}" />'
        f'<node package="com.qtx.demo" class="android.widget.Button" text="{label}" '
        'resource-id="com.qtx.demo:id/dismiss" clickable="true" enabled="true" />'
        '</node></node></hierarchy>'
    )
    observation = AutopilotDiscoveryService._runtime_prompt_observation(
        driver, source, tmp_path, "android", persist_evidence=False,
    )
    if detected:
        assert observation is not None
        assert observation.surface == "application"
        assert [(choice.label, choice.decision) for choice in observation.choices] == [(label, "deny")]
    else:
        assert observation is None



def test_prompt_discovery_grants_runtime_permission_and_declines_location_settings():
    class AppiumBy:
        ACCESSIBILITY_ID = "accessibility id"
        ID = "id"
        XPATH = "xpath"

    class Element:
        def __init__(self, driver, value):
            self.driver = driver
            self.value = value

        def is_enabled(self):
            return True

        def click(self):
            self.driver.clicked = self.value

    class Driver:
        clicked = None

        def find_element(self, _by, value):
            return Element(self, value)

    driver = Driver()
    runtime_choices = [
        RuntimePromptChoice(
            key="dont-allow",
            label="Don't allow",
            decision="deny",
            locators=[DiscoveryLocator(strategy="id", value="deny-button", confidence=0.99)],
        ),
        RuntimePromptChoice(
            key="while-using",
            label="While using the app",
            decision="allow",
            locators=[DiscoveryLocator(strategy="id", value="allow-button", confidence=0.99)],
        ),
    ]
    location_choices = [
        RuntimePromptChoice(
            key="turn-on",
            label="Turn on",
            decision="allow",
            locators=[DiscoveryLocator(strategy="id", value="turn-on", confidence=0.99)],
        ),
        RuntimePromptChoice(
            key="no-thanks",
            label="No thanks",
            decision="deny",
            locators=[DiscoveryLocator(strategy="id", value="no-thanks", confidence=0.99)],
        ),
    ]

    runtime_key, runtime_clicked = AutopilotDiscoveryService._choose_system_prompt_branch(
        driver, runtime_choices, AppiumBy, prompt_kind="runtime_permission"
    )
    assert (runtime_key, runtime_clicked) == ("while-using", True)
    assert driver.clicked == "allow-button"

    settings_key, settings_clicked = AutopilotDiscoveryService._choose_system_prompt_branch(
        driver, location_choices, AppiumBy, prompt_kind="location_settings"
    )
    assert (settings_key, settings_clicked) == ("no-thanks", True)
    assert driver.clicked == "no-thanks"

    confirmation_key, confirmation_clicked = AutopilotDiscoveryService._choose_system_prompt_branch(
        driver,
        [
            RuntimePromptChoice(
                key="proceed", label="Proceed", decision="allow",
                locators=[DiscoveryLocator(strategy="id", value="proceed", confidence=0.99)],
            ),
            RuntimePromptChoice(
                key="cancel", label="Cancel", decision="deny",
                locators=[DiscoveryLocator(strategy="id", value="cancel", confidence=0.99)],
            ),
        ],
        AppiumBy,
        prompt_kind="app_confirmation",
    )
    assert (confirmation_key, confirmation_clicked) == ("cancel", True)
    confirmation_key, confirmation_clicked = AutopilotDiscoveryService._choose_system_prompt_branch(
        driver,
        [
            RuntimePromptChoice(
                key="proceed", label="Proceed", decision="allow",
                locators=[DiscoveryLocator(strategy="id", value="proceed", confidence=0.99)],
            ),
            RuntimePromptChoice(
                key="cancel", label="Cancel", decision="deny",
                locators=[DiscoveryLocator(strategy="id", value="cancel", confidence=0.99)],
            ),
        ],
        AppiumBy,
        prompt_kind="app_confirmation",
        allow_app_confirmation=True,
    )
    assert (confirmation_key, confirmation_clicked) == ("proceed", True)
    assert driver.clicked == "proceed"


@pytest.mark.parametrize(("label", "decision"), [
    ("allow notifications", "allow"),
    ("do not proceed", "deny"),
    ("notifications", None),
])
def test_native_prompt_choice_uses_complete_option_words(label, decision):
    assert AutopilotDiscoveryService._prompt_choice_decision(label) == decision


def test_runtime_prompt_id_distinguishes_same_kind_with_different_prompt_copy(tmp_path):
    class Driver:
        current_activity = "com.android.permissioncontroller.permission.ui.GrantPermissionsActivity"

        def get_screenshot_as_file(self, path):
            Path(path).write_bytes(b"png")
            return True

    def prompt_source(permission_label):
        return (
            '<hierarchy><node package="com.android.permissioncontroller" '
            'class="android.widget.FrameLayout">'
            f'<node package="com.android.permissioncontroller" text="{permission_label}" '
            'class="android.widget.TextView" />'
            '<node package="com.android.permissioncontroller" text="Don\'t allow" '
            'resource-id="com.android.permissioncontroller:id/deny_button" '
            'class="android.widget.Button" clickable="true" enabled="true" />'
            '<node package="com.android.permissioncontroller" text="Allow while using the app" '
            'resource-id="com.android.permissioncontroller:id/allow_button" '
            'class="android.widget.Button" clickable="true" enabled="true" />'
            '</node></hierarchy>'
        )

    location = AutopilotDiscoveryService._runtime_prompt_observation(
        Driver(), prompt_source("Location permission"), tmp_path, "android"
    )
    camera = AutopilotDiscoveryService._runtime_prompt_observation(
        Driver(), prompt_source("Camera permission"), tmp_path, "android"
    )

    assert location is not None and camera is not None
    assert location.kind == camera.kind == "runtime_permission"
    assert location.prompt_id != camera.prompt_id


LABELLED_LOGIN_XML = '''
<hierarchy rotation="0">
  <node index="0" class="android.widget.FrameLayout" clickable="false" enabled="true">
    <node index="0" text="User ID" class="android.view.View" clickable="false" enabled="true" />
    <node index="1" text="(Email address)" class="android.view.View" clickable="false" enabled="true" />
    <node index="2" text="*" class="android.view.View" clickable="false" enabled="true" />
    <node index="3" text="" class="android.widget.EditText" clickable="true" enabled="true" bounds="[10,100][300,150]" />
    <node index="4" text="Password" class="android.view.View" clickable="false" enabled="true" />
    <node index="5" text="*" class="android.view.View" clickable="false" enabled="true" />
    <node index="6" text="" class="android.widget.EditText" clickable="true" enabled="true" bounds="[10,200][300,250]" />
  </node>
</hierarchy>
'''

GENERIC_LOGIN_XML = '''
<hierarchy rotation="0">
  <node index="0" class="android.widget.FrameLayout" clickable="false" enabled="true">
    <node index="0" text="" class="android.widget.EditText" clickable="true" enabled="true" resource-id="com.qtx:id/field_1" bounds="[10,100][300,150]" />
    <node index="1" text="" class="android.widget.EditText" clickable="true" enabled="true" resource-id="com.qtx:id/field_2" bounds="[10,200][300,250]" />
    <node index="2" text="Continue" class="android.widget.Button" clickable="true" enabled="true" resource-id="com.qtx:id/continue" bounds="[10,280][300,340]" />
  </node>
</hierarchy>
'''

GENERIC_SUBMIT_LOGIN_XML = '''
<hierarchy rotation="0">
  <node index="0" class="android.widget.FrameLayout" clickable="false" enabled="true">
    <node index="0" text="" class="android.widget.EditText" clickable="true" enabled="true" resource-id="com.qtx:id/field_1" bounds="[10,100][300,150]" />
    <node index="1" text="" class="android.widget.EditText" clickable="true" enabled="true" resource-id="com.qtx:id/field_2" bounds="[10,200][300,250]" />
    <node index="2" text="Submit" class="android.widget.Button" clickable="true" enabled="true" resource-id="com.qtx:id/submit" bounds="[10,280][300,340]" />
  </node>
</hierarchy>
'''

SCROLLABLE_XML = '''
<hierarchy rotation="0">
  <node index="0" class="android.widget.ScrollView" scrollable="true" enabled="true"
        resource-id="com.qtx:id/content" bounds="[0,0][1080,1920]" />
</hierarchy>
'''


def test_parse_controls_builds_semantics_and_locator_candidates():
    controls = AutopilotDiscoveryService.parse_controls(SAMPLE_XML)
    by_label = {control.semantic_label: control for control in controls}

    assert "Sign in" in by_label
    assert by_label["Sign in"].risk == "safe"
    assert by_label["Sign in"].locators[0].strategy == "id"
    assert by_label["Settings"].locators[0].strategy == "accessibility_id"
    assert by_label["Username"].input_capable is True
    assert by_label["Username"].input_kind == "credential"
    assert by_label["Username"].text == ""


def test_parse_controls_marks_scrollable_surfaces_for_bounded_traversal():
    controls = AutopilotDiscoveryService.parse_controls(SCROLLABLE_XML)

    assert len(controls) == 1
    assert controls[0].scrollable is True
    assert controls[0].semantic_label == "Scrollable content"
    # The container is observed as a reviewable surface; traversal invokes the
    # bounded gesture directly rather than clicking the container as a safe
    # business control.
    assert controls[0].risk == "review"
    assert controls[0].locators

def test_discovery_scroll_directions_follow_observed_scroll_container_axes():
    horizontal = SimpleNamespace(
        controls=[SimpleNamespace(scrollable=True, class_name="android.widget.HorizontalScrollView")]
    )
    mixed_axes = SimpleNamespace(
        controls=[
            SimpleNamespace(scrollable=True, class_name="android.widget.ScrollView"),
            SimpleNamespace(scrollable=True, class_name="android.widget.HorizontalScrollView"),
        ]
    )
    unmarked_surface = SimpleNamespace(controls=[])

    assert AutopilotDiscoveryService._scroll_directions(horizontal) == ["right"]
    assert AutopilotDiscoveryService._scroll_directions(mixed_axes) == ["down", "right"]
    # Preserve the previous bounded vertical probe when the hierarchy omits
    # an explicit scroll container.
    assert AutopilotDiscoveryService._scroll_directions(unmarked_surface) == ["down"]


def test_scroll_forward_uses_horizontal_appium_gesture_for_horizontal_surface():
    class Driver:
        def __init__(self):
            self.calls = []

        def get_window_size(self):
            return {"width": 400, "height": 800}

        def execute_script(self, command, arguments):
            self.calls.append((command, arguments))
            return True

    driver = Driver()

    assert AutopilotDiscoveryService._scroll_forward(driver, direction="right") is True
    assert driver.calls == [
        (
            "mobile: scrollGesture",
            {
                "left": 48,
                "top": 0,
                "width": 312,
                "height": 800,
                "direction": "right",
                "percent": 0.75,
            },
        )
    ]


def test_scroll_forward_falls_back_to_horizontal_native_swipe():
    class Driver:
        def __init__(self):
            self.swipes = []

        def get_window_size(self):
            return {"width": 400, "height": 800}

        def swipe(self, *args, **kwargs):
            self.swipes.append((args, kwargs))

    driver = Driver()

    assert AutopilotDiscoveryService._scroll_forward(driver, direction="right") is True
    assert driver.swipes == [((328, 400, 88, 400), {"duration": 700})]


def test_scroll_forward_distinguishes_end_of_content_from_unsupported_gesture():
    class Driver:
        def execute_script(self, command, arguments):
            return False

    assert AutopilotDiscoveryService._scroll_forward(Driver()) is False
    assert AutopilotDiscoveryService._scroll_forward(object()) is None


def test_scroll_gesture_uses_observed_container_bounds():
    driver = SimpleNamespace(
        get_window_size=lambda: {"width": 720, "height": 1600},
        execute_script=lambda command, arguments: observed.append((command, arguments)) or False,
    )
    observed = []
    container = DiscoveredControl(
        control_id="scroll", semantic_label="Scrollable content", class_name="android.widget.ScrollView",
        bounds="[27,489][693,1476]", scrollable=True,
    )

    assert AutopilotDiscoveryService._scroll_forward(driver, controls=[container]) is False
    assert observed == [("mobile: scrollGesture", {
        "left": 27, "top": 489, "width": 666, "height": 987, "direction": "down", "percent": 0.75,
    })]


def test_scroll_gesture_targets_the_observed_android_container_when_available():
    observed = []
    driver = SimpleNamespace(
        get_window_size=lambda: {"width": 720, "height": 1600},
        find_elements=lambda strategy, selector: (
            [SimpleNamespace(id="scroll-container")] if (strategy, selector) == ("id", "qa:id/results") else []
        ),
        execute_script=lambda command, arguments: observed.append((command, arguments)) or False,
    )
    container = DiscoveredControl(
        control_id="scroll", semantic_label="Results list", class_name="android.widget.ScrollView",
        bounds="[27,489][693,1476]", scrollable=True,
        locators=[DiscoveryLocator(strategy="id", value="qa:id/results", confidence=0.97)],
    )

    assert AutopilotDiscoveryService._scroll_forward(driver, controls=[container]) is False
    assert observed == [("mobile: scrollGesture", {
        "elementId": "scroll-container", "direction": "down", "percent": 0.75,
    })]


def test_scroll_viewport_preserves_new_clickable_controls():
    first_view = [
        DiscoveredControl(control_id=f"control-{index}", semantic_label=f"Item {name}", clickable=True)
        for index, name in enumerate(("Alpha", "Bravo", "Charlie", "Delta", "Echo"))
    ]
    screen = DiscoveredScreen(screen_id="first", fingerprint="first", controls=first_view)
    next_view = [*first_view, DiscoveredControl(control_id="next", semantic_label="More details", clickable=True)]

    assert AutopilotDiscoveryService._screen_similarity(screen, None, None, next_view) > 0.78
    assert AutopilotDiscoveryService._screen_similarity(
        screen, None, None, next_view, require_matching_viewport=True,
    ) == 0.0


def test_refreshing_a_known_control_preserves_its_recorded_transition_id():
    original = DiscoveredControl(
        control_id="observed-update", semantic_label="Update", class_name="android.view.View",
        bounds="[20,40][160,90]", enabled=True, clickable=True,
        locators=[DiscoveryLocator(strategy="accessibility_id", value="Update", confidence=0.98)],
    )
    screen = DiscoveredScreen(screen_id="profile", fingerprint="profile", controls=[original])
    refreshed = original.model_copy(update={
        "control_id": "moved-update", "bounds": "[20,90][160,140]", "enabled": False,
    })

    AutopilotDiscoveryService._merge_screen_controls(screen, [refreshed])

    [control] = screen.controls
    assert control.control_id == original.control_id
    assert control.bounds == refreshed.bounds
    assert control.enabled is False


def test_verified_uat_crawl_can_probe_named_navigation_controls():
    controls = AutopilotDiscoveryService.parse_controls(
        '<hierarchy><node class="android.widget.Button" enabled="true" clickable="true" content-desc="MF"/>'
        '<node class="android.widget.Button" enabled="true" clickable="true" content-desc="Send Invite"/>'
        '</hierarchy>'
    )
    avatar = next(control for control in controls if control.semantic_label == "MF")
    assert AutopilotDiscoveryService._select_safe_control(controls, set()) is None
    assert AutopilotDiscoveryService._select_safe_control(
        controls, set(), explore_named_uat_controls=True,
    ) == avatar
    assert AutopilotDiscoveryService._select_safe_control(
        controls, {avatar.control_id}, explore_named_uat_controls=True,
    ) is None


def test_runtime_input_requests_are_reference_only():
    controls = AutopilotDiscoveryService.parse_controls(SAMPLE_XML)
    from app.schemas.autopilot import DiscoveredScreen

    screen = DiscoveredScreen(
        screen_id="screen-001",
        fingerprint="fp",
        package_name="com.qtx",
        activity_name=".MainActivity",
        controls=controls,
    )
    requests = AutopilotDiscoveryService.runtime_input_requests([screen])
    assert len(requests) == 1
    assert requests[0].source == "runtime"
    assert requests[0].category == "credential"
    assert requests[0].sensitive is True
    assert requests[0].field_type == "credential"
    assert requests[0].reference_present is False
    assert "username" in requests[0].label.lower()
    assert requests[0].question
    assert "user id" in requests[0].question.lower()
    assert requests[0].placeholder
    assert requests[0].format_hint


def test_runtime_checkpoint_keeps_observed_screen_evidence_reference():
    from uuid import UUID
    from app.schemas.autopilot import DiscoveredScreen

    screen = DiscoveredScreen(
        screen_id="screen-evidence",
        fingerprint="e" * 64,
        screenshot_asset_id=UUID("11111111-1111-1111-1111-111111111111"),
        page_source_asset_id=UUID("22222222-2222-2222-2222-222222222222"),
        controls=[DiscoveredControl(
            control_id="email",
            semantic_label="Email",
            class_name="android.widget.EditText",
            input_capable=True,
            input_kind="credential",
            locators=[DiscoveryLocator(strategy="id", value="com.qtx:id/email", confidence=0.95)],
        )],
    )

    request = AutopilotDiscoveryService.runtime_input_requests([screen])[0]
    assert str(request.screenshot_asset_id) == "11111111-1111-1111-1111-111111111111"
    assert str(request.page_source_asset_id) == "22222222-2222-2222-2222-222222222222"


def test_runtime_input_requests_auto_select_bounded_synthetic_data_for_public_fields():
    from app.schemas.autopilot import DiscoveredScreen

    screen = DiscoveredScreen(
        screen_id="screen-public-form",
        fingerprint="public-form",
        controls=[
            DiscoveredControl(
                control_id="address",
                semantic_label="Address line 1",
                class_name="android.widget.EditText",
                input_capable=True,
                input_kind="test_data",
                locators=[DiscoveryLocator(strategy="id", value="com.qtx:id/address", confidence=0.95)],
            ),
        ],
    )

    requests = AutopilotDiscoveryService.runtime_input_requests([screen])

    assert len(requests) == 1
    assert requests[0].category == "test_data"
    assert requests[0].sensitive is False
    assert requests[0].status == "random"
    assert requests[0].reference_present is True
    assert "bounded synthetic" in requests[0].reason.lower()


def test_runtime_input_requests_use_accessibility_sibling_labels():
    controls = AutopilotDiscoveryService.parse_controls(LABELLED_LOGIN_XML)

    assert [control.semantic_label for control in controls if control.input_capable] == [
        "(Email address)",
        "Password",
    ]
    assert [control.input_kind for control in controls if control.input_capable] == [
        "credential",
        "credential",
    ]


def test_unlabelled_login_fields_are_promoted_to_user_id_and_password():
    controls = AutopilotDiscoveryService.parse_controls(GENERIC_LOGIN_XML)
    normalized = AutopilotDiscoveryService._ensure_auth_input_semantics(controls)
    inputs = [control for control in normalized if control.input_capable]

    assert [control.semantic_label for control in inputs] == ["User ID / email", "Password"]
    assert [control.input_kind for control in inputs] == ["credential", "credential"]


def test_ambiguous_generic_submit_does_not_guess_authentication():
    controls = AutopilotDiscoveryService.parse_controls(GENERIC_SUBMIT_LOGIN_XML)
    normalized = AutopilotDiscoveryService._ensure_auth_input_semantics(controls)
    inputs = [control for control in normalized if control.input_capable]

    # Resource IDs are retained as readable labels for ambiguous fields, but
    # their semantics must remain ordinary text (not guessed credentials).
    assert [control.semantic_label for control in inputs] == ["field 1", "field 2"]
    assert [control.input_kind for control in inputs] == ["test_data", "test_data"]
    assert AutopilotDiscoveryService._auth_submit_control(normalized) is None


def test_generic_continue_with_public_search_field_is_not_authentication():
    controls = [
        DiscoveredControl(
            control_id="search",
            semantic_label="Search",
            class_name="android.widget.EditText",
            input_capable=True,
            input_kind="test_data",
            locators=[DiscoveryLocator(strategy="id", value="com.qtx:id/search", confidence=0.95)],
        ),
        DiscoveredControl(
            control_id="continue",
            semantic_label="Continue",
            class_name="android.widget.Button",
            clickable=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="id", value="com.qtx:id/continue", confidence=0.95)],
        ),
    ]

    assert AutopilotDiscoveryService._auth_submit_control(controls) is None
    assert AutopilotDiscoveryService._ensure_auth_input_semantics(controls)[0].input_kind == "test_data"


def test_loading_screen_detection_is_conservative():
    from app.schemas.autopilot import DiscoveredScreen

    loading = DiscoveredScreen(
        screen_id="screen-001",
        fingerprint="fp",
        activity_name="LaunchScreen",
        controls=[],
    )
    assert AutopilotDiscoveryService._looks_like_loading_screen(loading) is True

    controls = AutopilotDiscoveryService.parse_controls(SAMPLE_XML)
    ready = DiscoveredScreen(screen_id="screen-002", fingerprint="fp2", controls=controls)
    assert AutopilotDiscoveryService._looks_like_loading_screen(ready) is False


def test_generic_unlocated_launch_view_is_not_treated_as_a_ready_screen():
    from app.schemas.autopilot import DiscoveredScreen

    splash = DiscoveredScreen(
        screen_id="screen-splash",
        fingerprint="splash",
        activity_name="com.example.investnation.MainActivity",
        controls=[
            DiscoveredControl(
                control_id="root-view",
                semantic_label="View",
                class_name="android.view.View",
                clickable=True,
                locators=[],
            )
        ],
    )

    assert AutopilotDiscoveryService._looks_like_loading_screen(splash) is True


def test_transactional_control_is_blocked_before_navigation():
    controls = AutopilotDiscoveryService.parse_controls(SAMPLE_XML)
    transfer = next(control for control in controls if control.semantic_label == "Transfer money")

    assert transfer.risk == "blocked"
    assert transfer.risk_reason
    safe = AutopilotDiscoveryService._select_safe_control(controls, set())
    assert safe is not None
    assert safe.semantic_label in {"Sign in", "Settings"}


def test_text_only_login_cta_is_reachable_for_auth_checkpoint():
    controls = AutopilotDiscoveryService.parse_controls(
        '''
        <hierarchy rotation="0">
          <node index="0" class="android.widget.FrameLayout" clickable="false" enabled="true">
            <node index="0" text="Login" class="android.widget.TextView" clickable="true" enabled="true" bounds="[10,10][200,80]" />
          </node>
        </hierarchy>
        '''
    )

    login = AutopilotDiscoveryService._select_safe_control(controls, set())

    assert login is not None
    assert login.semantic_label == "Login"
    assert max(locator.confidence for locator in login.locators) == pytest.approx(0.82)


def test_unique_text_only_android_controls_support_post_login_navigation():
    controls = AutopilotDiscoveryService.parse_controls(
        """
        <hierarchy>
          <node package="com.qtx" class="android.widget.Button" text="Profile" clickable="true" />
          <node package="com.qtx" class="android.widget.TextView" text="Profile" />
          <node package="com.qtx" class="android.widget.Button" text="Transfers" clickable="true" />
          <node package="com.qtx" class="android.widget.Button" text="Review transfer" clickable="true" />
          <node package="com.qtx" class="android.widget.Button" text="Submit transfer" clickable="true" />
          <node package="com.qtx" class="android.widget.Button" text="Help" clickable="true" bounds="[0,0][60,60]" />
          <node package="com.qtx" class="android.widget.Button" text="Help" clickable="true" bounds="[0,60][60,120]" />
        </hierarchy>
        """
    )
    ordinary = AutopilotDiscoveryService._eligible_navigation_controls(controls, set())
    isolated = AutopilotDiscoveryService._eligible_navigation_controls(
        controls, set(), include_transaction_journeys=True, explore_named_uat_controls=True,
    )

    assert {control.semantic_label for control in ordinary} == {"Profile"}
    assert {control.semantic_label for control in isolated} == {"Profile", "Transfers", "Review transfer"}
    assert all('count(//*[@package="com.qtx"' in control.locators[0].value for control in isolated)
    visited_elsewhere = {control.control_id for control in isolated if control.semantic_label != "Review transfer"}
    next_control = AutopilotDiscoveryService._select_safe_control(
        controls, set(), include_transaction_journeys=True, explore_named_uat_controls=True,
        previously_visited_controls=visited_elsewhere,
    )
    assert next_control.semantic_label == "Review transfer"
    review = DiscoveredTransition(
        from_screen_id="transfers", to_screen_id="review", control_id=next_control.control_id,
        control_label=next_control.semantic_label,
    )
    screens = {
        "transfers": DiscoveredScreen(screen_id="transfers", fingerprint="transfers", controls=controls),
        "review": DiscoveredScreen(screen_id="review", fingerprint="review"),
    }
    assert not AutopilotDiscoveryService._saved_navigation_routes(screens, [review])
    assert AutopilotDiscoveryService._saved_navigation_routes(screens, [review], verified_uat=True) == {
        "transfers": [review],
    }


def test_mobile_tab_labels_and_observed_transaction_routes_can_be_reopened():
    controls = AutopilotDiscoveryService.parse_controls(
        '<hierarchy>'
        '<node class="android.widget.ImageView" content-desc="Home&#10;Home" clickable="true" selected="true" />'
        '<node class="android.widget.ImageView" content-desc="Cards&#10;Cards" clickable="true" />'
        '<node class="android.view.View" content-desc="Send Money" clickable="true" />'
        '<node class="android.view.View" content-desc="Utilities" clickable="true" />'
        '<node class="android.view.View" content-desc="Submit transfer" clickable="true" />'
        '</hierarchy>'
    )
    ordinary = AutopilotDiscoveryService._eligible_navigation_controls(controls, set())
    full = AutopilotDiscoveryService._eligible_navigation_controls(controls, set(), include_transaction_journeys=True)
    assert {control.semantic_label for control in ordinary} == {"Home Home", "Cards Cards"}
    assert {control.semantic_label for control in full} == {"Home Home", "Cards Cards", "Send Money", "Utilities"}
    assert AutopilotDiscoveryService._active_tab_labels(controls) == ("home home",)

    entry = next(control for control in full if control.semantic_label == "Send Money")
    source = DiscoveredScreen(screen_id="home", fingerprint="home", controls=controls)
    target = DiscoveredScreen(screen_id="transfer", fingerprint="transfer")
    edge = DiscoveredTransition(
        from_screen_id=source.screen_id, to_screen_id=target.screen_id, control_id=entry.control_id,
        control_label=entry.semantic_label,
    )
    screens = {screen.screen_id: screen for screen in (source, target)}
    assert not AutopilotDiscoveryService._saved_navigation_routes(screens, [edge])
    assert AutopilotDiscoveryService._saved_navigation_routes(
        screens, [edge], include_transaction_journeys=True,
    ) == {"home": [edge]}


def test_persisted_mobile_hierarchy_redacts_input_values():
    source = (
        '<hierarchy><node class="android.widget.EditText" text="qa@example.test" '
        'value="qa@example.test" password="hunter2" content-desc="User ID" /></hierarchy>'
    )
    redacted = AutopilotDiscoveryService._redact_page_source(source)
    assert "qa@example.test" not in redacted
    assert "hunter2" not in redacted
    assert "User ID" in redacted


def test_screen_fingerprint_ignores_control_order():
    controls = AutopilotDiscoveryService.parse_controls(SAMPLE_XML)
    first = AutopilotDiscoveryService.fingerprint("com.qtx", ".MainActivity", controls)
    second = AutopilotDiscoveryService.fingerprint("com.qtx", ".MainActivity", list(reversed(controls)))

    assert first == second


def test_discovery_request_is_bounded():
    with pytest.raises(ValidationError):
        AutopilotDiscoveryRequest(max_screens=121)
    with pytest.raises(ValidationError):
        AutopilotDiscoveryRequest(max_actions=301)

    request = AutopilotDiscoveryRequest(observe_only=True, max_screens=1, max_actions=0)
    assert request.observe_only is True
    assert request.max_actions == 0
    normal = AutopilotDiscoveryRequest()
    assert normal.max_screens == 120
    assert normal.max_actions == 300
    assert normal.include_transaction_journeys is True


@pytest.mark.asyncio
async def test_browserstack_discovery_does_not_resolve_custom_appium(tmp_path, monkeypatch):
    apk_path = tmp_path / "app.apk"
    apk_path.write_bytes(b"apk")

    class Prototype:
        async def load_job(self, _job_id):
            return {"apk_path": str(apk_path), "filename": "app.apk"}

        async def load_analysis(self, _job_id):
            return SimpleNamespace(
                sha256="abc", app_name="Demo", package_name="com.qtx.demo", main_activity=".MainActivity"
            )

        async def _browserstack_app_url(self, _job_id, _apk_path, _sha256):
            return "bs://demo"

        def resolve_appium_url(self, _request):
            raise AssertionError("BrowserStack discovery must not resolve custom Appium")

        @staticmethod
        def _looks_like_connector_problem(_exc):
            return False

        async def _stop_device_farm_session(self, service, session):
            assert service is None and session is None

    settings = SimpleNamespace(
        BROWSERSTACK_HUB_URL="https://hub.browserstack.com/wd/hub",
        BROWSERSTACK_USERNAME="user",
        BROWSERSTACK_ACCESS_KEY="key",
        BROWSERSTACK_PROJECT_NAME="QTXpert",
        AUTOPILOT_APPIUM_INSTALL_TIMEOUT_SECONDS=30,
        AUTOPILOT_APPIUM_SERVER_LAUNCH_TIMEOUT_SECONDS=30,
        AUTOPILOT_APPIUM_ADB_EXEC_TIMEOUT_SECONDS=30,
        AUTOPILOT_DISCOVERY_TIMEOUT_SECONDS=30,
    )
    service = AutopilotDiscoveryService(settings, Prototype())
    captured = {}

    def fake_run(*args):
        captured.update(url=args[1], app=args[2], options=args[6])
        return {
            "screens": [], "transitions": [], "actions_attempted": 0,
            "stop_reason": "Observed initial screen", "warnings": [],
        }

    monkeypatch.setattr(service, "_run_sync", fake_run)
    result = await service.run("job-1", AutopilotDiscoveryRequest(provider="browserstack"))

    assert result.status == "partial"
    assert captured["url"] == settings.BROWSERSTACK_HUB_URL
    assert captured["app"] == "bs://demo"
    assert captured["options"]["userName"] == "user"


@pytest.mark.asyncio
@pytest.mark.parametrize(("continued", "fresh_checkpoint", "retains_proof"), [
    (True, False, True),
    (True, True, False),
    (False, False, False),
])
async def test_discovery_retains_verified_sign_in_only_for_the_same_continuation(
    tmp_path, monkeypatch, continued, fresh_checkpoint, retains_proof,
):
    apk_path = tmp_path / "app.apk"
    apk_path.write_bytes(b"apk")

    class Prototype:
        async def load_job(self, _job_id):
            return {"apk_path": str(apk_path)}

        async def load_analysis(self, _job_id):
            return SimpleNamespace(package_name="com.qtx.demo", main_activity=".MainActivity")

        def resolve_appium_url(self, _request):
            return "http://127.0.0.1:4723"

        async def _stop_device_farm_session(self, _service, _session):
            pass

    settings = SimpleNamespace(
        AUTOPILOT_APPIUM_INSTALL_TIMEOUT_SECONDS=30,
        AUTOPILOT_APPIUM_SERVER_LAUNCH_TIMEOUT_SECONDS=30,
        AUTOPILOT_APPIUM_ADB_EXEC_TIMEOUT_SECONDS=30,
        AUTOPILOT_DISCOVERY_TIMEOUT_SECONDS=30,
    )
    service = AutopilotDiscoveryService(settings, Prototype())
    previous = AutopilotDiscoveryResult(
        job_id="job-1", status="partial", provider="appium", device_name="Test phone",
        started_at="2026-11-25T00:00:00Z", finished_at="2026-11-25T00:01:00Z",
        duration_seconds=60, screen_count=1, target_ready=True,
        authenticated_surface_observed=True, exploration_cursor="saved-cursor",
    )
    monkeypatch.setattr(service, "_run_sync", lambda *args, **kwargs: {
        "screens": [], "transitions": [], "actions_attempted": 0, "warnings": [],
        "target_ready": True, "authenticated_surface_observed": False,
        "stop_reason": "OTP checkpoint detected." if fresh_checkpoint else "Discovery stopped with unreachable routes.",
    })
    request = AutopilotDiscoveryRequest(
        provider="appium", device_name="Test phone",
        continuation_token="saved-cursor" if continued else None,
    )

    result = await service.run("job-1", request, previous_discovery=previous)

    assert result.authenticated_surface_observed is retains_proof


@pytest.mark.asyncio
async def test_browserstack_upload_quota_is_returned_as_structured_blocker(tmp_path):
    apk_path = tmp_path / "app.apk"
    apk_path.write_bytes(b"apk")

    class Prototype:
        async def load_job(self, _job_id):
            return {"apk_path": str(apk_path), "filename": "app.apk"}

        async def load_analysis(self, _job_id):
            return SimpleNamespace(
                sha256="abc", app_name="Demo", package_name="com.qtx.demo", main_activity=".MainActivity"
            )

        async def _browserstack_app_url(self, _job_id, _apk_path, _sha256):
            raise RuntimeError("BrowserStack app upload failed (403): testing time expired")

        def resolve_appium_url(self, _request):
            raise AssertionError("BrowserStack discovery must not resolve custom Appium")

        @staticmethod
        def _looks_like_connector_problem(_exc):
            return True

        async def _stop_device_farm_session(self, service, session):
            assert service is None and session is None

    settings = SimpleNamespace(
        BROWSERSTACK_HUB_URL="https://hub.browserstack.com/wd/hub",
        BROWSERSTACK_USERNAME="user",
        BROWSERSTACK_ACCESS_KEY="key",
        BROWSERSTACK_PROJECT_NAME="QTXpert",
        AUTOPILOT_APPIUM_INSTALL_TIMEOUT_SECONDS=30,
        AUTOPILOT_APPIUM_SERVER_LAUNCH_TIMEOUT_SECONDS=30,
        AUTOPILOT_APPIUM_ADB_EXEC_TIMEOUT_SECONDS=30,
        AUTOPILOT_DISCOVERY_TIMEOUT_SECONDS=30,
    )
    service = AutopilotDiscoveryService(settings, Prototype())

    result = await service.run("job-1", AutopilotDiscoveryRequest(provider="browserstack"))

    assert result.status == "blocked"
    assert result.target_ready is False
    assert "testing time expired" in (result.error or "")
    assert "testing time expired" in (result.target_identity_reason or "")

@pytest.mark.parametrize(
    ("deny_click_returns", "disconnect_at_location", "allow_stays_open"),
    [(True, False, False), (False, False, False), (False, True, False), (False, False, True)],
)
def test_runtime_discovery_crawls_followup_location_prompt(
    tmp_path, monkeypatch, deny_click_returns, disconnect_at_location, allow_stays_open,
):
    import sys
    import types

    class AppiumBy:
        ACCESSIBILITY_ID = "accessibility id"
        ID = "id"
        XPATH = "xpath"

    class Options:
        def load_capabilities(self, _capabilities):
            return self

    class Element:
        def __init__(self, driver):
            self.driver = driver

        def __init__(self, driver, value):
            self.driver = driver
            self.value = value

        def is_enabled(self):
            return True

        def click(self):
            if self.value == "com.android.permissioncontroller:id/allow_button":
                if not allow_stays_open:
                    self.driver.state = "location_prompt"
            elif self.value == "com.android.permissioncontroller:id/deny_button":
                self.driver.state = "landing"
            elif self.value == "com.google.android.gms:id/negative_button":
                if disconnect_at_location:
                    self.driver.state = "disconnected"
                    raise RuntimeError("adb.exe: device 'runner-test-serial' not found")
                elif self.driver.deny_click_returns:
                    self.driver.state = "landing"
            elif self.value == "com.qtx.demo:id/login":
                self.driver.state = "login"

    class Driver:
        capabilities = {"appium:appPackage": "com.qtx.demo", "appium:appActivity": ".MainActivity"}

        def __init__(self, deny_click_returns):
            self.state = "runtime_permission_prompt"
            self.quit_called = False
            self.back_calls = 0
            self.deny_click_returns = deny_click_returns

        @property
        def current_activity(self):
            if self.state == "runtime_permission_prompt":
                return "com.android.permissioncontroller.permission.ui.GrantPermissionsActivity"
            if self.state == "location_prompt":
                return "com.google.android.location.settings.LocationSettingsCheckerActivity"
            return "com.qtx.demo.MainActivity"

        @property
        def page_source(self):
            if self.state == "disconnected":
                raise RuntimeError("adb.exe: device 'runner-test-serial' not found")
            if self.state == "runtime_permission_prompt":
                return (
                    '<hierarchy><node package="com.android.permissioncontroller" '
                    'class="android.widget.FrameLayout">'
                    '<node package="com.android.permissioncontroller" text="Location permission" '
                    'class="android.widget.TextView" />'
                    '<node package="com.android.permissioncontroller" text="Don\'t allow" '
                    'resource-id="com.android.permissioncontroller:id/deny_button" '
                    'class="android.widget.Button" clickable="true" enabled="true" />'
                    '<node package="com.android.permissioncontroller" text="Allow while using the app" '
                    'resource-id="com.android.permissioncontroller:id/allow_button" '
                    'class="android.widget.Button" clickable="true" enabled="true" />'
                    '</node></hierarchy>'
                )
            if self.state == "location_prompt":
                return (
                    '<hierarchy><node package="com.google.android.gms" text="Location settings" '
                    'class="android.widget.FrameLayout">'
                    '<node package="com.google.android.gms" text="Turn on" '
                    'resource-id="com.google.android.gms:id/positive_button" '
                    'class="android.widget.Button" clickable="true" enabled="true" />'
                    '<node package="com.google.android.gms" text="No thanks" '
                    'resource-id="com.google.android.gms:id/negative_button" '
                    'class="android.widget.Button" clickable="true" enabled="true" />'
                    '</node></hierarchy>'
                )
            if self.state == "landing":
                return (
                    '<hierarchy><node package="com.qtx.demo" class="android.widget.FrameLayout">'
                    '<node package="com.qtx.demo" text="Welcome" class="android.widget.TextView" />'
                    '<node package="com.qtx.demo" text="Login" resource-id="com.qtx.demo:id/login" '
                    'class="android.widget.Button" clickable="true" enabled="true" />'
                    '</node></hierarchy>'
                )
            return (
                '<hierarchy><node package="com.qtx.demo" class="android.widget.FrameLayout">'
                '<node package="com.qtx.demo" text="User ID" class="android.widget.TextView" />'
                '<node package="com.qtx.demo" resource-id="com.qtx.demo:id/user" '
                'class="android.widget.EditText" clickable="true" enabled="true" />'
                '<node package="com.qtx.demo" text="Password" class="android.widget.TextView" />'
                '<node package="com.qtx.demo" resource-id="com.qtx.demo:id/password" '
                'class="android.widget.EditText" clickable="true" enabled="true" />'
                '<node package="com.qtx.demo" text="Sign in" resource-id="com.qtx.demo:id/signin" '
                'class="android.widget.Button" clickable="true" enabled="true" />'
                '</node></hierarchy>'
            )

        def back(self):
            self.back_calls += 1
            if self.state in {"runtime_permission_prompt", "location_prompt"}:
                self.state = "landing"

        def find_element(self, by, value):
            assert by == AppiumBy.ID
            assert value in {
                "com.android.permissioncontroller:id/deny_button",
                "com.android.permissioncontroller:id/allow_button",
                "com.google.android.gms:id/negative_button",
                "com.google.android.gms:id/positive_button",
                "com.qtx.demo:id/login",
            }
            return Element(self, value)

        def get_screenshot_as_file(self, path):
            Path(path).write_bytes(b"png")
            return True

        def quit(self):
            self.quit_called = True

    driver = Driver(deny_click_returns)
    appium = types.ModuleType("appium")
    webdriver = types.ModuleType("appium.webdriver")
    webdriver.Remote = lambda *_args, **_kwargs: driver
    appium.webdriver = webdriver
    client_config_module = types.ModuleType("appium.webdriver.client_config")

    class FakeAppiumClientConfig:
        def __init__(self, remote_server_addr):
            self.remote_server_addr = remote_server_addr
            self.timeout = None

    client_config_module.AppiumClientConfig = FakeAppiumClientConfig
    appium_by_module = types.ModuleType("appium.webdriver.common.appiumby")
    appium_by_module.AppiumBy = AppiumBy
    android_options = types.ModuleType("appium.options.android")
    android_options.UiAutomator2Options = Options
    ios_options = types.ModuleType("appium.options.ios")
    ios_options.XCUITestOptions = Options
    for name, module in {
        "appium": appium,
        "appium.webdriver": webdriver,
        "appium.webdriver.client_config": client_config_module,
        "appium.webdriver.common": types.ModuleType("appium.webdriver.common"),
        "appium.webdriver.common.appiumby": appium_by_module,
        "appium.options": types.ModuleType("appium.options"),
        "appium.options.android": android_options,
        "appium.options.ios": ios_options,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    fake_clock = {"now": 0.0}

    def advance_clock(seconds=0.25):
        fake_clock["now"] += max(0.01, float(seconds))

    def fake_monotonic():
        fake_clock["now"] += 0.01
        return fake_clock["now"]

    monkeypatch.setattr("app.services.autopilot_discovery.time.sleep", advance_clock)
    monkeypatch.setattr("app.services.autopilot_discovery.time.monotonic", fake_monotonic)

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    service = AutopilotDiscoveryService(
        SimpleNamespace(AUTOPILOT_DISCOVERY_SETTLE_SECONDS=1, AUTOPILOT_DISCOVERY_SETTLE_RETRIES=0),
        Prototype(),
    )
    request = AutopilotDiscoveryRequest(
        provider="appium" if disconnect_at_location else "browserstack",
        max_screens=8,
        max_actions=12,
    )

    result = service._run_sync(
        "job-login-after-navigation",
        "https://hub.example.test/wd/hub",
        "bs://app",
        request,
        "com.qtx.demo",
        ".MainActivity",
        None,
        30_000,
        30_000,
        30_000,
    )

    permission_prompt = next(item for item in result["runtime_prompts"] if item.kind == "runtime_permission")
    permission_allowance = next(choice for choice in permission_prompt.choices if choice.decision == "allow")
    assert driver.quit_called is True
    if allow_stays_open:
        permission_denial = next(choice for choice in permission_prompt.choices if choice.decision == "deny")
        assert permission_allowance.outcome_status == "unavailable"
        assert permission_denial.outcome_status == "observed"
        assert permission_denial.resulting_screen_id == "screen-001"
        assert result["stop_reason"].startswith("Authentication checkpoint detected.")
        assert result["actions_attempted"] == 3
        assert driver.back_calls == 0
        return

    location_prompt = next(item for item in result["runtime_prompts"] if item.kind == "location_settings")
    assert permission_allowance.outcome_status == "observed"
    assert permission_allowance.resulting_prompt_id == location_prompt.prompt_id
    assert permission_allowance.resulting_screen_id is None

    if disconnect_at_location:
        assert result["target_ready"] is False
        assert result["interactive_surface_ready"] is False
        assert result["actions_attempted"] == 1
        assert result["provider_interruption"] == result["stop_reason"]
        assert result["checkpoint_message"].startswith("ADB lost the selected Android device")
        assert "runner-test-serial" not in result["checkpoint_message"]
        assert result["transitions"] == []
        return

    assert result["stop_reason"].startswith("Authentication checkpoint detected.")
    assert result["actions_attempted"] == 3
    assert driver.back_calls == (0 if deny_click_returns else 1)
    permission_denial = next(choice for choice in permission_prompt.choices if choice.decision == "deny")
    location_denial = next(choice for choice in location_prompt.choices if choice.decision == "deny")
    assert permission_denial.outcome_status == "planned"
    assert location_denial.outcome_status == ("observed" if deny_click_returns else "unavailable")
    assert location_denial.resulting_screen_id == ("screen-001" if deny_click_returns else None)
    assert len(result["screens"]) == 2
    assert result["screens"][1].screen_id == "screen-002"
    assert {control.semantic_label for control in result["screens"][1].controls if control.input_capable} == {
        "User ID / email",
        "Password",
    }
    assert len(result["transitions"]) == 1

@pytest.mark.parametrize(
    ("post_login_frames", "expect_authenticated", "expire_session", "resume_after_service_error",
     "password_follow_up", "late_landing_on_back"),
    [
        (2, True, False, False, None, False),
        (2, True, True, False, None, False),
        (50, False, False, False, None, False),
        (50, True, False, False, None, True),
        (2, True, False, True, None, False),
        (2, True, False, False, "Welcome back", False),
        (2, False, False, False, "Updated sign-in display", False),
        (2, False, False, False, "Enter verification code", False),
        (2, True, False, False, "Enter verification code", False),
    ],
)
def test_runtime_discovery_continues_across_authenticated_tabs_and_nested_pages(
    tmp_path, monkeypatch, post_login_frames, expect_authenticated, expire_session, resume_after_service_error,
    password_follow_up, late_landing_on_back,
):
    from appium import webdriver

    monkeypatch.setattr("app.services.autopilot_discovery.time.sleep", lambda _seconds: None)
    otp_challenge = password_follow_up == "Enter verification code"

    class Element:
        def __init__(self, driver, locator):
            self.driver = driver
            self.locator = locator
            self.id = locator

        def is_enabled(self):
            return True

        def is_displayed(self):
            return True

        def clear(self):
            self.driver.values[self.locator] = ""

        def click(self, *, touch=False):
            if self.locator == "com.qtx.demo:id/login_entry":
                self.driver.state = "username_step" if password_follow_up else "authentication"
            elif self.locator == "com.qtx.demo:id/continue_username" and self.driver.values.get("com.qtx.demo:id/user_id"):
                self.driver.state = "authentication"
            elif self.locator == "com.qtx.demo:id/guest_entry":
                self.driver.state = "guest"
            elif self.locator == "com.qtx.demo:id/login_submit":
                if self.driver.state == "password_follow_up" and not touch:
                    return
                if self.driver.values.get("com.qtx.demo:id/user_id") and self.driver.values.get(
                    "com.qtx.demo:id/password"
                ):
                    self.driver.password_submissions.append(self.driver.state)
                    if password_follow_up and self.driver.state == "authentication":
                        self.driver.values.pop("com.qtx.demo:id/password")
                        self.driver.state = "password_follow_up"
                        return
                    self.driver.state = "post_login_loading"
                    self.driver.post_login_frames = self.driver.configured_post_login_frames
            elif self.locator == "com.qtx.demo:id/verify" and self.driver.values.get("com.qtx.demo:id/otp") == "246810":
                self.driver.state = "post_login_loading"
                self.driver.post_login_frames = self.driver.configured_post_login_frames
            elif self.locator == "Scrim":
                self.driver.state = "tour"
            elif self.locator == "com.qtx.demo:id/tour_skip":
                self.driver.state = "home"
            elif self.locator == "com.qtx.demo:id/about" and expire_session and not self.driver.expired:
                self.driver.expired = True
                self.driver.state = "timeout"
            elif self.locator == "com.qtx.demo:id/accounts" and self.driver.state == "home":
                self.driver.state = "accounts"
            elif self.locator == "com.qtx.demo:id/activity":
                self.driver.state = "activity"
            elif self.locator == "com.qtx.demo:id/profile" and self.driver.state == "home":
                self.driver.state = "profile"

        def send_keys(self, value):
            if self.driver.state == "password_follow_up" and self.locator == "com.qtx.demo:id/password":
                self.driver.follow_up_reads_before_entry = self.driver.password_follow_up_reads
            self.driver.values[self.locator] = str(value)

        def get_attribute(self, name):
            if name in {"text", "value"}:
                return self.driver.values.get(self.locator, "")
            return None

    class Driver:
        capabilities = {
            "appium:appPackage": "com.qtx.demo",
            "appium:appActivity": "com.qtx.demo.MainActivity",
        }

        def __init__(self, configured_post_login_frames):
            self.state = "welcome"
            self.values = {}
            self.configured_post_login_frames = configured_post_login_frames
            self.post_login_frames = 0
            self.quit_called = False
            self.clicked = []
            self.reopened = 0
            self.service_restarts = 0
            self.expired = False
            self.password_submissions = []
            self.password_gestures = 0
            self.password_follow_up_reads = 0
            self.follow_up_reads_before_entry = None

        @property
        def current_package(self):
            if self.state == "launcher":
                return "com.android.launcher3"
            return "com.qtx.demo"

        @property
        def current_activity(self):
            if self.state == "launcher":
                return "com.android.launcher3.Launcher"
            return "com.qtx.demo.MainActivity"

        @property
        def page_source(self):
            if self.state == "password_follow_up":
                self.password_follow_up_reads += 1
            if self.state == "post_login_loading":
                if self.post_login_frames <= 0:
                    self.state = "home" if self.expired else "promotion"
                else:
                    self.post_login_frames -= 1
                    return (
                        '<hierarchy><node package="com.qtx.demo" text="View" '
                        'class="android.view.View" clickable="true" enabled="true" />'
                        '<node package="com.qtx.demo" text="ImageView" '
                        'class="android.widget.ImageView" enabled="true" />'
                        '<node package="com.qtx.demo" text="Scrollable content" '
                        'class="android.widget.HorizontalScrollView" scrollable="true" enabled="true" />'
                        '</hierarchy>'
                    )
            shells = {
                "launcher": (
                    '<node package="com.android.launcher3" class="android.view.View" '
                    'content-desc="All apps" enabled="true" />'
                ),
                "service_error": (
                    '<node package="com.qtx.demo" class="android.view.View" '
                    'text="An unexpected technical error has occurred" enabled="true" />'
                ),
                "welcome": (
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/login_entry" text="Login" clickable="true" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/guest_entry" text="Explore as a Guest" clickable="true" enabled="true" />'
                ),
                "guest": (
                    '<node package="com.qtx.demo" class="android.widget.TextView" '
                    'resource-id="com.qtx.demo:id/guest_home" text="Guest home" enabled="true" />'
                ),
                "authentication": (
                    '<node package="com.qtx.demo" text="User ID" class="android.widget.TextView" />'
                    '<node package="com.qtx.demo" class="android.widget.EditText" '
                    'resource-id="com.qtx.demo:id/user_id" hint="User ID" clickable="true" enabled="true" />'
                    '<node package="com.qtx.demo" text="Password" class="android.widget.TextView" />'
                    '<node package="com.qtx.demo" class="android.widget.EditText" '
                    'resource-id="com.qtx.demo:id/password" hint="Password" clickable="true" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/login_submit" text="Login" clickable="true" enabled="true" />'
                ),
                "username_step": (
                    '<node package="com.qtx.demo" text="Enter your username to continue" class="android.view.View" />'
                    '<node package="com.qtx.demo" class="android.widget.EditText" '
                    'resource-id="com.qtx.demo:id/user_id" hint="User ID" clickable="true" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/continue_username" text="Continue" clickable="true" enabled="true" />'
                ),
                "timeout": (
                    '<node package="com.qtx.demo" class="android.widget.TextView" text="Session Timeout" />'
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/login_entry" text="Login" clickable="true" enabled="true" />'
                ),
                "promotion": (
                    '<node package="com.qtx.demo" class="android.view.View" '
                    'content-desc="Share Your Referral Code" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.view.View" '
                    'content-desc="Scrim" clickable="true" enabled="true" />'
                ),
                "tour": (
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/accounts" text="Accounts" clickable="true" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/profile" text="Profile" clickable="true" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/tour_next" text="Next" clickable="true" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/tour_skip" text="Skip" clickable="true" enabled="true" />'
                ),
                "home": (
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/about" text="About" clickable="true" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/accounts" text="Accounts" clickable="true" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/profile" text="Profile" clickable="true" enabled="true" />'
                ),
                "accounts": (
                    '<node package="com.qtx.demo" class="android.widget.Button" '
                    'resource-id="com.qtx.demo:id/activity" text="Activity" clickable="true" enabled="true" />'
                ),
                "activity": (
                    '<node package="com.qtx.demo" class="android.widget.TextView" '
                    'resource-id="com.qtx.demo:id/recent_activity" text="Recent activity" enabled="true" />'
                ),
                "profile": (
                    '<node package="com.qtx.demo" class="android.widget.TextView" '
                    'resource-id="com.qtx.demo:id/profile_details" text="Profile details" enabled="true" />'
                ),
            }
            if late_landing_on_back:
                shells["promotion"] += (
                    '<node package="com.qtx.demo" class="android.view.View" '
                    'content-desc="Card **** 1234 Available Balance" enabled="true" />'
                    '<node package="com.qtx.demo" class="android.view.View" content-desc="Profile" enabled="true" />'
                )
            if password_follow_up:
                for state, heading in (
                    ("authentication", "Enter your password to continue"),
                    ("password_follow_up", password_follow_up),
                ):
                    clickable = "false" if state == "password_follow_up" else "true"
                    shells[state] = (
                        f'<node package="com.qtx.demo" text="{heading}" class="android.view.View" />'
                        '<node package="com.qtx.demo" class="android.widget.EditText" '
                        'resource-id="com.qtx.demo:id/password" hint="Password" clickable="true" enabled="true" />'
                        '<node package="com.qtx.demo" class="android.widget.Button" '
                        f'resource-id="com.qtx.demo:id/login_submit" text="Login" clickable="{clickable}" enabled="true" />'
                    )
                if otp_challenge:
                    shells["password_follow_up"] = (
                        '<node package="com.qtx.demo" text="Enter verification code" class="android.view.View" />'
                        '<node package="com.qtx.demo" class="android.widget.EditText" '
                        'resource-id="com.qtx.demo:id/otp" hint="Verification code" clickable="true" enabled="true" />'
                        '<node package="com.qtx.demo" class="android.widget.Button" '
                        'resource-id="com.qtx.demo:id/verify" text="Continue" clickable="true" enabled="true" />'
                    )
            return f'<hierarchy>{shells[self.state]}</hierarchy>'

        def find_element(self, _by, locator):
            self.clicked.append(locator)
            return Element(self, locator)

        def hide_keyboard(self):
            return None

        def back(self):
            if late_landing_on_back and self.state == "post_login_loading":
                self.state = "promotion"
                return
            self.state = {
                "authentication": "welcome",
                "username_step": "welcome",
                "password_follow_up": "welcome",
                "home": "launcher",
                "accounts": "home",
                "activity": "accounts",
                "profile": "home",
                "post_login_loading": "welcome",
                "guest": "welcome",
            }.get(self.state, "welcome")

        def start_activity(self, package, activity, **_kwargs):
            assert package == "com.qtx.demo"
            assert activity.endswith("MainActivity")
            if self.state == "launcher":
                self.state = "welcome"
                self.reopened += 1

        def terminate_app(self, package):
            assert package == "com.qtx.demo"
            assert self.state == "service_error"
            self.service_restarts += 1
            self.state = "launcher"

        def execute_script(self, command, arguments):
            if command == "mobile: clickGesture":
                assert self.state == "password_follow_up"
                assert arguments == {"elementId": "com.qtx.demo:id/login_submit"}
                self.password_gestures += 1
                Element(self, arguments["elementId"]).click(touch=True)
                return None
            return False

        def get_window_size(self):
            return {"width": 400, "height": 800}

        def get_screenshot_as_file(self, path):
            Path(path).write_bytes(b"test-screen")
            return True

        def quit(self):
            self.quit_called = True

    driver = Driver(post_login_frames)
    inputs = {"__auth_approved": "1", "__username": "qa@example.test", "__password": "test-only-password"}
    if otp_challenge and expect_authenticated:
        driver.state = "password_follow_up"
        otp_field = next(
            control for control in AutopilotDiscoveryService.parse_controls(driver.page_source) if control.input_capable
        )
        otp_key = AutopilotDiscoveryService.runtime_input_key("screen-004", otp_field.control_id, "credential")
        inputs[otp_key] = "246810"
        driver.state = "welcome"
    previous = None
    if resume_after_service_error:
        driver.state = "home"
        controls = AutopilotDiscoveryService.parse_controls(driver.page_source)
        remembered_home = DiscoveredScreen(
            screen_id="screen-001",
            fingerprint=AutopilotDiscoveryService.fingerprint(driver.current_package, driver.current_activity, controls),
            package_name=driver.current_package, activity_name=driver.current_activity, controls=controls,
        )
        previous = AutopilotDiscoveryResult(
            job_id="job-post-login-crawl", status="partial", provider="appium",
            started_at="2026-11-25T00:00:00Z", finished_at="2026-11-25T00:01:00Z",
            device_name="Google Pixel 8", screen_count=1, screens=[remembered_home],
            target_ready=True, duration_seconds=60,
        )
        driver.state = "service_error"
    monkeypatch.setattr(webdriver, "Remote", lambda *_args, **_kwargs: driver)

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    service = AutopilotDiscoveryService(
        SimpleNamespace(
            AUTOPILOT_DISCOVERY_SETTLE_SECONDS=1,
            AUTOPILOT_DISCOVERY_SETTLE_RETRIES=2,
        ),
        Prototype(),
    )
    result = service._run_sync(
        "job-post-login-crawl",
        "https://devicefarm.invalid/appium",
        "arn:uploaded-app",
        AutopilotDiscoveryRequest(
            provider="appium" if resume_after_service_error else "devicefarm",
            device_name="Google Pixel 8",
            max_screens=16 if password_follow_up else 12,
            max_actions=24,
            include_transaction_journeys=False,
        ),
        "com.qtx.demo",
        "com.qtx.demo.MainActivity",
        None,
        1000,
        1000,
        1000,
        inputs,
        previous_discovery=previous,
    )

    screen_controls = [
        {control.semantic_label for control in screen.controls}
        for screen in result["screens"]
    ]
    observed_labels = set().union(*screen_controls)
    assert {"Login", "Explore as a Guest", "Guest home"}.issubset(observed_labels)
    if password_follow_up and not otp_challenge:
        from app.services.autopilot_suite import AutopilotSuiteService

        assert ("password_follow_up" in driver.password_submissions) is expect_authenticated
        assert driver.password_gestures == int(expect_authenticated)
        if expect_authenticated:
            assert driver.follow_up_reads_before_entry < 18
        recorded_discovery = SimpleNamespace(screens=result["screens"], transitions=result["transitions"])
        replay_with_touch = [
            screen for screen in recorded_discovery.screens
            if AutopilotSuiteService._is_observed_password_follow_up(recorded_discovery, screen)
        ]
        assert len(replay_with_touch) == int(expect_authenticated)
    if otp_challenge:
        assert ("com.qtx.demo:id/verify" in driver.clicked) is expect_authenticated
        if expect_authenticated:
            assert result["verified_otp_fields"] == [otp_key]
    if resume_after_service_error:
        assert driver.service_restarts == 1
        assert any("after its service error and resumed discovery" in warning for warning in result["warnings"])
        assert any(edge.from_screen_id == remembered_home.screen_id and edge.control_label == "Profile"
                   for edge in result["transitions"])
    if expect_authenticated:
        assert {
            "Accounts", "Profile", "Activity", "Recent activity", "Profile details",
        }.issubset(observed_labels)
        promotion_screen = next(
            screen
            for screen in result["screens"]
            if any(control.semantic_label == "Scrim" for control in screen.controls)
        )
        assert any(
            transition.control_label == ("Continue" if otp_challenge else "Login")
            and transition.to_screen_id == promotion_screen.screen_id
            for transition in result["transitions"]
        )
        if expire_session:
            home_screen = next(screen for screen in result["screens"] if any(
                control.semantic_label == "About" for control in screen.controls
            ))
            assert "Session Timeout" in observed_labels
            assert any(
                transition.control_label == "Login" and transition.duplicate_state
                and transition.to_screen_id == home_screen.screen_id
                for transition in result["transitions"]
            )
            assert result["authentication_blocked"] is False
        else:
            assert any(
                transition.control_label == "About" and transition.duplicate_state
                for transition in result["transitions"]
            )
        assert driver.clicked.index("Scrim") < driver.clicked.index("com.qtx.demo:id/tour_skip")
        assert driver.clicked.index("com.qtx.demo:id/tour_skip") < driver.clicked.index("com.qtx.demo:id/accounts")
        if resume_after_service_error:
            assert driver.reopened == 2
        elif expire_session:
            assert driver.reopened >= 1
        else:
            assert driver.reopened == 1
        assert len({screen.screen_id for screen in result["screens"]}) == len(result["screens"])
        assert {"com.qtx.demo:id/accounts", "com.qtx.demo:id/activity", "com.qtx.demo:id/profile"}.issubset(
            set(driver.clicked)
        )
        assert result["authenticated_surface_observed"] is True
        if late_landing_on_back:
            assert not any("No authenticated landing or tabs were verified" in message for message in result["warnings"])
            assert "did not reach a usable post-login screen" not in result["stop_reason"]
        assert not any(
            AutopilotDiscoveryService._looks_like_loading_screen(screen)
            for screen in result["screens"]
        )
    else:
        assert "Accounts" not in observed_labels
        assert result["authenticated_surface_observed"] is False
        assert result["authentication_blocked"] is False
        expected_stop_reason = "sign-in did not reach a usable post-login screen"
        if otp_challenge:
            expected_stop_reason = "otp checkpoint detected"
        elif password_follow_up:
            expected_stop_reason = "the app changed its sign-in display but still requests the same credentials"
        assert result["stop_reason"].lower().startswith(expected_stop_reason)
        assert any("continued other " in warning for warning in result["warnings"])
        assert not any(
            AutopilotDiscoveryService._looks_like_loading_screen(screen)
            for screen in result["screens"]
        )
    assert "com.qtx.demo:id/guest_entry" in driver.clicked
    assert driver.state == "welcome"
    assert driver.quit_called is True
    assert "qa@example.test" not in repr(result["screens"])
    assert "test-only-password" not in repr(result["screens"])


def test_auth_entry_login_is_prioritized_over_higher_confidence_guest_route():
    controls = [
        DiscoveredControl(
            control_id="guest",
            semantic_label="Explore as a Guest",
            class_name="android.widget.Button",
            clickable=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="id", value="Explore as a Guest", confidence=0.99)],
        ),
        DiscoveredControl(
            control_id="login",
            semantic_label="Login",
            class_name="android.widget.TextView",
            clickable=False,
            risk="safe",
            locators=[DiscoveryLocator(strategy="id", value="Login", confidence=0.82)],
        ),
    ]

    selected = AutopilotDiscoveryService._select_safe_control(controls, set())

    assert selected is not None
    assert selected.semantic_label == "Login"
    assert not AutopilotDiscoveryService._looks_like_loading_screen(
        SimpleNamespace(activity_name=".MainActivity", title="", controls=[controls[1]])
    )


@pytest.mark.parametrize("label", [
    "Home Tab 1 of 4",
    "Investments Tab 2 of 4",
    "Cards Tab 3 of 4",
    "Bullion Tab 4 of 4",
])
def test_native_safe_tab_position_suffix_is_not_treated_as_a_risky_action(label):
    risk, reason = AutopilotDiscoveryService._risk(label, {})

    assert risk == "safe"
    assert reason is None


@pytest.mark.parametrize("label", ["Donate", "Make a donation", "Contribute", "Sponsor us", "Leave a tip"])
def test_giving_money_is_never_explored(label):
    assert AutopilotDiscoveryService._risk(label, {})[0] == "blocked"


def test_send_money_bottom_tab_is_mapped_only_when_transaction_journey_discovery_is_enabled():
    risk, reason = AutopilotDiscoveryService._risk("Send Money Tab 4 of 4", {})

    assert risk == "review"
    assert "map this screen only" in reason.lower()

    control = DiscoveredControl(
        control_id="send-money-tab",
        semantic_label="Send Money Tab 4 of 4",
        class_name="android.widget.Button",
        clickable=True,
        enabled=True,
        risk=risk,
        risk_reason=reason,
        locators=[DiscoveryLocator(strategy="accessibility_id", value="Send Money", confidence=0.99)],
    )

    assert AutopilotDiscoveryService._select_safe_control([control], set()) is None
    selected = AutopilotDiscoveryService._select_safe_control(
        [control], set(), include_transaction_journeys=True
    )
    assert selected is control


def test_flutter_duplicate_login_label_prefers_clickable_action_when_semantics_are_not_clickable():
    class AppiumBy:
        ACCESSIBILITY_ID = "accessibility id"
        ID = "id"
        XPATH = "xpath"

    class Element:
        def __init__(self, clickable=False):
            self.clickable = clickable

        def get_attribute(self, name):
            return {
                "class": "android.view.View",
                "clickable": str(self.clickable).lower(),
                "enabled": "true",
            }.get(name)

    heading = Element()
    button = Element(clickable=True)

    class Driver:
        def find_elements(self, strategy, value):
            assert strategy == AppiumBy.ACCESSIBILITY_ID
            assert value == "Login"
            return [heading, button]

        def find_element(self, *_args):
            raise AssertionError("Ambiguous first-match lookup must not be used")

    login = DiscoveredControl(
        control_id="login-button",
        semantic_label="Login",
        class_name="android.view.View",
        clickable=False,
        enabled=True,
        input_capable=False,
        locators=[DiscoveryLocator(strategy="accessibility_id", value="Login", confidence=0.99)],
    )

    resolved = AutopilotDiscoveryService._find_discovered_element(Driver(), login, AppiumBy)

    assert resolved is button



def test_auth_submit_prefers_native_button_over_duplicate_login_view():
    credential = DiscoveredControl(
        control_id="username",
        semantic_label="Username",
        class_name="android.widget.EditText",
        input_capable=True,
        input_kind="credential",
        locators=[DiscoveryLocator(strategy="id", value="username", confidence=0.99)],
    )
    view = DiscoveredControl(
        control_id="login-label",
        semantic_label="Login",
        class_name="android.view.View",
        clickable=True,
        locators=[DiscoveryLocator(strategy="accessibility_id", value="Login", confidence=0.99)],
    )
    button = DiscoveredControl(
        control_id="login-button",
        semantic_label="Login",
        class_name="android.widget.Button",
        clickable=False,
        locators=[DiscoveryLocator(strategy="accessibility_id", value="Login", confidence=0.99)],
    )

    assert AutopilotDiscoveryService._auth_submit_control([credential, view, button]) is button


def test_auth_submit_does_not_guess_between_equally_ranked_duplicate_buttons():
    credential = DiscoveredControl(
        control_id="username",
        semantic_label="Username",
        class_name="android.widget.EditText",
        input_capable=True,
        input_kind="credential",
        locators=[DiscoveryLocator(strategy="id", value="username", confidence=0.99)],
    )
    first = DiscoveredControl(
        control_id="login-button-a",
        semantic_label="Login",
        class_name="android.widget.Button",
        clickable=True,
        locators=[DiscoveryLocator(strategy="accessibility_id", value="Login", confidence=0.99)],
    )
    second = first.model_copy(update={"control_id": "login-button-b"})

    assert AutopilotDiscoveryService._auth_submit_control([credential, first, second]) is None


@pytest.mark.parametrize("message", [
    "Your account credentials are temporarily blocked.",
    "Too many login attempts. Try again later.",
])
def test_auth_feedback_detects_temporary_account_lock_without_returning_copy(message):
    source = (
        '<hierarchy><node class="android.widget.TextView" '
        f'text="{message}" /></hierarchy>'
    )

    assert AutopilotDiscoveryService._auth_feedback_code(source) == "account_locked"





def test_loading_screen_treats_unlabelled_root_view_as_incomplete():
    from app.schemas.autopilot import DiscoveredScreen

    screen = DiscoveredScreen(
        screen_id="screen-001",
        fingerprint="launch-surface",
        package_name="com.qtx.demo",
        activity_name="com.qtx.demo.MainActivity",
        controls=[DiscoveredControl(
            control_id="root-view",
            semantic_label="View",
            class_name="android.view.View",
            clickable=True,
            enabled=True,
        )],
    )

    assert AutopilotDiscoveryService._looks_like_loading_screen(screen) is True


def test_discovery_keeps_distinct_selected_tabs_with_identical_controls():
    service = AutopilotDiscoveryService
    package = "com.qtx.demo"
    activity = ".MainActivity"
    xml = (
        '<hierarchy><node package="com.qtx.demo" class="android.view.View" '
        'content-desc="Home&#10;Tab 1 of 2" clickable="true" selected="{home}" />'
        '<node package="com.qtx.demo" class="android.view.View" '
        'content-desc="Investments&#10;Tab 2 of 2" clickable="true" selected="{investments}" /></hierarchy>'
    )
    home = service.parse_controls(xml.format(home="true", investments="false"))
    investments = service.parse_controls(xml.format(home="false", investments="true"))
    fingerprint = service.fingerprint(package, activity, home)
    assert service.fingerprint(package, activity, investments) != fingerprint
    screen = DiscoveredScreen(
        screen_id="home", fingerprint=fingerprint, package_name=package, activity_name=activity, controls=home,
    )
    assert service._screen_similarity(screen, package, activity, investments) == 0.0


@pytest.mark.parametrize("launch_state", ["splash", "offline_dialog", "connection_error"])
def test_discovery_preserves_incomplete_launch_status(tmp_path, monkeypatch, launch_state):
    from appium import webdriver
    from app.config import Settings
    from app.schemas.autopilot import AutopilotDiscoveryRequest

    class Driver:
        capabilities = {
            "appium:appPackage": "com.qtx.demo",
            "appium:appActivity": "com.qtx.demo.MainActivity",
        }
        page_source = (
            '<hierarchy><node package="com.qtx.demo" '
            'class="android.view.View" text="" clickable="true" enabled="true" '
            'bounds="[0,0][1080,1920]" /></hierarchy>'
        )

        def get_screenshot_as_file(self, path):
            from pathlib import Path
            Path(path).write_bytes(b"screen")
            return True

        def quit(self):
            return None

    driver = Driver()
    if launch_state == "offline_dialog":
        driver.page_source = (
            '<hierarchy><node package="com.qtx.demo" class="android.view.View" '
            'enabled="true" content-desc="No Internet Connection" />'
            '<node package="com.qtx.demo" class="android.view.View" '
            'enabled="true" clickable="true" content-desc="Okay" /></hierarchy>'
        )
    elif launch_state == "connection_error":
        driver.page_source = (
            '<hierarchy><node package="com.qtx.demo" class="android.view.View" '
            'enabled="true" content-desc="Connection Error" />'
            '<node package="com.qtx.demo" class="android.view.View" enabled="true" '
            'content-desc="It seems like you are having trouble connecting to the internet. '
            'Please check your connection and try again." />'
            '<node package="com.qtx.demo" class="android.widget.Button" enabled="true" '
            'clickable="false" content-desc="Try Again" /></hierarchy>'
        )
    monkeypatch.setattr(webdriver, "Remote", lambda *args, **kwargs: driver)
    monkeypatch.setattr("app.services.autopilot_discovery.time.sleep", lambda _seconds: None)

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    service = AutopilotDiscoveryService(
        Settings(AUTOPILOT_DISCOVERY_SETTLE_SECONDS=1, AUTOPILOT_DISCOVERY_SETTLE_RETRIES=1),
        Prototype(),
    )
    request = AutopilotDiscoveryRequest(
        target_kind="android",
        provider="devicefarm",
        device_name="Google Pixel 8",
    )

    result = service._run_sync(
        "job-123",
        "https://devicefarm.invalid/appium",
        "arn:uploaded-app",
        request,
        "com.qtx.demo",
        "com.qtx.demo.MainActivity",
        None,
        1000,
        1000,
        1000,
    )

    assert ("non-interactive launch screen" if launch_state == "splash" else "connection error") in (
        result["stop_reason"].lower()
    )
    assert result["actions_attempted"] == 0
    assert result["transitions"] == []
    assert result["target_ready"] is True
    assert result["interactive_surface_ready"] is False
    assert "retry discovery" in result["checkpoint_message"].lower()



def test_discovery_rechecks_final_verified_capture_for_login_controls(tmp_path, monkeypatch):
    import appium
    from app.config import Settings
    from app.schemas.autopilot import AutopilotDiscoveryRequest

    class Driver:
        capabilities = {
            "appium:appPackage": "com.qtx.demo",
            "appium:appActivity": "com.qtx.demo.MainActivity",
        }
        page_source = (
            '<hierarchy><node package="com.qtx.demo" '
            'class="android.view.View" text="" clickable="true" enabled="true" '
            'bounds="[0,0][1080,1920]" /></hierarchy>'
        )

        def get_screenshot_as_file(self, path):
            Path(path).write_bytes(b"screen")
            return True

        def quit(self):
            return None

    driver = Driver()
    monkeypatch.setattr(appium.webdriver, "Remote", lambda *args, **kwargs: driver)
    monkeypatch.setattr("app.services.autopilot_discovery.time.sleep", lambda _seconds: None)

    class Prototype:
        @staticmethod
        def _job_dir(_job_id):
            return tmp_path

    service = AutopilotDiscoveryService(
        Settings(AUTOPILOT_DISCOVERY_SETTLE_SECONDS=1, AUTOPILOT_DISCOVERY_SETTLE_RETRIES=1),
        Prototype(),
    )
    parse_calls = 0

    def parse_controls(_page_source):
        nonlocal parse_calls
        parse_calls += 1
        if parse_calls < 3:
            return [DiscoveredControl(
                control_id="root-view",
                semantic_label="View",
                class_name="android.view.View",
                clickable=True,
                enabled=True,
            )]
        return [DiscoveredControl(
            control_id="sign-in",
            semantic_label="Sign in",
            class_name="android.widget.Button",
            clickable=True,
            enabled=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="accessibility_id", value="Sign in", confidence=0.99)],
        )]

    monkeypatch.setattr(service, "parse_controls", parse_controls)
    result = service._run_sync(
        "job-final-startup-capture",
        "https://devicefarm.invalid/appium",
        "arn:uploaded-app",
        AutopilotDiscoveryRequest(
            target_kind="android",
            provider="devicefarm",
            device_name="Google Pixel 8",
            observe_only=True,
        ),
        "com.qtx.demo",
        "com.qtx.demo.MainActivity",
        None,
        1000,
        1000,
        1000,
    )

    assert result["target_ready"] is True
    assert result["interactive_surface_ready"] is True
    assert result["screens"][0].controls[0].semantic_label == "Sign in"
    assert "non-interactive launch screen" not in result["stop_reason"].lower()
    assert any("final startup capture" in warning for warning in result["warnings"])
    assert "retry discovery" not in result.get("checkpoint_message", "").lower()

def test_loading_screen_ignores_generic_root_marked_as_input_capable():
    from app.schemas.autopilot import DiscoveredScreen

    screen = DiscoveredScreen(
        screen_id="screen-001",
        fingerprint="flutter-splash",
        package_name="com.qtx.demo",
        activity_name="com.qtx.demo.MainActivity",
        controls=[DiscoveredControl(
            control_id="root-view",
            semantic_label="View",
            class_name="android.view.View",
            clickable=True,
            enabled=True,
            input_capable=True,
            locators=[DiscoveryLocator(strategy="id", value="root", confidence=0.9)],
        )],
    )

    assert AutopilotDiscoveryService._looks_like_loading_screen(screen) is True


def test_loading_screen_accepts_a_real_safe_entry_point():
    from app.schemas.autopilot import DiscoveredScreen

    screen = DiscoveredScreen(
        screen_id="screen-001",
        fingerprint="real-entry",
        package_name="com.qtx.demo",
        activity_name="com.qtx.demo.MainActivity",
        controls=[DiscoveredControl(
            control_id="sign-in",
            semantic_label="Sign in",
            class_name="android.widget.Button",
            clickable=True,
            enabled=True,
            risk="safe",
            locators=[DiscoveryLocator(strategy="accessibility_id", value="Sign in", confidence=0.99)],
        )],
    )

    assert AutopilotDiscoveryService._looks_like_loading_screen(screen) is False


def test_rendered_app_controls_take_precedence_over_the_launcher_alias():
    from app.schemas.autopilot import DiscoveredScreen

    controls = AutopilotDiscoveryService.parse_controls(
        '<hierarchy><node class="android.widget.Button" content-desc="More options" '
        'clickable="true" enabled="true" bounds="[640,96][720,192]" /></hierarchy>'
    )
    screen = DiscoveredScreen(
        screen_id="first", fingerprint="ready",
        activity_name="org.example.notes.activities.SplashActivity.DefaultIcon",
        controls=controls,
    )

    assert controls[0].risk == "safe"
    assert AutopilotDiscoveryService._looks_like_loading_screen(screen) is False


def test_loading_screen_keeps_a_scrollable_generic_flutter_root_incomplete():
    from app.schemas.autopilot import DiscoveredScreen

    screen = DiscoveredScreen(
        screen_id="screen-001",
        fingerprint="scrollable-landing",
        package_name="com.qtx.demo",
        activity_name="com.qtx.demo.MainActivity",
        controls=[DiscoveredControl(
            control_id="content",
            semantic_label="ScrollView",
            class_name="android.widget.ScrollView",
            enabled=True,
            scrollable=True,
            locators=[DiscoveryLocator(strategy="id", value="content", confidence=0.95)],
        )],
    )

    assert AutopilotDiscoveryService._looks_like_loading_screen(screen) is True


def test_loading_screen_recognizes_post_login_flutter_skeleton_placeholders():
    screen = DiscoveredScreen(
        screen_id="screen-post-login-skeleton",
        fingerprint="post-login-skeleton",
        package_name="com.fhc.InvestNation.uat",
        activity_name="com.fhc.InvestNation.uat.MainActivity",
        controls=[
            DiscoveredControl(
                control_id="view",
                semantic_label="View",
                class_name="android.view.View",
                clickable=True,
                locators=[DiscoveryLocator(strategy="id", value="view", confidence=0.9)],
            ),
            DiscoveredControl(
                control_id="image",
                semantic_label="ImageView",
                class_name="android.widget.ImageView",
                locators=[DiscoveryLocator(strategy="id", value="image", confidence=0.9)],
            ),
            DiscoveredControl(
                control_id="horizontal-content",
                semantic_label="Scrollable content",
                class_name="android.widget.HorizontalScrollView",
                enabled=True,
                clickable=True,
                scrollable=True,
                locators=[DiscoveryLocator(strategy="id", value="horizontal-content", confidence=0.9)],
            ),
        ],
    )

    assert AutopilotDiscoveryService._looks_like_loading_screen(screen) is True


def test_loading_screen_accepts_meaningful_text_from_generic_native_widget():
    screen = DiscoveredScreen(
        screen_id="screen-dashboard",
        fingerprint="dashboard-heading",
        package_name="com.qtx.demo",
        activity_name="com.qtx.demo.MainActivity",
        controls=[DiscoveredControl(
            control_id="dashboard-heading",
            semantic_label="Dashboard",
            class_name="android.widget.TextView",
            enabled=True,
            locators=[DiscoveryLocator(strategy="id", value="dashboard", confidence=0.95)],
        )],
    )

    assert AutopilotDiscoveryService._looks_like_loading_screen(screen) is False


def test_loading_screen_treats_many_generic_nodes_as_incomplete():
    from app.schemas.autopilot import DiscoveredScreen

    screen = DiscoveredScreen(
        screen_id="screen-001",
        fingerprint="sparse-flutter-splash",
        package_name="com.qtx.demo",
        activity_name="com.qtx.demo.MainActivity",
        controls=[
            DiscoveredControl(control_id=f"view-{index}", semantic_label="View", class_name="android.view.View")
            for index in range(6)
        ],
    )

    assert AutopilotDiscoveryService._looks_like_loading_screen(screen) is True


def test_loading_screen_accepts_observed_credential_fields():
    from app.schemas.autopilot import DiscoveredScreen

    screen = DiscoveredScreen(
        screen_id="screen-001",
        fingerprint="login",
        package_name="com.qtx.demo",
        activity_name="com.qtx.demo.MainActivity",
        controls=[
            DiscoveredControl(
                control_id="username",
                semantic_label="User ID",
                class_name="android.widget.EditText",
                enabled=True,
                input_capable=True,
                input_kind="credential",
                locators=[DiscoveryLocator(strategy="id", value="username", confidence=0.99)],
            ),
            DiscoveredControl(
                control_id="password",
                semantic_label="Password",
                class_name="android.widget.EditText",
                enabled=True,
                input_capable=True,
                input_kind="credential",
                locators=[DiscoveryLocator(strategy="id", value="password", confidence=0.99)],
            ),
        ],
    )

    assert AutopilotDiscoveryService._looks_like_loading_screen(screen) is False


def test_startup_surface_diagnostic_reports_only_a_coarse_target_crash():
    class Driver:
        def get_log(self, log_type):
            assert log_type == "logcat"
            return [
                {"message": "FATAL EXCEPTION in com.qtx.demo: private crash detail"},
                {"message": "system_server FATAL EXCEPTION in unrelated.service"},
            ]

    diagnostic = AutopilotDiscoveryService._startup_surface_diagnostic(Driver(), "com.qtx.demo")

    assert diagnostic == "Startup diagnostics: the target app reported a launch crash."
    assert "private crash detail" not in diagnostic


@pytest.mark.parametrize(("message", "expected"), [
    ("com.qtx.demo: java.net.UnknownHostException", "Startup diagnostics: the target app could not reach a required service."),
    ("com.qtx.demo: MissingPluginException", "Startup diagnostics: Flutter reported an initialization error."),
])
def test_startup_surface_diagnostic_classifies_target_network_and_flutter_errors(message, expected):
    class Driver:
        def get_log(self, _log_type):
            return [{"message": message}]

    assert AutopilotDiscoveryService._startup_surface_diagnostic(Driver(), "com.qtx.demo") == expected


def test_startup_surface_diagnostic_ignores_unrelated_system_logs():
    class Driver:
        def get_log(self, _log_type):
            return [{"message": "system_server FATAL EXCEPTION in com.other.package"}]

    assert AutopilotDiscoveryService._startup_surface_diagnostic(Driver(), "com.qtx.demo") is None


def test_startup_surface_diagnostic_is_optional_when_provider_disables_logcat():
    class Driver:
        def get_log(self, _log_type):
            raise RuntimeError("provider does not expose device logs")

    assert AutopilotDiscoveryService._startup_surface_diagnostic(Driver(), "com.qtx.demo") is None



@pytest.mark.parametrize(
    ("label", "decision"),
    [
        ("Don't allow", "deny"),
        ("Don’t allow", "deny"),
        ("Do not allow", "deny"),
        ("No thanks", "deny"),
        ("Cancel", "deny"),
        ("Allow while using the app", "allow"),
        ("Turn on", "allow"),
    ],
)
def test_prompt_choice_decision_prioritizes_explicit_declines(label, decision):
    assert AutopilotDiscoveryService._prompt_choice_decision(label.lower()) == decision



@pytest.mark.parametrize("label", ["Precise", "Approximate"])
def test_location_accuracy_options_are_not_terminal_permission_decisions(label):
    assert AutopilotDiscoveryService._prompt_choice_decision(label.lower()) is None


def test_entry_screen_skips_sparse_startup_surface():
    def control(label, class_name, *, risk, clickable, locators=None):
        return SimpleNamespace(
            semantic_label=label,
            class_name=class_name,
            risk=risk,
            enabled=True,
            input_capable=False,
            clickable=clickable,
            locators=locators or [],
            scrollable=False,
        )

    sparse = SimpleNamespace(
        activity_name=".MainActivity",
        title=None,
        controls=[control("View", "android.view.View", risk="review", clickable=False)],
    )
    login_landing = SimpleNamespace(
        activity_name=".MainActivity",
        title="Authentication",
        controls=[control(
            "Login",
            "android.widget.Button",
            risk="safe",
            clickable=True,
            locators=[SimpleNamespace(confidence=0.99)],
        )],
    )

    assert AutopilotDiscoveryService.select_entry_screen([sparse, login_landing]) is login_landing
    assert AutopilotDiscoveryService.select_entry_screen([sparse]) is sparse
    assert AutopilotDiscoveryService.select_entry_screen([]) is None


_SETTINGS_XML = """<hierarchy>
<node package="a.b" class="android.widget.RelativeLayout" resource-id="a.b:id/settings_font_size_holder" clickable="true" enabled="true" bounds="[0,100][700,200]">
  <node package="a.b" class="android.widget.TextView" resource-id="a.b:id/settings_font_size_label" text="Font size" enabled="true" bounds="[20,110][400,190]" />
  <node package="a.b" class="android.widget.TextView" resource-id="a.b:id/settings_font_size" text="100%" enabled="true" bounds="[500,110][690,190]" />
</node>
<node package="a.b" class="android.widget.LinearLayout" resource-id="a.b:id/person" clickable="true" enabled="true" bounds="[0,200][700,300]">
  <node package="a.b" class="android.widget.TextView" text="Milk and bread" enabled="true" bounds="[20,210][400,290]" />
</node>
<node package="a.b" class="android.widget.LinearLayout" resource-id="a.b:id/person" clickable="true" enabled="true" bounds="[0,300][700,400]">
  <node package="a.b" class="android.widget.TextView" text="Call the bank" enabled="true" bounds="[20,310][400,390]" />
</node>
</hierarchy>"""


def test_a_settings_row_has_the_words_that_people_read():
    rows = [item for item in AutopilotDiscoveryService.parse_controls(_SETTINGS_XML) if item.clickable]
    # The rows of a list hold the person's own data, so they keep their technical name.
    assert [item.semantic_label for item in rows] == ["Font size", "person", "person"]
    assert rows[0].locators[0].value == "a.b:id/settings_font_size_holder"


def test_a_window_is_named_after_the_control_that_opened_it():
    page = DiscoveredScreen(
        screen_id="screen-001", fingerprint="1", controls=AutopilotDiscoveryService.parse_controls(_SETTINGS_XML),
    )
    sizes = [DiscoveredControl(control_id=size, semantic_label=size) for size in ("Small", "Medium", "Large")]
    assert AutopilotDiscoveryService._dialog_name(page.controls[0], page, sizes) == "Font size"
    # The same page after a tap is not a window, and a technical name helps nobody.
    assert AutopilotDiscoveryService._dialog_name(page.controls[0], page, page.controls) is None
    unnamed = page.controls[0].model_copy(update={"semantic_label": "settings font size holder"})
    assert AutopilotDiscoveryService._dialog_name(unnamed, page, sizes) is None


def test_one_page_that_android_reports_under_two_names_is_saved_once():
    controls = [
        DiscoveredControl(control_id=name, semantic_label=name, clickable=True)
        for name in ("Search", "Create a new note", "More options", "Note", "Counter")
    ]
    screen = DiscoveredScreen(
        screen_id="screen-001", fingerprint="1", package_name="a.b", activity_name=".MainActivity", controls=controls,
    )
    similar = AutopilotDiscoveryService._screen_similarity
    assert similar(screen, "a.b", ".SplashActivity.Grey_black", controls) == 1
    assert similar(screen, "a.b", ".SplashActivity.Grey_black", [
        *controls[:4], DiscoveredControl(control_id="next", semantic_label="Next", clickable=True),
    ]) == 0
