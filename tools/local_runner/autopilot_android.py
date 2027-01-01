"""Execute the Autopilot crawler's bounded native UI protocol on loopback."""
from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlparse

import httpx


ID = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+")
ACTIVITY = re.compile(r"\.?[A-Za-z_$][A-Za-z0-9_.$]{0,499}")
RELAY_RETRY_DELAYS = (0, 0.5, 1, 2, 4)
RELAY_RETRY_STATUSES = {429, 500, 502, 503, 504}
BASE_APK_PATH = re.compile(r"package:(/data/app/(?:[A-Za-z0-9_~+=@-][A-Za-z0-9_~+=@.-]*/)+base\.apk)")
NATIVE_COMMANDS = {
    "getPageSource": ("GET", "/source"),
    "screenshot": ("GET", "/screenshot"),
    "getWindowRect": ("GET", "/window/rect"),
    "findElement": ("POST", "/element"),
    "findElements": ("POST", "/elements"),
    "clickElement": ("POST", "/element/{id}/click"),
    "clear": ("POST", "/element/{id}/clear"),
    "clearElement": ("POST", "/element/{id}/clear"),
    "sendKeysToElement": ("POST", "/element/{id}/value"),
    "getElementText": ("GET", "/element/{id}/text"),
    "getElementRect": ("GET", "/element/{id}/rect"),
    "getElementAttribute": ("GET", "/element/{id}/attribute/{name}"),
    "isElementDisplayed": ("GET", "/element/{id}/displayed"),
    "isElementEnabled": ("GET", "/element/{id}/enabled"),
    "goBack": ("POST", "/back"),
    "actions": ("POST", "/actions"),
    "clearActionState": ("DELETE", "/actions"),
    "w3cExecuteScript": ("POST", "/execute/sync"),
    "quit": ("DELETE", ""),
}
MOBILE_UI_CALLS = {
    "getCurrentPackage", "getCurrentActivity", "getAppiumSessionCapabilities",
    "hideKeyboard", "isKeyboardShown", "scrollGesture", "swipeGesture",
    "swipe", "clickGesture", "type", "replaceElementValue", "backgroundApp",
}
PACKAGE_CALLS = {"activateApp", "terminateApp", "queryAppState", "isAppInstalled", "clearApp", "changePermissions"}


def _mobile_command(body: dict, package: str) -> None:
    script = body.get("script")
    args = body.get("args") or []
    if not isinstance(script, str) or not script.startswith("mobile: "):
        raise ValueError("Only native Android UI actions are supported.")
    name = script.removeprefix("mobile: ")
    if not isinstance(args, list) or len(args) > 1 or (args and not isinstance(args[0], dict)):
        raise ValueError("Invalid native Android UI arguments.")
    arguments = args[0] if args else {}
    if name in MOBILE_UI_CALLS:
        return
    if name == "pressKey" and arguments.get("keycode") in {3, 4, 66, 61, 62, 67, 111}:
        return
    if name in PACKAGE_CALLS:
        identifiers = [arguments.get(key) for key in ("appId", "appPackage", "bundleId") if key in arguments]
        if identifiers and all(identifier == package for identifier in identifiers):
            if name != "changePermissions" or (
                arguments.get("action") == "revoke" and arguments.get("target") == "pm"
                and arguments.get("permissions") == "all"
            ):
                return
    raise ValueError("This native action falls outside the selected Android application.")


class RunnerNotReady(RuntimeError):
    """A session could not start. The message is shown to the person in QTXpert."""


def installed_version_code(adb: str, device: str, package: str) -> int | None:
    """The build number on the phone, or None when the app is missing or cannot be read."""
    if not PACKAGE.fullmatch(package or "") or not ID.fullmatch(device or ""):
        return None
    command = [adb, "-s", device, "shell", "dumpsys", "package", package]
    try:
        output = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    # A preinstalled app is also listed under hidden packages. The first entry is the active one.
    found = re.search(rf"Package \[{re.escape(package)}\].*?\bversionCode=(\d+)", output, re.S)
    return int(found[1]) if found else None


def refuse_older_build(installed: int | None, selected) -> None:
    if installed is not None and str(selected or "").isdecimal() and installed > int(selected):
        raise RunnerNotReady(
            f"The phone has a newer build ({installed}) than the one selected ({selected}). Installing the older "
            "build would remove the newer one and its app data. Select the newer build in QTXpert, or uninstall "
            "the app from the phone first, then run again."
        )


