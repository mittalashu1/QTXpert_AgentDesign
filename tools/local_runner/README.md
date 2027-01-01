# QTXpert local Android runner

The runner connects a Windows laptop, and the Android phone or emulator on it,
to one QTXpert user. It serves every project that user owns, including projects
created later. It polls the QTXpert API over outbound HTTPS; no inbound port,
public IP, SSH tunnel, or public Appium endpoint is needed. Appium must listen
only on `127.0.0.1:4723`.

## Connect a laptop

1. On the laptop, open Autopilot or Test Execution in QTXpert and press
   **Connect local phone**. The browser downloads `Connect-QTXpert.cmd`.
2. Open the file. It carries a one-time code for your account, valid for 20
   minutes, and runs `connect.ps1`, which
   - installs Python, Node.js, Appium, Java and the Android tools under
     `%LOCALAPPDATA%\QTXpert`, without administrator rights. Python, Node.js,
     the Android SDK and Appium are reused if the laptop already has them,
   - connects the laptop, and retires its earlier pairings with the same site,
   - starts the runner, now and at every sign-in to Windows.
3. Allow USB debugging on the phone when it asks.

The runner reports a phone that is plugged in later, starts Appium again when it
stops, and takes over a new connection without a restart. To update it, or to
set up sign-in start for an existing connection, run the script without a code:

```powershell
powershell -ExecutionPolicy Bypass -File tools/local_runner/connect.ps1 -SiteUrl "https://design.qtxpert.com" -ApiUrl "https://qtxpert-agentdesign-backend.onrender.com/api/v1"
```

The website serves these files from `frontend/public/laptop`, because its image
is built from `frontend` alone. After a change here, copy `agent.py`,
`autopilot_android.py`, `requirements.txt`, `start.ps1` and `connect.ps1` there;
the GitHub checks fail if they differ.

The durable runner token is stored using Windows DPAPI under the current Windows
account; it is never written in plaintext by this agent. Do not copy the DPAPI
file to another machine. Disconnect a laptop under **Laptops** in QTXpert before
retiring it.

## Run from the repository

This needs Python 3.10+, Node.js, Appium 3 with the UiAutomator2 driver, Java,
and Android SDK Platform Tools. Check the local stack from the repository root:

```powershell
powershell -ExecutionPolicy Bypass -File tools/local_runner/setup.ps1
```

If Python is installed outside `PATH`, supply its executable explicitly:

```powershell
powershell -ExecutionPolicy Bypass -File tools/local_runner/setup.ps1 -PythonPath "C:\path\to\python.exe"
```

One laptop can also serve several QTXpert sites, such as a local copy. Give each
extra site a profile name with `--profile NAME` before `pair` and before `run`.

Start the outbound worker in a terminal:

```powershell
tools/local_runner/.venv/Scripts/python.exe tools/local_runner/agent.py run
```

To start the installed stack and runner in the background:

```powershell
powershell -ExecutionPolicy Bypass -File tools/local_runner/start.ps1
```

Add `-Profile NAME` to start the runner of a site paired under that name, or
`-AtSignIn` to start without waiting for a phone and without an emulator.

For a physical phone, connect one USB Android device, unlock it, allow USB debugging,
and start with `-UsbDevice`. This selects the phone for the runner even if an
emulator is present. An Android job that specifies a device must use that phone's
serial.

Appium uses Java to verify APK signatures. If Java is installed in a custom
directory, pass its JDK root as `-JavaHome` when starting Appium.

Supply `-EmulatorName` with an existing Android virtual device name to start it
when that emulator is not online. The startup script reuses a running Appium server and
runner, keeps Appium on loopback, and writes logs under `tools/local_runner/logs`.
It prefers the dedicated `QTXpert_Android14` AVD when installed. Android must
finish booting before the doctor reports ready: an ADB connection alone is not
enough. On low-memory laptops, the first cold boot may take several minutes.
Place a new AVD's data on a drive with sufficient free space rather than deleting
existing customer files or devices to make room.

Run a real Android Settings smoke check and save its screenshot and result:

```powershell
tools/local_runner/.venv/Scripts/python.exe tools/local_runner/smoke.py --output outputs/android-smoke
```

If multiple devices are online, pass `--device-serial SERIAL` to the smoke check.

Use `tools/local_runner/.venv/Scripts/python.exe tools/local_runner/agent.py run --once` to claim at most one run,
or `tools/local_runner/.venv/Scripts/python.exe tools/local_runner/agent.py doctor` to diagnose the local stack. The
runner currently supports Android only; iOS requires a separate macOS/XCUITest
runner.

## Safety and boundaries

- A runner belongs to one QTXpert user. It gets work only from projects that
  user owns, and none after it is disconnected or the user is deactivated.
- Only `local_runner` mobile execution plans are leased to this agent.
- APK bytes are streamed to a temporary directory, SHA-256 verified against
  repository metadata, and deleted after the run.
- Only the explicit mobile command language (launch, tap/click, fill,
  assert-text, assert-visible, back) is executed. Unsupported prose is marked
  blocked; it is never converted into actions by the runner.
- Run reports include bounded startup screenshot (5 MB max) and page source
  (2 MB max). The agent logs run IDs and counts, not test input values or tokens.
- Credentials for the AUT are not part of the runner protocol. Keep secrets out
  of test steps; use synthetic data or the app's approved secret references.
- Keep the laptop awake, connected, and Appium/ADB running for queued work.
  Expired job leases can be reclaimed a maximum of three times.

## Backend rollout prerequisite

The API schema migration `0029_local_device_runners` must be applied before
enrollment is enabled, and `0038_laptops_serve_all_projects` before a laptop can
be connected without a project. The feature must be deployed to the API and frontend
together. This source branch does not change production by itself.
