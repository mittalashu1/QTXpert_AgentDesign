"""Runs the real laptop setup on a Windows machine against a stand-in QTXpert.

It installs into a temporary LOCALAPPDATA with every tool downloaded, so it takes
minutes and is not part of `python -m unittest test_agent`.
"""
import json
import os
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import urllib.request

HERE = Path(__file__).resolve().parent
CODE = "qtxenroll_" + "x" * 43
RUN_KEY = r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
calls: list[tuple[str, dict]] = []


class QTXpert(SimpleHTTPRequestHandler):
    def __init__(self, *args):
        super().__init__(*args, directory=str(HERE))

    def translate_path(self, path):
        return super().translate_path(path.removeprefix("/laptop"))

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        calls.append((self.path, json.loads(body or b"{}")))
        pairing = self.path.endswith("/pair")
        idle = self.path.endswith("/claim")
        answer = b"" if idle else json.dumps({"runner_id": "laptop", "runner_token": "token"} if pairing else {}).encode()
        self.send_response(201 if pairing else 204 if idle else 200)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *_args):
        pass


def powershell(command: str, **options) -> str:
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command], check=True, **options,
    ).stdout


def wait_for(what: str, check, seconds: int = 120) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if check():
                print("OK:", what, flush=True)
                return
        except OSError:
            pass
        time.sleep(2)
    raise SystemExit(f"Not seen in {seconds} s: {what}. Calls: {[path for path, _ in calls][-10:]}")


def appium_ready() -> bool:
    with urllib.request.urlopen("http://127.0.0.1:4723/status", timeout=5) as response:
        return json.load(response)["value"]["ready"]


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), QTXpert)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site = f"http://127.0.0.1:{server.server_port}"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        folder = str(Path(folder).resolve())
        environment = {**os.environ, "LOCALAPPDATA": folder, "QTXPERT_CODE": CODE}
        for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT", "JAVA_HOME", "APPIUM_HOME"):
            environment.pop(name, None)
        connect = f"& '{HERE / 'connect.ps1'}' -SiteUrl '{site}' -ApiUrl '{site}/api/v1' -OwnTools"
        runner = Path(folder) / "QTXpert" / "runner"
        try:
            powershell(connect, env=environment)
            pairing = next(body for path, body in calls if path == "/api/v1/local-runners/pair")
            assert pairing["enrollment_token"] == CODE and pairing["device_names"] == [], pairing
            wait_for("the runner reports to QTXpert without a phone",
                     lambda: any(path == "/api/v1/local-runners/laptop/autopilot/claim" for path, _ in calls))
            wait_for("the runner started Appium", appium_ready)
            drivers = subprocess.run(
                [Path(folder) / "QTXpert/tools/node/node.exe",
                 Path(folder) / "QTXpert/android-runner/node_modules/appium/build/lib/main.js", "driver", "list", "--installed", "--json"],
                env={**environment, "APPIUM_HOME": str(Path(folder) / "QTXpert/android-runner/appium-home")},
                check=True, capture_output=True, text=True,
            ).stdout
            assert "uiautomator2" in json.loads(drivers), drivers
            print("OK: the Android driver is installed")

            # Sign in again: stop everything, then run exactly what Windows would run.
            sign_in = powershell(f"(Get-ItemProperty '{RUN_KEY}').'QTXpert runner'", capture_output=True, text=True).strip()
            assert str(runner / "start.ps1") in sign_in and sign_in.endswith("-AtSignIn"), sign_in
            stop(folder)
            calls.clear()
            subprocess.run(sign_in, check=True, env={**environment, "QTXPERT_CODE": ""})
            wait_for("the runner is back after signing in to Windows", lambda: any("heartbeat" in path for path, _ in calls))
            wait_for("Appium is back after signing in to Windows", appium_ready)

            # Opening it again without a code updates the files and keeps the connection.
            calls.clear()
            powershell(connect, env={**environment, "QTXPERT_CODE": ""})
            wait_for("an update keeps the connection", lambda: any("heartbeat" in path for path, _ in calls))
            assert not any(path.endswith("/pair") for path, _ in calls)
        except BaseException:
            for log in (runner / "logs").glob("*.log"):
                print(f"--- {log.name}\n{log.read_text(errors='replace')[-3000:]}")
            raise
        finally:
            powershell(f"Remove-ItemProperty '{RUN_KEY}' -Name 'QTXpert runner' -ErrorAction SilentlyContinue; exit 0")
            stop(folder)


def stop(folder: str) -> None:
    """Stop only what this test started: programs that run from its own folder."""
    powershell(
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='node.exe' or Name='adb.exe'\" | "
        f"Where-Object {{ \"$($_.ExecutablePath) $($_.CommandLine)\".Contains('{folder}') }} | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; exit 0"
    )


if __name__ == "__main__":
    main()