def _prepare_session(client, url, headers, session, ready_devices, prepare_apk, version_code=None) -> None:
    for delay in (2, 4, None):
        if session.device in ready_devices():
            break
        if delay is None:
            raise RunnerNotReady(
                "The phone is not reachable from the laptop. Reconnect it, unlock it and allow USB debugging, then run again."
            )
        time.sleep(delay)
    refuse_older_build(session.installed_version_code(), version_code)
    try:
        prepare_apk(client, url, headers, session.apk, session.digest)
    except (httpx.HTTPError, OSError, RuntimeError) as exc:
        logging.getLogger(__name__).warning("The application could not be downloaded (%s).", type(exc).__name__)
        raise RunnerNotReady(
            "The laptop could not download the app from QTXpert. Check its internet connection and free disk space, then run again."
        ) from exc


def _interruption(exc: Exception, command: str) -> str:
    """Name what stopped the command, without passing on provider or file details."""
    if isinstance(exc, RunnerNotReady):
        return str(exc)
    if isinstance(exc, httpx.ConnectError):
        return "Appium is not running on the laptop. Start the local runner again, then retry."
    if isinstance(exc, httpx.TimeoutException) and command == "newSession":
        return (
            "The phone did not install or open the app in time. "
            "Unlock it, accept any installation prompt on its screen, then run again."
        )
    if isinstance(exc, httpx.TimeoutException):
        return "The phone stopped responding during the run. Unlock it and check the cable, then run again."
    return "The connection between the laptop and the phone was interrupted. Check the cable, then run again."


