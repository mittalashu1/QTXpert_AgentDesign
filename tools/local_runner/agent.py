"""Windows outbound runner for QTXpert Android execution jobs.

No inbound firewall rule or public Appium endpoint is required. Connect the
laptop once with an expiring code from QTXpert; it then serves every project of
that QTXpert user. connect.ps1 does this, and starts the runner at sign-in.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
from ctypes import wintypes
import errno
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from contextlib import contextmanager
from functools import partial
from typing import Any
from urllib.parse import urlparse, urljoin
from uuid import uuid4
from xml.etree import ElementTree

LOG = logging.getLogger("qtxpert.local_runner")
DEFAULT_APPIUM_URL = "http://127.0.0.1:4723"
ANDROID_SERIAL_ENV = "QTXPERT_ANDROID_SERIAL"
RUNNER_PROFILE_ENV = "QTXPERT_RUNNER_PROFILE"
ENROLLMENT_CODE_ENV = "QTXPERT_CODE"
APPIUM_COMMAND_ENV = "QTXPERT_APPIUM_COMMAND"
APPIUM_RESTART_SECONDS = 90
REJECTED_RETRY_SECONDS = 60
LEASE_HEARTBEAT_SECONDS = 25
MAX_APK_BYTES = 1024 * 1024 * 1024
APK_CHUNK_BYTES = 1024 * 1024
MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024
RETRY_STATUSES = {429, 500, 502, 503, 504}
# None marks the last attempt.
DOWNLOAD_RETRY_DELAYS = (2, 5, None)
REPORT_RETRY_DELAYS = (1, 2, 5, 10, 20, None)
DEVICE_LOST_MESSAGE = "The Android device or its Appium session disconnected before this test finished."
DEVICE_LOST_MARKERS = (
    "device offline", "no devices/emulators found", "device not found", "socket hang up",
    "instrumentation process is not running", "session is either terminated or not started",
    "could not proxy command to the remote server",
)


class DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _windows_protect(data: bytes, *, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("The packaged runner currently stores its token with Windows DPAPI; run it on Windows.")
    buffer = ctypes.create_string_buffer(data)
    source = DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    output = DataBlob()
    if decrypt:
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(source), None, None, None, None, 0, ctypes.byref(output)
        )
    else:
        ok = ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(source), "QTXpert local runner", None, None, None, 0, ctypes.byref(output)
        )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(output.pbData)


def runner_profile() -> str:
    """Name of the saved identity to use when one laptop serves several QTXpert sites."""
    profile = os.environ.get(RUNNER_PROFILE_ENV, "").strip().lower()
    if profile and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", profile):
        raise ValueError("Use letters, numbers, hyphens or underscores for --profile (40 characters at most)")
    return profile


def credential_path() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    profile = runner_profile()
    return root / "QTXpert" / (f"local-runner-{profile}.dpapi" if profile else "local-runner.dpapi")


def save_credentials(credentials: dict[str, str]) -> Path:
    path = credential_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    ciphertext = _windows_protect(json.dumps(credentials).encode("utf-8"), decrypt=False)
    temp = path.with_suffix(".tmp")
    temp.write_bytes(ciphertext)
    os.replace(temp, path)
    return path


def _identities_for(api_url: str) -> dict[Path, dict[str, str]]:
    """Every identity this laptop saved for one QTXpert site, by file."""
    found = {}
    for path in credential_path().parent.glob("local-runner*.dpapi"):
        try:
            saved = load_credentials(path)
        except (OSError, RuntimeError):
            continue
        if saved["api_url"] == api_url:
            found[path] = saved
    return found


def load_credentials(path: Path | None = None) -> dict[str, str]:
    path = path or credential_path()
    if not path.is_file():
        raise RuntimeError("This laptop is not connected. Press Connect local phone in QTXpert Autopilot.")
    try:
        values = json.loads(_windows_protect(path.read_bytes(), decrypt=True))
    except Exception as exc:
        raise RuntimeError("The saved runner identity cannot be decrypted for this Windows user.") from exc
    if not all(isinstance(values.get(key), str) for key in ("api_url", "runner_id", "runner_token")):
        raise RuntimeError("The saved runner identity is invalid; revoke it in QTXpert and pair again.")
    return values


def normalize_api_url(value: str) -> str:
    base = value.strip().rstrip("/")
    if not base:
        raise ValueError("QTXpert API URL is required")
    parsed = urlparse(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Use a plain HTTP(S) API URL without embedded credentials, query parameters, or fragments")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1"}:
        raise ValueError("Runner-to-cloud traffic must use HTTPS")
    if not parsed.path.rstrip("/").endswith("/api/v1"):
        base += "/api/v1"
    return base


def _headers(credentials: dict[str, str], lease: str | None = None) -> dict[str, str]:
    result = {"Authorization": f"Bearer {credentials['runner_token']}"}
    if lease:
        result["X-QTXpert-Lease"] = lease
    return result


def _http_client() -> httpx.Client:
    import httpx

    return httpx.Client(timeout=httpx.Timeout(15, connect=10), follow_redirects=False)


def _adb_executable() -> str:
    """Prefer the Android SDK configured for this user, even if adb is not on PATH."""
    candidates: list[Path] = []
    for variable in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        value = os.environ.get(variable)
        if value:
            candidates.append(Path(value) / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb"))
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Android" / "Sdk" / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb"))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return "adb"


def inspect_local_stack(appium_url: str = DEFAULT_APPIUM_URL) -> dict[str, Any]:
    result: dict[str, Any] = {
        "os": platform.system(),
        "python": sys.version.split()[0],
        "appium_python": False,
        "appium_server": False,
        "adb": False,
        "adb_path": _adb_executable(),
        "online_devices": [],
        "boot_state": {},
        "devices": [],
        "ready": False,
    }
    try:
        import appium  # noqa: F401
        result["appium_python"] = True
    except ImportError:
        pass
    try:
        import httpx

        response = httpx.get(f"{appium_url.rstrip('/')}/status", timeout=5)
        result["appium_server"] = response.is_success and bool(response.json().get("value", {}).get("ready", True))
    except Exception as exc:
        result["appium_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
    try:
        completed = subprocess.run([result["adb_path"], "devices", "-l"], capture_output=True, text=True, timeout=8, check=True)
        result["adb"] = True
        result["online_devices"] = [
            line.split()[0]
            for line in completed.stdout.splitlines()[1:]
            if len(line.split()) >= 2 and line.split()[1] == "device"
        ]
        pinned_serial = os.environ.get(ANDROID_SERIAL_ENV)
        if pinned_serial:
            result["online_devices"] = [
                serial for serial in result["online_devices"] if serial == pinned_serial
            ]
            if not result["online_devices"]:
                result["device_error"] = "The selected Android device is disconnected or its ADB authorization is missing."
        for device in result["online_devices"]:
            try:
                boot = subprocess.run(
                    [result["adb_path"], "-s", device, "shell", "getprop", "sys.boot_completed"],
                    capture_output=True, text=True, timeout=8, check=True,
                )
                result["boot_state"][device] = "ready" if boot.stdout.strip() == "1" else "booting"
                if boot.stdout.strip() == "1":
                    result["devices"].append(device)
            except (OSError, subprocess.SubprocessError):
                result["boot_state"][device] = "unavailable"
    except Exception as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        result["adb_error"] = f"{type(exc).__name__}: {detail.strip()[:240]}"
    result["ready"] = bool(
        result["os"] == "Windows"
        and result["appium_python"]
        and result["appium_server"]
        and result["adb"]
        and result["devices"]
    )
    return result


def pair(api_url: str, enrollment_token: str, name: str, appium_url: str, *, replace: bool = False) -> Path:
    import httpx

    if not replace and credential_path().is_file():
        # Checked before the one-time token is spent.
        raise RuntimeError(
            "This laptop is already connected to QTXpert and serves all of that user's projects. "
            "To connect it again, for example for another user, add --replace after pair."
        )
    api_url = normalize_api_url(api_url)
    # The phone can be plugged in later; the running agent reports it then.
    stack = inspect_local_stack(appium_url)
    earlier = _identities_for(api_url)
    payload = {
        "enrollment_token": enrollment_token.strip(),
        "name": name.strip(),
        "os_name": "Windows",
        "platforms": ["android"],
        "device_names": stack["devices"],
        "replaces": [
            {key: saved[key] for key in ("runner_id", "runner_token")} for saved in list(earlier.values())[:20]
        ],
    }
    with _http_client() as client:
        response = client.post(f"{api_url}/local-runners/pair", json=payload)
    if response.status_code >= 400:
        raise RuntimeError(f"QTXpert pairing failed ({response.status_code}): {response.text[:500]}")
    response_data = response.json()
    path = save_credentials({
        "api_url": api_url,
        "runner_id": response_data["runner_id"],
        "runner_token": response_data["runner_token"],
        "appium_url": appium_url.rstrip("/"),
    })
    for redundant in earlier:
        if redundant != path:
            redundant.unlink(missing_ok=True)
    return path


def _start_appium() -> None:
    """Start Appium again with the command that start.ps1 prepared."""
    command = json.loads(os.environ[APPIUM_COMMAND_ENV])
    subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _download_artifact(client: httpx.Client, credentials: dict[str, str], job: dict[str, Any], lease: str, destination: Path) -> None:
    import httpx

    relative = str(job.get("artifact_path") or "")
    expected_prefix = f"/api/v1/local-runners/{credentials['runner_id']}/jobs/"
    if not relative.startswith(expected_prefix) or not relative.endswith("/artifact"):
        raise RuntimeError("QTXpert returned an invalid artifact route; refusing the download")
    url = urljoin(credentials["api_url"], relative)
    _stream_verified_artifact(
        client, url, _headers(credentials, lease), destination, str(job.get("app_sha256") or ""),
        timeout=httpx.Timeout(1800, connect=15),
    )


def _stream_verified_artifact(
    client: httpx.Client, url: str, headers: dict[str, str], destination: Path, expected: str,
    *, timeout: httpx.Timeout | float,
) -> None:
    import httpx

    for delay in DOWNLOAD_RETRY_DELAYS:
        try:
            with client.stream("GET", url, headers=headers, timeout=timeout) as response:
                _write_verified_artifact(response, destination, expected)
            return
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            retryable = not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code in RETRY_STATUSES
            if not retryable or delay is None:
                raise
            LOG.warning("The application download was interrupted (%s); trying again", type(exc).__name__)
            time.sleep(delay)


def _write_verified_artifact(response: httpx.Response, destination: Path, expected: str) -> None:
    response.raise_for_status()
    length = int(response.headers.get("content-length", "0") or 0)
    if length > MAX_APK_BYTES:
        raise RuntimeError("The application package exceeds the local runner size limit")
    _write_verified_apk(response.iter_bytes(APK_CHUNK_BYTES), destination, expected)


def _write_verified_apk(chunks: Iterable[bytes], destination: Path, expected: str) -> None:
    digest = hashlib.sha256()
    size = 0
    with destination.open("wb") as handle:
        for chunk in chunks:
            size += len(chunk)
            if size > MAX_APK_BYTES:
                raise RuntimeError("The application package exceeded the local runner size limit while downloading")
            digest.update(chunk)
            handle.write(chunk)
    expected = expected.lower()
    if expected and not hmac.compare_digest(digest.hexdigest(), expected):
        raise RuntimeError("The application checksum does not match the project repository")


def _prepare_autopilot_apk(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    destination: Path,
    expected: str,
    *,
    local_apk: Path | None,
) -> None:
    if local_apk is not None and re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        try:
            with local_apk.open("rb") as source:
                _write_verified_apk(iter(lambda: source.read(APK_CHUNK_BYTES), b""), destination, expected)
        except (OSError, RuntimeError):
            destination.unlink(missing_ok=True)
            LOG.warning("The configured local APK could not be verified. Downloading the selected Repository build.")
        else:
            LOG.info("Using a local APK verified against the selected Repository build.")
            return
    _stream_verified_artifact(client, url, headers, destination, expected, timeout=120)


def _locator(strategy: str | None):
    from appium.webdriver.common.appiumby import AppiumBy

    return {
        "accessibility_id": AppiumBy.ACCESSIBILITY_ID,
        "id": AppiumBy.ID,
        "xpath": AppiumBy.XPATH,
    }.get(strategy or "accessibility_id")


def compile_mobile_steps(steps: list[str]) -> list[tuple[str, str | None, str | None]]:
    """Match the backend's constrained mobile DSL; never interpret prose as actions."""
    compiled: list[tuple[str, str | None, str | None]] = []
    for raw in steps:
        step = str(raw).strip()
        lower = step.lower()
        if lower in {"launch", "launch app", "launch application", "open app", "start app", "install and launch application"}:
            continue
        if lower in {"back", "press back", "navigate back"}:
            compiled.append(("back", None, None))
            continue
        if lower.startswith("tap ") or lower.startswith("click "):
            locator = step[4:] if lower.startswith("tap ") else step[6:]
            strategy, value = _parse_locator(locator)
            compiled.append(("tap", strategy, value))
            continue
        if lower.startswith("fill ") and " :: " in step:
            parts = [part.strip() for part in step[5:].split(" :: ")]
            if len(parts) == 3 and parts[0].lower() in {"accessibility_id", "id", "xpath"}:
                strategy, locator, text_value = parts
            elif len(parts) == 2:
                strategy, locator, text_value = "accessibility_id", parts[0], parts[1]
            else:
                raise ValueError("Use fill <locator> :: <value> or fill <strategy> :: <locator> :: <value>.")
            if not locator or not text_value:
                raise ValueError("Mobile fill locator and value cannot be empty.")
            compiled.append(("fill", strategy.lower(), f"{locator} :: {text_value}"))
            continue
        if lower.startswith("assert-text "):
            expected = step[12:].strip()
            if not expected:
                raise ValueError("Mobile assert-text value cannot be empty.")
            compiled.append(("assert-text", None, expected))
            continue
        if lower.startswith("assert-visible "):
            strategy, value = _parse_locator(step[15:])
            compiled.append(("assert-visible", strategy, value))
            continue
        raise ValueError(f"Unsupported mobile automation step: {step!r}")
    return compiled


