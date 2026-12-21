"""Provider-safe Appium metadata helpers.

Some hosted Appium providers do not implement the ``mobile: getCurrentPackage``
extension used by the Python client's ``driver.current_package`` property.  A
metadata lookup must never terminate a discovery or execution session, so these
helpers derive identity from negotiated capabilities and the UI hierarchy only.
"""
from __future__ import annotations

import hashlib
from http.client import RemoteDisconnected
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any, Mapping, Optional

from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError


_LOGGER = logging.getLogger(__name__)


_PACKAGE_RE = re.compile(r'\bpackage="([^"]+)"')
_PACKAGE_SINGLE_RE = re.compile(r"\bpackage='([^']+)'")

# Appium hierarchies often include the Android system navigation/status bars
# alongside the application.  They are harmless when the target package is
# also present, but a hierarchy containing only these surfaces is a false
# positive: the provider created a session without launching the uploaded
# build.  Keep the list deliberately narrow so a product package is never
# rejected merely because it starts with a common vendor prefix.
_SYSTEM_PACKAGE_NAMES = {
    "android",
    "com.android.systemui",
    "com.android.permissioncontroller",
    "com.google.android.permissioncontroller",
    "com.android.packageinstaller",
    "io.appium.settings",
    "io.appium.uiautomator2.server",
    "io.appium.uiautomator2.server.test",
}
_ANDROID_LAUNCHER_PACKAGES = {
    "com.google.android.apps.nexuslauncher",
    "com.android.launcher3",
    "com.sec.android.app.launcher",
    "com.miui.home",
}
_SYSTEM_SURFACE_MARKERS = (
    "navigationbarbackground",
    "statusbar",
    "com.android.systemui",
    "permissioncontroller",
    "packageinstaller",
    "com.google.android.gms",
    "com.google.android.location.settings",
    "location settings checker activity",
    "android:id/navigationbar",
    "android:id/statusbar",
    # Android launchers are not in the framework package allow-list above:
    # they are ordinary apps, but they are still outside the uploaded target.
    # These markers are used only to reject unmistakable launcher surfaces.
    "com.google.android.apps.nexuslauncher",
    "com.android.launcher3",
    "com.sec.android.app.launcher",
    "com.miui.home",
    "search apps, web and more",
    "search on play store",
    "pixel launcher",
    "app suggestions",
    "all apps",
)


class ProviderLifecycleUnavailable(RuntimeError):
    """The connected device cloud cannot perform a lifecycle-only check safely."""


class AndroidDeviceDisconnected(RuntimeError):
    """The Android device or its Appium transport became unavailable."""


_ADB_DISCONNECT = re.compile(
    r"\badb(?:\.exe)?:\s*(?:device(?:\s+['\"][^'\"]+['\"])?\s+"
    r"(?:not found|offline)|no devices(?:/emulators)? found)\b",
    re.IGNORECASE,
)


def _is_system_package(value: Optional[str]) -> bool:
    normalized = str(value or "").strip().casefold()
    return not normalized or normalized in _SYSTEM_PACKAGE_NAMES


def _hierarchy_packages(page_source: str) -> list[str]:
    """Return package attributes visible in a native UI hierarchy."""
    if not page_source:
        return []
    values = [*(_PACKAGE_RE.findall(page_source)), *(_PACKAGE_SINGLE_RE.findall(page_source))]
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        package = str(value or "").strip()
        if package and package not in seen:
            seen.add(package)
            result.append(package)
    return result


def android_launcher_package(page_source: str) -> Optional[str]:
    """Identify the Android home screen in an observed native hierarchy."""
    return next(
        (package for package in _hierarchy_packages(page_source) if package.casefold() in _ANDROID_LAUNCHER_PACKAGES),
        None,
    )