class AndroidSession:
    def __init__(self, appium: httpx.Client, manifest: dict, apk: Path, adb: str):
        self.appium = appium
        self.device = manifest["device_name"]
        self.package = manifest["package_name"]
        self.digest = manifest["app_sha256"]
        self.apk = apk
        self.adb = adb
        self.session_id: str | None = None
        if not PACKAGE.fullmatch(self.package) or not ID.fullmatch(self.device):
            raise ValueError("The APK package or selected device is invalid.")

    def installed_version_code(self) -> int | None:
        return installed_version_code(self.adb, self.device, self.package)

    def _has_selected_apk(self) -> bool:
        """Only skip installation when the standalone installed APK matches the repository bytes."""
        shell = [self.adb, "-s", self.device, "shell"]
        opts = {"capture_output": True, "text": True, "check": True, "timeout": 8}
        try:
            paths = subprocess.run([*shell, "pm", "path", self.package], **opts).stdout.strip()
            base = BASE_APK_PATH.fullmatch(paths)
            if not base:
                return False
            digest = subprocess.run([*shell, "sha256sum", base[1]], **opts).stdout.split(maxsplit=1)
            return bool(digest and digest[0].lower() == self.digest.lower())
        except (OSError, subprocess.SubprocessError):
            return False

    def _replacement_launcher(self, activity: str) -> str | None:
        """Resolve an enabled launcher for the verified APK after an invalid activity."""
        if not self._has_selected_apk():
            return None
        resolver = [self.adb, "-s", self.device, "shell", "cmd", "package", "resolve-activity", "--brief"]
        opts = {"capture_output": True, "text": True, "check": True, "timeout": 8}
        prefix = f"{self.package}/"
        try:
            explicit = subprocess.run([*resolver, "-n", prefix + activity], **opts).stdout.splitlines()
            if any(line.strip().startswith(prefix) for line in explicit):
                return None
            resolved = subprocess.run([
                *resolver, "-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER", self.package,
            ], **opts).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            return None
        for line in resolved:
            package, _, launcher = line.strip().partition("/")
            if package == self.package and ACTIVITY.fullmatch(launcher):
                return launcher
        return None

    def _call(self, method: str, path: str, body: dict | None = None, *, timeout: int = 60) -> dict:
        response = self.appium.request(method, path.lstrip("/"), json=body, timeout=timeout)
        data = response.json()
        if not response.is_success:
            error = data.get("value") or {}
            if not isinstance(error, dict):
                error = {}
            message = str(error.get("message") or "").casefold()
            if error.get("error") == "invalid session id" or any(fragment in message for fragment in (
                "device offline", "no devices/emulators found", "device not found", "socket hang up",
                "instrumentation process is not running",
            )):
                return {"interrupted": "The Android device or its Appium session disconnected."}
            # Provider diagnostics can contain typed text or local paths.
            return {"status": error.get("error") or "unknown error", "value": {
                "message": f"Appium returned {error.get('error') or 'an error'} for a native UI command."
            }}
        return data

    def _foreground_activity(self, sid: str) -> str | None:
        path = f"/session/{sid}/execute/sync"
        try:
            package = self._call("POST", path, {"script": "mobile: getCurrentPackage", "args": []}, timeout=8).get("value")
            if package != self.package:
                return None
            current = self._call("POST", path, {"script": "mobile: getCurrentActivity", "args": []}, timeout=8).get("value")
        except (httpx.HTTPError, ValueError):
            return None
        return current if isinstance(current, str) and ACTIVITY.fullmatch(current) else None

    def _start(self, params: dict) -> dict:
        if self.session_id:
            raise ValueError("Finish the current Appium session before opening another.")
        requested = params.get("capabilities", {}).get("alwaysMatch", {})
        no_reset = requested.get("appium:noReset") is True
        full_reset = requested.get("appium:fullReset") is True
        grant_permissions = requested.get("appium:autoGrantPermissions") is True
        reuse_installed = no_reset and not full_reset and not grant_permissions and self._has_selected_apk()
        options = {
            "platformName": "Android",
            "appium:automationName": "UiAutomator2",
            "appium:deviceName": self.device,
            "appium:udid": self.device,
            "appium:appPackage": self.package,
            "appium:noReset": no_reset,
            "appium:fullReset": full_reset,
            "appium:autoGrantPermissions": grant_permissions,
            "appium:newCommandTimeout": 240,
            "appium:androidInstallTimeout": 180_000,
            "appium:uiautomator2ServerInstallTimeout": 180_000,
            "appium:uiautomator2ServerLaunchTimeout": 100_000,
            "appium:adbExecTimeout": 60_000,
            "appium:appWaitDuration": 60_000,
            "appium:forceAppLaunch": not reuse_installed,
            "appium:enforceAppInstall": not reuse_installed,
            "appium:dontStopAppOnReset": reuse_installed or requested.get("appium:dontStopAppOnReset") is True,
        }
        if reuse_installed:
            logging.getLogger(__name__).info("Resuming with the verified installed Android APK.")
        else:
            options["appium:app"] = str(self.apk)
        activity = requested.get("appium:appActivity")
        if isinstance(activity, str) and ACTIVITY.fullmatch(activity):
            options["appium:appActivity"] = activity
        launcher = None
        result = self._call("POST", "/session", {"capabilities": {"alwaysMatch": options, "firstMatch": [{}]}}, timeout=330)
        if options.get("appium:appActivity") and result.get("status") in {"unknown error", "session not created"}:
            launcher = self._replacement_launcher(options["appium:appActivity"])
            if launcher:
                logging.getLogger(__name__).info("Retrying the verified APK with its enabled Android launcher.")
                corrected = {**options, "appium:appActivity": launcher}
                result = self._call(
                    "POST", "/session", {"capabilities": {"alwaysMatch": corrected, "firstMatch": [{}]}}, timeout=330,
                )
        value = result.get("value", {})
        if not result.get("status") and not result.get("interrupted"):
            sid = value.get("sessionId")
            if not isinstance(sid, str) or not ID.fullmatch(sid):
                raise ValueError("Appium did not return a valid native session ID.")
            self.session_id = sid
            capabilities = value.get("capabilities") or {}
            reported = {
                name: capabilities[name] for name in (
                    "platformName", "appium:platformVersion", "appium:appPackage", "appium:appActivity",
                    "appium:deviceName", "appium:udid", "appium:automationName",
                ) if name in capabilities
            }
            # The launcher alias describes how Android started the app.
            # Report the actual foreground activity after recovery.
            current = self._foreground_activity(sid) if launcher else None
            if current:
                reported.pop("appium:appActivity", None)
                reported["currentActivity"] = current
            value["capabilities"] = reported
        return result

    def execute(self, name: str, params: dict) -> dict:
        if name == "newSession":
            return self._start(params)
        if self.session_id is None or params.get("sessionId") != self.session_id:
            return {"interrupted": "The native Android session is no longer active."}
        command = NATIVE_COMMANDS.get(name)
        if command is None:
            raise ValueError("This command is outside the Android UI protocol.")
        method, route = command
        body = {key: value for key, value in params.items() if key != "sessionId"}
        for key in ("id", "name"):
            if "{" + key + "}" in route:
                value = body.pop(key, "")
                if not isinstance(value, str) or not ID.fullmatch(value):
                    raise ValueError("Invalid native element identifier.")
                route = route.replace("{" + key + "}", value)
        if name == "w3cExecuteScript":
            _mobile_command(body, self.package)
        result = self._call(method, f"/session/{self.session_id}{route}", body if method == "POST" else None)
        if name == "quit" and not result.get("status"):
            self.session_id = None
        return result

    def close(self) -> None:
        if self.session_id:
            try:
                self._call("DELETE", f"/session/{self.session_id}", timeout=8)
            except (ValueError, httpx.HTTPError):
                pass