def _parse_locator(value: str) -> tuple[str, str]:
    raw = value.strip()
    if " :: " in raw:
        strategy, locator = raw.split(" :: ", 1)
        strategy = strategy.strip().lower()
        if strategy not in {"accessibility_id", "id", "xpath"}:
            raise ValueError("Mobile locator strategy must be accessibility_id, id, or xpath.")
        if not locator.strip():
            raise ValueError("Mobile locator cannot be empty.")
        return strategy, locator.strip()
    if not raw:
        raise ValueError("Mobile locator cannot be empty.")
    return "accessibility_id", raw


def _case_error(exc: Exception, steps: list[str]) -> str:
    message = str(exc)[:4000]
    # Even synthetic fill values may include a password or personal data.
    for step in steps:
        if str(step).lower().startswith("fill ") and " :: " in str(step):
            value = str(step).split(" :: ")[-1].strip()
            if value:
                message = message.replace(value, "[redacted input]")
    return message


def _device_was_lost(exc: Exception) -> bool:
    """Tell a lost phone or Appium session apart from a failure in the tested app."""
    if type(exc).__name__ == "InvalidSessionIdException" or type(exc).__module__.startswith("urllib3"):
        return True
    message = str(exc).casefold()
    return any(marker in message for marker in DEVICE_LOST_MARKERS) or bool(
        # adb quotes the serial number: "device 'R58N12ABCDE' not found".
        re.search(r"\bdevice '[^']*' (?:not found|is offline)", message)
    )


