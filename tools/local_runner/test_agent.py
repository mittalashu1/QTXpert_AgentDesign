"""Fast standard-library tests for the local runner's fail-closed boundaries."""
import hashlib
import json
import os
import unittest
from pathlib import Path
import tempfile
import threading
from unittest.mock import MagicMock, call, patch

import httpx

from agent import compile_mobile_steps, normalize_api_url, inspect_local_stack, _download_artifact, execute_android_job, _case_error, _post_report, _prepare_autopilot_apk, _validate_startup_ui, credential_path, pair, load_credentials, run_agent, save_credentials
from autopilot_android import AndroidSession, run_session


class LocalRunnerProtocolTests(unittest.TestCase):
    def test_each_profile_keeps_its_own_identity(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"LOCALAPPDATA": folder}):
            os.environ.pop("QTXPERT_RUNNER_PROFILE", None)
            self.assertEqual(credential_path().name, "local-runner.dpapi")
            os.environ["QTXPERT_RUNNER_PROFILE"] = "Bank"
            self.assertEqual(credential_path().name, "local-runner-bank.dpapi")
            for unsafe in ("../other", "a b", "x" * 41):
                os.environ["QTXPERT_RUNNER_PROFILE"] = unsafe
                with self.assertRaises(ValueError):
                    credential_path()

    def test_pairing_never_silently_replaces_another_connection(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"LOCALAPPDATA": folder}), \
                patch("agent.inspect_local_stack", return_value={"ready": False}) as stack:
            os.environ.pop("QTXPERT_RUNNER_PROFILE", None)
            path = credential_path()
            path.parent.mkdir(parents=True)
            path.write_bytes(b"first project")
            with self.assertRaisesRegex(RuntimeError, "--replace"):
                pair("https://design.example", "token", "name", "http://127.0.0.1:4723")
            stack.assert_not_called()
            self.assertEqual(path.read_bytes(), b"first project")

    def test_connecting_without_a_phone_replaces_every_pairing_with_that_site(self):
        sent = []

        def answer(request):
            sent.append(json.loads(request.content))
            return httpx.Response(201, json={"runner_id": "new", "runner_token": "new-token"})

        def identity(site, name):
            return {"api_url": f"https://{site}/api/v1", "runner_id": name, "runner_token": f"{name}-token"}

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"LOCALAPPDATA": folder}), \
                patch("agent._windows_protect", side_effect=lambda data, decrypt: data), \
                patch("agent.inspect_local_stack", return_value={"ready": False, "devices": []}), \
                patch("agent._http_client", side_effect=lambda: httpx.Client(transport=httpx.MockTransport(answer))):
            for profile, saved in (("bank", identity("design.example", "bank")), ("copy", identity("other.example", "copy")),
                                   ("", identity("design.example", "first"))):
                os.environ["QTXPERT_RUNNER_PROFILE"] = profile
                save_credentials(saved)
            pair("https://design.example", "token", "name", "http://127.0.0.1:4723", replace=True)
            self.assertEqual(load_credentials()["runner_id"], "new")
            os.environ["QTXPERT_RUNNER_PROFILE"] = "bank"
            self.assertFalse(credential_path().exists())
            os.environ["QTXPERT_RUNNER_PROFILE"] = "copy"
            self.assertEqual(load_credentials()["runner_id"], "copy")
        self.assertEqual(sent[0]["device_names"], [])
        self.assertEqual(sorted(item["runner_id"] for item in sent[0]["replaces"]), ["bank", "first"])

    def test_running_agent_restarts_appium_and_follows_a_new_connection(self):
        seen = []

        def answer(request):
            seen.append((request.url.path.split("/")[4], request.headers["authorization"]))
            if "/old/" in request.url.path:
                return httpx.Response(401)
            if request.url.path.endswith("/autopilot/claim"):
                raise KeyboardInterrupt
            return httpx.Response(200, json={})

        identities = [{"api_url": "https://design.example/api/v1", "runner_id": name, "runner_token": name} for name in ("old", "new")]
        stack = {"ready": False, "appium_python": True, "adb": True, "appium_server": False, "devices": []}
        with patch.dict(os.environ, {"QTXPERT_APPIUM_COMMAND": '["node", "main.js"]'}), \
                patch("agent.load_credentials", side_effect=identities), patch("agent.REJECTED_RETRY_SECONDS", 0), \
                patch("agent.inspect_local_stack", return_value=stack), patch("agent.subprocess.Popen") as appium, \
                patch("agent._http_client", side_effect=lambda: httpx.Client(transport=httpx.MockTransport(answer))):
            self.assertEqual(run_agent(), 0)
        appium.assert_called_once()
        self.assertEqual(appium.call_args.args[0], ["node", "main.js"])
        self.assertEqual(seen, [("old", "Bearer old"), ("new", "Bearer new"), ("new", "Bearer new")])

    def test_adb_formats_detect_only_online_devices(self):
        output = ("List of devices attached\n"
                  "emulator-5554          device product:sdk model:Pixel\n"
                  "usb-device\tdevice product:test\n"
                  "offline-device\toffline\n"
                  "locked-device unauthorized\n")
        with patch("agent.subprocess.run") as adb, patch("httpx.get") as status, patch("agent.platform.system", return_value="Windows"):
            adb.side_effect = [MagicMock(stdout=output), MagicMock(stdout="1\n"), MagicMock(stdout="1\n")]
            status.return_value.is_success = True
            status.return_value.json.return_value = {"value": {"ready": True}}
            result = inspect_local_stack()
        self.assertEqual(result["devices"], ["emulator-5554", "usb-device"])

    def test_online_but_booting_device_is_not_ready(self):
        with patch("agent.subprocess.run") as adb, patch("httpx.get") as status, patch("agent.platform.system", return_value="Windows"):
            adb.side_effect = [MagicMock(stdout="List of devices attached\nemulator-5554 device\n"), MagicMock(stdout="\n")]
            status.return_value.is_success = True
            status.return_value.json.return_value = {"value": {"ready": True}}
            result = inspect_local_stack()
        self.assertEqual(result["online_devices"], ["emulator-5554"])
        self.assertEqual(result["devices"], [])
        self.assertEqual(result["boot_state"]["emulator-5554"], "booting")
        self.assertFalse(result["ready"])

    def test_device_boot_probe_timeout_is_not_ready(self):
        import subprocess
        with patch("agent.subprocess.run") as adb, patch("httpx.get") as status, patch("agent.platform.system", return_value="Windows"):
            adb.side_effect = [MagicMock(stdout="List of devices attached\nemulator-5554 device\n"), subprocess.TimeoutExpired("adb", 8)]
            status.return_value.is_success = True
            status.return_value.json.return_value = {"value": {"ready": True}}
            result = inspect_local_stack()
        self.assertEqual(result["boot_state"]["emulator-5554"], "unavailable")
        self.assertFalse(result["ready"])

    def test_artifact_download_keeps_one_api_prefix_and_checks_hash(self):
        import uuid
        runner_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
        route = f"/api/v1/local-runners/{runner_id}/jobs/{run_id}/artifact"
        content = b"test apk bytes"
        def handle(request):
            self.assertEqual(str(request.url), "https://design.example" + route)
            self.assertEqual(request.headers["x-qtxpert-lease"], "lease")
            return httpx.Response(200, content=content)
        credentials = {"runner_id": runner_id, "runner_token": "test-secret", "api_url": "https://design.example/api/v1"}
        with httpx.Client(transport=httpx.MockTransport(handle)) as client, tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "app.apk"
            job = {"artifact_path": route, "app_sha256": hashlib.sha256(content).hexdigest()}
            _download_artifact(client, credentials, job, "lease", path)
            self.assertEqual(path.read_bytes(), content)
            job["app_sha256"] = "0" * 64
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                _download_artifact(client, credentials, job, "lease", path)

    def test_local_autopilot_apk_must_match_the_selected_repository_build(self):
        content = b"selected build bytes"
        expected = hashlib.sha256(content).hexdigest()
        url = "https://design.example/api/v1/autopilot/artifact"
        download = MagicMock(return_value=httpx.Response(200, content=content))
        with httpx.Client(transport=httpx.MockTransport(download)) as client, tempfile.TemporaryDirectory() as temp:
            local_apk = Path(temp) / "provided.apk"
            destination = Path(temp) / "runner.apk"
            local_apk.write_bytes(content)
            _prepare_autopilot_apk(client, url, {}, destination, expected, local_apk=local_apk)
            self.assertEqual(destination.read_bytes(), content)
            download.assert_not_called()

            local_apk.write_bytes(b"older build")
            _prepare_autopilot_apk(client, url, {}, destination, expected, local_apk=local_apk)
            self.assertEqual(destination.read_bytes(), content)
            download.assert_called_once()

    def test_android_resume_reuses_only_the_repository_apk(self):
        digest = "a" * 64
        manifest = {"device_name": "usb-device", "package_name": "com.example.app", "app_sha256": digest}
        path = "/data/app/~~instance/com.example.app-instance/base.apk"
        for installed_digest, should_install in ((digest, False), ("b" * 64, True)):
            with self.subTest(should_install=should_install), patch(
                "autopilot_android.subprocess.run",
                side_effect=[MagicMock(stdout=f"package:{path}\n"), MagicMock(stdout=f"{installed_digest}  {path}\n")],
            ) as adb:
                session = AndroidSession(MagicMock(), manifest, Path("app.apk"), "adb")
                with patch.object(session, "_call", return_value={"value": {"sessionId": "binary-session"}}) as call:
                    session.execute("newSession", {"capabilities": {"alwaysMatch": {"appium:noReset": True}}})
                capabilities = call.call_args.args[2]["capabilities"]["alwaysMatch"]
                self.assertEqual("appium:app" in capabilities, should_install)
                self.assertEqual(capabilities["appium:enforceAppInstall"], should_install)
                self.assertEqual(capabilities["appium:forceAppLaunch"], should_install)
                self.assertEqual(adb.call_args.args[0], ["adb", "-s", "usb-device", "shell", "sha256sum", path])

    def test_android_session_recovers_from_a_disabled_launcher_for_the_verified_apk(self):
        manifest = {"device_name": "usb-device", "package_name": "com.example.app", "app_sha256": "a" * 64}
        failed = {"status": "unknown error"}
        started = {"value": {"sessionId": "binary-session", "capabilities": {
            "appium:appPackage": "com.example.app",
            "appium:appActivity": ".SplashActivity.Green",
        }}}
        disabled = "com.example.app.SplashActivity.Grey"
        session = AndroidSession(MagicMock(), manifest, Path("app.apk"), "adb")

        with (
            patch.object(session, "_has_selected_apk", return_value=True),
            patch.object(session, "_call", side_effect=[
                failed, started, {"value": "com.example.app"}, {"value": ".MainActivity"},
            ]) as appium_call,
            patch("autopilot_android.subprocess.run", side_effect=[
                MagicMock(stdout="No activity found\n"),
                MagicMock(stdout="priority=0 preferredOrder=0\ncom.example.app/.SplashActivity.Green\n"),
            ]) as adb,
        ):
            result = session.execute("newSession", {"capabilities": {"alwaysMatch": {"appium:appActivity": disabled}}})

        self.assertEqual(session.session_id, "binary-session")
        self.assertTrue(adb.call_args_list[0].args[0][-1].endswith("/" + disabled))
        submitted = [entry.args[2]["capabilities"]["alwaysMatch"] for entry in appium_call.call_args_list[:2]]
        self.assertEqual([entry["appium:appActivity"] for entry in submitted], [disabled, ".SplashActivity.Green"])
        self.assertTrue(all(entry["appium:appPackage"] == "com.example.app" for entry in submitted))
        self.assertEqual(result["value"]["capabilities"], {
            "appium:appPackage": "com.example.app", "currentActivity": ".MainActivity",
        })

    def test_lost_relay_responses_keep_the_session_and_never_repeat_a_device_action(self):
        first = {"command_id": "first", "name": "clickElement", "params": {"id": "continue"}}
        second = {"command_id": "second", "name": "getPageSource", "params": {}}
        issued = iter([None, first, first, second, False])
        acknowledged = []

        def relay(request):
            self.assertEqual(request.headers["X-QTXpert-Command-Recovery"], "1")
            if request.url.path.endswith("/next"):
                command = next(issued)
                if command is None:
                    raise httpx.ReadTimeout("The connection closed before delivery.", request=request)
                if not command:
                    return httpx.Response(409)
                return httpx.Response(200, json=command)
            body = json.loads(request.content)
            acknowledged.append(body)
            if len(acknowledged) == 1:
                return httpx.Response(409)
            if len(acknowledged) == 3:
                raise httpx.ConnectError("Could not send the answer.", request=request)
            return httpx.Response(204)

        manifest = {
            "session_id": "session", "device_name": "usb-device",
            "package_name": "com.example.app", "app_sha256": "a" * 64,
        }
        with httpx.Client(transport=httpx.MockTransport(relay)) as client, patch(
            "autopilot_android.AndroidSession",
        ) as native, patch("autopilot_android.time.sleep"):
            session = native.return_value
            session.execute.return_value = {"value": None}
            run_session(client, "https://design.example/autopilot", {}, manifest, "http://127.0.0.1:4723", None, None, adb="adb")
            self.assertEqual(session.execute.call_args_list, [
                call("clickElement", {"id": "continue"}), call("getPageSource", {}),
            ])
            session.close.assert_called_once()
        self.assertEqual([answer["command_id"] for answer in acknowledged], ["first", "first", "second", "second"])
        self.assertEqual(acknowledged[0], acknowledged[1])

    def test_screenshot_upload_failure_keeps_the_device_session(self):
        screenshot = {"command_id": "image", "name": "screenshot", "params": {}}
        source = {"command_id": "hierarchy", "name": "getPageSource", "params": {}}
        manifest = {
            "session_id": "session", "device_name": "usb-device",
            "package_name": "com.example.app", "app_sha256": "a" * 64,
        }

        for failure in ("write timeout", "payload too large"):
            with self.subTest(failure=failure):
                commands = iter([screenshot, screenshot, source, None])
                replies = []

                def relay(request):
                    if request.url.path.endswith("/next"):
                        command = next(commands)
                        return httpx.Response(200, json=command) if command else httpx.Response(409)
                    payload = json.loads(request.content)
                    reply = json.loads(payload["response_json"])
                    replies.append((payload["command_id"], reply))
                    if reply.get("value") == "screenshot bytes":
                        if failure == "write timeout":
                            raise httpx.WriteTimeout("Screenshot could not be sent.", request=request)
                        return httpx.Response(413)
                    return httpx.Response(409 if len(replies) == 2 else 204)

                with httpx.Client(transport=httpx.MockTransport(relay)) as client, patch(
                    "autopilot_android.AndroidSession",
                ) as native:
                    session = native.return_value
                    session.execute.side_effect = [{"value": "screenshot bytes"}, {"value": "<hierarchy />"}]
                    run_session(
                        client, "https://design.example/autopilot", {}, manifest,
                        "http://127.0.0.1:4723", None, None, adb="adb",
                    )
                    self.assertEqual(session.execute.call_args_list, [
                        call("screenshot", {}), call("getPageSource", {}),
                    ])
                self.assertEqual([command_id for command_id, _ in replies], ["image", "image", "image", "hierarchy"])
                self.assertEqual(replies[1], replies[2])
                self.assertEqual(replies[1][1]["status"], "unknown error")
                self.assertEqual(replies[-1][1], {"value": "<hierarchy />"})

    def test_android_runner_accepts_appium_clear_as_well_as_selenium_clear(self):
        manifest = {"device_name": "usb-device", "package_name": "com.example.app", "app_sha256": "a" * 64}
        session = AndroidSession(MagicMock(), manifest, Path("app.apk"), "adb")
        session.session_id = "test-session"
        with patch.object(session, "_call", return_value={"value": None}) as call:
            for command in ("clear", "clearElement"):
                session.execute(command, {"sessionId": "test-session", "id": "field-1"})
                call.assert_called_with("POST", "/session/test-session/element/field-1/clear", {})

    def test_api_url_requires_https_for_cloud(self):
        self.assertEqual(normalize_api_url("https://design.example"), "https://design.example/api/v1")
        self.assertEqual(normalize_api_url("http://127.0.0.1:8000"), "http://127.0.0.1:8000/api/v1")
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            normalize_api_url("http://design.example")
        for invalid in ("ftp://localhost", "https://user:secret@design.example", "https://design.example?token=secret", "https://design.example#secret"):
            with self.assertRaises(ValueError):
                normalize_api_url(invalid)

    def test_mobile_compiler_accepts_only_explicit_actions(self):
        actions = compile_mobile_steps([
            "launch app",
            "tap accessibility_id :: Sign in",
            "fill id :: username :: qa-user",
            "assert-text Home",
            "assert-visible xpath :: //android.widget.Button[@text='Continue']",
            "back",
        ])
        self.assertEqual([item[0] for item in actions], ["tap", "fill", "assert-text", "assert-visible", "back"])
        self.assertEqual(actions[0], ("tap", "accessibility_id", "Sign in"))
        self.assertEqual(actions[1], ("fill", "id", "username :: qa-user"))

    def test_unknown_prose_and_locator_strategies_are_blocked(self):
        with self.assertRaisesRegex(ValueError, "Unsupported mobile automation step"):
            compile_mobile_steps(["explore the investment page and choose something suitable"])
        with self.assertRaisesRegex(ValueError, "strategy"):
            compile_mobile_steps(["tap css :: .submit"])

    def test_empty_steps_and_hidden_control_are_not_passed(self):
        driver = MagicMock()
        driver.get_screenshot_as_png.return_value = b"png"
        driver.page_source = "<screen/>"
        driver.capabilities = {}
        driver.current_package = "com.example.app"
        driver.current_activity = ".MainActivity"
        driver.find_element.return_value.is_displayed.return_value = False
        job = {"target_kind": "android", "cases": [
            {"result_id": "empty", "steps": []},
            {"result_id": "hidden", "steps": ["assert-visible id :: target"]},
        ]}
        with patch("appium.webdriver.Remote", return_value=driver), patch("agent.inspect_local_stack", return_value={"devices": ["emulator-5554"]}), patch("agent.time.sleep"):
            report = execute_android_job(Path("app.apk"), job, "http://127.0.0.1:4723")
        self.assertEqual([item["status"] for item in report["results"]], ["blocked", "failed"])
        driver.quit.assert_called_once()

    def test_execution_never_replaces_a_newer_build_and_records_the_tested_one(self):
        driver = MagicMock()
        driver.get_screenshot_as_png.return_value = b"png"
        driver.page_source = "<screen/>"
        driver.capabilities = {"appium:appPackage": "com.example.app"}
        driver.current_package = "com.example.app"
        driver.current_activity = ".MainActivity"
        found = MagicMock(stdout="Packages:\n  Package [com.example.app] (1a2b3c):\n    versionCode=404 minSdk=24\n")
        for selected, opens in (("380", False), ("404", True), (None, True)):
            with self.subTest(selected=selected):
                job = {
                    "target_kind": "android", "app_package": "com.example.app", "app_version_code": selected,
                    "cases": [{"result_id": "one", "steps": ["assert-visible id :: target"]}],
                }
                with patch("appium.webdriver.Remote", return_value=driver) as remote, patch(
                    "agent.inspect_local_stack", return_value={"devices": ["emulator-5554"]},
                ), patch("agent.time.sleep"), patch("autopilot_android.subprocess.run", return_value=found):
                    if opens:
                        report = execute_android_job(Path("app.apk"), job, "http://127.0.0.1:4723")
                        self.assertEqual(report["app_version_code"], 404)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "newer build \\(404\\)"):
                            execute_android_job(Path("app.apk"), job, "http://127.0.0.1:4723")
                        remote.assert_not_called()

    def test_cancelled_lease_prevents_device_actions(self):
        driver = MagicMock()
        driver.get_screenshot_as_png.return_value = b"png"
        driver.page_source = "<screen/>"
        driver.capabilities = {}
        driver.current_package = "com.example.app"
        driver.current_activity = ".MainActivity"
        stop = threading.Event()
        stop.set()
        job = {"target_kind": "android", "cases": [{"result_id": "cancelled", "steps": ["tap Login"]}]}
        with patch("appium.webdriver.Remote", return_value=driver), patch("agent.inspect_local_stack", return_value={"devices": ["emulator-5554"]}), patch("agent.time.sleep"):
            report = execute_android_job(Path("app.apk"), job, "http://127.0.0.1:4723", stop)
        self.assertEqual(report["results"][0]["status"], "failed")
        driver.find_element.assert_not_called()
        driver.quit.assert_called_once()

    def test_authored_batch_relaunches_only_when_app_state_is_not_retained(self):
        from selenium.common.exceptions import NoSuchElementException

        for keep_app_state in (False, True):
            with self.subTest(keep_app_state=keep_app_state):
                driver = MagicMock()
                driver.get_screenshot_as_png.return_value = b"png"
                driver.page_source = "<screen/>"
                driver.capabilities = {"appium:appPackage": "com.example.app"}
                driver.current_package = "com.example.app"
                driver.current_activity = ".MainActivity"
                state = {"screen": "welcome"}

                def find_element(strategy, locator):
                    if locator != state["screen"]:
                        raise NoSuchElementException()
                    element = MagicMock()
                    element.click.side_effect = lambda: state.update(screen="home")
                    return element

                driver.find_element.side_effect = find_element
                driver.activate_app.side_effect = lambda package: state.update(screen="welcome")
                job = {"target_kind": "android", "no_reset": keep_app_state, "cases": [
                    {"result_id": "first", "authored_steps": [
                        {"action": "tap", "strategy": "id", "locator": "welcome"},
                    ]},
                    {"result_id": "second", "authored_steps": [
                        {"action": "assert_visible", "strategy": "id", "locator": "home" if keep_app_state else "welcome"},
                    ]},
                ]}
                with (
                    patch("appium.webdriver.Remote", return_value=driver),
                    patch("agent.inspect_local_stack", return_value={"devices": ["emulator-5554"]}),
                    patch("agent.time.sleep"),
                ):
                    report = execute_android_job(Path("app.apk"), job, "http://127.0.0.1:4723")
                self.assertEqual([item["status"] for item in report["results"]], ["passed", "passed"])
                lifecycle_calls = [entry for entry in driver.method_calls if entry[0] in ("terminate_app", "activate_app")]
                self.assertEqual(lifecycle_calls, [] if keep_app_state else [
                    call.terminate_app("com.example.app"), call.activate_app("com.example.app"),
                ])
                cleared = call.execute_script("mobile: clearApp", {"appId": "com.example.app"})
                self.assertEqual(driver.method_calls.count(cleared), 0 if keep_app_state else 1)

    def test_fill_values_do_not_leak_into_error_report(self):
        self.assertEqual(_case_error(RuntimeError("request contained private-value"), ["fill id :: password :: private-value"]), "request contained [redacted input]")

    def test_finished_results_survive_a_short_outage_without_rerunning(self):
        report = {"results": [{"result_id": "one", "status": "passed"}], "screenshot_base64": "image"}
        dropped = httpx.ReadTimeout("reply lost")
        for replies, expected in (
            ([httpx.Response(503), httpx.Response(200, json={})], 200),
            # The first delivery was recorded even though its reply was lost.
            ([dropped, httpx.Response(409)], None),
            ([httpx.Response(413), httpx.Response(200, json={})], 200),
        ):
            with self.subTest(replies=replies), patch("agent.time.sleep"):
                sent = []

                def deliver(request):
                    sent.append(json.loads(request.content))
                    reply = replies[len(sent) - 1]
                    if isinstance(reply, Exception):
                        raise reply
                    return reply

                with httpx.Client(transport=httpx.MockTransport(deliver)) as client:
                    response = _post_report(client, "https://design.example/complete", {}, report)
                self.assertEqual(response and response.status_code, expected)
                self.assertEqual(len(sent), 2)
                self.assertEqual(sent[1]["results"], report["results"])
                self.assertEqual(sent[1]["screenshot_base64"], 
                    None if getattr(replies[0], "status_code", 0) == 413 else "image")

    def test_rejected_results_are_not_retried(self):
        reject = MagicMock(return_value=httpx.Response(409))
        with httpx.Client(transport=httpx.MockTransport(reject)) as client, self.assertRaises(httpx.HTTPStatusError):
            _post_report(client, "https://design.example/complete", {}, {"results": []})
        reject.assert_called_once()

    def test_interrupted_application_download_is_retried_from_the_start(self):
        content = b"complete application"
        replies = iter([httpx.ReadError("connection lost"), httpx.Response(502), httpx.Response(200, content=content)])

        def download(_):
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

        credentials = {"runner_id": "runner", "runner_token": "secret", "api_url": "https://design.example/api/v1"}
        job = {
            "artifact_path": "/api/v1/local-runners/runner/jobs/run/artifact",
            "app_sha256": hashlib.sha256(content).hexdigest(),
        }
        with httpx.Client(transport=httpx.MockTransport(download)) as client, tempfile.TemporaryDirectory() as temp, patch(
            "agent.time.sleep",
        ):
            path = Path(temp) / "app.apk"
            _download_artifact(client, credentials, job, "lease", path)
            self.assertEqual(path.read_bytes(), content)

    def _start_session(self, *, devices, prepare=None, appium=None, selected=None, on_phone=None):
        """Deliver one newSession command and return the messages the server would receive."""
        commands = iter([{"command_id": "start", "name": "newSession", "params": {"app_version_code": selected}}, None])
        replies = []

        def relay(request):
            if request.url.path.endswith("/next"):
                command = next(commands)
                return httpx.Response(200, json=command) if command else httpx.Response(409)
            replies.append(json.loads(json.loads(request.content)["response_json"]))
            return httpx.Response(204)

        def prepare_apk(_client, _url, _headers, destination, _digest):
            if prepare:
                raise prepare
            destination.write_bytes(b"apk")

        manifest = {
            "session_id": "session", "device_name": "usb-device",
            "package_name": "com.example.app", "app_sha256": "a" * 64,
        }
        found = MagicMock(stdout=on_phone and (
            f"Packages:\n  Package [com.example.app] (1a2b3c):\n    versionCode={on_phone} minSdk=24 targetSdk=34\n"
            "Hidden system packages:\n  Package [com.example.app] (4d5e6f):\n    versionCode=1 minSdk=24\n"
        ) or "Unable to find package: com.example.app")
        with httpx.Client(transport=httpx.MockTransport(relay)) as client, patch(
            "autopilot_android.time.sleep",
        ), patch("autopilot_android.subprocess.run", return_value=found), patch.object(AndroidSession, "_start", side_effect=appium, return_value={"value": {}}):
            run_session(
                client, "https://design.example/autopilot", {}, manifest, "http://127.0.0.1:4723",
                MagicMock(side_effect=devices), prepare_apk, adb="adb",
            )
        return replies

    def test_each_session_start_fault_has_its_own_message(self):
        ready = [["usb-device"]]
        for expected, options in {
            "The phone is not reachable": {"devices": [[], [], []]},
            "could not download the app": {"devices": ready, "prepare": httpx.ReadError("lost")},
            "Appium is not running": {"devices": ready, "appium": httpx.ConnectError("refused")},
            "did not install or open the app in time": {"devices": ready, "appium": httpx.ReadTimeout("slow")},
        }.items():
            with self.subTest(expected):
                (reply,) = self._start_session(**options)
                self.assertIn(expected, reply["interrupted"])

    def test_a_locked_application_file_does_not_stop_the_runner(self):
        # An unanswered installation prompt keeps the APK open in Appium, and Windows refuses to delete it.
        def in_use(*_args, **_options):
            raise PermissionError(13, "in use")

        with patch("autopilot_android.Path.unlink", new=in_use):
            (reply,) = self._start_session(devices=[["usb-device"]], appium=httpx.ReadTimeout("slow"))
        self.assertIn("accept any installation prompt", reply["interrupted"])

    def test_session_starts_when_the_phone_reappears(self):
        self.assertEqual(self._start_session(devices=[[], ["usb-device"]]), [{"value": {}}])

    def test_an_older_build_never_replaces_a_newer_one_on_the_phone(self):
        ready = [["usb-device"]]
        (reply,) = self._start_session(devices=ready, selected="380", on_phone="404", prepare=AssertionError("no download"))
        self.assertIn("newer build (404) than the one selected (380)", reply["interrupted"])
        for selected, on_phone in (("404", "404"), ("405", "404"), ("380", None), (None, "404")):
            with self.subTest(selected=selected, on_phone=on_phone):
                self.assertEqual(self._start_session(devices=ready, selected=selected, on_phone=on_phone), [{"value": {}}])

    def test_autopilot_application_download_is_retried(self):
        content = b"complete application"
        replies = iter([httpx.Response(502), httpx.Response(200, content=content)])
        with httpx.Client(transport=httpx.MockTransport(lambda _: next(replies))) as client, \
                tempfile.TemporaryDirectory() as temp, patch("agent.time.sleep"):
            path = Path(temp) / "app.apk"
            _prepare_autopilot_apk(
                client, "https://design.example/artifact", {}, path, hashlib.sha256(content).hexdigest(), local_apk=None,
            )
            self.assertEqual(path.read_bytes(), content)

    def test_lost_device_blocks_tests_instead_of_reporting_product_failures(self):
        from selenium.common.exceptions import NoSuchElementException, WebDriverException
        for reported in ("socket hang up", "adb: device 'R58N12ABCDE' not found"):
            with self.subTest(reported):
                driver = MagicMock(capabilities={}, page_source="<node text='Home'/>")
                driver.get_screenshot_as_png.return_value = b""
                missing = MagicMock(side_effect=[
                    NoSuchElementException("missing"), WebDriverException(reported), AssertionError("must not run"),
                ])
                driver.find_element = missing
                cases = [{"result_id": name, "steps": ["tap Pay"]} for name in ("product", "device", "after")]
                with patch("agent.inspect_local_stack", return_value={"devices": ["usb-device"]}), patch(
                    "appium.webdriver.Remote", return_value=driver,
                ), patch("agent.time.sleep"):
                    report = execute_android_job(
                        Path("app.apk"), {"target_kind": "android", "cases": cases}, "http://127.0.0.1:4723",
                    )
                self.assertEqual(
                    [(item["result_id"], item["status"]) for item in report["results"]],
                    [("product", "failed"), ("device", "blocked"), ("after", "blocked")],
                )
                self.assertEqual(missing.call_count, 2)

    def test_system_crash_dialog_cannot_validate_app_startup(self):
        for source in ("", '<node resource-id="android:id/aerr_close"/>', '<node resource-id="android:id/aerr_wait"/>'):
            with self.assertRaises(RuntimeError):
                _validate_startup_ui(source)
        _validate_startup_ui('<node package="com.example.app" text="Sign in"/>')


if __name__ == "__main__":
    unittest.main(verbosity=2)
