"""The container start script serves API routes with AWS telemetry off and on."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

BACKEND = Path(__file__).parents[1]


@pytest.mark.parametrize("telemetry", ["false", "true"])
def test_start_script_serves_api_routes(telemetry, tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ, "PORT": str(port), "RUN_MIGRATIONS": "false", "AWS_APM_ENABLED": telemetry,
        "OTEL_TRACES_EXPORTER": "console", "OTEL_LOGS_EXPORTER": "none", "OTEL_TRACES_SAMPLER": "always_on",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:1", "OTEL_BSP_SCHEDULE_DELAY": "100",
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
    }
    log = tmp_path / "server.log"
    with log.open("w") as output:
        server = subprocess.Popen(["sh", "entrypoint.sh"], cwd=BACKEND, env=env, stdout=output, stderr=output)
        try:
            url = f"http://127.0.0.1:{port}/api/v1"
            for _ in range(120):
                assert server.poll() is None, log.read_text()
                try:
                    live = httpx.get(f"{url}/health/live", timeout=5)
                    break
                except httpx.TransportError:
                    time.sleep(0.5)
            else:
                pytest.fail(log.read_text())
            projects = httpx.get(f"{url}/projects", timeout=5)
            time.sleep(1)  # Let the trace exporter write.
        finally:
            server.terminate()
            server.wait(timeout=30)

    assert (live.status_code, projects.status_code) == (200, 401), log.read_text()
    # Requests are still traced when telemetry is on.
    assert ("http.status_code" in log.read_text()) is (telemetry == "true")


@pytest.mark.parametrize("environment, starts", [("production", False), ("local", True)])
def test_production_does_not_start_after_a_failed_migration(environment, starts, tmp_path):
    calls = tmp_path / "calls"
    for name, script in {
        "alembic": f"echo migrate >> {calls}; exit 1",
        "uvicorn": f"echo serve >> {calls}",
    }.items():
        command = tmp_path / name
        command.write_text(f"#!/bin/sh\n{script}\n")
        command.chmod(0o755)
    done = subprocess.run(["sh", "entrypoint.sh"], cwd=BACKEND, timeout=20, env={
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "APP_ENV": environment,
        "MIGRATION_ATTEMPTS": "3", "MIGRATION_RETRY_SECONDS": "0",
    })
    assert calls.read_text().split() == ["migrate"] * 3 + ["serve"] * starts
    assert (done.returncode == 0) is starts