def _validate_startup_ui(source: str) -> None:
    if not source.strip():
        raise RuntimeError("The device returned an empty UI hierarchy; startup was not validated")
    if any(marker in source for marker in ("android:id/aerr_close", "android:id/aerr_wait", "android:id/aerr_restart")):
        raise RuntimeError("An Android crash or application-not-responding dialog is blocking the test. Check the device logs.")


def _native_text_visible(source: str, expected: str) -> bool:
    try:
        root = ElementTree.fromstring(source)
    except ElementTree.ParseError:
        return False
    return any(
        node.get("displayed") != "false" and node.get("visible") != "false"
        and node.get("password") != "true"
        and expected in {node.get("text"), node.get("content-desc"), node.get("label")}
        for node in root.iter()
    )


def _clear_app_data(driver, package: str, grant_permissions: bool) -> None:
    """Give the next independent case a first start, as the first case had.

    Without it, a case that begins on a welcome page fails after another case
    finished the setup. A device that refuses keeps the earlier behaviour.
    """
    try:
        driver.execute_script("mobile: clearApp", {"appId": package})
        if grant_permissions:
            driver.execute_script("mobile: changePermissions", {
                "permissions": "all", "action": "grant", "appPackage": package,
            })
    except Exception as exc:
        LOG.info("The app data was not fully reset between tests (%s)", type(exc).__name__)


