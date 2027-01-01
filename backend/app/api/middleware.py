"""Request limits, security headers and the audit trail of changes.

The limiter is an in-process sliding window, which is exact for the single web
instance. With several instances, back `RateLimiter` with a shared store.
"""
import asyncio
import logging
import re
import time
from collections import defaultdict, deque
from typing import Deque, Dict

import jwt
from fastapi import Request, Response, status
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import Settings, get_settings
from app.database.models.config_and_audit import AuditLog
from app.database.session import AsyncSessionLocal

logger = logging.getLogger(__name__)

_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_RUNNER_BEARER = re.compile(r"Bearer qtxrunner_[A-Za-z0-9_-]{64}")
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def client_ip(request: Request, settings: Settings | None = None) -> str | None:
    """The caller's address.

    On Render every request passes Cloudflare, which overwrites this header.
    Elsewhere the header is whatever the caller sent, so it is not trusted.
    """
    if (settings or get_settings()).RENDER and (forwarded := request.headers.get("cf-connecting-ip")):
        return forwarded[:64]
    return request.client.host if request.client else None


class _InMemoryLimiter:
    def __init__(self, limit_per_minute: int):
        self._limit = limit_per_minute
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._swept_at = time.monotonic()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        window_start = now - 60
        if self._swept_at < window_start:
            self._swept_at = now
            for idle in [name for name, hits in self._hits.items() if not hits or hits[-1] < window_start]:
                del self._hits[idle]
        hits = self._hits[key]
        while hits and hits[0] < window_start:
            hits.popleft()
        if len(hits) >= self._limit:
            return False
        hits.append(now)
        return True


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, settings: Settings):
        super().__init__(app)
        self._settings = settings
        self._limiter = _InMemoryLimiter(settings.RATE_LIMIT_PER_MINUTE)
        self._runner_limiter = _InMemoryLimiter(settings.LOCAL_RUNNER_RATE_LIMIT_PER_MINUTE)
        # A page of screenshots must not use up the allowance that the page itself needs.
        self._picture_limiter = _InMemoryLimiter(settings.RATE_LIMIT_PER_MINUTE * 3)
        self._picture = re.compile(rf"{re.escape(settings.API_V1_PREFIX)}/uploads/{_UUID}/content")
        self._runner_rpc = re.compile(
            rf"{re.escape(settings.API_V1_PREFIX)}/local-runners/{_UUID}/"
            rf"(?:heartbeat|jobs/claim|jobs/{_UUID}/(?:heartbeat|artifact|complete|fail)"
            rf"|autopilot/claim|autopilot/{_UUID}/(?:next|answer|artifact))"
        )

    def _key(self, request: Request) -> str:
        """Colleagues behind one office address each keep their own allowance."""
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and token:
            try:
                claims = jwt.decode(token, self._settings.JWT_SECRET, algorithms=[self._settings.JWT_ALGORITHM])
                return f"user:{claims['sub']}"
            except (jwt.InvalidTokenError, KeyError):
                pass
        return f"ip:{client_ip(request, self._settings) or 'unknown'}"

    async def dispatch(self, request: Request, call_next) -> Response:
        if request.url.path in {f"{self._settings.API_V1_PREFIX}/health", f"{self._settings.API_V1_PREFIX}/health/live"}:
            return await call_next(request)
        # Paired Android actively polls command endpoints. Keep that traffic
        # bounded per IP without consuming the end user's browser allowance.
        # The runner routes still authenticate every bearer and lease.
        is_runner_rpc = self._runner_rpc.fullmatch(request.url.path) and _RUNNER_BEARER.fullmatch(
            request.headers.get("authorization", "")
        )
        is_picture = request.method == "GET" and self._picture.fullmatch(request.url.path)
        limiter = self._runner_limiter if is_runner_rpc else self._picture_limiter if is_picture else self._limiter
        if not limiter.allow(self._key(request)):
            return Response(
                content='{"detail":"Rate limit exceeded"}',
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                media_type="application/json",
                headers={"Retry-After": "60"},
            )
        return await call_next(request)


class SecurityHeadersMiddleware:
    """Send API answers with headers that stop framing, sniffing and plain HTTP."""

    def __init__(self, app, settings: Settings):
        self.app = app
        self._headers = [
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"no-referrer"),
        ]
        if settings.APP_ENV == "production":
            self._headers.append((b"strict-transport-security", b"max-age=31536000"))

    async def __call__(self, scope, receive, send):
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                present = {name.lower() for name, _ in message.get("headers", [])}
                message["headers"] = [
                    *message.get("headers", []), *(item for item in self._headers if item[0] not in present),
                ]
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


class AuditTrailMiddleware:
    """Record who changed or exported what, once the server has accepted it.

    Only the route and its ids are kept, never request bodies or answers. Routes
    that write their own, more specific entries are left out.
    """

    _SELF_AUDITED = ("/auth/", "/retention/", "/settings/integrations")
    # Saved on every edit of the setup form.
    _NOISE = frozenset({"save_autopilot_run_draft"})

    def __init__(self, app, settings: Settings):
        self.app = app
        self._prefix = settings.API_V1_PREFIX
        self._settings = settings
        self._writes: set[asyncio.Task] = set()

    async def __call__(self, scope, receive, send):
        async def send_and_record(message):
            if message["type"] == "http.response.start" and message["status"] < 400:
                entry = self._entry(scope)
                if entry is not None:
                    # Background work can keep the request open for an hour.
                    task = asyncio.create_task(self._write(entry))
                    self._writes.add(task)
                    task.add_done_callback(self._writes.discard)
            await send(message)

        await self.app(scope, receive, send_and_record if scope["type"] == "http" else send)

    def _entry(self, scope) -> AuditLog | None:
        user_id = scope.get("state", {}).get("audit_user_id")
        action = getattr(scope.get("endpoint"), "__name__", "")
        path = scope["path"].removeprefix(self._prefix)
        if user_id is None or not action or action in self._NOISE or path.startswith(self._SELF_AUDITED):
            return None
        if scope["method"] in SAFE_METHODS and not re.search(r"export|download", action):
            return None
        ids = {key: str(value)[:100] for key, value in (scope.get("path_params") or {}).items()}
        return AuditLog(
            user_id=user_id, action=action[:100], resource_type=(path.strip("/").split("/")[0] or "api")[:100],
            resource_id=next(iter(ids.values()), None), detail={"method": scope["method"], **ids},
            ip_address=client_ip(Request(scope), self._settings),
        )

    @staticmethod
    async def _write(entry: AuditLog) -> None:
        try:
            async with AsyncSessionLocal() as db:
                db.add(entry)
                await db.commit()
        except Exception as exc:
            logger.error("Audit entry could not be saved action=%s (%s)", entry.action, type(exc).__name__)