def observed_app_identity(driver: Any, *, page_source: Optional[str] = None) -> dict[str, Any]:
    """Resolve identity without falling back to an analysis hint.

    ``safe_app_identity`` intentionally uses ``package_hint`` as a last
    resort so legacy smoke checks can still produce useful evidence.  Target
    validation must distinguish that hint from what the provider actually
    exposed; otherwise an Android system hierarchy can be reported as the
    uploaded app.  This helper returns the hierarchy package list so callers
    can fail fast on a wrong or unlaunched target.
    """
    capabilities = safe_capabilities(driver)
    hierarchy = page_source if page_source is not None else safe_page_source(driver)
    hierarchy_packages = _hierarchy_packages(hierarchy)
    package = next((item for item in hierarchy_packages if not _is_system_package(item)), None)
    activity = _first(
        capabilities,
        "appium:appActivity",
        "appActivity",
        "currentActivity",
    )
    if not package:
        package = _first(
            capabilities,
            "appium:appPackage",
            "appPackage",
            "packageName",
            "appium:bundleId",
            "bundleId",
        )
    source = "hierarchy" if hierarchy_packages and package in hierarchy_packages else "capabilities" if package else None
    return {
        "package": package,
        "activity": activity,
        "identity_source": source,
        "hierarchy_packages": hierarchy_packages,
    }


def safe_current_activity(driver: Any) -> str:
    """Read the active Android activity when available; tolerate providers that omit it."""
    try:
        return str(getattr(driver, "current_activity", "") or "").strip()
    except Exception:
        return ""


def _is_google_location_settings_checker(
    driver: Any, page_source: str, *, observed_activity: Optional[str] = None,
) -> bool:
    """Recognize Google's location-settings activity even when its overlay is transparent.

    On Android, this resolution activity can be foreground while the accessibility
    hierarchy still exposes only the underlying app package. The exact activity
    name is authoritative in that case; requiring a Google package in the
    hierarchy would miss the prompt and leave Flutter apps parked on their splash.
    """
    activity = (safe_current_activity(driver) if observed_activity is None else observed_activity).casefold()
    if "locationsettingscheckeractivity" in activity:
        return True

    packages = {item.casefold() for item in _hierarchy_packages(page_source)}
    if not packages.intersection({"com.google.android.gms", "com.google.android.location.settings"}):
        return False
    return "locationsettingscheckeractivity" in page_source.casefold()


def known_android_prompt_kind(
    driver: Any, page_source: str, *, observed_activity: Optional[str] = None,
) -> Optional[str]:
    """Classify supported Android system prompts without treating them as app UI."""
    activity = (safe_current_activity(driver) if observed_activity is None else observed_activity).casefold()
    if _is_google_location_settings_checker(driver, page_source, observed_activity=activity):
        return "location_settings"
    packages = {item.casefold() for item in _hierarchy_packages(page_source)}
    permission_packages = {
        "com.android.permissioncontroller",
        "com.google.android.permissioncontroller",
        "com.android.packageinstaller",
    }
    source = str(page_source or "").casefold()
    permission_copy = any(
        marker in source
        for marker in (
            "allow while using the app",
            "only this time",
            "don’t allow",
            "don't allow",
            "deny permission",
        )
    )
    if packages.intersection(permission_packages) and (permission_copy or "permission" in activity):
        return "runtime_permission"
    return None


def known_ios_prompt_kind(page_source: str) -> Optional[str]:
    """Recognize native iOS permission and confirmation alerts by their observed hierarchy."""
    source = str(page_source or "").casefold()
    if "xcuielementtypealert" not in source:
        return None
    permission_copy = any(
        marker in source
        for marker in (
            "would like to access",
            "would like to use",
            "access your location",
            "access your photos",
            "access your camera",
            "permission",
        )
    )
    return "runtime_permission" if permission_copy else "app_confirmation"


def known_native_prompt_kind(
    driver: Any, page_source: str, target_kind: str, *, observed_activity: Optional[str] = None,
) -> Optional[str]:
    """Recognize supported prompt surfaces for a native target platform."""
    if str(target_kind or "").casefold() == "ios":
        return known_ios_prompt_kind(page_source)
    return known_android_prompt_kind(driver, page_source, observed_activity=observed_activity)