def execute_android_job(app_path: Path, job: dict[str, Any], appium_url: str, stop: threading.Event | None = None) -> dict[str, Any]:
    from appium import webdriver
    from appium.options.android import UiAutomator2Options
    from selenium.common.exceptions import NoSuchElementException
    from selenium.webdriver.support.ui import WebDriverWait
    if __package__:
        from .autopilot_android import installed_version_code, refuse_older_build
    else:
        from autopilot_android import installed_version_code, refuse_older_build

    if job.get("target_kind") != "android":
        raise RuntimeError("This Windows runner only accepts Android jobs. Pair a Mac runner for iOS.")
    configured_device = str(job.get("device_name") or "").strip()
    cases = job.get("cases", [])
    authored_cases = any(case.get("authored_steps") for case in cases)
    keep_app_state = bool(job.get("no_reset", False))
    pinned_serial = os.environ.get(ANDROID_SERIAL_ENV)
    if pinned_serial and configured_device and configured_device != pinned_serial:
        raise RuntimeError("This job requested a different Android device from the one selected on the runner.")
    devices = inspect_local_stack(appium_url).get("devices", [])
    if not devices:
        if pinned_serial:
            raise RuntimeError("The selected Android device is not ready in ADB. Reconnect it and allow USB debugging.")
        raise RuntimeError("No Android device or emulator is online in ADB")
    if configured_device and configured_device not in devices:
        if authored_cases:
            raise RuntimeError("The selected execution device is no longer connected.")
        # A friendly Android model name is accepted only when exactly one ADB
        # device is connected. This prevents running on an unintended device.
        if len(devices) != 1:
            raise RuntimeError(f"Requested device {configured_device!r} is not online; available: {', '.join(devices)}")
        configured_device = devices[0]
    elif not configured_device:
        if len(devices) != 1:
            raise RuntimeError("Set a specific emulator/device because more than one Android device is connected")
        configured_device = devices[0]

    capabilities = {
        "platformName": "Android",
        "appium:automationName": "UiAutomator2",
        "appium:deviceName": configured_device,
        "appium:udid": configured_device,
        "appium:app": str(app_path),
        "appium:noReset": keep_app_state,
        "appium:autoGrantPermissions": bool(job.get("auto_grant_permissions", True)),
        "appium:newCommandTimeout": 180,
        "appium:androidInstallTimeout": 300_000,
        "appium:uiautomator2ServerInstallTimeout": 300_000,
        "appium:uiautomator2ServerLaunchTimeout": 120_000,
        "appium:adbExecTimeout": 120_000,
        "appium:appWaitDuration": 120_000,
        # An opening screen may hand over to the real first screen at once.
        "appium:appWaitActivity": "*",
    }
    if job.get("platform_version"):
        capabilities["appium:platformVersion"] = str(job["platform_version"])
    adb = _adb_executable()
    refuse_older_build(
        installed_version_code(adb, configured_device, str(job.get("app_package") or "")), job.get("app_version_code"),
    )
    options = UiAutomator2Options().load_capabilities(capabilities)
    driver = webdriver.Remote(appium_url, options=options)
    results: list[dict[str, Any]] = []
    try:
        driver.implicitly_wait(5)
        time.sleep(2)
        source = driver.page_source or ""
        _validate_startup_ui(source)
        capture_startup = not any(case.get("uses_fixture") for case in cases)
        screenshot = driver.get_screenshot_as_png() if capture_startup else b""
        if len(screenshot) > MAX_SCREENSHOT_BYTES:
            raise RuntimeError("Startup screenshot exceeds the 5MB evidence cap")
        page_source = source.encode("utf-8")[:MAX_SOURCE_BYTES] if capture_startup else b""
        app_package = driver.current_package
        app_activity = driver.current_activity
        target_package = driver.capabilities.get("appPackage") or driver.capabilities.get("appium:appPackage")
        device_lost = False
        for index, case in enumerate(cases):
            started = time.monotonic()
            if device_lost:
                results.append({
                    "result_id": case["result_id"], "status": "blocked", "duration_ms": 0,
                    "error_message": "Not run: the Android device disconnected during an earlier test.",
                    "business_reference": None,
                })
                continue
            outcome, error = "passed", None
            reference = None
            current_action = "start case"
            try:
                if stop is not None and stop.is_set():
                    raise RuntimeError("Execution lease was revoked or lost; no further device actions are allowed")
                authored = case.get("authored_steps")
                if authored and index and not keep_app_state:
                    current_action = "relaunch app"
                    if not target_package:
                        raise ValueError("Appium did not identify the APK package needed to start this case independently.")
                    driver.terminate_app(target_package)
                    _clear_app_data(driver, target_package, bool(job.get("auto_grant_permissions", True)))
                    if stop is not None and stop.is_set():
                        raise RuntimeError("Execution lease was revoked or lost; no further device actions are allowed")
                    driver.activate_app(target_package)
                    _validate_startup_ui(driver.page_source or "")
                    current_action = "start case"
                if case.get("ledger_identity") and driver.current_package != case["ledger_identity"]:
                    raise ValueError("The allowlisted UAT app is outside the active device surface.")
                if not authored and not case.get("steps"):
                    raise ValueError("This test has no executable steps; it has not been validated")
                for step in authored or []:
                    if stop is not None and stop.is_set():
                        raise RuntimeError("The execution lease ended.")
                    current_action = step["action"]
                    if current_action == "back":
                        driver.back()
                        continue
                    if current_action == "scroll":
                        size = driver.get_window_size()
                        driver.execute_script("mobile: scrollGesture", {
                            "left": size["width"] // 10, "top": size["height"] // 5,
                            "width": size["width"] * 8 // 10, "height": size["height"] * 3 // 5,
                            "direction": "down", "percent": 0.75,
                        })
                        continue
                    if current_action == "assert_text":
                        WebDriverWait(driver, 10).until(
                            lambda session: _native_text_visible(session.page_source, step["value"]),
                            "The expected mobile UI text was absent.",
                        )
                        continue
                    try:
                        element = driver.find_element(_locator(step["strategy"]), step["locator"])
                    except NoSuchElementException:
                        if current_action == "capture_reference":
                            continue
                        raise
                    if current_action == "tap":
                        element.click()
                    elif current_action == "fill":
                        element.clear()
                        element.send_keys(step["value"])
                    elif current_action == "assert_visible":
                        if not element.is_displayed():
                            raise AssertionError("The expected mobile control was hidden.")
                    elif current_action == "capture_reference":
                        candidate = (element.text or "").strip() if element.is_displayed() else ""
                        if re.fullmatch(r"[A-Za-z0-9_.:-]{4,128}", candidate):
                            reference = candidate
                    else:
                        raise ValueError("Unknown authored mobile action.")
                legacy = [] if authored else compile_mobile_steps(case.get("steps") or [])
                for action, strategy, value in legacy:
                    if stop is not None and stop.is_set():
                        raise RuntimeError("Execution lease was revoked or lost; no further device actions are allowed")
                    if action == "back":
                        driver.back()
                    elif action == "tap":
                        driver.find_element(_locator(strategy), value or "").click()
                    elif action == "fill":
                        locator, text_value = (value or "").split(" :: ", 1)
                        element = driver.find_element(_locator(strategy), locator)
                        element.clear()
                        element.send_keys(text_value)
                    elif action == "assert-text":
                        if (value or "").casefold() not in (driver.page_source or "").casefold():
                            raise AssertionError(f"Expected UI text {value!r} was not visible")
                    elif action == "assert-visible":
                        if not driver.find_element(_locator(strategy), value or "").is_displayed():
                            raise AssertionError("The expected UI control exists but is not visible")
            except ValueError as exc:
                outcome, error = "blocked", _case_error(exc, case.get("steps") or [])
            except Exception as exc:
                device_lost = _device_was_lost(exc)
                outcome, error = ("blocked", DEVICE_LOST_MESSAGE) if device_lost else ("failed",
                    f"Authored mobile action {current_action} failed with {type(exc).__name__}."
                    if case.get("uses_fixture") else _case_error(exc, case.get("steps") or [])
                )
                if device_lost:
                    LOG.error("The Android device disconnected; the remaining tests were not run")
            results.append({
                "result_id": case["result_id"],
                "status": outcome,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "error_message": error,
                "business_reference": reference,
            })
        return {
            "results": results,
            "current_package": app_package,
            "current_activity": app_activity,
            # The build that was really tested, whichever one was selected.
            "app_version_code": installed_version_code(adb, configured_device, str(target_package or app_package or "")),
            "device_name": configured_device,
            "platform_version": driver.capabilities.get("platformVersion") or driver.capabilities.get("appium:platformVersion"),
            "screenshot_base64": base64.b64encode(screenshot).decode("ascii") if screenshot else None,
            "page_source_base64": base64.b64encode(page_source).decode("ascii") if page_source else None,
        }
    finally:
        try:
            driver.quit()
        except Exception:
            LOG.debug("Appium session cleanup failed", exc_info=True)