def _post_relay(client, url, headers, *, body=None, retry_write_errors=True) -> httpx.Response:
    for attempt, delay in enumerate(RELAY_RETRY_DELAYS, start=1):
        if delay:
            time.sleep(delay)
        final_attempt = attempt == len(RELAY_RETRY_DELAYS)
        try:
            response = client.post(url, headers=headers, json=body)
        except httpx.TransportError as exc:
            if final_attempt or (
                not retry_write_errors and isinstance(exc, (httpx.WriteError, httpx.WriteTimeout))
            ):
                raise
            continue
        if final_attempt or response.status_code not in RELAY_RETRY_STATUSES:
            return response
    raise AssertionError("No Android relay attempt was made.")


NEXT_POLL_SECONDS = (0.1, 0.1, 0.2, 0.35)


def run_session(client, base_url, headers, manifest, appium_url, ready_devices, prepare_apk, *, adb: str) -> None:
    parsed = urlparse(appium_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"} or parsed.username:
        raise ValueError("The paired runner requires a loopback-only Appium endpoint.")
    session_url = f"{base_url}/{manifest['session_id']}"
    headers = {**headers, "X-QTXpert-Command-Recovery": "1"}
    last_answer = None
    idle_polls = 0
    with tempfile.TemporaryDirectory(prefix="qtxpert-autopilot-", ignore_cleanup_errors=True) as directory, httpx.Client(
        base_url=appium_url.rstrip("/") + "/", trust_env=False,
    ) as local_appium:
        apk = Path(directory) / "application.apk"
        session = AndroidSession(local_appium, manifest, apk, adb)
        try:
            while True:
                response = _post_relay(client, f"{session_url}/next", headers)
                if response.status_code in {401, 409}:
                    return
                if response.status_code == 204:
                    # The next command usually follows an answer at once; wait longer only when idle.
                    time.sleep(NEXT_POLL_SECONDS[min(idle_polls, len(NEXT_POLL_SECONDS) - 1)])
                    idle_polls += 1
                    continue
                idle_polls = 0
                response.raise_for_status()
                command = response.json()
                command_id = command["command_id"]
                if last_answer is None or last_answer["command_id"] != command_id:
                    try:
                        if command["name"] == "newSession" and not apk.is_file():
                            _prepare_session(
                                client, f"{session_url}/artifact", headers, session, ready_devices, prepare_apk,
                                command["params"].get("app_version_code"),
                            )
                        result = session.execute(command["name"], command["params"])
                        if len(json.dumps(result)) > 7_900_000:
                            raise ValueError("Appium evidence exceeded the command size limit.")
                    except (httpx.HTTPError, OSError, RuntimeError) as exc:
                        if command["name"] == "newSession" and not session.session_id:
                            # Windows keeps the file locked while an installation prompt is still open.
                            with suppress(OSError):
                                apk.unlink(missing_ok=True)
                        reason = _interruption(exc, command["name"])
                        logging.getLogger(__name__).warning("%s (%s)", reason, type(exc).__name__)
                        result = {"interrupted": reason}
                    except ValueError as exc:
                        result = {"status": "invalid argument", "value": {"message": str(exc)[:200]}}
                    last_answer = {"command_id": command_id, "response_json": json.dumps(result)}

                answering_screenshot = command["name"] == "screenshot"
                try:
                    answer = _post_relay(
                        client, f"{session_url}/answer", headers, body=last_answer,
                        retry_write_errors=not answering_screenshot,
                    )
                except (httpx.WriteError, httpx.WriteTimeout):
                    if not answering_screenshot:
                        raise
                    answer = None
                if answering_screenshot and (answer is None or answer.status_code == 413):
                    # A missing image should not abandon the device session.
                    # Save the small reply under the same ID so redelivery
                    # does not capture another image or repeat a device action.
                    logging.getLogger(__name__).warning("Retrying the screenshot reply without the image.")
                    last_answer = {"command_id": command_id, "response_json": json.dumps({
                        "status": "unknown error",
                        "value": {"message": "The runner could not upload the screenshot."},
                    })}
                    answer = _post_relay(client, f"{session_url}/answer", headers, body=last_answer)
                if answer.status_code == 401:
                    return
                if answer.status_code != 409:
                    answer.raise_for_status()
                # A 409 after a retry can mean the server already took the
                # answer and queued the next command. /next checks the lease.
        finally:
            session.close()
