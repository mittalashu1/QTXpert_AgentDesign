"""Let Autopilot workers stop between actions while retaining completed evidence."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from threading import Event

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.database.models.autopilot_job import AutopilotJob
from app.database.session import AsyncSessionLocal

logger = logging.getLogger(__name__)
_stop_event: ContextVar[Event | None] = ContextVar("autopilot_stop_event", default=None)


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

    async def read_stop_request() -> None:
        try:
            async with AsyncSessionLocal() as db:
                requested = await db.scalar(select(AutopilotJob.stop_requested).where(AutopilotJob.job_id == job_id))
            if requested:
                event.set()
        except (SQLAlchemyError, OSError):
            logger.warning("Autopilot could not check the saved stop request job_id=%s", job_id)

    async def poll() -> None:
        while not event.is_set():
            await asyncio.sleep(3)
            await read_stop_request()

    await read_stop_request()
    token = _stop_event.set(event)
    watcher = asyncio.create_task(poll())
    try:
        yield
    finally:
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher
        _stop_event.reset(token)