def _heartbeat_loop(credentials: dict[str, str], run_id: str, lease: str, stop: threading.Event) -> None:
    endpoint = f"{credentials['api_url']}/local-runners/{credentials['runner_id']}/jobs/{run_id}/heartbeat"
    with _http_client() as client:
        while not stop.wait(LEASE_HEARTBEAT_SECONDS):
            try:
                response = client.post(endpoint, headers=_headers(credentials, lease))
                if response.status_code in {401, 409}:
                    LOG.error("Runner authorization or execution lease is no longer valid; stopping this job")
                    stop.set()
                    return
                response.raise_for_status()
            except Exception as exc:
                LOG.warning("Could not renew execution lease; will retry next heartbeat (%s)", type(exc).__name__)


def _post_report(client: httpx.Client, endpoint: str, headers: dict[str, str], report: dict[str, Any]) -> httpx.Response | None:
    """Deliver finished results through a short outage without running the tests again."""
    import httpx

    sent_before = False
    for delay in REPORT_RETRY_DELAYS:
        try:
            response = client.post(endpoint, headers=headers, json=report, timeout=60)
        except httpx.TransportError as exc:
            if isinstance(exc, (httpx.WriteError, httpx.WriteTimeout)) and report.get("screenshot_base64"):
                LOG.warning("The connection could not carry the screenshot; sending the results without it")
                report = {**report, "screenshot_base64": None}
            if delay is None:
                raise
        else:
            if response.status_code == 409 and sent_before:
                # The first delivery ended this lease although its reply was lost.
                LOG.info("QTXpert already recorded this run")
                return None
            if response.status_code == 413 and report.get("screenshot_base64"):
                report = {**report, "screenshot_base64": None}
            elif response.status_code not in RETRY_STATUSES or delay is None:
                response.raise_for_status()
                return response
        sent_before = True
        if delay is not None:
            time.sleep(delay)
    raise RuntimeError("QTXpert did not accept the run report")