def native_prompt_fingerprint(driver: Any, page_source: str, target_kind: str) -> Optional[str]:
    """Return a stable opaque identity for an observed native prompt.

    The visible copy distinguishes sequential prompts of the same broad kind
    (for example location followed by camera permission) without persisting
    prompt text or treating system controls as product screens.
    """
    kind = known_native_prompt_kind(driver, page_source, target_kind)
    if not kind:
        return None
    visible_copy: set[str] = set()
    try:
        root = ET.fromstring(page_source or "")
        for node in root.iter():
            for key in ("text", "content-desc", "hint", "label", "name"):
                value = re.sub(r"\s+", " ", str(node.attrib.get(key) or "").strip()).casefold()
                if value and len(value) <= 240:
                    visible_copy.add(value)
    except ET.ParseError:
        pass
    identity = "|".join(
        (
            kind,
            safe_current_activity(driver).casefold(),
            "|".join(sorted(visible_copy)),
        )
    )
    return hashlib.sha1(identity.encode("utf-8", errors="ignore")).hexdigest()[:16]


def validate_target_surface(
    driver: Any,
    *,
    expected_package: Optional[str] = None,
    expected_activity: Optional[str] = None,
    page_source: Optional[str] = None,
    control_labels: Optional[list[str]] = None,
    observed_activity: Optional[str] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Verify that a live session is attached to the uploaded application.

    A successful Appium handshake is not enough for Autopilot: BrowserStack
    and custom providers can leave the Android system UI foreground when an
    app upload, package or launch capability is wrong.  Return a structured,
    actionable diagnostic instead of allowing that state to generate a
    misleading "completed" discovery or passing smoke case.
    """
    hierarchy = page_source if page_source is not None else safe_page_source(driver)
    identity = observed_app_identity(driver, page_source=hierarchy)
    expected = str(expected_package or "").strip()
    packages = list(identity.get("hierarchy_packages") or [])
    if _is_google_location_settings_checker(driver, hierarchy, observed_activity=observed_activity):
        return (
            False,
            "Google Play Services' location-settings prompt is foreground; location was not enabled automatically.",
            identity,
        )
    if expected and "com.google.android.gms" in packages and expected not in packages:
        return (
            False,
            f"Runtime session foreground package 'com.google.android.gms' does not match uploaded package {expected!r}; Google Play Services UI is active.",
            identity,
        )
    non_system = [item for item in packages if not _is_system_package(item)]
    labels = [str(item or "").strip().casefold() for item in (control_labels or []) if str(item or "").strip()]
    launcher_package = android_launcher_package(hierarchy)
    system_only_labels = bool(labels) and all(
        any(marker in label for marker in _SYSTEM_SURFACE_MARKERS)
        for label in labels
    )
    system_surface = any(marker in hierarchy.casefold() for marker in _SYSTEM_SURFACE_MARKERS)
    if not labels and system_surface:
        system_only_labels = True

    # Reject a hierarchy containing a launcher package even when stale target
    # nodes remain elsewhere in the XML. Package presence alone is not proof
    # that the uploaded application is the foreground surface.
    if launcher_package:
        return (
            False,
            f"Runtime session reached Android launcher package {launcher_package!r}, outside the uploaded application.",
            identity,
        )

    if expected:
        actual = next((item for item in non_system), identity.get("package"))
        if actual and str(actual).strip() != expected:
            return (
                False,
                f"Runtime session foreground package {actual!r} does not match uploaded package {expected!r}.",
                identity,
            )
        # A hierarchy may contain a stale/underlying target package while the
        # visible foreground has already moved to another app (commonly the
        # Android launcher).  The foreground package must match before the
        # target's mere presence anywhere in the XML can count as proof.
        if expected in packages:
            return True, "Target package observed in the live hierarchy.", identity
        # A few providers omit package attributes from the hierarchy while
        # advertising the requested appPackage in capabilities.  Accept that
        # state only when the hierarchy is not recognisably system-only.
        if identity.get("package") == expected and not system_only_labels:
            return True, "Target package supplied by the provider capabilities.", identity
        if system_only_labels:
            return (
                False,
                "Runtime session reached only Android system UI; the uploaded application was not launched.",
                identity,
            )
        return (
            False,
            f"Runtime provider did not expose uploaded package {expected!r} in the live application surface.",
            identity,
        )

    if system_surface or system_only_labels:
        return (
            False,
            "Runtime session reached Android system or launcher UI rather than a verifiable product surface.",
            identity,
        )
    if non_system:
        return True, "A non-system application package was observed in the live hierarchy.", identity
    if identity.get("package") and not _is_system_package(str(identity.get("package"))):
        return True, "A non-system application package was supplied by the provider.", identity
    if system_only_labels or packages:
        return (
            False,
            "Runtime session reached only Android system UI; configure the uploaded app package/activity or retry the device session.",
            identity,
        )
    return (
        False,
        "Runtime provider did not expose a verifiable application package; configure appPackage/appActivity or a supported device session.",
        identity,
    )



def activate_verified_target_surface(
    driver: Any,
    expected_package: Optional[str],
    *,
    expected_activity: Optional[str] = None,
    timeout_seconds: float = 15.0,
    poll_interval: float = 0.5,
    page_source: Optional[str] = None,
    force_launch: bool = False,
    preserve_known_system_prompt: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Reopen a known target using its observed activity, then package fallback.

    Hosted Appium sessions can accept an activity-launch command without
    actually bringing the target app to the foreground. Always verify the
    live hierarchy after each launch strategy, and try package activation if
    the explicit activity was not observed. Cap the total retry window so this
    recovery cannot hang a discovery or suite run.
    """
    package = str(expected_package or "").strip()
    activity = str(expected_activity or "").strip() or None
    source = page_source if page_source is not None else safe_page_source(driver)
    ready, reason, identity = validate_target_surface(
        driver,
        expected_package=package,
        expected_activity=activity,
        page_source=source,
    )
    if (ready and not force_launch) or not package:
        return ready, reason, identity

    platform = str(safe_capabilities(driver).get("platformName") or safe_capabilities(driver).get("appium:platformName") or "Android")
    prompt_kind = (
        known_ios_prompt_kind(source)
        if platform.casefold() == "ios"
        else known_android_prompt_kind(driver, source)
    )
    if preserve_known_system_prompt and prompt_kind:
        return (
            True,
            f"Recognized native {prompt_kind.replace('_', ' ')} prompt is ready for its observed choice branch.",
            {**identity, "package": identity.get("package") or package},
        )

    # Some Flutter apps invoke Google Play Services' location checker during
    # startup. Treat Back as a safe decline: never switch on device location
    # or accept a privacy prompt on the user's behalf. If the app returns, the
    # normal package check below verifies that its own UI is actually visible.
    if _is_google_location_settings_checker(driver, source):
        try:
            driver.back()
        except Exception:
            return (
                False,
                "A Google Play Services location-settings prompt is blocking the app; provider Back is unavailable, and location was not enabled automatically.",
                identity,
            )
        prompt_deadline = time.monotonic() + min(5.0, max(0.0, float(timeout_seconds)))
        while True:
            source = safe_page_source(driver)
            ready, reason, identity = validate_target_surface(
                driver,
                expected_package=package,
                expected_activity=activity,
                page_source=source,
            )
            if ready:
                return (
                    True,
                    f"{reason} Returned from the Google location prompt using Back; device location remained unchanged.",
                    identity,
                )
            if not _is_google_location_settings_checker(driver, source):
                break
            if time.monotonic() >= prompt_deadline:
                return (
                    False,
                    "The Google Play Services location-settings prompt remained after Back; device location was not enabled automatically.",
                    identity,
                )
            time.sleep(min(max(0.05, float(poll_interval)), max(0.0, prompt_deadline - time.monotonic())))

    strategies: list[tuple[str, Any]] = []
    start_activity = getattr(driver, "start_activity", None)
    if activity and callable(start_activity):
        strategies.append(("observed activity", lambda: start_activity(package, activity)))
    activate_app = getattr(driver, "activate_app", None)
    if callable(activate_app):
        strategies.append(("package activation", lambda: activate_app(package)))
    if not strategies:
        return False, f"{reason} The device provider exposes no supported app-launch command.", identity

    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    attempts: list[str] = []
    for index, (strategy_name, launch) in enumerate(strategies):
        try:
            launch()
            attempts.append(f"{strategy_name} requested")
        except Exception as exc:
            # Keep provider internals and any command payload out of evidence.
            attempts.append(f"{strategy_name} unavailable ({type(exc).__name__})")

        source = safe_page_source(driver)
        prompt_kind = known_android_prompt_kind(driver, source)
        if preserve_known_system_prompt and prompt_kind:
            return (
                True,
                f"Recognized Android {prompt_kind.replace('_', ' ')} prompt is ready for its observed choice branch.",
                {**observed_app_identity(driver, page_source=source), "package": package},
            )
        ready, reason, identity = validate_target_surface(
            driver,
            expected_package=package,
            expected_activity=activity,
            page_source=source,
        )
        if ready:
            return True, f"{reason} Reached via {strategy_name}.", identity

        strategies_remaining = len(strategies) - index
        remaining = max(0.0, deadline - time.monotonic())
        attempt_deadline = time.monotonic() + remaining / max(1, strategies_remaining)
        while time.monotonic() < attempt_deadline:
            interval = max(0.05, float(poll_interval))
            time.sleep(min(interval, max(0.0, attempt_deadline - time.monotonic())))
            source = safe_page_source(driver)
            prompt_kind = (
                known_ios_prompt_kind(source)
                if platform.casefold() == "ios"
                else known_android_prompt_kind(driver, source)
            )
            if preserve_known_system_prompt and prompt_kind:
                return (
                    True,
                    f"Recognized native {prompt_kind.replace('_', ' ')} prompt appeared via {strategy_name} "
                    "and is ready for its observed choice branch.",
                    {**observed_app_identity(driver, page_source=source), "package": package},
                )
            ready, reason, identity = validate_target_surface(
                driver,
                expected_package=package,
                expected_activity=activity,
                page_source=source,
            )
            if ready:
                return True, f"{reason} Reached via {strategy_name}.", identity
        attempts[-1] += "; target was not verified in the foreground"

    detail = "; ".join(attempts)
    return False, f"{reason} Launch attempts: {detail}.", identity

def safe_page_source(driver: Any, *, detect_android_disconnect: bool = False) -> str:
    """Read the hierarchy, optionally distinguishing transport loss from an empty surface."""
    try:
        return str(driver.page_source or "")
    except AndroidDeviceDisconnected:
        if detect_android_disconnect:
            raise
        return ""
    except Exception as exc:
        if detect_android_disconnect:
            if _ADB_DISCONNECT.search(str(exc)):
                raise AndroidDeviceDisconnected(
                    "ADB lost the selected Android device during discovery. Reconnect it to the Appium runner and retry."
                ) from None
            transport_error = exc.reason if isinstance(exc, MaxRetryError) else exc
            causes = transport_error.args if isinstance(transport_error, ProtocolError) else (transport_error,)
            if any(isinstance(cause, (NewConnectionError, ConnectionError, RemoteDisconnected)) for cause in causes):
                raise AndroidDeviceDisconnected(
                    "The Android Appium connection closed during discovery. Check the runner and connected device, then retry."
                ) from None
        return ""


def safe_capabilities(driver: Any) -> dict[str, Any]:
    """Return a plain capability mapping without invoking mobile commands."""
    try:
        raw = driver.capabilities
    except Exception:
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def safe_app_identity(
    driver: Any,
    *,
    page_source: Optional[str] = None,
    package_hint: Optional[str] = None,
    activity_hint: Optional[str] = None,
) -> dict[str, Optional[str]]:
    """Resolve app identity without calling ``current_package/current_activity``."""
    capabilities = safe_capabilities(driver)
    package = _first(
        capabilities,
        "appium:appPackage",
        "appPackage",
        "packageName",
        "appium:bundleId",
        "bundleId",
    )
    activity = _first(
        capabilities,
        "appium:appActivity",
        "appActivity",
        "currentActivity",
    )
    source = "capabilities" if package else None
    hierarchy = page_source if page_source is not None else safe_page_source(driver)
    if not package and hierarchy:
        match = _PACKAGE_RE.search(hierarchy)
        if match:
            package = match.group(1).strip() or None
            source = "page_source"
    if not package and package_hint:
        package = package_hint.strip() or None
        source = "analysis_hint" if package else source
    if not activity and activity_hint:
        activity = activity_hint.strip() or None
    return {"package": package, "activity": activity, "identity_source": source}


def expected_package_state(driver: Any, expected: Optional[str], *, page_source: Optional[str] = None) -> Optional[bool]:
    """Return whether the live foreground matches, without trusting appPackage alone."""
    if not expected:
        return None
    hierarchy = page_source if page_source is not None else safe_page_source(driver)
    ready, reason, identity = validate_target_surface(
        driver,
        expected_package=expected,
        page_source=hierarchy,
    )
    if ready:
        return True

    # A package attribute in the live hierarchy is stronger than the requested
    # appPackage capability. System UI, a launcher, or another foreground app
    # must never be reported as the target just because the session requested it.
    if identity.get("hierarchy_packages"):
        return False

    reason_key = reason.casefold()
    if any(
        marker in reason_key
        for marker in ("system ui", "launcher", "does not match", "google play services")
    ):
        return False

    actual = identity.get("package")
    if actual:
        return actual == expected
    if hierarchy:
        return expected in hierarchy
    return None


def safe_navigate_back(driver: Any, *, target_kind: str = "android") -> str:
    """Navigate back using only a platform-appropriate provider operation."""
    platform = str(target_kind or "").strip().lower()
    try:
        driver.back()
        return "webdriver_back"
    except Exception as webdriver_error:
        if platform != "android":
            raise ProviderLifecycleUnavailable(
                "Back navigation is unavailable through this device provider."
            ) from webdriver_error

    try:
        driver.press_keycode(4)
        return "android_back_keycode"
    except Exception:
        pass

    try:
        driver.execute_script("mobile: pressKey", {"keycode": 4})
        return "android_mobile_press_key"
    except Exception:
        pass

    try:
        driver.execute_script(
            "mobile: shell",
            {
                "command": "input",
                "args": ["keyevent", "4"],
                "includeStderr": True,
                "timeout": 5000,
            },
        )
        return "android_mobile_shell_back"
    except Exception as exc:
        raise ProviderLifecycleUnavailable(
            "Android back navigation is unavailable through this device provider."
        ) from exc

def enter_observed_text(
    driver: Any, element: Any, value: str, *, target_kind: str = "android", verify_text: bool = False,
    prefer_element_entry: bool = False, verify_masked_length: bool = False,
) -> Optional[bool]:
    """Replace one observed field, restoring focus after clear and checking delivery.

    Some Flutter/native adapters lose input focus during clear. Keyboard input
    must focus the field afterwards. A confirmed failed delivery may fall back
    to targeted entry, always replacing rather than appending. Only a boolean
    leaves this function; provider errors must never expose supplied values.
    """
    def prepare() -> None:
        element.clear()
        element.click()

    def confirmation() -> Optional[bool]:
        if not (verify_text or verify_masked_length):
            return None
        try:
            actual = element.get_attribute("text")
            if actual is None:
                return None
            text = str(actual)
            if verify_masked_length and not text:
                return None
            if verify_masked_length and text and set(text) <= {"*", "•", "●", "·"}:
                return len(text) == len(value)
            if verify_masked_length and text and text.casefold() != value.casefold():
                # A hint or an opaque provider value cannot establish how
                # many characters were received by the secure control.
                return None
            return text == value
        except Exception:
            return None

    try:
        prepare()
        keyboard = getattr(driver, "execute_script", None)
        keyboard_attempted = False
        if target_kind == "android" and callable(keyboard) and not prefer_element_entry:
            try:
                keyboard("mobile: type", {"text": value})
                keyboard_attempted = True
            except Exception as exc:
                if not any(term in str(exc).casefold() for term in (
                    "unknown mobile command", "unknown command", "not implemented",
                    "unsupported command", "not supported",
                )):
                    raise
                element.send_keys(value)
        else:
            element.send_keys(value)
        confirmed = confirmation()
        if confirmed is False or (confirmed is None and keyboard_attempted and verify_text):
            # The keyboard command can succeed without delivering text to a
            # Flutter field. Some providers also return no readable ``text``
            # attribute, making success unknowable. In either case replace
            # only this observed field through ordinary element entry before
            # allowing the caller to inspect whether Continue became enabled.
            # Clear first so an uncertain first delivery cannot be appended.
            prepare()
            element.send_keys(value)
            confirmed = confirmation()
            element_id = getattr(element, "id", None)
            if confirmed is False and target_kind == "android" and callable(keyboard) and element_id:
                keyboard("mobile: replaceElementValue", {"elementId": element_id, "text": value})
                confirmed = confirmation()
        return confirmed
    except Exception:
        raise ProviderLifecycleUnavailable("The observed input could not be entered through this device provider.") from None


def safe_quit(driver: Any, *, timeout_seconds: float = 10.0) -> bool:
    """Best-effort, bounded session cleanup that cannot mask a recorded result.

    Hosted Appium providers can leave ``quit()`` waiting on a remote DELETE
    response after the last test has already finished. Run that call in a
    daemon thread so teardown can never keep the suite request open forever.
    A timed-out remote session is left for the provider's session timeout to
    reap; the caller can continue to persist the result immediately.
    """
    quit_method = getattr(driver, "quit", None) if driver is not None else None
    if not callable(quit_method):
        return True

    failures: list[Exception] = []

    def quit_remote_session() -> None:
        try:
            quit_method()
        except Exception as exc:
            failures.append(exc)

    worker = threading.Thread(
        target=quit_remote_session,
        name="appium-session-cleanup",
        daemon=True,
    )
    worker.start()
    timeout = max(0.0, float(timeout_seconds))
    worker.join(timeout)
    if worker.is_alive():
        _LOGGER.warning(
            "Appium session cleanup timed out after %.1fs; continuing result persistence",
            timeout,
        )
        return False
    if failures:
        _LOGGER.debug("Appium session cleanup failed: %s", type(failures[0]).__name__)
        return False
    return True


def safe_background_application(
    driver: Any,
    seconds: float = 2.0,
    *,
    package: Optional[str] = None,
) -> str:
    """Background Android using the strongest lifecycle control the provider exposes.

    Local Appium supports ``background_app`` directly. BrowserStack's current
    UiAutomator2 endpoint can reject ``backgroundApp``, ``pressKey`` and
    ``terminateApp`` while advertising ``mobile: shell``. In that case an Android
    HOME key event backgrounds the app without mutating its state; the caller then
    restores the package. If the provider also denies shell, return an actionable
    capability block instead of leaking an UnknownMethodException as a test failure.
    """
    try:
        driver.background_app(seconds)
        return "background_app"
    except Exception as exc:
        message = str(exc).lower()
        if "unknown mobile command" not in message or "backgroundapp" not in message:
            raise

    try:
        driver.execute_script(
            "mobile: shell",
            {
                "command": "input",
                "args": ["keyevent", "3"],
                "includeStderr": True,
                "timeout": 5000,
            },
        )
        time.sleep(max(0.0, seconds))
        return "mobile_shell_home"
    except Exception as exc:
        raise ProviderLifecycleUnavailable(
            "Background/foreground lifecycle control is unavailable on this device provider. "
            "Run this resilience check with custom/local Appium or enable the provider's mobile shell capability."
        ) from exc


def _first(values: Mapping[str, Any], *keys: str) -> Optional[str]:
    for key in keys:
        value = values.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


