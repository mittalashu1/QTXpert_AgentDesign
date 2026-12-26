"""Transactions run only on targets that the server or the owner marked as test systems."""
from __future__ import annotations

import logging
from typing import Any, Optional
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.database.models.confirmed_test_target import ConfirmedTestTarget

logger = logging.getLogger(__name__)


def target_identity(record: Any) -> tuple[str, Optional[str]]:
    """The platform and exact identity that a confirmation covers."""
    kind = str(getattr(record, "target_kind", None) or "android")
    if kind == "web":
        identity = urlparse(str(getattr(record, "target_url", None) or "")).netloc
    else:
        analysis = getattr(record, "analysis", None) or {}
        identity = analysis.get("package_name") if isinstance(analysis, dict) else None
    return kind, str(identity or "").strip().casefold() or None


async def find_confirmation(
    db: AsyncSession, project_id: Optional[UUID], kind: str, identity: Optional[str],
) -> Optional[ConfirmedTestTarget]:
    if project_id is None or not identity:
        return None
    return await db.scalar(select(ConfirmedTestTarget).where(
        ConfirmedTestTarget.project_id == project_id, ConfirmedTestTarget.target_key == f"{kind}:{identity}",
    ))


async def settings_for_target(
    db: AsyncSession, settings: Settings, project_id: Optional[UUID], kind: str, identity: Optional[str],
) -> Settings:
    """Add the owner's confirmation of this one target to the server's own list."""
    if project_id is None or not identity or settings.full_uat_target_is_allowed(kind, identity, identity):
        return settings
    try:
        confirmed = await find_confirmation(db, project_id, kind, identity)
    except (SQLAlchemyError, OSError):
        # Without the record, transactions stay off.
        logger.warning("Test system confirmation could not be read", exc_info=True)
        await db.rollback()
        return settings
    if confirmed is None:
        return settings
    allowed = settings.AUTOPILOT_FULL_UAT_TARGET_ALLOWLIST if settings.AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED else ""
    return settings.model_copy(update={
        "AUTOPILOT_FULL_UAT_SANDBOX_VERIFIED": True,
        "AUTOPILOT_FULL_UAT_TARGET_ALLOWLIST": ",".join(filter(None, [allowed, f"{kind}:{identity}"])),
    })