def _execute_claimed_job(client: httpx.Client, credentials: dict[str, str], job: dict[str, Any]) -> None:
    run_id = str(job["run_id"])
    lease = str(job["lease_token"])
    stop_heartbeat = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat_loop,
        args=(credentials, run_id, lease, stop_heartbeat),
        daemon=True,
    )
    heartbeat.start()
    try:
        with tempfile.TemporaryDirectory(prefix="qtxpert-local-runner-", ignore_cleanup_errors=True) as temp_dir:
            app_path = Path(temp_dir) / Path(str(job.get("app_filename") or "application.apk")).name
            _download_artifact(client, credentials, job, lease, app_path)
            if stop_heartbeat.is_set():
                raise RuntimeError("Execution lease is no longer valid")
            report = execute_android_job(app_path, job, credentials.get("appium_url", DEFAULT_APPIUM_URL), stop_heartbeat)
            endpoint = f"{credentials['api_url']}/local-runners/{credentials['runner_id']}/jobs/{run_id}/complete"
            response = _post_report(client, endpoint, _headers(credentials, lease), report)
            if response is None:
                return
            outcome = response.json()
            LOG.info(
                "Run %s completed: passed=%s failed=%s blocked=%s",
                run_id, outcome.get("passed", 0), outcome.get("failed", 0), outcome.get("blocked", 0),
            )
    except Exception as exc:
        message = f"Local runner could not complete the Android job ({type(exc).__name__}): {str(exc)[:1200]}"
        # HTTP/Appium exceptions can contain request bodies. Never write their
        # full traceback to a persistent log, where test credentials may leak.
        LOG.error("Run %s failed (%s)", run_id, type(exc).__name__)
        endpoint = f"{credentials['api_url']}/local-runners/{credentials['runner_id']}/jobs/{run_id}/fail"
        try:
            _post_report(client, endpoint, _headers(credentials, lease), {"message": message})
        except Exception as report_exc:
            LOG.error("Could not report the runner failure to QTXpert (%s)", type(report_exc).__name__)
    finally:
        stop_heartbeat.set()
        heartbeat.join(timeout=2)


