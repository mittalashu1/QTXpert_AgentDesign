"""Appium transport for an isolated APK on a project-paired Android runner."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from concurrent.futures import TimeoutError as ThreadTimeout
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.database.models.local_runner import LocalAutopilotSession, LocalDeviceRunner, LocalRunnerJob
from app.database.models.uploaded_asset import UploadedAsset
from app.database.session import AsyncSessionLocal
from app.services.appium_compat import AndroidDeviceDisconnected
from app.services.autopilot_input_store import _fernet

BOOT_TIMEOUT = 400
COMMAND_TIMEOUT = 150
LEASE_IDLE_SECONDS = 250
ANSWER_POLL_SECONDS = (0.15, 0.15, 0.25, 0.45)
APK_SERIAL = re.compile(r"^[A-Za-z0-9._:-]{1,120}$")
PACKAGE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")


logger = logging.getLogger(__name__)


class LocalDeviceUnavailable(AndroidDeviceDisconnected):
    pass


@dataclass(frozen=True)
class LocalAndroidTarget:
    runner_id: UUID
    owner_id: UUID
    project_id: UUID
    asset_id: UUID
    device_name: str
    package_name: str
    sha256: str
    version_code: str | None = None


def now() -> datetime:
    return datetime.now(timezone.utc)


def pack(settings: Settings, value: dict) -> str:
    return _fernet(settings).encrypt(json.dumps(value).encode()).decode("ascii")


def unpack(settings: Settings, value: str) -> dict:
    return json.loads(_fernet(settings).decrypt(value.encode("ascii")))


class LocalAutopilotTransport:
    def __init__(self, settings: Settings, target: LocalAndroidTarget):
        self.settings = settings
        self.target = target
        self.session_id = uuid4()
        self.loop = asyncio.get_running_loop()
        self._command_lock = asyncio.Lock()
        self.interruption: str | None = None

    @classmethod
    async def open(cls, settings: Settings, target: LocalAndroidTarget) -> LocalAutopilotTransport:
        if not APK_SERIAL.fullmatch(target.device_name) or not PACKAGE_NAME.fullmatch(target.package_name):
            raise LocalDeviceUnavailable("Select an Android device and an APK with a verified package identity.")
        transport = cls(settings, target)
        # Detect unavailable encryption before reserving a device.
        _fernet(settings)
        async with AsyncSessionLocal() as db:
            runner = await db.scalar(
                select(LocalDeviceRunner).where(
                    LocalDeviceRunner.id == target.runner_id,
                    LocalDeviceRunner.owner_id == target.owner_id,
                    LocalDeviceRunner.project_id == target.project_id,
                    LocalDeviceRunner.status == "active",
                ).with_for_update()
            )
            if (
                runner is None or not runner.last_seen_at
                or runner.last_seen_at < now() - timedelta(seconds=75)
                or not runner.capabilities.get("autopilot_android")
                or target.device_name not in runner.capabilities.get("devices", [])
            ):
                raise LocalDeviceUnavailable("The selected Android device is offline. Start the updated paired runner and reconnect the device.")
            artifact = await db.scalar(select(UploadedAsset.id).where(
                UploadedAsset.id == target.asset_id,
                UploadedAsset.owner_id == target.owner_id,
                UploadedAsset.project_id == target.project_id,
                UploadedAsset.extension == "apk",
                UploadedAsset.status == "ready",
                UploadedAsset.sha256 == target.sha256,
            ))
            if artifact is None:
                raise LocalDeviceUnavailable("The APK no longer matches the analyzed build in this project's repository.")
            busy = await db.scalar(select(LocalRunnerJob.execution_run_id).where(
                LocalRunnerJob.runner_id == runner.id,
                LocalRunnerJob.status == "leased",
                LocalRunnerJob.lease_expires_at > now(),
            ).limit(1))
            reservation = await db.get(LocalAutopilotSession, runner.id, with_for_update=True)
            if busy or (reservation and reservation.expires_at > now()):
                raise LocalDeviceUnavailable("The selected runner is executing another job. Retry when it is available.")
            if reservation is None:
                reservation = LocalAutopilotSession(runner_id=runner.id)
                db.add(reservation)
            reservation.session_id = transport.session_id
            reservation.asset_id = target.asset_id
            reservation.device_name = target.device_name
            reservation.package_name = target.package_name
            reservation.expires_at = now() + timedelta(seconds=BOOT_TIMEOUT + 10)
            reservation.worker_id = None
            reservation.command_id = None
            reservation.command_delivered = False
            reservation.command_payload = None
            reservation.command_answer = None
            await db.commit()
        return transport

    async def close(self) -> None:
        try:
            async with AsyncSessionLocal() as db:
                current = await db.get(LocalAutopilotSession, self.target.runner_id, with_for_update=True)
                if current and current.session_id == self.session_id:
                    await db.delete(current)
                    await db.commit()
        except SQLAlchemyError:
            logger.warning("The local Android reservation could not close immediately and will expire.")

    async def _enqueue(self, command_id: UUID, payload: str, timeout: int) -> None:
        async with AsyncSessionLocal() as db:
            session = await db.get(LocalAutopilotSession, self.target.runner_id, with_for_update=True)
            if not session or session.session_id != self.session_id or session.expires_at <= now():
                raise LocalDeviceUnavailable("The paired Android session ended. Reconnect the device and continue discovery.")
            if session.command_id == command_id:
                return  # A connection can close just after the enqueue commits.
            if session.command_id is not None and session.command_answer is None:
                raise LocalDeviceUnavailable("The previous Android command did not complete.")
            session.command_id = command_id
            session.command_delivered = False
            session.command_payload = payload
            session.command_answer = None
            session.expires_at = now() + timedelta(seconds=max(timeout + 10, LEASE_IDLE_SECONDS))
            await db.commit()

    async def _answer(self, command_id: UUID) -> str | None:
        async with AsyncSessionLocal() as db:
            row = (await db.execute(
                select(
                    LocalAutopilotSession.session_id,
                    LocalAutopilotSession.command_id,
                    LocalAutopilotSession.command_answer,
                ).where(LocalAutopilotSession.runner_id == self.target.runner_id)
            )).one_or_none()
            if row is None or row.session_id != self.session_id or row.command_id != command_id:
                raise LocalDeviceUnavailable("The paired runner session was closed.")
            # Keep the answer until the next enqueue to make reading it safe
            # to repeat without a database write to retire it.
            return row.command_answer

    async def _exchange(self, command: str, params: dict) -> dict:
        timeout = BOOT_TIMEOUT if command == "newSession" else COMMAND_TIMEOUT
        try:
            return await asyncio.wait_for(self._exchange_serially(command, params, timeout), timeout)
        except asyncio.TimeoutError as exc:
            self.interruption = "The Android command timed out before its result could be verified."
            logger.warning("autopilot_local_relay_timeout command=%s", command)
            raise LocalDeviceUnavailable(self.interruption) from exc
        except LocalDeviceUnavailable as exc:
            self.interruption = str(exc)
            raise

    async def _exchange_serially(self, command: str, params: dict, timeout: int) -> dict:
        async with self._command_lock:
            if self.interruption:
                raise LocalDeviceUnavailable(self.interruption)
            command_id = uuid4()
            if command == "newSession":
                # The runner compares it with the installed build before replacing it.
                params = {**params, "app_version_code": self.target.version_code}
            payload = pack(self.settings, {"name": command, "params": params})
            for attempt in range(3):
                try:
                    await self._enqueue(command_id, payload, timeout)
                    break
                except (SQLAlchemyError, OSError, asyncio.TimeoutError):
                    if attempt == 2:
                        raise LocalDeviceUnavailable("Database connectivity interrupted the Android command.") from None
                    await asyncio.sleep(0.5 * (attempt + 1))
            polls = 0
            while True:
                # Most commands finish quickly; slow ones are checked less often.
                await asyncio.sleep(ANSWER_POLL_SECONDS[min(polls, len(ANSWER_POLL_SECONDS) - 1)])
                polls += 1
                try:
                    response = await self._answer(command_id)
                except (SQLAlchemyError, OSError, asyncio.TimeoutError):
                    # The action may already have run. Read its saved answer
                    # again using the original command ID.
                    continue
                if response is not None:
                    answer = unpack(self.settings, response)
                    if "interrupted" in answer:
                        raise LocalDeviceUnavailable(str(answer["interrupted"]))
                    return answer

    def connection(self):
        from appium.webdriver.appium_connection import AppiumConnection
        from appium.webdriver.client_config import AppiumClientConfig

        transport = self

        class RelayConnection(AppiumConnection):
            def execute(self, command, params):
                timeout = BOOT_TIMEOUT if command == "newSession" else COMMAND_TIMEOUT
                future = asyncio.run_coroutine_threadsafe(
                    transport._exchange(command, params or {}), transport.loop
                )
                try:
                    response = future.result(timeout=timeout + 5)
                except ThreadTimeout as exc:
                    future.cancel()
                    transport.interruption = "The Android runner command timed out."
                    raise LocalDeviceUnavailable(transport.interruption) from exc
                if response.get("status"):
                    # Appium's Python client unwraps the value returned by its
                    # HTTP executor before reading the W3C error payload. Keep
                    # the same shape so missing locators raise typed exceptions
                    # and the caller can try other observed locators.
                    error = str(response["status"])
                    details = response.get("value")
                    message = details.get("message") if isinstance(details, dict) else None
                    return {"value": {"value": {
                        "error": error,
                        "message": message or error,
                    }}}
                return response

        return RelayConnection(client_config=AppiumClientConfig(
            remote_server_addr="http://127.0.0.1",
        ))
