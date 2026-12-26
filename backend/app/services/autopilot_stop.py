"""Let Autopilot workers stop between actions while retaining completed evidence."""

import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Event
from typing import Sequence

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from app.database.models.autopilot_job import AutopilotJob
from app.database.session import AsyncSessionLocal
from app.schemas.autopilot import DiscoveredScreen

logger = logging.getLogger(__name__)
# A working discovery refreshes its record, so a quiet one was lost in a restart.
DISCOVERY_HEARTBEAT_SECONDS = 45
_stop_event: ContextVar[Event | None] = ContextVar("autopilot_stop_event", default=None)


@dataclass
class DiscoveryActivity:
    snapshot: dict | None = None


_discovery_activity: ContextVar[DiscoveryActivity | None] = ContextVar("autopilot_discovery_activity", default=None)


def record_discovered_screens(screens: Sequence[DiscoveredScreen]) -> None:
    activity = _discovery_activity.get()
    if activity is None:
        return

    def label(value: str | None, default: str) -> str:
        value = " ".join((value or "").split())
        if (
            not value or "@" in value or "/" in value or re.search(r"\d{4,}", value)
            or re.fullmatch(r"(?:image|text|scroll)?\s*view|edittext|loading|button", value, re.I)
        ):
            return default
        return value[:80]

    activity.snapshot = {
        "screen_count": len(screens),
        "recent_screens": [
            {
                "screen": label(screen.page_label, f"Screen {index}"),
                "module": label(screen.journey, ""),
            }
            for index, screen in enumerate(screens[-5:], start=max(1, len(screens) - 4))
        ],
    }


class AutopilotStopped(Exception):
    pass


def stop_requested() -> bool:
    event = _stop_event.get()
    return event is not None and event.is_set()


def check_stop_requested() -> None:
    if stop_requested():
        raise AutopilotStopped()


@asynccontextmanager
async def watch_stop_request(job_id: str, *, enabled: bool = True):
    if not enabled or _stop_event.get() is not None:
        yield
        return

    event = Event()
    activity = DiscoveryActivity()
    saved_snapshot = None

    async def read_stop_request() -> None:
        nonlocal saved_snapshot
        snapshot = activity.snapshot
        try:
            async with AsyncSessionLocal() as db:
                requested = await db.scalar(select(AutopilotJob.stop_requested).where(AutopilotJob.job_id == job_id))
                if requested:
                    event.set()
                if snapshot is not None and snapshot != saved_snapshot:
                    await db.execute(
                        update(AutopilotJob).where(
                            AutopilotJob.job_id == job_id, AutopilotJob.phase == "exploring",
                        ).values(activity_detail=snapshot)
                    )
                    await db.commit()
                    saved_snapshot = snapshot
        except (SQLAlchemyError, OSError):
            logger.warning("Autopilot could not check the saved stop request job_id=%s", job_id)

    async def keep_discovery_alive() -> None:
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(AutopilotJob).where(
                        AutopilotJob.job_id == job_id, AutopilotJob.phase == "exploring",
                    ).values(updated_at=datetime.now(timezone.utc))
                )
                await db.commit()
        except (SQLAlchemyError, OSError):
            logger.warning("Autopilot could not refresh the running discovery job_id=%s", job_id)

    async def poll() -> None:
        refreshed = time.monotonic()
        while True:
            await asyncio.sleep(3)
            if not event.is_set():
                await read_stop_request()
            if time.monotonic() - refreshed >= DISCOVERY_HEARTBEAT_SECONDS:
                refreshed = time.monotonic()
                await keep_discovery_alive()

    await read_stop_request()
    token = _stop_event.set(event)
    activity_token = _discovery_activity.set(activity)
    watcher = asyncio.create_task(poll())
    try:
        yield
    finally:
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher
        _discovery_activity.reset(activity_token)
        _stop_event.reset(token)