@contextmanager
def _android_stack_slot(appium_url: str):
    """Keep project runners from using the same local Appium server at once."""
    if os.name != "nt":
        yield True
        return

    import msvcrt

    endpoint = urlparse(appium_url)
    host = "loopback" if endpoint.hostname in {"localhost", "127.0.0.1", "::1"} else endpoint.hostname
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    key = hashlib.sha256(f"{host}:{port}".encode()).hexdigest()[:16]
    path = Path(tempfile.gettempdir()) / f"qtxpert-appium-{key}.lock"
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno != errno.EACCES:
                raise
            yield False
            return
        try:
            yield True
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def run_agent(*, once: bool = False, poll_seconds: int = 5, autopilot_apk: Path | None = None) -> int:
    import httpx

    credentials = load_credentials()
    appium_url = credentials.get("appium_url", DEFAULT_APPIUM_URL)
    stack = inspect_local_stack(appium_url)
    if not stack["ready"] and (once or not (stack["appium_python"] and stack["adb"])):
        LOG.error("Local Android setup is not ready: %s", json.dumps(stack))
        return 2
    runner_url = f"{credentials['api_url']}/local-runners/{credentials['runner_id']}"
    prepare_apk = partial(_prepare_autopilot_apk, local_apk=autopilot_apk)
    worker_id = str(uuid4())
    headers = {**_headers(credentials), "X-QTXpert-Worker": worker_id}
    refresh_devices_at = time.monotonic() + 15
    next_heartbeat_at = 0.0
    next_appium_start_at = 0.0
    stop = threading.Event()
    with _http_client() as client:
        try:
            while not stop.is_set():
                try:
                    now = time.monotonic()
                    if now >= refresh_devices_at:
                        stack = inspect_local_stack(appium_url)
                        refresh_devices_at = now + 15
                    if not stack["appium_server"] and os.environ.get(APPIUM_COMMAND_ENV) and now >= next_appium_start_at:
                        LOG.info("Starting Appium")
                        _start_appium()
                        next_appium_start_at = now + APPIUM_RESTART_SECONDS
                    # A separate heartbeat keeps an idle project visible while
                    # another pairing has an active session on the same phone.
                    if now >= next_heartbeat_at:
                        client.post(f"{runner_url}/heartbeat", headers=_headers(credentials)).raise_for_status()
                        if not next_heartbeat_at:
                            LOG.info("Runner online; device(s): %s", ", ".join(stack["devices"]))
                        next_heartbeat_at = now + LEASE_HEARTBEAT_SECONDS
                    with _android_stack_slot(appium_url) as available:
                        if available:
                            discovery = client.post(f"{runner_url}/autopilot/claim", headers=headers, json={
                                "worker_id": worker_id, "devices": stack["devices"] if stack["ready"] else [],
                            })
                            if discovery.status_code == 200:
                                if __package__:
                                    from .autopilot_android import run_session
                                else:
                                    from autopilot_android import run_session

                                try:
                                    run_session(
                                        client, f"{runner_url}/autopilot", headers, discovery.json(), appium_url,
                                        lambda: inspect_local_stack(appium_url)["devices"], prepare_apk,
                                        adb=_adb_executable(),
                                    )
                                finally:
                                    # A new claimant must never re-enter a lease without its command journal.
                                    worker_id = str(uuid4())
                                    headers["X-QTXpert-Worker"] = worker_id
                                if once:
                                    return 0
                                refresh_devices_at = 0
                                continue
                            if discovery.status_code != 404:
                                discovery.raise_for_status()
                            if stack["ready"]:
                                response = client.post(f"{runner_url}/jobs/claim", headers=_headers(credentials))
                                response.raise_for_status()
                                if response.status_code != 204:
                                    job = response.json()
                                    LOG.info("Claimed run %s with %s cases", job.get("run_id"), len(job.get("cases", [])))
                                    _execute_claimed_job(client, credentials, job)
                    if once:
                        return 0
                    stop.wait(poll_seconds)
                except httpx.HTTPError as exc:
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401:
                        LOG.error("QTXpert no longer accepts this laptop. Press Connect local phone in QTXpert to connect it again.")
                        if once:
                            return 4
                        stop.wait(REJECTED_RETRY_SECONDS)
                        # Connecting the laptop again saves a new identity.
                        credentials = load_credentials()
                        runner_url = f"{credentials['api_url']}/local-runners/{credentials['runner_id']}"
                        headers.update(_headers(credentials))
                        continue
                    LOG.warning("QTXpert connection unavailable (%s); retrying", type(exc).__name__)
                    if once:
                        return 3
                    stop.wait(max(5, poll_seconds))
        except KeyboardInterrupt:
            LOG.info("Stopping local runner gracefully")
            stop.set()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="QTXpert Windows Android runner (outbound HTTPS only)")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--device-serial", help="Use only this ADB device")
    parser.add_argument("--profile", help="Saved identity to use, so one laptop can serve several QTXpert sites")
    subparsers = parser.add_subparsers(dest="command", required=True)
    pair_parser = subparsers.add_parser("pair", help="Connect this Windows laptop with a one-time QTXpert code")
    pair_parser.add_argument("--api-url", required=True, help="QTXpert API origin or /api/v1 URL")
    pair_parser.add_argument("--token", default=os.environ.get(ENROLLMENT_CODE_ENV),
                             help=f"One-time code created in QTXpert. {ENROLLMENT_CODE_ENV} keeps it out of the process list")
    pair_parser.add_argument("--name", default=platform.node() or "Windows laptop")
    pair_parser.add_argument("--appium-url", default=DEFAULT_APPIUM_URL)
    pair_parser.add_argument("--replace", action="store_true", help="Replace the connection saved on this laptop")
    subparsers.add_parser("doctor", help="Check local Appium, Python client, and ADB device state")
    run_parser = subparsers.add_parser("run", help="Poll QTXpert and execute queued Android runs")
    run_parser.add_argument("--once", action="store_true", help="Claim at most one run and exit")
    run_parser.add_argument("--poll-seconds", type=int, default=5, choices=range(2, 31))
    run_parser.add_argument(
        "--autopilot-apk",
        type=Path,
        help="Use this local APK when its SHA-256 matches the selected Autopilot Repository build",
    )
    args = parser.parse_args()
    if args.device_serial:
        os.environ[ANDROID_SERIAL_ENV] = args.device_serial
    if args.profile:
        os.environ[RUNNER_PROFILE_ENV] = args.profile
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        if args.command == "doctor":
            result = inspect_local_stack()
            print(json.dumps(result, indent=2))
            return 0 if result["ready"] else 2
        if args.command == "pair":
            if not args.token:
                raise RuntimeError("The one-time code from QTXpert is missing")
            saved = pair(args.api_url, args.token, args.name, args.appium_url, replace=args.replace)
            LOG.info("Pairing complete. Runner token is DPAPI-protected for this Windows user at %s", saved)
            return 0
        return run_agent(once=args.once, poll_seconds=args.poll_seconds, autopilot_apk=args.autopilot_apk)
    except Exception as exc:
        LOG.error("%s", str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
