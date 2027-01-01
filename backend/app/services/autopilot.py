"""Autonomous QA service for websites, Android APKs and iOS IPAs.

The prototype separates deterministic binary/runtime analysis from LLM enrichment.
If the configured LLM is unavailable, QTXpert still returns a useful test plan.
Real-device smoke execution can use BrowserStack App Automate when credentials are
configured, while a generic Appium endpoint remains available for local/private labs;
web targets use a bounded Playwright adapter.
"""
from __future__ import annotations

import asyncio
import hashlib
import html.parser
import ipaddress
import json
import logging
import plistlib
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid
import weakref
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List
from uuid import UUID, uuid4
from urllib.parse import urldefrag, urljoin, urlparse, urlunparse

import httpx
from sqlalchemy import select

from app.config import Settings
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.autopilot_plan import AutopilotPlan
from app.database.models.autopilot_application_map import AutopilotApplicationMap as AutopilotApplicationMapRecord
from app.database.models.autopilot_context_source import AutopilotContextSource
from app.database.session import AsyncSessionLocal
from app.llm.base import LLMMessage
from app.llm.factory import get_llm_provider
from app.schemas.autopilot import (
    AutopilotAnalysis,
    AutopilotBusinessAnswer,
    AutopilotContextRequest,
    AutopilotContextResponse,
    AutopilotExecutionRequest,
    AutopilotExecutionResult,
    AutopilotJobStatus,
    AutopilotTest,
    AutopilotScopeSource,
    AutopilotDiscoveryResult,
    AutopilotApplicationMap,
    AutopilotGenerationPlan,
    DiscoveredControl,
    DiscoveredScreen,
)
from app.services.android_security import android_security_findings, android_security_settings
from app.services.autopilot_instructions import (
    is_primary_tab, matches_module, repeated_primary_tab_name, saved_run_brief, scope_allows_design_case,
)
from app.services.autopilot_progress import business_context
from app.services.appium_compat import (
    ProviderLifecycleUnavailable,
    activate_verified_target_surface,
    known_native_prompt_kind,
    safe_app_identity,
    safe_page_source,
    safe_quit,
    validate_target_surface,
)
from app.services.autopilot_context import default_context, get_profile, sanitize_target_url
from app.services.autopilot_labels import (
    SAME_LINK,
    SIMILAR_PAGE,
    input_probe_guidance, is_personal_label, is_technical_label, observed_journey_label, observed_page_label, observed_personal_labels,
)
from app.services.autopilot_ir import OPEN_OBSERVED_WEB_PAGE, is_blocking_input_request
from app.services.autopilot_main_jobs import item_form, main_job_cases
from app.services.autopilot_field_probes import field_probe_value
from app.services.autopilot_research import AutopilotResearchService
from app.services.browserstack_errors import upload_error_message
from app.services.autopilot_scope import (
    FUNCTIONAL_CASE_BUCKETS,
    add_test_provenance,
    annotate_scope_usage,
    compile_scope,
    is_functional_only_request,
    requested_journey_names,
    update_scope_with_discovery,
)
from app.services.autopilot_stop import AutopilotStopped, check_stop_requested, watch_stop_request
from app.services.autopilot_workflow import (
    build_application_map,
    build_generation_plan,
    phase_for_job,
    status_phase_for_job,
    transition_phase,
)
from app.services.device_farm import DeviceFarmService, DeviceFarmSession
from app.services.local_autopilot import LocalAndroidTarget, LocalAutopilotTransport, LocalDeviceUnavailable

logger = logging.getLogger(__name__)
_MISSING = object()
_JOB_UPDATE_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_JOB_UPDATE_LOCKS_GUARD = threading.Lock()
_PERSISTENCE_DISABLED_UNTIL = 0.0
_PERSISTENCE_CIRCUIT_GUARD = threading.Lock()
_DURABLE_JOB_LOADS: dict[tuple[int, str], asyncio.Task[Dict[str, Any] | None]] = {}
_DURABLE_JOB_LOADS_GUARD = threading.Lock()


def _persistence_circuit_open() -> bool:
    with _PERSISTENCE_CIRCUIT_GUARD:
        return time.monotonic() < _PERSISTENCE_DISABLED_UNTIL


def _disable_persistence_for(seconds: float = 60.0) -> None:
    global _PERSISTENCE_DISABLED_UNTIL
    deadline = time.monotonic() + max(0.0, seconds)
    with _PERSISTENCE_CIRCUIT_GUARD:
        _PERSISTENCE_DISABLED_UNTIL = max(_PERSISTENCE_DISABLED_UNTIL, deadline)



def _job_update_lock(path: Path) -> asyncio.Lock:
    """Share one in-process manifest lock across service instances for a job."""
    key = str(path.resolve())
    with _JOB_UPDATE_LOCKS_GUARD:
        lock = _JOB_UPDATE_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _JOB_UPDATE_LOCKS[key] = lock
        return lock


def _is_uuid(value: object) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (TypeError, ValueError):
        return False


def normalize_surface_identity(
    target_kind: str,
    *,
    target_url: str | None = None,
    artifact_sha256: str | None = None,
    filename: str | None = None,
) -> str:
    """Return a deterministic, non-secret identity for an Autopilot target.

    A website is identified by its normalized URL; a mobile build is identified
    by its content hash so renaming an APK/IPA cannot mix its evidence with a
    different binary. The filename is only a legacy fallback for jobs created
    before hashes were available.
    """
    kind = (target_kind or "android").strip().lower()
    if kind == "web":
        parsed = urlparse((target_url or "").strip())
        if parsed.scheme and parsed.hostname:
            host = parsed.hostname.lower().rstrip(".")
            port = parsed.port
            default_port = (parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80)
            netloc = host if not port or default_port else f"{host}:{port}"
            path = parsed.path.rstrip("/") or "/"
            # Query strings can carry invite codes, tokens or session state;
            # the surface identity intentionally scopes to the safe origin/path.
            return f"{parsed.scheme.lower()}://{netloc}{path}"[:500]
        return (target_url or "").strip().rstrip("/")[:500] or "website:[TO_CONFIRM]"
    digest = (artifact_sha256 or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", digest):
        return f"sha256:{digest}"
    return f"filename:{Path(filename or 'application').name.lower()}"[:500]


def build_surface_key(profile_id: str | None, target_kind: str, identity: str) -> str:
    """Hash the profile + target identity for compact DB indexing."""
    raw = "|".join(((profile_id or "uae_fintech").strip().lower(), (target_kind or "android").strip().lower(), identity.strip()))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_report_tab_key(surface_key: str | None, surface_version: int | None, job_id: str) -> str:
    """Build a stable UI key for one retained report version.

    The scope key is shared by duplicate detection; the version and job id
    distinguish explicit ``new`` report tabs without exposing target details.
    """
    version = max(1, int(surface_version or 1))
    return f"{str(surface_key or '')}:{version}:{job_id}"

# APK parsers can briefly use hundreds of MiB for resource tables. Render's
# low-cost instance has a small memory envelope, so serialize the expensive
# analysis section across requests and restart recovery. The semaphore lives
# at process scope and is acquired from a worker thread so it never blocks the
# async event loop.
_ANALYSIS_SLOT = threading.BoundedSemaphore(1)
_MAX_ARCHIVE_ENTRIES = 200_000
_MAX_ARCHIVE_UNCOMPRESSED_BYTES = 4 * 1024 * 1024 * 1024
# AndroidManifest.xml is normally a small binary-XML entry even when the APK
# itself is hundreds of megabytes.  Read only this bounded entry on the large
# artifact path; never inflate the complete resource table in the web worker.
_MAX_BINARY_MANIFEST_BYTES = 8 * 1024 * 1024
_MANIFEST_RESOURCE_SETTINGS = {"networkSecurityConfig", "fullBackupContent", "dataExtractionRules"}
_MANIFEST_SECURITY_SETTINGS = _MANIFEST_RESOURCE_SETTINGS | {"allowBackup", "usesCleartextTraffic"}
# Words that follow "password is" in a requirement rather than in a shared secret.
_RULE_WORDS = (
    "refused|rejected|required|accepted|invalid|valid|wrong|correct|incorrect|empty|blank|missing|unique|"
    "case-sensitive|case-insensitive|stored|saved|hidden|masked|shown|displayed|encrypted|hashed|expired|"
    "changed|reset|entered|sent|used|readable|plain|not|never|always|too|at|in|on|by|the|a|an"
)


class _WebSurfaceParser(html.parser.HTMLParser):
    """Small, dependency-free parser for bounded website reconnaissance."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.links: list[dict[str, str]] = []
        self.forms = 0
        self.inputs = 0
        self.buttons = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): (value or "") for key, value in attrs}
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
        elif tag == "a" and values.get("href"):
            self.links.append({"href": values["href"][:2048], "text": values.get("aria-label") or values.get("title") or ""})
        elif tag == "form":
            self.forms += 1
        elif tag in {"input", "select", "textarea"}:
            self.inputs += 1
        elif tag in {"button", "summary"}:
            self.buttons += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and data.strip():
            self.title_parts.append(data.strip())


class AutopilotStorageUnavailable(RuntimeError):
    """Raised when durable Autopilot data cannot be read temporarily."""

class AutopilotUploadTooLarge(ValueError):
    """Raised when an Autopilot upload exceeds the configured byte limit."""


class AutopilotUploadInvalid(ValueError):
    """Raised when an Autopilot upload is empty or otherwise unusable."""


# Plans for a first look at an app. The cases of the mapped pages take their place.
_REPLACED_BY_APP_MAP = {
    "QT-AUTO-PAGE-001", "QT-AUTO-FUNC-001", "QT-AUTO-FUNC-002",
    "QT-AUTO-UI-POS-001", "QT-AUTO-UI-NEG-001", "QT-AUTO-REG-001",
}
# Checks that no run can perform by itself: they need limits, other devices or a network switch that QTXpert
# does not have. They stay in the plan only for a person who asked for that type of testing.
_NEEDS_A_REQUEST = {
    "QT-AUTO-PERF-001": ("performance", "load"), "QT-AUTO-COMPAT-001": ("compatib", "device"),
    "QT-AUTO-NET-001": ("resilien", "network", "offline"),
}
_DANGEROUS_PERMISSION_HINTS = {
    "android.permission.CAMERA": ("Camera", "Validate camera permission grant/deny and recovery flows."),
    "android.permission.ACCESS_FINE_LOCATION": ("Location", "Validate precise-location permission, denial and degraded behavior."),
    "android.permission.ACCESS_COARSE_LOCATION": ("Location", "Validate approximate-location behavior and fallback."),
    "android.permission.RECORD_AUDIO": ("Microphone", "Validate microphone permission grant/deny behavior."),
    "android.permission.READ_CONTACTS": ("Contacts", "Validate contacts permission and privacy-safe fallback."),
    "android.permission.POST_NOTIFICATIONS": ("Notifications", "Validate notification permission and notification-dependent journeys."),
    "android.permission.READ_MEDIA_IMAGES": ("Media", "Validate media selection permission and denied-state UX."),
}


class AutopilotPrototypeService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.root = Path(settings.AUTOPILOT_STORAGE_PATH).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._persistence_disabled_until = 0.0

    @staticmethod
    def validate_web_url(value: str, *, allow_private: bool = False) -> str:
        """Normalize a URL and reject credential-bearing/unsafe targets.

        Autopilot fetches a user-supplied URL from a hosted worker, so embedded
        credentials and private-network destinations are rejected. Localhost
        remains available for local development and tests only.
        """
        raw = (value or "").strip()
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Website target must be a valid HTTP(S) URL.")
        if parsed.username or parsed.password:
            raise ValueError("Do not embed website credentials in the URL; use the secure setup reference.")
        hostname = parsed.hostname.lower().rstrip(".")
        if not allow_private and hostname in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Hosted Autopilot cannot access localhost; use a reachable HTTPS environment URL.")
        if not allow_private:
            try:
                addresses = {
                    ipaddress.ip_address(item[4][0])
                    for item in socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
                }
                if any(address.is_private or address.is_loopback or address.is_link_local or address.is_reserved for address in addresses):
                    raise ValueError("Private-network website targets are disabled for hosted Autopilot.")
            except socket.gaierror as exc:
                raise ValueError("Website target hostname could not be resolved.") from exc
        return raw.rstrip("/") or raw

    @staticmethod
    def _redact_context(value: str) -> str:
        """Remove obvious secret assignments before a context reaches an LLM/UI."""
        sensitive = re.compile(
            r"(?im)(?P<key>[\"']?\b(password|passcode|token|secret|otp|api[_ -]?key|access[_ -]?key|user[_ -]?id|username|email)\b[\"']?)\s*(?P<sep>[:=])\s*(?P<value>[\"'][^\"']*[\"']|[^,;\s}\]]+)"
        )
        redacted = sensitive.sub(lambda match: f"{match.group('key')}{match.group('sep')}[REDACTED]", value)
        # People often paste a natural-language checkpoint ("password is …"
        # or "token as …") instead of a JSON/key-value pair.  Treat those
        # forms as secrets too, while retaining the field name so the context
        # still explains which input is needed.
        natural_language_secret = re.compile(
            r"(?im)(?P<key>\b(?:password|passcode|token|secret|otp|api[_ -]?key|access[_ -]?key|user[_ -]?id|username|email)\b)\s+(?:is|as)\s+"
            # A rule such as "a wrong password is refused" names no secret.
            rf"(?!(?:{_RULE_WORDS})(?=[\s.,;:!?)]|$))"
            r"(?P<value>[\"'][^\"']*[\"']|[^,;\s}\]]+)"
        )
        redacted = natural_language_secret.sub(
            lambda match: f"{match.group('key')} [REDACTED]",
            redacted,
        )
        query_secret = re.compile(
            r"(?i)([?&](?:password|passcode|token|secret|otp|api[_-]?key|access[_-]?key|user[_-]?id|username|email)=)[^&#\s]+"
        )
        return query_secret.sub(r"\1[REDACTED]", redacted)

    @staticmethod
    def _ensure_context_identity(generated: str, baseline: str) -> str:
        """Keep the selected profile/target/build identity in AI-written text."""
        generated = generated.strip()
        baseline_lines = baseline.splitlines()
        required = ("Profile category:", "Application:", "Target:", "Target URL:")
        prefix = [
            line for line in baseline_lines
            if any(line.casefold().startswith(label.casefold()) for label in required)
            and not re.search(rf"^{re.escape(line.split(':', 1)[0])}\s*:", generated, re.IGNORECASE | re.MULTILINE)
        ]
        return "\n".join(prefix + [generated]) if prefix else generated

    async def _inspect_context_target(self, request: AutopilotContextRequest) -> tuple[dict[str, Any], list[str]]:
        """Fetch a tiny, read-only public snapshot for AI context enrichment.

        This is deliberately separate from full Autopilot analysis: it follows
        at most two validated redirects, reads at most 128 KiB and extracts only
        public metadata. It never submits forms, executes scripts or forwards
        credentials, which keeps the "Improve with AI" button safe by default.
        """
        if (request.platform or "").strip().lower() != "web" or not request.target_url:
            return {}, []
        warnings: list[str] = []
        try:
            url = self.validate_web_url(
                request.target_url,
                allow_private=self.settings.APP_ENV == "local",
            )
            timeout = httpx.Timeout(8.0, connect=4.0)
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=timeout,
                headers={"User-Agent": "QTXpert-Autopilot/1.0 (safe context metadata)"},
            ) as client:
                request_url = url
                status_code = 0
                response_headers: httpx.Headers = httpx.Headers()
                response_encoding = "utf-8"
                body_bytes = b""
                for _ in range(3):
                    async with client.stream("GET", request_url) as response:
                        status_code = response.status_code
                        response_headers = response.headers
                        response_encoding = response.encoding or "utf-8"
                        if status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                        else:
                            location = None
                            chunks: list[bytes] = []
                            remaining = 128 * 1024
                            async for chunk in response.aiter_bytes():
                                if remaining <= 0:
                                    break
                                piece = chunk[:remaining]
                                if piece:
                                    chunks.append(piece)
                                    remaining -= len(piece)
                            body_bytes = b"".join(chunks)
                    if status_code not in {301, 302, 303, 307, 308} or not location:
                        break
                    request_url = self.validate_web_url(
                        urljoin(request_url, location),
                        allow_private=self.settings.APP_ENV == "local",
                    )
                if not status_code:
                    raise RuntimeError("No HTTP response")
            body = body_bytes.decode(response_encoding, errors="replace")
            title = re.search(r"<title[^>]*>(.*?)</title>", body, re.IGNORECASE | re.DOTALL)
            description = re.search(
                r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\'](.*?)["\']',
                body,
                re.IGNORECASE | re.DOTALL,
            )
            headings = re.findall(r"<h[1-3][^>]*>(.*?)</h[1-3]>", body, re.IGNORECASE | re.DOTALL)
            strip_tags = lambda value: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", value)).strip()
            snapshot = {
                "url": urlunparse((urlparse(request_url).scheme, urlparse(request_url).netloc, urlparse(request_url).path, "", "", ""))[:500],
                "status_code": status_code,
                "content_type": response_headers.get("content-type", "")[:120],
                "title": self._redact_context(strip_tags(title.group(1))[:240]) if title else None,
                "description": self._redact_context(strip_tags(description.group(1))[:500]) if description else None,
                "headings": [self._redact_context(strip_tags(item)[:160]) for item in headings[:12]],
            }
            if status_code >= 400:
                warnings.append(f"Website returned HTTP {status_code}; keep business conclusions pending.")
            return snapshot, warnings
        except Exception as exc:
            warnings.append(f"Public website metadata was unavailable: {type(exc).__name__}.")
            return {}, warnings

    async def generate_context(self, request: AutopilotContextRequest) -> AutopilotContextResponse:
        """Generate a safe business profile, with a deterministic fallback.

        Context generation is intentionally independent from APK analysis so a
        user can prepare/refine the profile before starting a run. The LLM is
        asked to preserve unknowns as placeholders and never to manufacture
        metrics, credentials or compliance evidence.
        """
        profile = get_profile(request.profile_id)
        baseline = default_context(
            request.application_name or request.build_name,
            request.platform,
            profile.id,
            target_url=request.target_url,
            build_name=request.build_name,
        )
        if request.mode == "default":
            scope = compile_scope(
                profile_id=profile.id,
                profile_name=profile.name,
                target_kind=request.platform,
                target_url=request.target_url,
                application_name=request.application_name or request.build_name,
                package_name=request.package_name,
                context=baseline,
                document_asset_ids=[str(value) for value in request.document_asset_ids],
                document_analysis_run_id=str(request.document_analysis_run_id) if request.document_analysis_run_id else None,
                document_context=request.document_context,
            )
            return AutopilotContextResponse(context=baseline, source="default", profile_id=profile.id, scope=scope)

        # The editable brief is user-controlled and is persisted by the
        # caller.  Redact it before including it in the enrichment prompt as
        # well as before returning the generated text.
        current = self._redact_context(request.current_context.strip())
        observed_target, target_warnings = await self._inspect_context_target(request)
        research_sources, research_warnings = await AutopilotResearchService().research(
            request,
            profile_name=profile.name,
        )
        safe_target_url = sanitize_target_url(request.target_url)
        prompt = {
            "application_name": request.application_name,
            "package_name": request.package_name,
            "platform": request.platform,
            "target_url": safe_target_url,
            "build_name": request.build_name,
            "observed_target_metadata": observed_target,
            "caller_observations": self._redact_context(
                json.dumps(request.observed_metadata, ensure_ascii=False)
            )[:3000],
            "focus": request.focus,
            "profile_id": profile.id,
            "profile_name": profile.name,
            "profile_description": profile.description,
            "profile_brief": profile.brief_context,
            "current_context": current[:8000],
            "default_profile": baseline,
            "public_reference_signals": [item.model_dump(mode="json") for item in research_sources[:6]],
            "document_context": self._redact_context(request.document_context[:8000]),
        }
        try:
            provider = get_llm_provider()
            response = await provider.complete(
                [
                    LLMMessage(
                        role="system",
                        content=(
                            "You are a senior QA and domain-compliance context editor for a website or mobile app. "
                            "Return strict JSON with one key, context, containing a concise (under 1,800 "
                            "characters) but complete "
                            "test context for an autonomous QA agent. Preserve facts supplied by the user, "
                            "use [TO CONFIRM] for unknowns, and never invent metrics, defects, credentials, "
                            "penetration-test results, regulatory approvals or data-residency evidence. "
                            "Keep payments, transfers, OTP and destructive actions approval-gated. Include "
                            "application overview, target audience, core features, critical journeys, "
                            "environment/device scope, test data and compliance/reporting expectations."
                            " Use public reference signals only as hypotheses: never copy an external site's claims as observed facts,"
                            " and keep the final scope concise with plain-language functional and non-functional sections."
                        ),
                    ),
                    LLMMessage(role="user", content=json.dumps(prompt, ensure_ascii=False)),
                ],
                temperature=0.1,
                max_tokens=2200,
                response_format_json=True,
            )
            data = json.loads(response.content)
            generated = self._redact_context(str(data.get("context") or "").strip())
            if generated:
                generated = self._ensure_context_identity(generated, baseline)
                generated = self._append_research_signals(generated, research_sources)
                scope = compile_scope(
                    profile_id=profile.id,
                    profile_name=profile.name,
                    target_kind=request.platform,
                    target_url=request.target_url,
                    application_name=request.application_name or request.build_name,
                    package_name=request.package_name,
                    context=generated,
                    document_asset_ids=[str(value) for value in request.document_asset_ids],
                    document_analysis_run_id=str(request.document_analysis_run_id) if request.document_analysis_run_id else None,
                    document_context=request.document_context,
                    research_sources=research_sources,
                )
                return AutopilotContextResponse(
                    context=generated[:2400],
                    source="ai",
                    profile_id=profile.id,
                    warning=" ".join(target_warnings + research_warnings) if (target_warnings + research_warnings) else None,
                    scope=scope,
                    research_sources=research_sources,
                )
        except Exception as exc:  # pragma: no cover - provider availability is environment-specific
            logger.info("Autopilot context AI generation unavailable: %s", exc)

        # For an "improve" request keep the user's text rather than silently
        # replacing it. For a blank request return the ready-to-use profile.
        fallback = self._redact_context(current or baseline)
        if current and not current.lower().startswith("profile category:"):
            fallback = f"Profile category: {profile.name}\n{self._redact_context(current)}"
        fallback = self._append_research_signals(fallback[:2400], research_sources)
        scope = compile_scope(
            profile_id=profile.id,
            profile_name=profile.name,
            target_kind=request.platform,
            target_url=request.target_url,
            application_name=request.application_name or request.build_name,
            package_name=request.package_name,
            context=fallback,
            document_asset_ids=[str(value) for value in request.document_asset_ids],
            document_analysis_run_id=str(request.document_analysis_run_id) if request.document_analysis_run_id else None,
            document_context=request.document_context,
            research_sources=research_sources,
        )
        return AutopilotContextResponse(
            context=fallback[:2400],
            source="fallback",
            profile_id=profile.id,
            warning=" ".join(target_warnings + research_warnings + ["AI context generation was unavailable; a safe deterministic profile was applied."]),
            scope=scope,
            research_sources=research_sources,
        )

    @staticmethod
    def _append_research_signals(context: str, sources: list[AutopilotScopeSource]) -> str:
        """Persist only short public source labels/URLs with the editable brief."""

        if not sources:
            return context[:2400]
        signal = "; ".join(
            f"{item.label} ({item.reference})"
            for item in sources[:4]
            if item.reference
        )
        if not signal:
            return context[:2400]
        # Keep the source trail separate from the prose so the scope compiler
        # and the report can distinguish public hypotheses from user claims.
        return f"{context[:2050].rstrip()}\nPublic reference signals (hypotheses, not evidence): {signal}"[:2400]

    @property
    def _durable_results_enabled(self) -> bool:
        """Use the database for deployed jobs while keeping local tests local.

        Render services normally set ``APP_ENV=production``. The connection
        string check is an additional safeguard for an existing service whose
        environment was created before that variable was added: a non-local
        database should still get durable Autopilot results.
        """
        if getattr(self.settings, "AUTOPILOT_DEGRADED_MODE_ENABLED", False):
            return False
        configured = getattr(self.settings, "AUTOPILOT_DB_PERSISTENCE_ENABLED", None)
        if configured is not None:
            return configured
        if self.settings.APP_ENV != "local":
            return True
        database_url = str(getattr(self.settings, "POSTGRES_URL", "")).lower()
        return not any(host in database_url for host in ("localhost", "127.0.0.1", "postgres:5432"))

    async def _persist_job(self, job: Dict[str, Any], analysis: Any = _MISSING) -> None:
        """Best-effort durable write; filesystem operation must never fail on DB hiccups."""
        if not self._durable_results_enabled or _persistence_circuit_open() or time.monotonic() < self._persistence_disabled_until:
            return

        async def persist_once() -> None:
            owner_id = uuid.UUID(str(job["owner_id"]))
            created_at = datetime.fromisoformat(str(job["created_at"]).replace("Z", "+00:00"))
            async with AsyncSessionLocal() as session:
                record = await session.scalar(
                    select(AutopilotJob).where(AutopilotJob.job_id == str(job["job_id"]))
                )
                if record is None:
                    record = AutopilotJob(
                        job_id=str(job["job_id"]),
                        owner_id=owner_id,
                        filename=str(job.get("filename", "application.apk")),
                        project_id=uuid.UUID(str(job["project_id"])) if job.get("project_id") else None,
                        created_at=created_at,
                    )
                    session.add(record)
                record.filename = str(job.get("filename", record.filename))
                record.owner_id = owner_id
                record.project_id = uuid.UUID(str(job["project_id"])) if job.get("project_id") else record.project_id
                record.target_kind = str(job.get("target_kind", getattr(record, "target_kind", "android")))
                record.target_url = job.get("target_url")
                record.profile_id = str(job.get("profile_id", getattr(record, "profile_id", "uae_fintech")) or "uae_fintech")[:80]
                record.surface_key = str(job.get("surface_key", getattr(record, "surface_key", "")) or "")[:64]
                record.surface_identity = str(job.get("surface_identity", getattr(record, "surface_identity", "")) or "")[:500]
                record.surface_version = int(job.get("surface_version", getattr(record, "surface_version", 1)) or 1)
                repository_asset_id = job.get("repository_asset_id")
                record.repository_asset_id = (
                    uuid.UUID(str(repository_asset_id)) if repository_asset_id else None
                )
                record.context = str(job.get("context", ""))[:8000]
                document_asset_ids = job.get("document_asset_ids")
                record.document_asset_ids = [str(value) for value in (document_asset_ids or [])][:20]
                document_analysis_run_id = job.get("document_analysis_run_id")
                record.document_analysis_run_id = (
                    uuid.UUID(str(document_analysis_run_id))
                    if document_analysis_run_id and _is_uuid(document_analysis_run_id)
                    else None
                )
                record.apk_path = job.get("apk_path")
                record.status = str(job.get("status", "uploaded"))
                record.stage = str(job.get("stage", "queued"))
                record.phase = str(job.get("phase") or phase_for_job(job))
                record.progress = int(job.get("progress", 0))
                record.error = job.get("error")
                if "setup_profile" in job:
                    record.setup_profile = job.get("setup_profile")
                if "plan" in job:
                    record.plan = job.get("plan")
                if "application_map" in job:
                    record.application_map = job.get("application_map")
                if "case_reviews" in job:
                    record.case_reviews = job.get("case_reviews")
                if "shared_generation_run_id" in job:
                    shared_run_id = job.get("shared_generation_run_id")
                    record.shared_generation_run_id = (
                        uuid.UUID(str(shared_run_id)) if shared_run_id and _is_uuid(shared_run_id) else None
                    )
                if analysis is not _MISSING:
                    record.analysis = analysis
                # Persist the bounded context-source index separately from the
                # analysis JSON. It is safe to query by project and lets the
                # UI distinguish used/unused evidence after a restart.
                scope_payload = None
                if isinstance(analysis, dict):
                    scope_payload = analysis.get("scope")
                elif analysis is not _MISSING and hasattr(analysis, "get"):
                    scope_payload = analysis.get("scope")
                if scope_payload is None and isinstance(job.get("analysis"), dict):
                    scope_payload = job["analysis"].get("scope")
                if isinstance(scope_payload, dict) and job.get("job_id"):
                    sources = scope_payload.get("sources") or []
                    await session.flush()
                    seen_source_ids: set[str] = set()
                    for raw_source in sources[:30]:
                        if not isinstance(raw_source, dict):
                            continue
                        source_id = str(raw_source.get("source_id") or raw_source.get("reference") or raw_source.get("label") or "")[:80]
                        if not source_id or source_id in seen_source_ids:
                            continue
                        seen_source_ids.add(source_id)
                        source_record = await session.scalar(
                            select(AutopilotContextSource).where(
                                AutopilotContextSource.autopilot_job_id == record.id,
                                AutopilotContextSource.source_id == source_id,
                            )
                        )
                        retrieved_at = raw_source.get("retrieved_at")
                        parsed_retrieved_at = None
                        if retrieved_at:
                            try:
                                parsed_retrieved_at = datetime.fromisoformat(str(retrieved_at).replace("Z", "+00:00"))
                            except (TypeError, ValueError):
                                parsed_retrieved_at = None
                        values = {
                            "job_id": str(job["job_id"]),
                            "owner_id": owner_id,
                            "project_id": record.project_id,
                            "kind": str(raw_source.get("kind") or "system")[:30],
                            "label": str(raw_source.get("label") or "Context source")[:180],
                            "reference": str(raw_source.get("reference") or "")[:500] or None,
                            "summary": str(raw_source.get("summary") or "")[:2000],
                            "confidence": float(raw_source.get("confidence", 0.5) or 0.5),
                            "trust_level": str(raw_source.get("trust_level") or "medium")[:12],
                            "observed": bool(raw_source.get("observed", False)),
                            "used": bool(raw_source.get("used", False)),
                            "influenced_plan_items": list(raw_source.get("influenced_plan_items") or [])[:50],
                            "influenced_test_ids": list(raw_source.get("influenced_test_ids") or [])[:100],
                            "retrieved_at": parsed_retrieved_at,
                        }
                        if source_record is None:
                            session.add(AutopilotContextSource(
                                autopilot_job_id=record.id,
                                source_id=source_id,
                                **values,
                            ))
                        else:
                            for key, value in values.items():
                                setattr(source_record, key, value)
                # Keep individually queryable plan/map revisions in addition
                # to the compact job snapshot used by legacy clients.
                if job.get("plan"):
                    await session.flush()
                    plan_payload = dict(job["plan"])
                    plan_version = int(plan_payload.get("version") or 1)
                    plan_record = await session.scalar(
                        select(AutopilotPlan).where(
                            AutopilotPlan.autopilot_job_id == record.id,
                            AutopilotPlan.version == plan_version,
                        )
                    )
                    if plan_record is None:
                        plan_record = AutopilotPlan(
                            autopilot_job_id=record.id,
                            job_id=str(job["job_id"]),
                            owner_id=owner_id,
                            project_id=record.project_id,
                            version=plan_version,
                            status=str(plan_payload.get("status") or "pending_review"),
                            plan=plan_payload,
                            generated_at=datetime.fromisoformat(
                                str(plan_payload.get("generated_at") or datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")
                            ),
                        )
                        session.add(plan_record)
                    else:
                        plan_record.status = str(plan_payload.get("status") or plan_record.status)
                        plan_record.plan = plan_payload
                if job.get("application_map"):
                    await session.flush()
                    map_payload = dict(job["application_map"])
                    map_version = int(map_payload.get("version") or 1)
                    map_record = await session.scalar(
                        select(AutopilotApplicationMapRecord).where(
                            AutopilotApplicationMapRecord.autopilot_job_id == record.id,
                            AutopilotApplicationMapRecord.version == map_version,
                        )
                    )
                    if map_record is None:
                        map_record = AutopilotApplicationMapRecord(
                            autopilot_job_id=record.id,
                            job_id=str(job["job_id"]),
                            owner_id=owner_id,
                            project_id=record.project_id,
                            version=map_version,
                            map=map_payload,
                            generated_at=datetime.fromisoformat(
                                str(map_payload.get("generated_at") or datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")
                            ),
                        )
                        session.add(map_record)
                    else:
                        map_record.map = map_payload
                await session.commit()

        attempts = max(1, min(3, int(getattr(self.settings, "AUTOPILOT_DB_RETRY_ATTEMPTS", 2))))
        backoff = max(0.05, float(getattr(self.settings, "AUTOPILOT_DB_RETRY_BACKOFF_SECONDS", 0.25)))
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                await persist_once()
                return
            except Exception as exc:  # pragma: no cover - provider/network specific
                last_error = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(backoff * (attempt + 1))
        # Do not turn a healthy APK analysis into a failed job just because the
        # optional result store is temporarily unavailable. Avoid repeatedly
        # waiting on a broken connection for the next minute.
        self._persistence_disabled_until = time.monotonic() + 60
        _disable_persistence_for()
        logger.warning(
            "Autopilot durable result write skipped after %d attempt(s); error_type=%s",
            attempts,
            type(last_error).__name__ if last_error is not None else "UnknownError",
        )

    async def _load_job_from_db(self, job_id: str) -> Dict[str, Any] | None:
        if not self._durable_results_enabled:
            return None
        if _persistence_circuit_open() or time.monotonic() < self._persistence_disabled_until:
            raise AutopilotStorageUnavailable(
                "Autopilot job storage is temporarily unavailable."
            )

        # A page restore makes several API calls for the same job at once.
        # Coalesce those reads so the burst uses one database connection.
        loop_key = id(asyncio.get_running_loop())
        cache_key = (loop_key, job_id)
        with _DURABLE_JOB_LOADS_GUARD:
            pending = _DURABLE_JOB_LOADS.get(cache_key)
            if pending is None or pending.done():
                pending = asyncio.create_task(self._read_job_from_db(job_id))
                _DURABLE_JOB_LOADS[cache_key] = pending

        try:
            return await asyncio.shield(pending)
        finally:
            if pending.done():
                with _DURABLE_JOB_LOADS_GUARD:
                    if _DURABLE_JOB_LOADS.get(cache_key) is pending:
                        _DURABLE_JOB_LOADS.pop(cache_key, None)

    async def _read_job_from_db(self, job_id: str) -> Dict[str, Any] | None:
        try:
            async with AsyncSessionLocal() as session:
                record = await session.scalar(
                    select(AutopilotJob).where(AutopilotJob.job_id == job_id)
                )
                if record is None:
                    return None
                result: Dict[str, Any] = {
                    "job_id": record.job_id,
                    "owner_id": str(record.owner_id),
                    "project_id": str(record.project_id) if record.project_id else None,
                    "filename": record.filename,
                    "target_kind": record.target_kind or "android",
                    "target_url": record.target_url,
                    "profile_id": getattr(record, "profile_id", None) or "uae_fintech",
                    "surface_key": getattr(record, "surface_key", None) or "",
                    "surface_identity": getattr(record, "surface_identity", None) or "",
                    "surface_version": int(getattr(record, "surface_version", None) or 1),
                    "repository_asset_id": str(record.repository_asset_id) if record.repository_asset_id else None,
                    "context": record.context or "",
                    "document_asset_ids": list(getattr(record, "document_asset_ids", None) or []),
                    "document_analysis_run_id": (
                        str(record.document_analysis_run_id)
                        if getattr(record, "document_analysis_run_id", None)
                        else None
                    ),
                    "apk_path": record.apk_path,
                    "status": record.status,
                    "stage": record.stage,
                    "phase": getattr(record, "phase", None) or phase_for_job({
                        "status": record.status,
                        "stage": record.stage,
                    }),
                    "shared_generation_run_id": (
                        str(record.shared_generation_run_id)
                        if getattr(record, "shared_generation_run_id", None)
                        else None
                    ),
                    "progress": record.progress,
                    "error": record.error,
                    "created_at": record.created_at.isoformat(),
                    "updated_at": record.updated_at.isoformat(),
                }
                if getattr(record, "setup_profile", None) is not None:
                    result["setup_profile"] = record.setup_profile
                if getattr(record, "plan", None) is not None:
                    result["plan"] = record.plan
                if getattr(record, "application_map", None) is not None:
                    result["application_map"] = record.application_map
                if getattr(record, "case_reviews", None) is not None:
                    result["case_reviews"] = record.case_reviews
                if record.analysis is not None:
                    result["analysis"] = record.analysis
                return result
        except Exception as exc:  # pragma: no cover - exercised by unavailable production DBs
            self._persistence_disabled_until = time.monotonic() + 60
            _disable_persistence_for()
            logger.warning(
                "Autopilot durable result read failed; error_type=%s",
                type(exc).__name__,
            )
            raise AutopilotStorageUnavailable(
                "Autopilot job storage is temporarily unavailable."
            ) from exc

    async def _latest_job_id_from_db(self, owner_id: str) -> str | None:
        if not self._durable_results_enabled:
            return None
        if _persistence_circuit_open() or time.monotonic() < self._persistence_disabled_until:
            raise AutopilotStorageUnavailable(
                "Autopilot job storage is temporarily unavailable."
            )
        try:
            async with AsyncSessionLocal() as session:
                return await session.scalar(
                    select(AutopilotJob.job_id)
                    .where(
                        AutopilotJob.owner_id == uuid.UUID(str(owner_id)),
                        AutopilotJob.status != "superseded",
                    )
                    .order_by(AutopilotJob.created_at.desc())
                    .limit(1)
                )
        except Exception as exc:  # pragma: no cover - exercised by unavailable production DBs
            self._persistence_disabled_until = time.monotonic() + 60
            _disable_persistence_for()
            logger.warning(
                "Autopilot durable latest-job read failed; error_type=%s",
                type(exc).__name__,
            )
            raise AutopilotStorageUnavailable(
                "Autopilot job storage is temporarily unavailable."
            ) from exc

    def _job_dir(self, job_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f-]{36}", job_id):
            raise ValueError("Invalid Autopilot job id")
        return self.root / job_id

    def _metadata_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "analysis.json"

    def _execution_dir(self, job_id: str) -> Path:
        """Return the per-job execution directory used as a local fallback."""
        return self._job_dir(job_id) / "executions"

    async def cleanup_local_staging(self) -> int:
        """Remove abandoned atomic-write files without touching job data.

        APK materialization and manifest updates write ``.part``/``.tmp``
        files before an atomic rename. A worker restart can leave those files
        behind; on a 512 MiB Render instance an abandoned 221 MB materialized
        build is expensive disk pressure even though it is not a durable source
        asset. This sweep is intentionally narrow: manifests, analyses,
        execution evidence and source artifacts are never selected.
        """
        ttl = max(300, int(getattr(self.settings, "AUTOPILOT_LOCAL_STAGING_TTL_SECONDS", 3600)))
        cutoff = time.time() - ttl
        root = self.root.resolve()

        def sweep() -> int:
            removed = 0
            try:
                paths = list(root.rglob("*"))
            except OSError:
                return 0
            for path in paths:
                if not path.is_file() or path.suffix.lower() not in {".part", ".tmp"}:
                    continue
                try:
                    resolved = path.resolve()
                    if resolved != root and root not in resolved.parents:
                        continue
                    if path.stat().st_mtime >= cutoff:
                        continue
                    path.unlink()
                    removed += 1
                except OSError:
                    logger.debug("Unable to remove stale Autopilot staging file %s", path, exc_info=True)
            return removed

        removed = await asyncio.to_thread(sweep)
        if removed:
            logger.info("Removed %d stale Autopilot staging file(s)", removed)
        return removed

    async def _persist_execution_file(
        self,
        result: AutopilotExecutionResult,
        request: AutopilotExecutionRequest,
    ) -> None:
        """Keep a local copy when the database is unavailable.

        Production requests are additionally persisted in PostgreSQL by the
        API route. The file fallback is intentionally one JSON file per run so
        repeated smoke attempts never overwrite one another.
        """
        try:
            execution_dir = self._execution_dir(result.job_id)
            await asyncio.to_thread(execution_dir.mkdir, parents=True, exist_ok=True)
            payload = {
                "execution_id": str(result.execution_id),
                "request": request.model_dump(mode="json"),
                "result": result.model_dump(mode="json"),
            }
            path = execution_dir / f"{result.execution_id}.json"
            await asyncio.to_thread(path.write_text, json.dumps(payload, indent=2), "utf-8")
        except Exception as exc:  # pragma: no cover - defensive local fallback
            logger.warning("Autopilot execution file write skipped: %s", exc)

    async def list_execution_files(self, job_id: str) -> list[dict[str, Any]]:
        """Read filesystem fallback execution records in newest-first order."""
        directory = self._execution_dir(job_id)
        if not directory.exists():
            return []

        def read_all() -> list[dict[str, Any]]:
            records: list[dict[str, Any]] = []
            for path in directory.glob("*.json"):
                try:
                    payload = json.loads(path.read_text("utf-8"))
                    if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
                        records.append(payload)
                except (OSError, ValueError):
                    continue
            records.sort(
                key=lambda item: str(item.get("result", {}).get("started_at", "")),
                reverse=True,
            )
            return records

        return await asyncio.to_thread(read_all)

    async def save_upload(
        self,
        filename: str,
        data: bytes,
        owner_id: str,
        context: str = "",
        *,
        target_kind: str | None = None,
        project_id: str | None = None,
        document_asset_ids: list[str] | None = None,
        document_analysis_run_id: str | None = None,
        profile_id: str = "uae_fintech",
        surface_key: str = "",
        surface_identity: str = "",
        surface_version: int = 1,
    ) -> tuple[str, Path]:
        job_id = str(uuid4())
        job_dir = self._job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=False)
        safe_name = Path(filename).name or "application.apk"
        artifact_path = job_dir / safe_name
        await asyncio.to_thread(artifact_path.write_bytes, data)
        kind = target_kind or ("ios" if safe_name.lower().endswith(".ipa") else "android")
        seed = {
            "job_id": job_id,
            "owner_id": owner_id,
            "project_id": project_id,
            "filename": safe_name,
            "target_kind": kind,
            "target_url": None,
            "profile_id": profile_id,
            "surface_key": surface_key,
            "surface_identity": surface_identity,
            "surface_version": surface_version,
            "context": context[:8000],
            "document_asset_ids": [str(value) for value in (document_asset_ids or [])][:20],
            "document_analysis_run_id": str(document_analysis_run_id) if document_analysis_run_id else None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "apk_path": str(artifact_path),
            "status": "uploaded",
            "stage": "queued",
            "phase": "draft",
            "progress": 5,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await asyncio.to_thread((job_dir / "job.json").write_text, json.dumps(seed, indent=2), "utf-8")
        await self._persist_job(seed)
        return job_id, artifact_path

    async def save_upload_stream(
        self,
        filename: str,
        upload: Any,
        owner_id: str,
        context: str = "",
        max_bytes: int = 0,
        *,
        target_kind: str | None = None,
        project_id: str | None = None,
        document_asset_ids: list[str] | None = None,
        document_analysis_run_id: str | None = None,
        profile_id: str = "uae_fintech",
        surface_key: str = "",
        surface_identity: str = "",
        surface_version: int = 1,
    ) -> tuple[str, Path]:
        """Persist an UploadFile incrementally instead of duplicating it in memory.

        Starlette already spools large multipart bodies to a temporary file, so
        reading one bounded chunk at a time and writing directly to the job file
        keeps the process memory stable even for the 300 MB product limit.
        """
        job_id = str(uuid4())
        job_dir = self._job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=False)
        safe_name = Path(filename).name or "application.apk"
        artifact_path = job_dir / safe_name
        kind = target_kind or ("ios" if safe_name.lower().endswith(".ipa") else "android")
        total = 0
        handle = None
        try:
            handle = await asyncio.to_thread(artifact_path.open, "wb")
            while chunk := await upload.read(1024 * 1024):
                total += len(chunk)
                if max_bytes and total > max_bytes:
                    raise AutopilotUploadTooLarge(
                        f"Mobile artifact exceeds the {max_bytes // (1024 * 1024)}MB Autopilot upload limit"
                    )
                await asyncio.to_thread(handle.write, chunk)
            await asyncio.to_thread(handle.flush)
            if total < 1024:
                raise AutopilotUploadInvalid("APK file is empty or invalid")
            seed = {
                "job_id": job_id,
                "owner_id": owner_id,
                "project_id": project_id,
                "filename": safe_name,
                "target_kind": kind,
                "target_url": None,
                "profile_id": profile_id,
                "surface_key": surface_key,
                "surface_identity": surface_identity,
                "surface_version": surface_version,
                "context": context[:8000],
                "document_asset_ids": [str(value) for value in (document_asset_ids or [])][:20],
                "document_analysis_run_id": str(document_analysis_run_id) if document_analysis_run_id else None,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "apk_path": str(artifact_path),
                "status": "uploaded",
                "stage": "queued",
                "phase": "draft",
                "progress": 5,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            await asyncio.to_thread((job_dir / "job.json").write_text, json.dumps(seed, indent=2), "utf-8")
            await self._persist_job(seed)
            return job_id, artifact_path
        except Exception:
            if handle is not None:
                await asyncio.to_thread(handle.close)
                handle = None
            await asyncio.to_thread(shutil.rmtree, job_dir, ignore_errors=True)
            raise
        finally:
            if handle is not None:
                await asyncio.to_thread(handle.close)

    async def save_reused_asset_job(
        self,
        filename: str,
        owner_id: str,
        repository_asset_id: str | UUID,
        context: str = "",
        *,
        target_kind: str | None = None,
        project_id: str | None = None,
        document_asset_ids: list[str] | None = None,
        document_analysis_run_id: str | None = None,
        profile_id: str = "uae_fintech",
        surface_key: str = "",
        surface_identity: str = "",
        surface_version: int = 1,
    ) -> tuple[str, Path]:
        """Create a job for a repository asset without blocking on its bytes.

        Reusing a large APK/IPA used to materialize the whole object and then
        stream it into a second job file before returning the HTTP 202. On a
        hosted service that transfer can outlive the proxy timeout. Persist a
        queued manifest first; the route schedules materialization and analysis
        after the response, while the repository asset remains the durable
        source of truth.
        """
        job_id = str(uuid4())
        job_dir = self._job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=False)
        safe_name = Path(filename).name or "application.apk"
        artifact_path = job_dir / safe_name
        kind = target_kind or ("ios" if safe_name.lower().endswith(".ipa") else "android")
        seed = {
            "job_id": job_id,
            "owner_id": owner_id,
            "project_id": project_id,
            "filename": safe_name,
            "target_kind": kind,
            "target_url": None,
            "profile_id": profile_id,
            "surface_key": surface_key,
            "surface_identity": surface_identity,
            "surface_version": surface_version,
            "context": context[:8000],
            "document_asset_ids": [str(value) for value in (document_asset_ids or [])][:20],
            "document_analysis_run_id": str(document_analysis_run_id) if document_analysis_run_id else None,
            "repository_asset_id": str(repository_asset_id),
            "artifact_materialization": "queued",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "apk_path": str(artifact_path),
            "status": "uploaded",
            "stage": "queued",
            "phase": "draft",
            "progress": 5,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await asyncio.to_thread((job_dir / "job.json").write_text, json.dumps(seed, indent=2), "utf-8")
        await self._persist_job(seed)
        return job_id, artifact_path

    async def save_web_target(
        self,
        target_url: str,
        owner_id: str,
        context: str = "",
        *,
        project_id: str | None = None,
        document_asset_ids: list[str] | None = None,
        document_analysis_run_id: str | None = None,
        profile_id: str = "uae_fintech",
        surface_key: str = "",
        surface_identity: str = "",
        surface_version: int = 1,
    ) -> str:
        """Create a durable URL job without copying website data to storage."""
        url = self.validate_web_url(target_url, allow_private=self.settings.APP_ENV == "local")
        job_id = str(uuid4())
        job_dir = self._job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=False)
        parsed = urlparse(url)
        filename = (parsed.hostname or "website")[:240]
        seed = {
            "job_id": job_id,
            "owner_id": owner_id,
            "project_id": project_id,
            "filename": filename,
            "target_kind": "web",
            "target_url": url,
            "profile_id": profile_id,
            "surface_key": surface_key,
            "surface_identity": surface_identity,
            "surface_version": surface_version,
            "context": context[:8000],
            "document_asset_ids": [str(value) for value in (document_asset_ids or [])][:20],
            "document_analysis_run_id": str(document_analysis_run_id) if document_analysis_run_id else None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "uploaded",
            "stage": "queued",
            "phase": "draft",
            "progress": 5,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await asyncio.to_thread((job_dir / "job.json").write_text, json.dumps(seed, indent=2), "utf-8")
        await self._persist_job(seed)
        return job_id

    async def update_job(self, job_id: str, **changes: Any) -> Dict[str, Any]:
        path = self._job_dir(job_id) / "job.json"
        async with _job_update_lock(path):
            job = await self.load_job(job_id)
            if "phase" in changes:
                current_phase = str(job.get("phase") or phase_for_job(job))
                changes["phase"] = transition_phase(current_phase, str(changes["phase"]))
                changes["phase_updated_at"] = datetime.now(timezone.utc).isoformat()
            job.update(changes)
            job["updated_at"] = datetime.now(timezone.utc).isoformat()
            if path.parent.exists():
                # Unique staging paths prevent unrelated writers from racing
                # to replace the same .tmp file. The per-job lock also keeps
                # partial updates from overwriting each other's manifest keys.
                temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
                try:
                    await asyncio.to_thread(temporary.write_text, json.dumps(job, indent=2), "utf-8")
                    await asyncio.to_thread(temporary.replace, path)
                finally:
                    if temporary.exists():
                        await asyncio.to_thread(temporary.unlink)
            # The JSON manifest and analysis snapshot are both local fallbacks in
            # degraded mode. Whenever a caller supplies a replacement analysis,
            # update the snapshot atomically as well; otherwise a resumed input
            # checkpoint can be overwritten by the older pending analysis after a
            # process restart even though the job status is already analyzed.
            persisted_analysis = changes.get("analysis", _MISSING)
            if persisted_analysis is not _MISSING:
                if hasattr(persisted_analysis, "model_dump_json"):
                    analysis_json = persisted_analysis.model_dump_json(indent=2)
                else:
                    analysis_json = json.dumps(persisted_analysis, indent=2)
                metadata_path = self._metadata_path(job_id)
                if metadata_path.parent.exists():
                    temporary_metadata = metadata_path.with_name(f"{metadata_path.name}.{uuid.uuid4().hex}.tmp")
                    try:
                        await asyncio.to_thread(temporary_metadata.write_text, analysis_json, "utf-8")
                        await asyncio.to_thread(temporary_metadata.replace, metadata_path)
                    finally:
                        if temporary_metadata.exists():
                            await asyncio.to_thread(temporary_metadata.unlink)
            # Keep the JSON analysis and setup checkpoint in sync with the durable
            # job row. This matters after a Render restart, where the local
            # manifest is intentionally disposable.
            await self._persist_job(job, analysis=persisted_analysis)
            return job

    async def get_job_status(self, job_id: str) -> AutopilotJobStatus:
        job = await self.load_job(job_id)
        target_kind = str(job.get("target_kind") or ("ios" if str(job.get("filename", "")).lower().endswith(".ipa") else "android"))
        analysis = None
        if job.get("status") in {"analyzed", "waiting_for_input", "superseded"}:
            try:
                analysis = await self.load_analysis(job_id)
            except FileNotFoundError:
                await self.update_job(job_id, status="failed", stage="failed", error="Analysis result is missing")
                job = await self.load_job(job_id)
        elif job.get("status") in {"uploaded", "analyzing"}:
            # A Render deploy replaces the container filesystem. Do not leave a
            # durable in-flight job polling forever when its artifact is gone.
            apk_path = job.get("apk_path")
            repository_asset_available = bool(job.get("repository_asset_id"))
            target_available = (
                bool(job.get("target_url"))
                if target_kind == "web"
                else bool(apk_path and Path(apk_path).is_file()) or repository_asset_available
            )
            if not target_available:
                await self.update_job(
                    job_id,
                    status="failed",
                    stage="failed",
                    progress=100,
                    error=(
                        "The website target is no longer available after a service restart. Please submit the URL again."
                        if target_kind == "web"
                        else "The uploaded mobile artifact is no longer available after a service restart. Please upload it again."
                    ),
                )
                job = await self.load_job(job_id)
        persisted_phase = phase_for_job(job)
        status_phase = status_phase_for_job(job)
        if analysis is not None and status_phase != persisted_phase:
            analysis = analysis.model_copy(update={"phase": status_phase})
        artifact_path = job.get("apk_path")
        document_asset_ids: list[uuid.UUID] = []
        for value in job.get("document_asset_ids", []) or []:
            try:
                document_asset_ids.append(uuid.UUID(str(value)))
            except (TypeError, ValueError):
                continue
        document_analysis_run_id = None
        if job.get("document_analysis_run_id") and _is_uuid(job.get("document_analysis_run_id")):
            document_analysis_run_id = uuid.UUID(str(job["document_analysis_run_id"]))
        manifest_requests = list(job.get("input_requests") or [])
        input_requests = manifest_requests or list(analysis.input_requests if analysis else [])
        # After Runtime Discovery the field-level requests live in the setup
        # profile. Merge them into the status response as a fallback so a
        # refresh or a transient setup read still exposes the input banner.
        setup_snapshot = job.get("setup_profile") or {}
        if isinstance(setup_snapshot, dict):
            setup_requests = [
                *list(setup_snapshot.get("input_requests") or []),
                *list(setup_snapshot.get("runtime_input_requests") or []),
            ]
            known_keys = {
                str(item.get("key"))
                for item in input_requests
                if isinstance(item, dict) and item.get("key")
            }
            for item in setup_requests:
                key = str(item.get("key")) if isinstance(item, dict) and item.get("key") else ""
                if key and key not in known_keys:
                    input_requests.append(item)
                    known_keys.add(key)
        saved_instructions, profile_context = saved_run_brief(job)
        return AutopilotJobStatus(
            job_id=job_id,
            filename=job["filename"],
            status=job.get("status", "uploaded"),
            target_kind=target_kind,
            target_url=job.get("target_url"),
            profile_id=str(job.get("profile_id") or "uae_fintech"),
            report_tab_key=build_report_tab_key(
                str(job.get("surface_key") or ""),
                int(job.get("surface_version") or 1),
                job_id,
            ),
            surface_key=str(job.get("surface_key") or ""),
            surface_identity=str(job.get("surface_identity") or ""),
            surface_version=int(job.get("surface_version") or 1),
            repository_asset_id=UUID(str(job["repository_asset_id"])) if job.get("repository_asset_id") and _is_uuid(job.get("repository_asset_id")) else None,
            stage=job.get("stage", "queued"),
            progress=int(job.get("progress", 0)),
            created_at=job["created_at"],
            updated_at=job.get("updated_at", job["created_at"]),
            context=str(job.get("context", "")),
            saved_run_instructions=saved_instructions,
            test_data_selection=setup_snapshot.get("test_data_selection") if isinstance(setup_snapshot, dict) else None,
            profile_context=profile_context,
            document_asset_ids=document_asset_ids,
            document_analysis_run_id=document_analysis_run_id,
            artifact_available=(
                bool(job.get("target_url"))
                if target_kind == "web"
                else bool(artifact_path and Path(artifact_path).is_file()) or bool(job.get("repository_asset_id"))
            ),
            error=job.get("error"),
            analysis=analysis,
            checkpoint_stage=str(job.get("checkpoint_stage") or (analysis.checkpoint_stage if analysis else "queued")),
            checkpoint_message=job.get("checkpoint_message"),
            input_requests=input_requests,
            phase=status_phase,
            phase_updated_at=job.get("phase_updated_at") or job.get("updated_at"),
            generation_plan=(
                AutopilotGenerationPlan.model_validate(job["plan"])
                if isinstance(job.get("plan"), dict)
                else (analysis.generation_plan if analysis else None)
            ),
            application_map=(
                AutopilotApplicationMap.model_validate(job["application_map"])
                if isinstance(job.get("application_map"), dict)
                else (analysis.application_map if analysis else None)
            ),
            case_reviews={
                str(key): str(value)
                for key, value in (job.get("case_reviews") or {}).items()
                if key and value
            },
        )

    async def get_latest_job_status(self, owner_id: str) -> AutopilotJobStatus | None:
        """Return the newest job owned by a user, if one has been uploaded."""
        # Prefer the database in deployed environments. This is what makes a
        # completed result survive a Render deploy; the local scan remains a
        # fast path for development and for the APK artifact itself.
        job_id = await self._latest_job_id_from_db(owner_id)
        if not job_id:
            job_id = await asyncio.to_thread(self._latest_job_id_sync, owner_id)
        if not job_id:
            return None
        return await self.get_job_status(job_id)

    async def list_local_jobs(self, owner_id: str, project_id: str | None = None) -> list[Dict[str, Any]]:
        """Read local job manifests for degraded-mode history and duplicate checks."""
        def read_all() -> list[Dict[str, Any]]:
            jobs: list[Dict[str, Any]] = []
            try:
                entries = list(self.root.iterdir())
            except OSError:
                return jobs
            for job_dir in entries:
                if not job_dir.is_dir() or job_dir.name.startswith("_"):
                    continue
                try:
                    job = json.loads((job_dir / "job.json").read_text("utf-8"))
                except (OSError, ValueError):
                    continue
                # Older manifests did not persist a surface identity. Read
                # only the analysis digest needed to reconstruct one; do not
                # load the full test plan into the history response.
                if not job.get("surface_identity"):
                    try:
                        analysis = json.loads((job_dir / "analysis.json").read_text("utf-8"))
                        if isinstance(analysis, dict) and analysis.get("sha256"):
                            job["_analysis_sha256"] = str(analysis["sha256"])
                    except (OSError, ValueError):
                        pass
                if str(job.get("owner_id")) != str(owner_id):
                    continue
                if project_id and str(job.get("project_id") or "") != str(project_id):
                    continue
                jobs.append(job)
            jobs.sort(key=lambda item: str(item.get("created_at", "")), reverse=True)
            return jobs
        return await asyncio.to_thread(read_all)

    def _latest_job_id_sync(self, owner_id: str) -> str | None:
        latest: tuple[str, str] | None = None
        try:
            entries = list(self.root.iterdir())
        except OSError:
            return None
        for job_dir in entries:
            if not job_dir.is_dir():
                continue
            try:
                job = json.loads((job_dir / "job.json").read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if str(job.get("owner_id")) != owner_id or not job.get("job_id") or job.get("status") == "superseded":
                continue
            created_at = str(job.get("created_at", ""))
            if latest is None or created_at > latest[0]:
                latest = (created_at, str(job["job_id"]))
        return latest[1] if latest else None

    async def analyze_safely(self, job_id: str) -> None:
        async with watch_stop_request(job_id, enabled=self._durable_results_enabled):
            await self._run_initial_analysis(job_id)

    async def _run_initial_analysis(self, job_id: str) -> None:
        started = time.perf_counter()
        acquired = False
        try:
            check_stop_requested()
            await asyncio.to_thread(_ANALYSIS_SLOT.acquire)
            acquired = True
            check_stop_requested()
            job = await self.load_job(job_id)
            target_kind = str(job.get("target_kind") or "android")
            await self.update_job(
                job_id,
                status="analyzing",
                stage="fetching_website" if target_kind == "web" else "reading_mobile_artifact",
                progress=15,
                phase="preflight",
                error=None,
            )
            await asyncio.wait_for(self.analyze(job_id), timeout=self.settings.AUTOPILOT_ANALYSIS_TIMEOUT_SECONDS)
            check_stop_requested()
            analysis = await self.load_analysis(job_id)
            has_deferred_cases = any(
                test.requires_auth
                or test.requires_test_data
                or test.bucket in {"uat", "integration", "sit"}
                for test in analysis.tests
            )
            # Static analysis is only the inventory phase.  For every supported
            # target with a generated plan, hand off to Runtime Discovery even
            # when the static plan contains no executable smoke case.  This is
            # what lets Autopilot invoke the app/site, detect the real sign-in
            # form, and ask for the exact User ID/password before it requests
            # secondary UAT/SIT data.  The discovery runner remains bounded and
            # never submits destructive business actions.
            if (analysis.tests or analysis.scope_modules) and target_kind in {"android", "ios", "web"}:
                ready = analysis.model_copy(update={"checkpoint_stage": "ready_for_discovery", "input_requests": []})
                await asyncio.to_thread(self._metadata_path(job_id).write_text, ready.model_dump_json(indent=2), "utf-8")
                await self.update_job(
                    job_id, status="analyzed", stage="ready_for_discovery", progress=100,
                    checkpoint_stage="ready_for_discovery", input_requests=[],
                    checkpoint_message=(
                        "Ready for Runtime Discovery. Autopilot will inspect the target first, "
                        "then ask for the exact sign-in and field inputs it observes."
                    ),
                    analysis=ready.model_dump(mode="json"),
                )
                return
            # The first pass deliberately stops at a durable checkpoint when
            # any generated case needs credentials, seeded data, acceptance
            # criteria or an API oracle.  This prevents an apparently complete
            # report from being produced without the customer's approval.
            if has_deferred_cases:
                from app.schemas.autopilot import AutopilotSetupProfile
                from app.services.autopilot_ir import build_input_requests

                raw_setup = dict(job.get("setup_profile") or {})
                setup = None
                if raw_setup:
                    raw_setup["job_id"] = job_id
                    setup = AutopilotSetupProfile.model_validate(raw_setup)
                requests = [
                    item
                    for item in build_input_requests(analysis, setup)
                    if (not setup or (setup.input_decisions or {}).get(item.key) != "skip")
                    and is_blocking_input_request(item)
                ]
                if not requests and setup is not None:
                    ready_analysis = analysis.model_copy(
                        update={"checkpoint_stage": "ready_for_discovery", "input_requests": []}
                    )
                    await asyncio.to_thread(
                        self._metadata_path(job_id).write_text,
                        ready_analysis.model_dump_json(indent=2),
                        "utf-8",
                    )
                    await self.update_job(
                        job_id,
                        status="analyzed",
                        stage="ready_for_discovery",
                        progress=100,
                        checkpoint_stage="ready_for_discovery",
                        checkpoint_message=(
                            "Saved setup references confirmed. Run Runtime Discovery to map screens and controls before semantic execution."
                        ),
                        input_requests=[],
                        setup_profile=setup.model_copy(
                            update={
                                "last_validated_at": datetime.now(timezone.utc).isoformat(),
                                "checkpoint_stage": "ready_for_discovery",
                                "checkpoint_message": "Saved setup references confirmed. Runtime Discovery is the next step.",
                                "input_requests": [],
                                "missing_fields": [],
                            }
                        ).model_dump(mode="json"),
                        analysis=ready_analysis.model_dump(mode="json"),
                    )
                    logger.info(
                        "Autopilot analysis resumed with saved setup job_id=%s duration_seconds=%.2f",
                        job_id,
                        time.perf_counter() - started,
                    )
                    return
                checkpoint_analysis = analysis.model_copy(
                    update={
                        "checkpoint_stage": "input_collection",
                        "input_requests": requests,
                    }
                )
                await asyncio.to_thread(
                    self._metadata_path(job_id).write_text,
                    checkpoint_analysis.model_dump_json(indent=2),
                    "utf-8",
                )
                await self.update_job(
                    job_id,
                    status="waiting_for_input",
                    stage="input_collection",
                    progress=75,
                    checkpoint_stage="input_collection",
                    checkpoint_message=(
                        "Analysis paused safely. Confirm approved non-production references "
                        "before authenticated, data-dependent or UAT cases continue."
                    ),
                    input_requests=[item.model_dump(mode="json") for item in requests],
                    analysis=checkpoint_analysis.model_dump(mode="json"),
                )
                logger.info(
                    "Autopilot analysis paused for setup job_id=%s requests=%s duration_seconds=%.2f",
                    job_id,
                    len(requests),
                    time.perf_counter() - started,
                )
            else:
                await self.update_job(
                    job_id,
                    status="analyzed",
                    stage="complete",
                    progress=100,
                    checkpoint_stage="complete",
                    checkpoint_message=None,
                )
                logger.info("Autopilot analysis completed job_id=%s duration_seconds=%.2f", job_id, time.perf_counter() - started)
        except AutopilotStopped:
            await self.update_job(job_id, status="stopped", stage="stopped", error=None)
        except asyncio.TimeoutError:
            message = (
                f"Autopilot analysis exceeded {self.settings.AUTOPILOT_ANALYSIS_TIMEOUT_SECONDS}s. "
                "The job was stopped safely; retry with a bounded website target or a smaller/deep-parse-safe artifact."
            )
            logger.error("Autopilot analysis timed out job_id=%s after %.2fs", job_id, time.perf_counter() - started)
            await self.update_job(job_id, status="failed", stage="failed", progress=100, error=message)
        except Exception as exc:
            logger.exception("Autopilot analysis failed job_id=%s", job_id)
            await self.update_job(
                job_id,
                status="failed",
                stage="failed",
                progress=100,
                error=f"{type(exc).__name__}: {exc}"[:1000],
            )
        finally:
            if acquired:
                _ANALYSIS_SLOT.release()

    async def _load_analysis_for_resume(self, job_id: str) -> AutopilotAnalysis:
        """Load a checkpoint snapshot, rebuilding it when only the source remains.

        Render's filesystem is disposable.  A job can therefore retain its
        repository-backed APK/IPA (or URL) while the per-job ``analysis.json``
        snapshot was lost during an instance replacement.  Treat that as a
        recoverable checkpoint: the resume worker replays the bounded analysis
        once, instead of marking the job failed and making the user start over.
        """
        try:
            return await self.load_analysis(job_id)
        except FileNotFoundError:
            job = await self.load_job(job_id)
            target_kind = str(job.get("target_kind") or "android").lower()
            artifact_path = Path(str(job.get("apk_path") or ""))
            source_available = target_kind == "web" or artifact_path.is_file()
            if not source_available:
                raise
            logger.warning(
                "Autopilot analysis snapshot missing; rebuilding from source job_id=%s target_kind=%s",
                job_id,
                target_kind,
            )
            return await self.analyze(job_id)

    async def resume_analysis(self, job_id: str, *, allow_runtime_discovery: bool = False) -> None:
        """Resume a checkpointed analysis after setup references are confirmed.

        References are checked against the same IR readiness rules used by the
        automation compiler.  No secret is read or copied into the job.  The
        first runtime-discovery pass is allowed to proceed while non-secret
        plan references are still pending: the live app must be inspected
        before QTXpert can know which credentials and field values it actually
        needs.  Credential checkpoints remain a hard stop.
        """

        started = time.perf_counter()
        acquired = False
        try:
            await asyncio.to_thread(_ANALYSIS_SLOT.acquire)
            acquired = True
            analysis = await self._load_analysis_for_resume(job_id)
            # ``analyze`` may have refreshed the manifest while rebuilding a
            # missing snapshot. Read it again so the latest setup checkpoint is
            # used for the readiness calculation below.
            job = await self.load_job(job_id)
            from app.schemas.autopilot import AutopilotSetupProfile
            from app.services.autopilot_ir import build_input_requests

            raw_setup = dict(job.get("setup_profile") or {})
            raw_setup["job_id"] = job_id
            setup = AutopilotSetupProfile.model_validate(raw_setup)
            requests = [
                item
                for item in build_input_requests(analysis, setup)
                if (not setup or (setup.input_decisions or {}).get(item.key) != "skip")
                and is_blocking_input_request(item)
            ]
            pending_runtime_credentials = [
                item
                for item in (setup.runtime_input_requests or [])
                if item.category == "credential" and item.status == "pending"
            ]
            if pending_runtime_credentials or (requests and not allow_runtime_discovery):
                checkpoint_requests = [*pending_runtime_credentials, *requests]
                checkpoint_analysis = analysis.model_copy(
                    update={"checkpoint_stage": "input_collection", "input_requests": checkpoint_requests}
                )
                await asyncio.to_thread(
                    self._metadata_path(job_id).write_text,
                    checkpoint_analysis.model_dump_json(indent=2),
                    "utf-8",
                )
                await self.update_job(
                    job_id,
                    status="waiting_for_input",
                    stage="input_collection",
                    progress=75,
                    checkpoint_stage="input_collection",
                    checkpoint_message="Additional approved setup references are still required before continuation.",
                    input_requests=[item.model_dump(mode="json") for item in checkpoint_requests],
                    analysis=checkpoint_analysis.model_dump(mode="json"),
                )
                return

            # Keep the durable plan requests in the setup profile for the next
            # checkpoint, but clear the job/analysis-level request list while
            # the target is being explored. Runtime Discovery will rehydrate
            # and merge the plan plus field-level requests after each pass.
            setup_checkpoint = setup.model_copy(
                update={
                    "last_validated_at": datetime.now(timezone.utc).isoformat(),
                    "checkpoint_stage": "ready_for_discovery",
                    "checkpoint_message": (
                        "Runtime Discovery is the next step; remaining plan references will be requested after the live map."
                    ),
                    "input_requests": [],
                }
            )
            await self.update_job(
                job_id,
                status="analyzed",
                stage="ready_for_discovery",
                progress=100,
                checkpoint_stage="ready_for_discovery",
                checkpoint_message=(
                    "Setup references confirmed. Run Runtime Discovery to map screens and controls, "
                    "then execute the safe deterministic suite."
                ),
                input_requests=[],
                setup_profile=setup_checkpoint.model_dump(mode="json"),
                analysis=analysis.model_copy(
                    update={"checkpoint_stage": "ready_for_discovery", "input_requests": []}
                ).model_dump(mode="json"),
            )
            logger.info(
                "Autopilot checkpoint resumed job_id=%s duration_seconds=%.2f",
                job_id,
                time.perf_counter() - started,
            )
        except AutopilotStopped:
            await self.update_job(job_id, status="analyzed", stage="stopped", error=None)
        except Exception as exc:
            logger.exception("Autopilot checkpoint resume failed job_id=%s", job_id)
            await self.update_job(
                job_id,
                status="failed",
                stage="failed",
                progress=100,
                error=f"{type(exc).__name__}: {exc}"[:1000],
            )
        finally:
            if acquired:
                _ANALYSIS_SLOT.release()

    async def load_job(self, job_id: str) -> Dict[str, Any]:
        path = self._job_dir(job_id) / "job.json"
        if path.exists():
            return json.loads(await asyncio.to_thread(path.read_text, "utf-8"))
        durable = await self._load_job_from_db(job_id)
        if durable is None:
            raise FileNotFoundError(job_id)
        return durable

    async def load_analysis(self, job_id: str) -> AutopilotAnalysis:
        path = self._metadata_path(job_id)
        if path.exists():
            return AutopilotAnalysis.model_validate_json(await asyncio.to_thread(path.read_text, "utf-8"))
        durable = await self._load_job_from_db(job_id)
        if not durable or durable.get("analysis") is None:
            raise FileNotFoundError(job_id)
        return AutopilotAnalysis.model_validate(durable["analysis"])

    async def analyze(self, job_id: str) -> AutopilotAnalysis:
        job = await self.load_job(job_id)
        setup = job.get("setup_profile") or {}
        scope_modules = list(setup.get("scope_modules") or [])
        context_text = str(job.get("context") or "").strip()
        target_kind = str(job.get("target_kind") or ("ios" if str(job.get("filename", "")).lower().endswith(".ipa") else "android"))
        if target_kind == "web":
            metadata = await self._analyze_web(str(job.get("target_url") or ""))
        elif target_kind == "ios":
            metadata = await asyncio.to_thread(self._analyze_ipa_sync, Path(job["apk_path"]))
        else:
            metadata = await asyncio.to_thread(self._analyze_apk_sync, Path(job["apk_path"]))
        check_stop_requested()
        await self.update_job(job_id, status="analyzing", stage="reviewing_scope", progress=45)
        deterministic_tests = self._build_deterministic_tests(metadata)
        deterministic_tests = self._filter_tests_for_requested_scope(deterministic_tests, context_text)
        confirmed = business_context(AutopilotBusinessAnswer.model_validate(item) for item in setup.get("business_answers") or [])
        planning_context = f"{context_text[:5200]}\n\nConfirmed business outcomes\n{confirmed}" if confirmed else context_text
        await self.update_job(job_id, status="analyzing", stage="designing_tests", progress=65)
        enrichment = await self._enrich_with_ai(metadata, planning_context)
        check_stop_requested()
        ai_enrichment_used = bool(enrichment.pop("_ai_used", False))
        await self.update_job(job_id, status="analyzing", stage="finalizing", progress=90)

        # The LLM may describe context-scoped journeys, but the initial pass
        # has no runtime controls with which to prove them.  Keep only safe,
        # evidence-neutral AI cases until discovery observes the corresponding
        # surface; otherwise a profile word such as "investment" or "SIP"
        # would become an invented checkpoint.
        ai_tests, held_back_ai_cases = self._filter_unobserved_ai_tests(
            enrichment.get("tests", []), metadata
        )
        tests = deterministic_tests + ai_tests
        deduped: list[AutopilotTest] = []
        seen: set[str] = set()
        for test in tests:
            key = re.sub(r"\W+", " ", test.title.lower()).strip()
            if key and key not in seen:
                deduped.append(test)
                seen.add(key)

        # Compile the scope before persistence so the same editable brief,
        # document lineage and public research signals explain both the plan
        # and every individual test.  Runtime Discovery enriches this object
        # later; it never replaces the static/document sources.
        research_sources = []
        for source in compile_scope(
            profile_id=job.get("profile_id"),
            profile_name=get_profile(job.get("profile_id")).name,
            target_kind=target_kind,
            target_url=job.get("target_url"),
            application_name=metadata.get("app_name") or job.get("filename"),
            package_name=metadata.get("package_name"),
            context=context_text,
            document_asset_ids=[str(value) for value in (job.get("document_asset_ids") or [])],
            document_analysis_run_id=str(job.get("document_analysis_run_id")) if job.get("document_analysis_run_id") else None,
            document_context=context_text,
        ).sources:
            if source.kind == "internet":
                research_sources.append(source)
        scope = compile_scope(
            profile_id=job.get("profile_id"),
            profile_name=get_profile(job.get("profile_id")).name,
            target_kind=target_kind,
            target_url=job.get("target_url"),
            application_name=metadata.get("app_name") or job.get("filename"),
            package_name=metadata.get("package_name"),
            context=context_text,
            document_asset_ids=[str(value) for value in (job.get("document_asset_ids") or [])],
            document_analysis_run_id=str(job.get("document_analysis_run_id")) if job.get("document_analysis_run_id") else None,
            document_context=context_text,
            research_sources=research_sources,
        )
        deduped = [
            add_test_provenance(
                test,
                target_kind=target_kind,
                profile_id=str(job.get("profile_id") or "uae_fintech"),
                context_present=bool(context_text),
                document_asset_ids=[str(value) for value in (job.get("document_asset_ids") or [])],
                research_sources=research_sources,
            )
            for test in deduped
        ]
        deduped = self._filter_tests_for_requested_scope(deduped, scope.requested_test_types)

        coverage_counts: dict[str, int] = {}
        for test in deduped:
            coverage_counts[test.bucket] = coverage_counts.get(test.bucket, 0) + 1
        input_summary: list[str] = []
        auth_cases = sum(test.requires_auth for test in deduped)
        data_cases = sum(test.requires_test_data for test in deduped)
        approval_cases = sum(test.destructive for test in deduped)
        if auth_cases:
            input_summary.append(f"{auth_cases} case(s) need an approved non-production User ID/email and Password or secure vault reference")
        if data_cases:
            input_summary.append(f"{data_cases} case(s) need named synthetic/seeded test data")
        if approval_cases:
            input_summary.append(f"{approval_cases} case(s) remain approval-gated because they may be destructive or financial")
        if not input_summary:
            input_summary.append(
                "Static analysis has not observed a sign-in screen; Runtime Discovery will request credentials only if it finds one."
            )

        document_asset_ids = [
            uuid.UUID(str(value))
            for value in (job.get("document_asset_ids", []) or [])
            if _is_uuid(value)
        ]
        document_analysis_run_id = None
        if job.get("document_analysis_run_id") and _is_uuid(job.get("document_analysis_run_id")):
            document_analysis_run_id = uuid.UUID(str(job["document_analysis_run_id"]))
        analysis_basis = [
            "Target metadata plus bounded static HTML/binary evidence; runtime controls are required for deeper journeys",
            (
                "Selected profile and user-supplied context used as analysis scope"
                if context_text
                else "No user context supplied; profile scope was unavailable"
            ),
            "Deterministic coverage and safety rules",
            "LLM enrichment applied to context-aware journeys and test design"
            if ai_enrichment_used
            else "LLM enrichment unavailable; deterministic fallback retained the selected scope",
        ]
        analysis_basis.append(
            f"Scope compiler v1 preserved {len(scope.document_sections)} document section(s) and "
            f"{len(scope.scope_sections)} scope section(s), "
            f"{len(scope.requested_test_types)} requested test type(s) and {len(scope.sources)} source reference(s)"
        )
        if research_sources:
            analysis_basis.append(
                f"{len(research_sources)} public reference signal(s) informed context hypotheses; they are not runtime evidence"
            )
        if scope.requested_journeys:
            analysis_basis.append(
                f"Preserved {len(scope.requested_journeys)} user-requested journey(s) as unverified scope; detailed cases wait for matching Runtime Discovery evidence"
            )
        if held_back_ai_cases:
            analysis_basis.append(
                f"Held back {held_back_ai_cases} AI-generated setup-gated or unobserved business case(s) until Runtime Discovery observes the relevant controls; profile/context alone never creates a checkpoint"
            )
        if document_asset_ids:
            analysis_basis.append(
                f"{len(document_asset_ids)} selected repository document(s) supplied bounded, redacted context"
            )
        if document_analysis_run_id:
            analysis_basis.append(
                "Completed Document Intelligence baseline linked; its findings are static evidence and remain pending runtime validation"
            )

        analysis = AutopilotAnalysis(
            job_id=job_id,
            filename=job["filename"],
            platform=target_kind,
            target_kind=target_kind,
            target_url=job.get("target_url"),
            status="analysis_partial" if metadata.get("warnings") else "analyzed",
            app_name=metadata.get("app_name"),
            package_name=metadata.get("package_name"),
            version_name=metadata.get("version_name"),
            version_code=metadata.get("version_code"),
            min_sdk=metadata.get("min_sdk"),
            target_sdk=metadata.get("target_sdk"),
            main_activity=metadata.get("main_activity"),
            activities=metadata.get("activities", []),
            services=metadata.get("services", []),
            receivers=metadata.get("receivers", []),
            permissions=metadata.get("permissions", []),
            file_count=metadata.get("file_count", 0),
            size_bytes=metadata.get("size_bytes", 0),
            sha256=metadata["sha256"],
            debuggable=metadata.get("debuggable"),
            manifest_metadata_complete=bool(metadata.get("manifest_metadata_complete", False)),
            manifest_components=metadata.get("manifest_components", []),
            security_settings=metadata.get("security_settings"),
            inferred_domain=enrichment.get("inferred_domain") or self._infer_domain(metadata, context_text),
            app_summary=enrichment.get("app_summary") or self._fallback_summary(metadata),
            critical_journeys=list(dict.fromkeys([
                *requested_journey_names(context_text),
                *(enrichment.get("critical_journeys") or self._fallback_journeys(metadata)),
            ]))[:20],
            scope_modules=scope_modules,
            clarification_questions=(
                self._filter_initial_clarification_questions(
                    enrichment.get("clarification_questions"), metadata
                )
                or self._fallback_questions(metadata)
            ),
            # Keep every distinct, evidence-scoped case. Runtime expansion is
            # finite because it is derived from the discovered screen/control
            # graph; execution remains separately batchable.
            tests=[test for test in deduped if scope_allows_design_case(scope_modules, test, set())],
            release_risks=list(dict.fromkeys([
                *(f"{finding}." for finding in android_security_findings(metadata.get("security_settings"))),
                *(enrichment.get("release_risks") or self._fallback_risks(metadata)),
            ])),
            warnings=metadata.get("warnings", []),
            capabilities=self._capabilities(metadata),
            coverage_counts=coverage_counts,
            generation_policy=(
                [
                    "The requested scope is functional only; non-functional cases are excluded from this plan",
                    "Keep each named journey visible as requested but unverified until Runtime Discovery observes its screens and controls",
                    "Generate positive/negative cases only from observed controls; keep authentication and risky actions behind the secure checkpoint",
                ]
                if is_functional_only_request(scope.requested_test_types)
                else [
                    "Generate every distinct evidence-scoped case supported by the target, runtime graph and selected scope",
                    "Cover functional positive/negative, UAT/SIT, UI/accessibility, platform and security guardrails when target evidence supports them",
                    "Keep setup-gated, destructive and unobserved behavior pending until the checkpoint and runtime evidence are supplied",
                ]
            ),
            input_summary=input_summary,
            context_considered=bool(context_text),
            ai_enrichment_used=ai_enrichment_used,
            analysis_basis=analysis_basis,
            document_asset_ids=document_asset_ids,
            document_analysis_run_id=document_analysis_run_id,
            scope=scope,
        )
        # Make the plan a first-class, reviewable artifact.  The legacy stage
        # remains compatible with existing clients, while the explicit phase
        # tells newer clients that runtime exploration must be grounded in the
        # generated scope rather than guessed from profile words.
        plan = build_generation_plan(analysis)
        compiled_scope = annotate_scope_usage(analysis.scope, plan)
        analysis = analysis.model_copy(
            update={
                "phase": "plan_pending_review",
                "generation_plan": plan,
                "scope": compiled_scope,
            }
        )
        try:
            await self.update_job(job_id, phase="context_ready")
            await self.update_job(
                job_id,
                phase="plan_pending_review",
                plan=plan.model_dump(mode="json"),
            )
        except ValueError:
            logger.info("Autopilot plan phase update skipped for legacy job_id=%s", job_id)
        await asyncio.to_thread(self._metadata_path(job_id).write_text, analysis.model_dump_json(indent=2), "utf-8")
        persisted_job = await self.load_job(job_id)
        persisted_job["phase"] = "plan_pending_review"
        persisted_job["plan"] = plan.model_dump(mode="json")
        await self._persist_job(persisted_job, analysis=analysis.model_dump(mode="json"))
        return analysis

    async def _analyze_web(self, target_url: str) -> Dict[str, Any]:
        """Inspect a bounded public website surface without executing writes.

        This first pass intentionally gathers HTTP/HTML evidence only. Login,
        authenticated journeys and business assertions remain pending until the
        user supplies an approved credential/data reference through Setup.
        """
        url = self.validate_web_url(target_url, allow_private=self.settings.APP_ENV == "local")
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        result: Dict[str, Any] = {
            "platform": "web",
            "sha256": digest,
            "size_bytes": 0,
            "warnings": [],
            "activities": [],
            "services": [],
            "receivers": [],
            "permissions": [],
            "file_count": 0,
            "app_name": urlparse(url).hostname or "Website",
            "package_name": None,
            "main_activity": None,
            "web_url": url,
            "web_status_code": None,
            "web_final_url": url,
            "web_title": None,
            "web_link_count": 0,
            "web_form_count": 0,
            "web_input_count": 0,
            "web_button_count": 0,
            "web_links": [],
        }
        timeout = httpx.Timeout(float(self.settings.AUTOPILOT_WEB_TIMEOUT_SECONDS), connect=10.0)
        try:
            # Do not let a public open-redirect turn the reconnaissance worker
            # into an SSRF proxy. Validate every redirect hop before following
            # it and keep the chain deliberately short.
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=timeout,
                headers={"User-Agent": "QTXpert-Autopilot/1.0 (safe reconnaissance)"},
            ) as client:
                request_url = url
                response = None
                for _ in range(5):
                    response = await client.get(request_url)
                    if response.status_code not in {301, 302, 303, 307, 308}:
                        break
                    location = response.headers.get("location")
                    if not location:
                        break
                    request_url = self.validate_web_url(
                        urljoin(request_url, location),
                        allow_private=self.settings.APP_ENV == "local",
                    )
                if response is None:
                    raise RuntimeError("Website returned no HTTP response")
            result["web_status_code"] = response.status_code
            result["web_final_url"] = request_url
            content = response.text[:2_000_000]
            parser = _WebSurfaceParser()
            parser.feed(content)
            result.update(
                {
                    "web_title": " ".join(parser.title_parts)[:300] or None,
                    "web_link_count": len(parser.links),
                    "web_form_count": parser.forms,
                    "web_input_count": parser.inputs,
                    "web_button_count": parser.buttons,
                    "web_links": parser.links[: self.settings.AUTOPILOT_WEB_MAX_PAGES * 3],
                    "size_bytes": len(response.content),
                }
            )
            if response.status_code >= 400:
                result["warnings"].append(f"Website returned HTTP {response.status_code}; functional evidence is pending.")
            if "text/html" not in response.headers.get("content-type", "").lower():
                result["warnings"].append("Website target did not return HTML; runtime UI discovery may be limited.")
        except Exception as exc:
            # Keep the job analyzable with a clear blocked dependency rather
            # than allowing a transient target outage to become a hung job.
            result["warnings"].append(f"Website surface fetch was partial: {type(exc).__name__}: {str(exc)[:240]}")
        return result

    def _analyze_ipa_sync(self, ipa_path: Path) -> Dict[str, Any]:
        """Read iOS bundle metadata without unpacking the entire IPA."""
        digest = hashlib.sha256()
        with ipa_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        result: Dict[str, Any] = {
            "platform": "ios",
            "sha256": digest.hexdigest(),
            "size_bytes": ipa_path.stat().st_size,
            "warnings": [],
            "activities": [],
            "services": [],
            "receivers": [],
            "permissions": [],
            "file_count": 0,
            "app_name": None,
            "package_name": None,
            "version_name": None,
            "version_code": None,
            "min_sdk": None,
            "target_sdk": None,
            "main_activity": None,
            "debuggable": None,
        }
        try:
            with zipfile.ZipFile(ipa_path) as archive:
                infos = archive.infolist()
                result["file_count"] = len(infos)
                plist_name = next(
                    (info.filename for info in infos if re.match(r"Payload/[^/]+\.app/Info\.plist$", info.filename)),
                    None,
                )
                if not plist_name:
                    result["warnings"].append("IPA does not contain a standard Payload/*.app/Info.plist bundle metadata file.")
                    return result
                with archive.open(plist_name) as handle:
                    plist = plistlib.load(handle)
                result.update(
                    {
                        "app_name": plist.get("CFBundleDisplayName") or plist.get("CFBundleName"),
                        "package_name": plist.get("CFBundleIdentifier"),
                        "version_name": plist.get("CFBundleShortVersionString"),
                        "version_code": str(plist.get("CFBundleVersion")) if plist.get("CFBundleVersion") is not None else None,
                    }
                )
        except Exception as exc:
            result["warnings"].append(f"IPA metadata parsing was partial: {type(exc).__name__}: {str(exc)[:240]}")
        return result

    @staticmethod
    def _safe_zip_inventory(artifact_path: Path, artifact_label: str) -> tuple[int, str | None]:
        """Return a bounded archive entry count without affecting analysis.

        ``ZipFile.infolist`` reads the archive central directory only; it does
        not decompress the package payload.  That makes it a safe fallback for
        large APK/IPA files when the resource-table parser is intentionally
        skipped.  Keep this helper in one place so the fallback never imports
        ``zipfile`` inside the parser function (an inner import would shadow
        the module-level name and raise ``UnboundLocalError`` on the large-file
        path).
        """
        try:
            with zipfile.ZipFile(artifact_path) as archive:
                infos = archive.infolist()
                if len(infos) > _MAX_ARCHIVE_ENTRIES:
                    return len(infos), (
                        f"{artifact_label} archive exceeds the {_MAX_ARCHIVE_ENTRIES:,}-entry safety budget; "
                        "bounded metadata was retained without deep parsing."
                    )
                uncompressed_bytes = 0
                for info in infos:
                    uncompressed_bytes += max(0, int(info.file_size or 0))
                    if uncompressed_bytes > _MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                        return len(infos), (
                            f"{artifact_label} archive exceeds the 4 GB uncompressed safety budget; "
                            "bounded metadata was retained without deep parsing."
                        )
                return len(infos), None
        except Exception as exc:  # pragma: no cover - corrupt archives/provider files
            return 0, f"{artifact_label} ZIP inventory was unavailable: {type(exc).__name__}"

    @staticmethod
    def _parse_binary_axml_manifest(payload: bytes) -> Dict[str, Any]:
        """Extract launch identity and safe manifest facts from binary AXML.

        Android packages store ``AndroidManifest.xml`` as a compact binary XML
        document.  Parsing this one entry is cheap and bounded, while
        Androguard's full resource-table parse can consume hundreds of MiB on
        a release APK.  The parser intentionally returns only metadata needed
        to launch and scope the target; it never evaluates resources or code.
        """
        if len(payload) < 8:
            return {}

        def u16(offset: int) -> int:
            return struct.unpack_from("<H", payload, offset)[0]

        def u32(offset: int) -> int:
            return struct.unpack_from("<I", payload, offset)[0]

        def chunk_header(offset: int) -> tuple[int, int, int] | None:
            if offset < 0 or offset + 8 > len(payload):
                return None
            chunk_type, header_size, chunk_size = struct.unpack_from("<HHI", payload, offset)
            if header_size < 8 or chunk_size < header_size or offset + chunk_size > len(payload):
                return None
            return chunk_type, header_size, chunk_size

        def decode_length8(offset: int) -> tuple[int, int] | None:
            if offset >= len(payload):
                return None
            first = payload[offset]
            if first & 0x80:
                if offset + 1 >= len(payload):
                    return None
                return ((first & 0x7F) << 7) | (payload[offset + 1] & 0x7F), 2
            return first, 1

        def decode_length16(offset: int) -> tuple[int, int] | None:
            if offset + 2 > len(payload):
                return None
            first = u16(offset)
            if first & 0x8000:
                if offset + 4 > len(payload):
                    return None
                return ((first & 0x7FFF) << 15) | (u16(offset + 2) & 0x7FFF), 4
            return first, 2

        def parse_string_pool(offset: int, header_size: int, chunk_size: int) -> list[str]:
            # ResStringPool_header: stringCount, styleCount, flags,
            # stringsStart, stylesStart.
            if header_size < 28 or offset + 28 > len(payload):
                return []
            string_count, _style_count, flags, strings_start, _styles_start = struct.unpack_from(
                "<5I", payload, offset + 8
            )
            # A corrupt manifest must not turn a bounded parser into an
            # allocation primitive.
            if string_count > 200_000 or offset + 28 + string_count * 4 > len(payload):
                return []
            offsets = [u32(offset + 28 + index * 4) for index in range(string_count)]
            string_base = offset + strings_start
            chunk_end = min(len(payload), offset + chunk_size)
            utf8 = bool(flags & 0x100)
            values: list[str] = []
            for relative in offsets:
                start = string_base + relative
                if start < string_base or start >= chunk_end:
                    values.append("")
                    continue
                try:
                    if utf8:
                        decoded_length = decode_length8(start)
                        if decoded_length is None:
                            values.append("")
                            continue
                        _utf16_length, first_size = decoded_length
                        byte_length = decode_length8(start + first_size)
                        if byte_length is None:
                            values.append("")
                            continue
                        length, second_size = byte_length
                        data_start = start + first_size + second_size
                        raw = payload[data_start : data_start + length]
                        values.append(raw.decode("utf-8", errors="replace"))
                    else:
                        decoded_length = decode_length16(start)
                        if decoded_length is None:
                            values.append("")
                            continue
                        length, length_size = decoded_length
                        data_start = start + length_size
                        raw = payload[data_start : data_start + length * 2]
                        values.append(raw.decode("utf-16le", errors="replace"))
                except (IndexError, UnicodeError, struct.error):
                    values.append("")
            return values

        root = chunk_header(0)
        if root is None or root[0] != 0x0003:
            return {}

        strings: list[str] = []
        namespace_uris: dict[int, str] = {}
        stack: list[dict[str, Any]] = []
        activity_records: list[dict[str, Any]] = []
        package_name: str | None = None
        app_name: str | None = None
        version_name: str | None = None
        version_code: str | None = None
        min_sdk: str | None = None
        target_sdk: str | None = None
        debuggable: bool | None = None
        application_settings: dict[str, str] | None = None
        permissions: set[str] = set()
        services: set[str] = set()
        receivers: set[str] = set()
        activities: set[str] = set()
        manifest_components: list[dict[str, Any]] = []

        def string_at(index: int) -> str:
            return strings[index] if 0 <= index < len(strings) else ""

        def attr_value(index: int, raw_index: int, value_type: int, value_data: int) -> str | None:
            raw = string_at(raw_index)
            if raw:
                return raw
            if value_type == 0x03:  # TYPE_STRING
                return string_at(value_data) or None
            if value_type == 0x12:  # TYPE_INT_BOOLEAN
                return "true" if value_data else "false"
            if value_type in {0x10, 0x11, 0x1D, 0x1E, 0x1F}:
                return str(value_data)
            return None

        def parse_attributes(offset: int, attribute_start: int, attribute_size: int, count: int) -> dict[str, str]:
            if attribute_size < 20 or count < 0 or count > 512:
                return {}
            attrs: dict[str, str] = {}
            # ``attributeStart`` is relative to ResXMLTree_attrExt (which
            # begins after the 16-byte ResXMLTree_node), not to the chunk
            # header itself.  In normal manifests this is 20, yielding the
            # first attribute at offset + 36.
            base = offset + 16 + attribute_start
            for index in range(count):
                position = base + index * attribute_size
                if position + 20 > len(payload) or position + 20 > offset + (chunk_header(offset) or (0, 0, 0))[2]:
                    break
                try:
                    _namespace, name_index, raw_index = struct.unpack_from("<III", payload, position)
                    value_size = u16(position + 12)
                    value_type = payload[position + 15]
                    value_data = u32(position + 16)
                    # ``value_size`` is normally 8; reject malformed entries
                    # rather than reading beyond the attribute record.
                    if value_size < 8:
                        continue
                    name = string_at(name_index)
                    value = attr_value(name_index, raw_index, value_type, value_data)
                    if name and value is not None:
                        attrs[name] = value
                    elif name in _MANIFEST_RESOURCE_SETTINGS:
                        # The value is a file inside the app; its presence is what matters here.
                        attrs[name] = "@resource"
                except (IndexError, struct.error):
                    break
            return attrs

        def qualify_component(value: str | None) -> str | None:
            if not value:
                return None
            value = value.strip()
            if value.startswith(".") and package_name:
                return f"{package_name}{value}"
            if "." not in value and package_name:
                return f"{package_name}.{value}"
            return value

        offset = root[1]
        # A binary XML document is a sequence of chunks.  Limit the walk to
        # the declared root size even when the file has trailing bytes.
        root_end = min(len(payload), root[2])
        while offset + 8 <= root_end:
            header = chunk_header(offset)
            if header is None:
                break
            chunk_type, header_size, chunk_size = header
            if chunk_type == 0x0001:  # RES_STRING_POOL_TYPE
                strings = parse_string_pool(offset, header_size, chunk_size)
            elif chunk_type == 0x0100 and offset + 24 <= root_end:  # START_NAMESPACE
                try:
                    prefix_index = u32(offset + 16)
                    uri_index = u32(offset + 20)
                    namespace_uris[prefix_index] = string_at(uri_index)
                except struct.error:
                    pass
            elif chunk_type == 0x0102 and offset + 28 <= root_end:  # START_ELEMENT
                try:
                    _line, _comment, _namespace, name_index = struct.unpack_from("<4I", payload, offset + 8)
                    attribute_start, attribute_size, attribute_count, _id, _class, _style = struct.unpack_from(
                        "<6H", payload, offset + 24
                    )
                    name = string_at(name_index)
                    attrs = parse_attributes(offset, attribute_start, attribute_size, attribute_count)
                    record: dict[str, Any] = {"name": name, "attrs": attrs, "main": False, "launcher": False}

                    if name == "manifest":
                        package_name = attrs.get("package") or package_name
                        version_name = attrs.get("versionName") or version_name
                        version_code = attrs.get("versionCode") or version_code
                    elif name == "application":
                        app_name = attrs.get("label") or app_name
                        # android:debuggable defaults to false when omitted.
                        debuggable = attrs.get("debuggable", "false").casefold() == "true"
                        application_settings = {
                            key: attrs[key] for key in _MANIFEST_SECURITY_SETTINGS if key in attrs
                        }
                    elif name == "uses-sdk":
                        min_sdk = attrs.get("minSdkVersion") or min_sdk
                        target_sdk = attrs.get("targetSdkVersion") or target_sdk
                    elif name in {"uses-permission", "uses-permission-sdk-23"}:
                        permission = attrs.get("name")
                        if permission:
                            permissions.add(permission)
                    elif name in {"activity", "activity-alias", "service", "receiver", "provider"}:
                        component = qualify_component(attrs.get("name"))
                        if component:
                            if name in {"activity", "activity-alias"}:
                                activities.add(component)
                                record["component"] = component
                                activity_records.append(record)
                            elif name == "service":
                                services.add(component)
                            elif name == "receiver":
                                receivers.add(component)
                            manifest_component = {
                                "kind": name,
                                "name": component,
                                "exported": (
                                    attrs.get("exported", "").casefold() == "true"
                                    if "exported" in attrs
                                    else None
                                ),
                                "permission": attrs.get("permission") or None,
                                "has_intent_filter": False,
                            }
                            manifest_components.append(manifest_component)
                            record["manifest_component"] = manifest_component

                    # ``action`` and ``category`` belong to the nearest
                    # activity's intent-filter; mark the launch activity while
                    # walking the nested element stack.
                    if name == "intent-filter":
                        for parent in reversed(stack):
                            component_metadata = parent.get("manifest_component")
                            if component_metadata is not None:
                                component_metadata["has_intent_filter"] = True
                                break
                    elif name == "action" and attrs.get("name") == "android.intent.action.MAIN":
                        for parent in reversed(stack):
                            if parent.get("name") in {"activity", "activity-alias"}:
                                parent["main"] = True
                                break
                    elif name == "category" and attrs.get("name") == "android.intent.category.LAUNCHER":
                        for parent in reversed(stack):
                            if parent.get("name") in {"activity", "activity-alias"}:
                                parent["launcher"] = True
                                break
                    stack.append(record)
                except (IndexError, struct.error):
                    break
            elif chunk_type == 0x0103:  # END_ELEMENT
                if stack:
                    stack.pop()
            offset += chunk_size

        enabled_activities = [
            record for record in activity_records
            if record["attrs"].get("enabled", "true").casefold() != "false"
        ]
        main_activity = next(
            (record["component"] for record in enabled_activities if record["main"] and record["launcher"]),
            enabled_activities[0]["component"] if enabled_activities else None,
        )
        result: Dict[str, Any] = {
            "app_name": app_name,
            "package_name": package_name,
            "version_name": version_name,
            "version_code": version_code,
            "min_sdk": min_sdk,
            "target_sdk": target_sdk,
            "main_activity": main_activity,
            "activities": sorted(activities),
            "services": sorted(services),
            "receivers": sorted(receivers),
            "permissions": sorted(permissions),
            "debuggable": debuggable,
            "application_settings": application_settings,
            "manifest_metadata_complete": bool(package_name),
            "manifest_components": sorted(
                manifest_components,
                key=lambda item: (item["kind"], item["name"]),
            ),
        }
        return {key: value for key, value in result.items() if value not in (None, [], "")}

    @classmethod
    def _bounded_apk_manifest_metadata(cls, apk_path: Path) -> Dict[str, Any]:
        """Read only ``AndroidManifest.xml`` and parse it without full APK IO."""
        try:
            with zipfile.ZipFile(apk_path) as archive:
                info = archive.getinfo("AndroidManifest.xml")
                if info.file_size <= 0 or info.file_size > _MAX_BINARY_MANIFEST_BYTES:
                    return {}
                payload = archive.read(info)
            manifest = cls._parse_binary_axml_manifest(payload)
            application = manifest.pop("application_settings", None)
            if application is not None:
                manifest["security_settings"] = android_security_settings(
                    apk_path, application, manifest.get("target_sdk"),
                )
            return manifest
        except (KeyError, OSError, ValueError, zipfile.BadZipFile, RuntimeError):
            return {}

    @staticmethod
    def _lightweight_apk_metadata(apk_path: Path) -> Dict[str, Any]:
        """Extract only launch metadata without parsing the resource table.

        Large release APKs can exceed the memory budget of Androguard's full
        resource parser.  ``aapt2``/``aapt``/``apkanalyzer`` are much cheaper
        manifest readers when an Android SDK tool is present in the worker.
        The helper is optional and bounded: a missing tool or a malformed
        output simply returns an empty mapping, leaving the existing safe ZIP
        inventory fallback in place.
        """
        commands: list[list[str]] = []
        for binary, args in (
            ("apkanalyzer", ["manifest", "print"]),
            ("aapt2", ["dump", "badging"]),
            ("aapt", ["dump", "badging"]),
        ):
            resolved = shutil.which(binary)
            if resolved:
                commands.append([resolved, *args, str(apk_path)])
        if not commands:
            return {}
        output = ""
        for command in commands:
            try:
                completed = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=45,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            output = (completed.stdout or "")[:2_000_000]
            if output.strip():
                break
        if not output.strip():
            return {}

        def first(patterns: Iterable[str]) -> str | None:
            for pattern in patterns:
                match = re.search(pattern, output, flags=re.IGNORECASE)
                if match and match.group(1).strip():
                    return match.group(1).strip()
            return None

        metadata: Dict[str, Any] = {
            "activities": [],
            "services": [],
            "receivers": [],
            "permissions": [],
        }
        metadata["package_name"] = first(
            [
                r"package:\s+name=['\"]([^'\"]+)['\"]",
                r"<manifest[^>]+\b(?:android:)?package=['\"]([^'\"]+)['\"]",
            ]
        )
        metadata["version_name"] = first(
            [r"versionName=['\"]([^'\"]+)['\"]", r"android:versionName=['\"]([^'\"]+)['\"]"]
        )
        metadata["version_code"] = first(
            [r"versionCode=['\"]([^'\"]+)['\"]", r"android:versionCode=['\"]([^'\"]+)['\"]"]
        )
        metadata["main_activity"] = first(
            [
                r"launchable-activity:\s+name=['\"]([^'\"]+)['\"]",
                r"<activity[^>]+android:name=['\"]([^'\"]+)['\"][^>]*>[^<]*(?:MAIN|LAUNCHER)",
            ]
        )
        metadata["app_name"] = first(
            [r"application-label(?:-[^:]+)?:['\"]([^'\"]+)['\"]", r"<application[^>]+android:label=['\"]([^'\"]+)['\"]"]
        )
        permissions = re.findall(
            r"(?:uses-permission[^>]+(?:android:)?name=|uses-permission:\s+name=)['\"]?([^'\"\s>]+)",
            output,
            flags=re.IGNORECASE,
        )
        metadata["permissions"] = sorted({item.strip() for item in permissions if item.strip()})
        metadata["activities"] = sorted(
            {
                item.strip()
                for item in re.findall(r"<activity(?:-alias)?[^>]+(?:android:)?name=['\"]([^'\"]+)", output, flags=re.IGNORECASE)
                if item.strip()
            }
        )
        metadata["services"] = sorted(
            {
                item.strip()
                for item in re.findall(r"<service[^>]+(?:android:)?name=['\"]([^'\"]+)", output, flags=re.IGNORECASE)
                if item.strip()
            }
        )
        metadata["receivers"] = sorted(
            {
                item.strip()
                for item in re.findall(r"<receiver[^>]+(?:android:)?name=['\"]([^'\"]+)", output, flags=re.IGNORECASE)
                if item.strip()
            }
        )
        debug = first([r"application-debuggable", r"(?:android:)?debuggable=['\"](true|false)['\"]"])
        metadata["debuggable"] = debug.casefold() == "true" if debug else None
        return {key: value for key, value in metadata.items() if value not in (None, [], "")}

    def _analyze_apk_sync(self, apk_path: Path) -> Dict[str, Any]:
        digest = hashlib.sha256()
        with apk_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)

        result: Dict[str, Any] = {
            "platform": "android",
            "sha256": digest.hexdigest(),
            "size_bytes": apk_path.stat().st_size,
            "warnings": [],
            "activities": [],
            "services": [],
            "receivers": [],
            "permissions": [],
            "file_count": 0,
        }
        deep_parse_limit = self.settings.AUTOPILOT_DEEP_PARSE_MAX_MB * 1024 * 1024
        if result["size_bytes"] > deep_parse_limit:
            result["warnings"].append(
                f"Large APK handled in safe metadata mode ({result['size_bytes'] / (1024 * 1024):.1f}MB; "
                f"deep resource threshold {self.settings.AUTOPILOT_DEEP_PARSE_MAX_MB}MB) to protect the analysis worker memory budget; "
                "bounded archive metadata and SHA-256 remain available, and the build remains eligible for runtime execution."
            )
            file_count, warning = self._safe_zip_inventory(apk_path, "APK")
            result["file_count"] = file_count
            if warning:
                result["warnings"].append(warning)
            lightweight = self._lightweight_apk_metadata(apk_path)
            bounded_manifest = self._bounded_apk_manifest_metadata(apk_path)
            manifest_metadata = {**lightweight, **bounded_manifest}
            if manifest_metadata:
                result.update(manifest_metadata)
            if bounded_manifest.get("manifest_metadata_complete"):
                result["warnings"].append(
                    "Manifest identity and component-security facts were recovered with a bounded binary/XML reader; deep resource parsing remains skipped."
                )
            elif lightweight.get("package_name"):
                result["warnings"].append(
                    "APK launch identity was recovered with a lightweight metadata reader; complete manifest security facts remain unavailable."
                )
            return result
        # Inspect the central directory before invoking Androguard. This is
        # cheap compared with resource-table parsing and prevents a crafted
        # ZIP bomb from bypassing the 300 MB product-size guard.
        inventory_count, inventory_warning = self._safe_zip_inventory(apk_path, "APK")
        result["file_count"] = inventory_count
        if inventory_warning and "safety budget" in inventory_warning:
            result["warnings"].append(inventory_warning)
            return result
        try:
            # Androguard 4.x uses Loguru for resource-table diagnostics. Its
            # DEBUG stream can contain tens of thousands of lines for a normal
            # APK and can exhaust Render's log/memory budget. Suppress only the
            # third-party namespace; Autopilot's warnings and exceptions remain
            # visible through the application logger.
            try:
                from loguru import logger as androguard_logger

                androguard_logger.disable("androguard")
            except Exception:
                pass
            from androguard.core.apk import APK

            apk = APK(str(apk_path))
            result.update(
                {
                    "app_name": apk.get_app_name() or None,
                    "package_name": apk.get_package() or None,
                    "version_name": apk.get_androidversion_name() or None,
                    "version_code": apk.get_androidversion_code() or None,
                    "min_sdk": apk.get_min_sdk_version() or None,
                    "target_sdk": apk.get_target_sdk_version() or None,
                    "main_activity": apk.get_main_activity() or None,
                    "activities": sorted(apk.get_activities() or []),
                    "services": sorted(apk.get_services() or []),
                    "receivers": sorted(apk.get_receivers() or []),
                    "permissions": sorted(apk.get_permissions() or []),
                    "file_count": len(apk.get_files() or []),
                }
            )
            debuggable = apk.get_attribute_value("application", "debuggable")
            result["debuggable"] = str(debuggable).lower() == "true" if debuggable is not None else None
            bounded_manifest = self._bounded_apk_manifest_metadata(apk_path)
            if bounded_manifest.get("manifest_metadata_complete"):
                result.update(bounded_manifest)
        except Exception as exc:
            result["warnings"].append(f"Deep APK parsing was partial: {type(exc).__name__}: {exc}")
            file_count, _ = self._safe_zip_inventory(apk_path, "APK")
            result["file_count"] = file_count
            lightweight = self._lightweight_apk_metadata(apk_path)
            bounded_manifest = self._bounded_apk_manifest_metadata(apk_path)
            manifest_metadata = {**lightweight, **bounded_manifest}
            if manifest_metadata:
                result.update(manifest_metadata)
                result["warnings"].append(
                    "Manifest identity was recovered with a bounded binary/XML metadata reader after deep parsing was unavailable."
                )
        return result

    def _build_deterministic_tests(self, meta: Dict[str, Any]) -> List[AutopilotTest]:
        if meta.get("platform") == "web":
            return self._build_web_tests(meta)
        platform = str(meta.get("platform") or "android").strip().lower()
        platform_label = "iOS" if platform == "ios" else "Android"
        mobile_app_label = f"{platform_label} application" if platform == "ios" else "application"
        artifact_label = "IPA" if platform == "ios" else "APK"
        device_label = f"{platform_label} device"
        tests: list[AutopilotTest] = [
            AutopilotTest(
                id="QT-AUTO-SMOKE-001",
                suite="Smoke",
                bucket="installation",
                title=f"Install and cold-launch {mobile_app_label}",
                priority="critical",
                objective="Verify the uploaded build installs and reaches a stable foreground UI without an immediate crash.",
                steps=[f"Install uploaded {artifact_label} on clean {device_label}", f"Cold-launch the {mobile_app_label}", "Wait for first stable foreground screen", "Capture screenshot, UI hierarchy and device state"],
                expected=["Installation succeeds", "Application becomes foreground process", "No immediate fatal crash is detected", "A readable UI hierarchy or rendered screen is available"],
            ),
            AutopilotTest(
                id="QT-AUTO-SMOKE-002",
                suite="Smoke",
                bucket="resilience",
                title="Background and foreground recovery",
                priority="high",
                objective="Verify the app survives a basic lifecycle interruption.",
                steps=["Launch application", "Send application to background", "Wait briefly", "Restore application to foreground"],
                expected=["Application remains responsive", "No unexpected logout or crash occurs unless explicitly designed"],
            ),
            AutopilotTest(
                id="QT-AUTO-UX-001",
                suite="Accessibility",
                bucket="accessibility",
                title="Initial-screen accessibility and semantic control scan",
                priority="medium",
                objective="Identify missing labels, inaccessible controls and obvious semantic UI defects on discovered entry screens.",
                steps=["Capture UI hierarchy", "Enumerate interactive controls", "Check labels/content descriptions and enabled states"],
                expected=["Critical interactive controls are discoverable and semantically labelled"],
            ),
            AutopilotTest(
                id="QT-AUTO-SEC-001",
                suite="Security",
                bucket="security",
                title=f"{platform_label} application security posture baseline",
                priority="high",
                objective=f"Baseline {platform_label} bundle exposure, requested permissions and debug posture before deeper dynamic security testing.",
                steps=[
                    f"Inspect {platform_label} application metadata",
                    "Inventory permissions, exported components and debug posture",
                    "Flag high-risk configuration for review",
                ],
                expected=["No unexplained high-risk package configuration remains unreviewed"],
            ),
            AutopilotTest(
                id="QT-AUTO-PAGE-001",
                suite="Page-level",
                bucket="page_level",
                title="Screen inventory and navigation coverage",
                priority="high",
                objective="Discover every safely reachable screen and maintain an evidence-backed navigation map.",
                steps=["Inventory runtime screens", "Map safe navigation controls and transitions", "Record unreachable or approval-gated pages"],
                expected=["Each discovered screen has a stable identity, entry path and captured UI hierarchy"],
                dependency="Runtime screen discovery and an approved navigation map are required.",
            ),
            AutopilotTest(
                id="QT-AUTO-FUNC-001",
                suite="Functional · Positive",
                bucket="functional_positive",
                title="Open the app and check the first usable screen",
                journey="App startup",
                priority="critical",
                objective="Verify that the app opens and responds to its first available action.",
                steps=["Launch the app", "Check that the first screen is readable", "Try an available entry action observed during discovery"],
                expected=["The first screen is visible and responsive", "The observed entry action opens the next screen or shows its expected prompt"],
                dependency="Run discovery to find the first screen and its entry action.",
                evidence_required=["launch screenshot", "UI hierarchy", "navigation evidence"],
            ),
            AutopilotTest(
                id="QT-AUTO-FUNC-002",
                suite="Functional · Negative",
                bucket="functional_negative",
                title="Safe startup and navigation recovery baseline",
                priority="high",
                objective="Observe safe startup, permission and navigation failures and verify that the app recovers without inventing a business workflow.",
                steps=["Launch application", "Observe any startup or safe navigation error", "Verify the user-facing recovery state", "Capture the resulting UI evidence"],
                expected=["Safe failures are visible and recoverable", "The app does not crash or enter an invalid state", "No input or transaction data is required for this baseline"],
                dependency="Runtime screen discovery is required to exercise an observed safe recovery state.",
                evidence_required=["error-state screenshot", "UI hierarchy", "recovery evidence"],
            ),
            AutopilotTest(
                id="QT-AUTO-UI-001",
                suite="UI",
                bucket="ui",
                title="Page-level UI visual and interaction baseline",
                priority="medium",
                objective="Capture an initial evidence baseline for layout, labels, viewport behavior and safe interactions.",
                steps=["Inspect the current page layout and controls", "Capture screenshot and UI hierarchy", "Compare against approved device and visual baselines"],
                expected=["The visible page has no obvious clipping, overlap, unreadable labels or inaccessible safe controls"],
                dependency="Runtime screen discovery, supported viewport matrix and approved visual baselines are required.",
            ),
            AutopilotTest(
                id="QT-AUTO-UI-POS-001",
                suite="UI · Positive",
                bucket="ui_positive",
                title="Observed screen visual baseline",
                priority="medium",
                objective="Capture readable layout, semantic labels and safe positive interaction states from screens observed at runtime.",
                steps=["Discover the first readable screen", "Inspect visible labels and safe controls", "Capture screenshot and UI hierarchy"],
                expected=["Observed screens have readable labels, stable layout and usable safe controls"],
                dependency="Runtime screen discovery and an approved viewport/device baseline are required.",
                evidence_required=["screen screenshot", "UI hierarchy"],
            ),
            AutopilotTest(
                id="QT-AUTO-UI-NEG-001",
                suite="UI · Negative",
                bucket="ui_negative",
                title="Observed error and empty-state baseline",
                priority="medium",
                objective="Record the visual and accessibility quality of error, empty, loading and recoverable states when they are observed.",
                steps=["Discover a safe error or empty state", "Inspect its labels and recovery controls", "Capture screenshot and UI hierarchy"],
                expected=["Observed error or empty states are readable, accessible and do not obscure safe controls"],
                dependency="Runtime discovery is required; no synthetic input or business workflow is assumed for this baseline.",
                evidence_required=["error-state screenshot", "UI hierarchy"],
            ),
            AutopilotTest(
                id="QT-AUTO-PERF-001",
                suite="Performance",
                bucket="performance",
                title="Startup, responsiveness and resource footprint",
                priority="high",
                objective="Measure startup and key interaction responsiveness on the approved device matrix.",
                steps=["Measure cold and warm startup", "Measure key interaction latency", "Capture CPU, memory, network and battery indicators"],
                expected=["Observed measurements are reported against approved thresholds without inventing a pass decision"],
                dependency="Performance thresholds, representative devices and an approved measurement environment are required.",
            ),
            AutopilotTest(
                id="QT-AUTO-COMPAT-001",
                suite="Compatibility",
                bucket="compatibility",
                title=f"Supported {platform_label} device matrix",
                priority="high",
                objective="Validate installation, launch and primary safe journeys across the supported OS/device matrix.",
                steps=["Install the release build on each approved device and OS", "Run launch and safe navigation checks", "Record platform-specific differences"],
                expected=["Compatibility outcomes are traceable by device, OS and application version"],
                dependency=(
                    "A signed iOS build is required for iOS coverage."
                    if platform == "ios"
                    else "Android APK evidence applies only to Android; use an approved Android device matrix for compatibility coverage."
                ),
            ),
            AutopilotTest(
                id="QT-AUTO-REG-001",
                suite="Regression",
                bucket="regression",
                title="Repeatable release regression pack",
                priority="high",
                objective="Re-execute an approved baseline and compare the current build with the previous release.",
                steps=["Load the selected baseline suite", "Execute eligible safe checks", "Compare results and evidence with the prior build", "Flag new or changed failures"],
                expected=["Every baseline case has a current outcome and version-to-version comparison"],
                dependency="A selected baseline, stable synthetic data and reset/cleanup reference are required.",
            ),
        ]
        if platform == "ios" or "android.permission.INTERNET" in meta.get("permissions", []):
            tests.append(
                AutopilotTest(
                    id="QT-AUTO-NET-001",
                    suite="Resilience",
                    bucket="resilience",
                    title="Network loss and recovery behavior",
                    priority="high",
                    objective="Verify graceful behavior when connectivity is interrupted and restored.",
                    steps=["Launch app online", "Interrupt connectivity at a safe non-transactional state", "Observe error handling", "Restore connectivity"],
                    expected=["User receives controlled feedback", "App does not crash", "App recovers without corrupting state"],
                )
            )
        for permission, (label, objective) in _DANGEROUS_PERMISSION_HINTS.items():
            if permission in meta.get("permissions", []):
                slug = re.sub(r"\W+", "-", label.upper()).strip("-")
                tests.append(
                    AutopilotTest(
                        id=f"QT-AUTO-PERM-{slug}",
                        suite="Permissions",
                        bucket="permissions",
                        title=f"{label} permission grant and denial",
                        priority="medium",
                        objective=objective,
                        steps=[f"Navigate to a non-destructive feature requiring {label.lower()} access", "Deny permission", "Verify controlled fallback", "Grant permission and retry"],
                        expected=["Denial is handled without crash", "Permission rationale is understandable when required", "Feature recovers after permission is granted"],
                    )
                )
        if meta.get("debuggable") is True:
            tests.append(
                AutopilotTest(
                    id="QT-AUTO-SEC-DEBUG",
                    suite="Security",
                    bucket="security",
                    title="Debuggable production-build finding",
                    priority="high",
                    objective="Confirm whether android:debuggable=true is intentional for this environment.",
                    steps=["Inspect application debug flag", "Compare with declared test environment"],
                    expected=["Production/release builds are not debuggable unless an approved exception exists"],
                )
            )

        # UAT, SIT and other business-specific journeys are intentionally not
        # guessed from a binary manifest.  Runtime Discovery adds them only
        # after it observes a concrete authenticated or service-backed flow.
        return tests

    @staticmethod
    def _runtime_case_id(prefix: str, *parts: str) -> str:
        """Create a stable, non-sensitive id from observed runtime metadata."""
        material = "|".join(str(part or "") for part in parts)
        digest = hashlib.sha1(material.encode("utf-8", errors="ignore")).hexdigest()[:10].upper()
        return f"QT-RUNTIME-{prefix}-{digest}"

    @staticmethod
    def _runtime_screen_label(screen: DiscoveredScreen, index: int) -> str:
        # Keep raw screen IDs/URLs as replay metadata, never as the name shown
        # to an end user. The label is derived from observed title/activity or
        # a meaningful control and remains honest when a page is unnamed.
        return screen.page_label or observed_page_label(screen, index) or f"Observed page {index}"

    @staticmethod
    def _is_runtime_assertion_anchor(control: DiscoveredControl) -> bool:
        label = " ".join(control.semantic_label.casefold().split())
        return bool(re.search(r"[^\W\d_]", label)) and not is_technical_label(control.semantic_label) and label not in {
            "hi", "hello", "back", "go back", "close", "view", "imageview", "button", "control",
        }

    @classmethod
    def expand_discovered_coverage(
        cls,
        analysis: AutopilotAnalysis,
        discovery: Optional[AutopilotDiscoveryResult],
    ) -> AutopilotAnalysis:
        """Expand the plan from evidence returned by Runtime Discovery.

        The initial APK/IPA pass deliberately creates a small, honest baseline
        because it cannot infer product behavior from a binary alone. Once a
        device provider returns screens and semantic controls, this method
        creates bounded cases for each observed surface across positive,
        negative, UI and accessibility coverage. UAT/SIT coverage is added only
        when a concrete credential form is observed, which makes the first
        public pass useful without guessing business workflows. Every
        interaction is derived from a discovered label/locator; input,
        business and integration cases retain their setup gates and are never
        silently promoted to pass.
        """
        if discovery is None or (not discovery.screens and not discovery.runtime_prompts):
            return analysis

        # Runtime Discovery already bounds the screen/action graph at the
        # provider boundary. Do not apply a second arbitrary case cap here;
        # every observed screen and safe control must be represented in the
        # report, even when that produces hundreds of cases.
        from app.services.autopilot_discovery import AutopilotDiscoveryService

        screens = list(discovery.screens)
        screen_map = {screen.screen_id: screen for screen in screens}
        expired_session_screens = {
            screen.screen_id for screen in screens if AutopilotDiscoveryService._is_session_timeout(screen)
        }
        observed_uat_taps = {
            (transition.from_screen_id, transition.control_id)
            for transition in discovery.transitions
            if transition.action == "tap"
            and transition.from_screen_id != transition.to_screen_id
            and transition.to_screen_id in screen_map
            and transition.to_screen_id not in expired_session_screens
        } if discovery.full_uat_exploration else set()

        web_taps = {
            transition.control_id for transition in discovery.transitions
            if transition.action == "tap" and transition.to_screen_id in screen_map
        }

        from app.services.autopilot_web import LINK_ACTS, AutopilotWebService

        web_views: set[str] = set()
        if discovery.target_kind == "web":

            # Dialogs and other views that a control opened without a new address.
            web_views = set(AutopilotWebService._dialog_openers(discovery.screens, discovery.transitions))
        # A view repeats the controls of its page, which need no second case.
        tested_on_page: set[tuple[str, str]] = set()
        not_opened: set[str] = set()
        tested_fields: dict[tuple[str, str], str] = {}

        # Pages behind Send money and the like. Without transactions a case can look, not go on.
        transaction_screens: set[str] = set()
        if discovery.target_kind in {"android", "ios"} and not discovery.full_uat_exploration:
            entries = {
                (screen.screen_id, control.control_id) for screen in screens for control in screen.controls
                if AutopilotDiscoveryService._is_transaction_navigation_entry(control.semantic_label)
            }
            changed = True
            while changed:
                changed = False
                for edge in discovery.transitions:
                    target = screen_map.get(edge.to_screen_id)
                    if (
                        target and edge.action in {"tap", "scroll"} and target.screen_id not in transaction_screens
                        and ((edge.from_screen_id, edge.control_id) in entries or edge.from_screen_id in transaction_screens)
                        and not any(is_primary_tab(control.semantic_label) for control in target.controls)
                    ):
                        transaction_screens.add(target.screen_id)
                        changed = True

        def shown_name(label: str | None) -> str:
            """A control's name in a title, in quotes so that it reads as the text on the screen."""
            return f"\u201c{' '.join(str(label or '').split())[:80]}\u201d"

        def is_observed_navigation(screen_id: str, control: DiscoveredControl) -> bool:
            if control.input_capable:
                return False
            if screen_id in transaction_screens and AutopilotDiscoveryService._is_transaction_progress_control(
                control.semantic_label
            ):
                return False
            if control.risk == "safe":
                return True
            return (screen_id, control.control_id) in observed_uat_taps and control.risk == "review"

        # Ignore sparse startup/splash observations when grounding routes. A
        # case starts from the first settled screen with a real safe entry point.
        entry_screen = AutopilotDiscoveryService.select_entry_screen(screens)
        paths: dict[str, list[str]] = {entry_screen.screen_id: []} if entry_screen else {}
        uat_paths = dict(paths)
        pending = [entry_screen.screen_id] if entry_screen else []
        while pending:
            source_id = pending.pop(0)
            for transition in discovery.transitions:
                if (
                    transition.from_screen_id != source_id or transition.action not in {"tap", "scroll"}
                    or transition.to_screen_id not in screen_map or transition.to_screen_id in paths
                    or transition.to_screen_id in expired_session_screens
                ):
                    continue
                if transition.action == "scroll":
                    direction = "right" if transition.control_label.casefold() == "scroll right" else "down"
                    step = f"Scroll {direction} to reveal more content"
                    paths[transition.to_screen_id] = [*paths[source_id], step]
                    uat_paths[transition.to_screen_id] = [*uat_paths[source_id], step]
                    pending.append(transition.to_screen_id)
                    continue
                control = next(
                    (item for item in screen_map[source_id].controls
                     if item.control_id == transition.control_id and is_observed_navigation(source_id, item)),
                    None,
                )
                if control and control.semantic_label:
                    step = f"Tap {control.semantic_label}"
                    paths[transition.to_screen_id] = [*paths[source_id], step]
                    milestones = [*uat_paths[source_id], step]
                    if discovery.target_kind in {"android", "ios"}:
                        before = AutopilotDiscoveryService._active_tab_labels(screen_map[source_id].controls)
                        destination = screen_map[transition.to_screen_id]
                        selected = set(AutopilotDiscoveryService._active_tab_labels(destination.controls)).difference(before)
                        milestones.extend(
                            f"Verify selected tab {item.semantic_label}"
                            for item in destination.controls
                            if item.selected and AutopilotDiscoveryService._normalize(item.semantic_label) in selected
                        )
                    uat_paths[transition.to_screen_id] = milestones
                    pending.append(transition.to_screen_id)
        prompt_tests: list[AutopilotTest] = []
        checkpoint_tests: list[AutopilotTest] = []
        if discovery.runtime_prompts:
            # Older persisted maps can contain non-terminal options such as
            # location accuracy toggles, even though new captures filter them.
            # Revalidate the label at case generation so legacy records cannot
            # turn a modifier into a runnable allow/deny branch.
            from app.services.autopilot_discovery import AutopilotDiscoveryService

        for prompt in discovery.runtime_prompts:
            for choice in prompt.choices:
                normalized_choice = re.sub(r"\s+", " ", str(choice.label or "")).strip().lower()
                terminal_decision = AutopilotDiscoveryService._prompt_choice_decision(
                    normalized_choice, exact=prompt.kind == "app_confirmation",
                )
                if (
                    choice.decision not in {"allow", "deny"}
                    or terminal_decision != choice.decision
                ):
                    continue
                decision_label = "allow" if choice.decision == "allow" else "deny"
                prompt_label = prompt.title or f"{prompt.kind.replace('_', ' ')} prompt"
                has_locator = bool(choice.locators)
                prompt_tests.append(
                    AutopilotTest(
                        id=cls._runtime_case_id("PROMPT", prompt.prompt_id, choice.key),
                        suite="Permissions",
                        bucket="permissions",
                        title=f"Choose {choice.label} when the app shows: {prompt_label}",
                        priority="high",
                        objective=(
                            f"Verify the application behavior when the user chooses the observed "
                            f"{decision_label} option {choice.label!r} on the {prompt_label.lower()}."
                        ),
                        steps=["Launch application", f"Choose observed prompt option {choice.label}"],
                        expected=[
                            f"The {choice.label} choice is applied to the observed {prompt_label.lower()}",
                            f"The application returns to observed screen {choice.resulting_screen_id}"
                            if choice.resulting_screen_id
                            else f"The choice opens {choice.resulting_surface_label}"
                            if choice.resulting_surface_kind and choice.resulting_surface_label
                            else "The application remains usable after the prompt choice",
                        ],
                        preconditions=[
                            "Reset the app/device prompt state so this branch is visible before execution.",
                            "Android may remember a permission or location choice between runs.",
                        ],
                        evidence_required=["prompt screenshot", "selected choice", "resulting app screen"],
                        autonomous_candidate=has_locator,
                        dependency=(
                            None
                            if has_locator
                            else "The prompt option was observed but has no deterministic locator for replay."
                        ),
                        runtime_prompt_id=prompt.prompt_id,
                        runtime_prompt_choice=choice.key,
                        observation_refs=[prompt.observation_ref] if prompt.observation_ref else [],
                    )
                )

        requested_types = " ".join(analysis.scope.requested_test_types).casefold()

        def asked_for(*terms: str) -> bool:
            return any(re.search(rf"\b{term}", requested_types) for term in terms)

        queues: dict[str, list[AutopilotTest]] = {
            "main_job": [],
            "page": [],
            "functional_positive": [],
            "functional_negative": [],
            "ui_positive": [],
            "ui_negative": [],
            "accessibility": [],
            "uat_positive": [],
            "uat_negative": [],
            "sit_positive": [],
            "sit_negative": [],
        }
        # Cases that only a person with the service's own data can perform, and that nobody asked for.
        left_out: list[AutopilotTest] = []
        scroll_destinations: dict[tuple[str, str], DiscoveredScreen] = {}
        for transition in discovery.transitions:
            if (
                transition.action == "scroll"
                and transition.from_screen_id != transition.to_screen_id
                and transition.to_screen_id in screen_map
            ):
                direction = "right" if transition.control_label.casefold() == "scroll right" else "down"
                scroll_destinations.setdefault((transition.from_screen_id, direction), screen_map[transition.to_screen_id])
        # Business-acceptance and system-integration cases are a second-stage
        # expansion.  They are eligible only when discovery actually observes
        # a credential form; a public page with a contact/search field is not
        # evidence of UAT, SIT, SIP, investment or vault workflows.
        def screen_has_auth_checkpoint(screen: DiscoveredScreen) -> bool:
            # A lone email field (newsletter/contact/search) is ordinary
            # public test data, not a login.  Authentication becomes a real
            # checkpoint only when the live screen exposes a sign-in control,
            # or a conventional username + password pair.  This keeps UAT/
            # SIT expansion evidence-driven instead of profile-driven.
            # Import lazily because the discovery adapter imports this service
            # for its execution helpers.
            from app.services.autopilot_discovery import AutopilotDiscoveryService

            credentials = [
                control
                for control in screen.controls
                if control.enabled and control.input_capable and control.input_kind == "credential"
            ]
            # A public "Log in"/"Sign in" link can simply be navigation to a
            # separate route. It is not a credential checkpoint until the live
            # screen exposes at least one credential field. This prevents a
            # header link from promoting UAT/SIT cases before the form is
            # actually reached.
            if not credentials:
                return False
            if AutopilotDiscoveryService._auth_submit_control(screen.controls) is None:
                # A conventional username + password pair is sufficient even
                # when the submit control uses a product-specific label.
                hints: set[str] = set()
                for control in credentials:
                    semantic = " ".join(
                        [
                            control.semantic_label or "",
                            control.content_description or "",
                            control.resource_id or "",
                            control.class_name or "",
                        ]
                    ).casefold()
                    hints.add(
                        "password"
                        if any(
                            token in semantic
                            for token in ("password", "passcode", "secret", "pin", "secure")
                        )
                        else "username"
                    )
                return "password" in hints and "username" in hints
            # An explicit sign-in/continue control plus one credential field
            # is enough: many products collect User ID first and ask for the
            # password on the following screen.
            return True

        # A guest run leaves out the cases that only an account can perform.
        guest_run = discovery.target_kind == "web" and discovery.skip_sign_in and not discovery.authenticated_surface_observed
        auth_observed = not guest_run and any(screen_has_auth_checkpoint(screen) for screen in screens)
        affirmative_checkpoint_labels = {
            "proceed", "continue", "confirm", "yes", "accept", "allow", "enable", "verify", "submit",
        }
        negative_checkpoint_labels = {
            "cancel", "no", "not now", "no thanks", "decline", "reject", "back", "stay",
        }
        confirmation_copy = re.compile(
            r"\b(?:are you sure|by proceeding|do you want|confirmation|this action will|"
            r"will be logged out|logged out from|cannot be undone|discard|remove|delete|sign out|log out)\b",
            re.I,
        )
        high_impact_confirmation_copy = re.compile(
            r"\b(?:money|payment|pay|transfer|withdraw|deposit|purchase|buy|sell|trade|transaction|funds|"
            r"delete|remove|erase|clear\s+(?:all\s+)?data|close\s+(?:the\s+)?account|"
            r"terminate\s+(?:the\s+)?account|permanently|cannot\s+be\s+undone|irreversible|"
            r"reset\s+(?:the\s+)?password|change\s+(?:the\s+)?password|revoke\s+access|"
            r"disable\s+(?:(?:two|2)\s*[- ]?factor|mfa))\b",
            re.I,
        )

        def normalized_checkpoint_label(value: str | None) -> str:
            return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold())).strip()

        web_entry_screens: dict[str, str] = {}
        if discovery.target_kind == "web":
            for screen in screens:
                if screen.url:
                    web_entry_screens.setdefault(screen.url, screen.screen_id)

        reached_tabs = {
            AutopilotDiscoveryService._active_tab_labels(screen.controls) for screen in screens if screen.screen_id in paths
        }
        personal_labels = observed_personal_labels(screens) if discovery.target_kind != "web" else set()
        label_screens = Counter(
            label for screen in screens
            for label in {AutopilotDiscoveryService._normalize(control.semantic_label) for control in screen.controls}
        )

        def field_key(control: DiscoveredControl) -> tuple[str, str]:
            return AutopilotDiscoveryService._normalize(control.semantic_label), control.locators[0].value

        field_screens = Counter(
            key for screen in screens
            for key in {field_key(control) for control in screen.controls if control.input_capable and control.locators}
        )

        def distinctiveness(control: DiscoveredControl) -> tuple[bool, int]:
            """Prefer what is fixed on a page and not repeated on every other page."""
            return (
                bool(re.search(r"\d", control.semantic_label)) or len(control.semantic_label) > 60,
                label_screens[AutopilotDiscoveryService._normalize(control.semantic_label)],
            )

        def found_once(control: DiscoveredControl) -> bool:
            return any(locator.confidence >= 0.90 for locator in control.locators)

        def best_shown(page_controls: list[DiscoveredControl]) -> list[DiscoveredControl]:
            """A website repeats its name and menu on every page, so they do not show which page opened."""
            names = Counter(AutopilotDiscoveryService._normalize(item.semantic_label) for item in page_controls)

            def order(control: DiscoveredControl) -> tuple[bool, bool, bool]:
                name = AutopilotDiscoveryService._normalize(control.semantic_label)
                return (
                    not found_once(control) or names[name] > 1,
                    len(screens) > 2 and label_screens[name] * 2 > len(screens),
                    control.class_name not in {"h1", "h2"},
                )

            return sorted(page_controls, key=order)

        # A menu is on every page of a website. One page tests each entry, where it opens another page.
        menu_pages: dict[tuple[str, str], str] = {}
        if discovery.target_kind == "web":
            for moves in (True, False):
                for edge in discovery.transitions:
                    if (
                        edge.action == "tap" and (edge.from_screen_id != edge.to_screen_id) is moves
                        and edge.from_screen_id in screen_map and edge.from_screen_id not in expired_session_screens
                    ):
                        menu_pages.setdefault(
                            (AutopilotDiscoveryService._normalize(edge.control_label), edge.to_screen_id), edge.from_screen_id,
                        )

        # The same tabs are on every page. One page tests each of them, where it opened another page.
        tab_pages: dict[str, str] = {}
        if discovery.target_kind != "web":
            for screen, moves in ((screen, moves) for moves in (True, False) for screen in screens):
                for control in screen.controls:
                    if (
                        screen.screen_id in paths and is_primary_tab(control.semantic_label)
                        and any(
                            edge.from_screen_id == screen.screen_id and edge.control_id == control.control_id
                            and edge.action == "tap" and (edge.to_screen_id != screen.screen_id) is moves
                            for edge in discovery.transitions
                        )
                    ):
                        tab_pages.setdefault(AutopilotDiscoveryService._navigation_label(control.semantic_label), screen.screen_id)
        # Without a selected tab to compare, the name tells two views of one page.
        names_reached = set() if any(
            AutopilotDiscoveryService._active_tab_labels(screen.controls) for screen in screens
        ) else {screen.page_label for screen in screens if screen.screen_id in paths and screen.page_label}
        # Without an account nothing that the app keeps can be told apart from a customer's own data.
        job_form = item_form(discovery, paths) if not auth_observed or discovery.full_uat_exploration else None
        if job_form is not None:
            job_screen = cls._runtime_screen_label(job_form.source, screens.index(job_form.source) + 1)
            for job in main_job_cases(job_form, paths[job_form.source.screen_id]):
                queues["main_job"].append(AutopilotTest(
                    id=cls._runtime_case_id(f"JOB-{job['key']}", job_form.source.screen_id, job_form.entry.control_id),
                    suite="Main jobs",
                    bucket="functional_positive",
                    title=job["title"],
                    priority="critical",
                    objective=job["objective"],
                    steps=job["steps"],
                    expected=job["expected"],
                    autonomous_candidate=True,
                    synthetic_data_strategy=f"main_job:{job_form.thing}",
                    evidence_required=["screenshot after each job", "UI hierarchy"],
                    journey=f"{job_form.thing.capitalize()} management",
                    page_label=job_screen,
                    page_url=job_form.source.url,
                    runtime_screen_id=job_form.source.screen_id,
                    runtime_control_id=job_form.entry.control_id,
                ))
        for screen_index, screen in enumerate(screens, start=1):
            if discovery.target_kind != "web" and screen.screen_id not in paths and (
                # Nobody can bring up an expired session on demand.
                screen.screen_id in expired_session_screens
                # A second view of a tab page that has its own route adds nothing that can run.
                or (tabs := AutopilotDiscoveryService._active_tab_labels(screen.controls)) and tabs in reached_tabs
                or screen.page_label in names_reached and any(is_primary_tab(control.semantic_label) for control in screen.controls)
            ):
                continue
            screen_label = cls._runtime_screen_label(screen, screen_index)
            journey_label = screen.journey or observed_journey_label(screen, screen_index)
            controls = [
                control for control in screen.controls
                if control.enabled and control.locators and not control.resource_id.startswith("android:id/")
                # A customer's name is personal data, and is wrong for the next user.
                and (control.input_capable or not is_personal_label(control.semantic_label, personal_labels))
                and (
                    not analysis.scope_modules or not is_primary_tab(control.semantic_label)
                    or matches_module(analysis.scope_modules, control.semantic_label)
                )
            ]
            label_counts = Counter(
                AutopilotDiscoveryService._normalize(control.semantic_label)
                for control in screen.controls if control.enabled and control.locators
            )
            named_controls = [
                control for control in controls
                if cls._is_runtime_assertion_anchor(control)
                and label_counts[AutopilotDiscoveryService._normalize(control.semantic_label)] == 1
            ]
            anchor = (
                next(iter(best_shown(named_controls)), None) if discovery.target_kind == "web"
                else min(named_controls, key=distinctiveness, default=None)
            )
            if discovery.target_kind == "android":
                anchor = next(
                    (control for control in named_controls
                     if not control.input_capable
                     and AutopilotDiscoveryService._is_transaction_navigation_entry(control.semantic_label)),
                    anchor,
                )
            anchor_label = anchor.semantic_label if anchor else None
            direct_web_entry = screen.url and web_entry_screens.get(screen.url) == screen.screen_id
            navigation = (
                [OPEN_OBSERVED_WEB_PAGE] if direct_web_entry else ["Launch application", *paths.get(screen.screen_id, [])]
            )

            visible_labels = {AutopilotDiscoveryService._normalize(item.semantic_label) for item in screen.controls}
            source_tabs = AutopilotDiscoveryService._active_tab_labels(screen.controls)
            for direction in ("down", "right"):
                viewport = scroll_destinations.get((screen.screen_id, direction))
                if viewport is None or AutopilotDiscoveryService._is_session_timeout(viewport) or AutopilotDiscoveryService._credential_controls(viewport):
                    continue
                destination_tabs = AutopilotDiscoveryService._active_tab_labels(viewport.controls)
                if source_tabs and destination_tabs and source_tabs != destination_tabs:
                    continue
                revealed = next((item for item in viewport.controls if (
                    item.enabled and not item.input_capable and not item.scrollable
                    and not is_personal_label(item.semantic_label, personal_labels)
                    and AutopilotDiscoveryService._normalize(item.semantic_label) not in visible_labels | {"", "view", "imageview", "button", "control"}
                    and any(locator.confidence >= 0.82 for locator in item.locators)
                )), None)
                if revealed is None:
                    continue
                label = re.sub(r"\s+", " ", revealed.semantic_label).strip()
                queues["functional_positive"].append(AutopilotTest(
                    id=cls._runtime_case_id("SCROLL", screen.screen_id, direction),
                    suite="Functional · Positive",
                    bucket="functional_positive",
                    title=f"Scrolling {direction} on {screen_label} shows {label}",
                    priority="medium",
                    objective="Verify the scroll reveals a specific control outside the starting viewport.",
                    steps=[*navigation, f"Scroll {direction} to reveal more content", f"Verify {label}"],
                    expected=[f"{label} is visible after scrolling {direction}"],
                    autonomous_candidate=screen.screen_id in paths,
                    dependency=None if screen.screen_id in paths else "An observed navigation route to this scroll is required.",
                    evidence_required=["scroll action", "resulting UI hierarchy"],
                    journey=journey_label,
                    page_label=screen_label,
                    page_url=screen.url,
                    runtime_screen_id=screen.screen_id,
                ))

            # App-level confirmations are ordinary discovered screens, not
            # native OS prompts. Generate both observed branches only when the
            # hierarchy contains explanatory confirmation copy and a paired
            # affirmative/cancel control with deterministic locators.
            visible_confirmation_copy = " ".join(
                value
                for control in screen.controls
                if (
                    not control.input_capable
                    and normalized_checkpoint_label(control.semantic_label)
                    not in affirmative_checkpoint_labels | negative_checkpoint_labels
                )
                for value in (
                    control.semantic_label,
                    control.text,
                    control.content_description,
                )
                if value
            )
            if confirmation_copy.search(visible_confirmation_copy):
                branch_controls = [
                    control
                    for control in screen.controls
                    if control.enabled
                    and control.clickable
                    and not control.input_capable
                    and control.locators
                    and control.risk == "review"
                ]
                affirmative = {}
                negative = {}
                for control in branch_controls:
                    label = normalized_checkpoint_label(control.semantic_label)
                    confidence = max((item.confidence for item in control.locators), default=0.0)
                    if label in affirmative_checkpoint_labels:
                        previous = affirmative.get(label)
                        if previous is None or confidence > max(
                            (item.confidence for item in previous.locators), default=0.0
                        ):
                            affirmative[label] = control
                    if label in negative_checkpoint_labels:
                        previous = negative.get(label)
                        if previous is None or confidence > max(
                            (item.confidence for item in previous.locators), default=0.0
                        ):
                            negative[label] = control

                if affirmative and negative:
                    for decision, choices in (("confirm", affirmative), ("cancel", negative)):
                        for label, control in choices.items():
                            reachable = screen.screen_id in paths
                            checkpoint_tests.append(
                                AutopilotTest(
                                    id=cls._runtime_case_id(
                                        "CHECKPOINT", screen.screen_id, control.control_id
                                    ),
                                    suite="Functional · Confirmation",
                                    bucket=(
                                        "functional_positive"
                                        if decision == "confirm"
                                        else "functional_negative"
                                    ),
                                    title=(
                                        f"Choose {control.semantic_label} "
                                        f"on {screen_label}"
                                    ),
                                    priority="high",
                                    risk_level="high" if decision == "confirm" else "medium",
                                    objective=(
                                        "Verify the observed application confirmation branch and "
                                        "the resulting screen state."
                                    ),
                                    steps=[
                                        *navigation,
                                        f"Tap {control.semantic_label}",
                                        "Verify the application leaves or changes the observed confirmation state",
                                    ],
                                    expected=[
                                        (
                                            f"The observed {control.semantic_label} confirmation choice "
                                            "changes the application screen."
                                            if decision == "confirm"
                                            else "The observed cancel choice closes the confirmation "
                                            "without taking its affirmative action."
                                        ),
                                        "The application remains responsive after the choice.",
                                    ],
                                    preconditions=[
                                        "Use the observed prompt copy and controls from Runtime Discovery.",
                                        (
                                            "Run affirmative branches only with an isolated non-production "
                                            "test account."
                                            if decision == "confirm"
                                            else "The cancel branch must leave the affirmative action unapplied."
                                        ),
                                    ],
                                    cleanup_requirements=(
                                        [
                                            "Restore or re-authenticate the isolated test account if "
                                            "the observed action invalidates other sessions."
                                        ]
                                        if decision == "confirm"
                                        else []
                                    ),
                                    # Reversible session confirmations such as
                                    # "log out other devices" are prompt
                                    # branches the user explicitly asked
                                    # Autopilot to explore. Keep actual money,
                                    # deletion, account closure and security
                                    # changes behind the existing UAT gate.
                                    destructive=(
                                        decision == "confirm"
                                        and high_impact_confirmation_copy.search(visible_confirmation_copy) is not None
                                    ),
                                    requires_auth=auth_observed,
                                    autonomous_candidate=reachable,
                                    dependency=(
                                        None
                                        if reachable
                                        else "A safe observed route from application launch to this confirmation screen is required."
                                    ),
                                    evidence_required=[
                                        "confirmation screenshot",
                                        "selected option",
                                        "before-and-after UI hierarchy",
                                    ],
                                    journey=journey_label,
                                    page_label=screen_label,
                                    page_url=screen.url,
                                    runtime_screen_id=screen.screen_id,
                                    source_refs=(
                                        [screen.observation_ref]
                                        if screen.observation_ref
                                        else []
                                    ),
                                )
                            )

            own_fields = [control for control in controls if control.input_capable]
            if discovery.target_kind == "web":
                # A search or newsletter field at the edge of every page needs one test, not one on each page.
                own_fields = [
                    control for control in own_fields
                    if field_screens[field := field_key(control)] * 2 <= len(screens) or len(screens) < 3
                    or tested_fields.setdefault(field, screen.screen_id) == screen.screen_id
                ]

            if anchor_label:
                queues["page"].append(
                    AutopilotTest(
                        id=cls._runtime_case_id("PAGE", screen.screen_id),
                        suite="Page-level",
                        bucket="page_level",
                        title=f"{screen_label} opens and shows {shown_name(anchor_label)}",
                        priority="high",
                        objective="Verify the observed screen renders and exposes at least one deterministic interactive or semantic control.",
                        steps=[*navigation, f"Verify {anchor_label}"],
                        expected=[f"{anchor_label} is visible on {screen_label}"],
                        evidence_required=["screen screenshot", "UI hierarchy"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                    )
                )
                # The same check as the one above, for a plan in which the person wants to see interface checks.
                (queues["ui_positive"] if asked_for("ui", "visual", "user interface") else left_out).append(
                    AutopilotTest(
                        id=cls._runtime_case_id("UI", screen.screen_id, anchor.control_id),
                        suite="UI · Positive",
                        bucket="ui_positive",
                        title=f"{shown_name(anchor_label)} can be read and used on {screen_label}",
                        priority="medium",
                        objective="Check an observed screen's primary control for stable visibility, readable semantics and safe interaction readiness.",
                        steps=[*navigation, f"Verify {anchor_label}"],
                        expected=[f"{anchor_label} is visible, labelled and usable on {screen_label}"],
                        evidence_required=["screen screenshot", "UI hierarchy"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                    )
                )

            if anchor_label and discovery.target_kind == "web" and screen is not screens[0]:
                # The accessibility baseline checks the first page.
                queues["accessibility"].append(
                    AutopilotTest(
                        id=cls._runtime_case_id("A11Y", screen.screen_id),
                        suite="Accessibility",
                        bucket="accessibility",
                        title=f"Everything on {screen_label} has a name for screen readers",
                        priority="medium",
                        objective="Verify that every link, button and field on the page has a name that a screen reader can say.",
                        steps=[*navigation, f"Verify {anchor_label}"],
                        expected=[f"Each link, button and field on {screen_label} has an accessible name"],
                        evidence_required=["UI hierarchy", "locator evidence"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                    )
                )

            if auth_observed:
                # UAT and SIT are intentionally represented per observed
                # screen only after a concrete sign-in control was found.
                # A website opens each page by its address, which the page case already checks.
                (left_out if anchor_label and discovery.target_kind == "web" else queues["uat_positive"]).append(
                    AutopilotTest(
                        id=cls._runtime_case_id("UAT-POS", screen.screen_id),
                        suite="UAT · Positive",
                        bucket="uat",
                        title=f"A customer can reach {screen_label}",
                        priority="high",
                        objective="Replay the observed navigation journey and verify its destination. Business acceptance remains subject to approved criteria.",
                        steps=["Launch application", *uat_paths[screen.screen_id], f"Verify {anchor_label or screen_label}"] if screen.screen_id in uat_paths else [f"Navigate to {screen_label}"],
                        expected=[f"The observed destination control {anchor_label or screen_label} is visible"],
                        requires_auth=True,
                        autonomous_candidate=bool(anchor_label and screen.screen_id in paths),
                        dependency=None if screen.screen_id in paths else "A replayable navigation path to this screen is required.",
                        evidence_required=["acceptance trace", "journey screenshot", "business oracle"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                    )
                )
                (queues["uat_negative"] if own_fields and asked_for("uat", "acceptance") else left_out).append(
                    AutopilotTest(
                        id=cls._runtime_case_id("UAT-NEG", screen.screen_id),
                        suite="UAT · Negative",
                        bucket="uat",
                        title=f"{screen_label} follows the agreed rules for wrong input",
                        priority="high",
                        objective="Validate signed-off rejection, boundary and recovery behavior associated with this observed screen.",
                        steps=[f"Navigate to {screen_label}", "Exercise an approved invalid or boundary scenario", "Verify recovery feedback"],
                        expected=[f"The negative acceptance criteria for {screen_label} are satisfied without invalid state"],
                        requires_auth=True,
                        requires_test_data=True,
                        dependency="Signed-off negative acceptance criteria, approved synthetic fixtures, oracle access and cleanup are required.",
                        evidence_required=["acceptance trace", "error screenshot", "oracle result"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                    )
                )
                (queues["sit_positive"] if asked_for("sit", "system integration", "integration") else left_out).append(
                    AutopilotTest(
                        id=cls._runtime_case_id("SIT-POS", screen.screen_id),
                        suite="SIT · Positive",
                        bucket="sit",
                        title=f"{screen_label} shows the same data as its service",
                        priority="high",
                        objective="Correlate the observed screen outcome with the approved backend and third-party contract.",
                        steps=[f"Navigate to {screen_label}", "Correlate the UI outcome with the API/oracle", "Verify persisted state"],
                        expected=[f"The service and UI outcomes agree for the {screen_label} path"],
                        requires_auth=True,
                        requires_test_data=True,
                        dependency="Non-production endpoints, API/oracle reference, synthetic data and reset capability are required.",
                        evidence_required=["request/response evidence", "UI screenshot", "persistence result"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                    )
                )
                (queues["sit_negative"] if asked_for("sit", "system integration", "integration") else left_out).append(
                    AutopilotTest(
                        id=cls._runtime_case_id("SIT-NEG", screen.screen_id),
                        suite="SIT · Negative",
                        bucket="sit",
                        title=f"{screen_label} recovers when its service fails",
                        priority="high",
                        objective="Validate timeout, malformed response and recoverable dependency failures at this observed screen.",
                        steps=[f"Navigate to {screen_label}", "Inject an approved non-production dependency failure", "Verify retry and recovery behavior"],
                        expected=[f"The {screen_label} flow surfaces a controlled error and preserves data integrity"],
                        requires_auth=True,
                        requires_test_data=True,
                        dependency="Approved non-production fault injection, API/oracle reference, synthetic data and reset capability are required.",
                        evidence_required=["failure request/response", "retry telemetry", "cleanup result"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                    )
                )

            # Keep every observed safe control in the compiled plan.  The old
            # six-control slice silently hid functional journeys on dense
            # screens and made the plan look complete when it was not.
            safe_controls = [
                control
                for control in controls
                if control.clickable and is_observed_navigation(screen.screen_id, control)
            ]
            questions = [control for control in safe_controls if control.semantic_label.endswith(("?", "\u061f"))]
            opened = {
                edge.control_id for edge in discovery.transitions
                if edge.action == "tap" and edge.from_screen_id == screen.screen_id and edge.to_screen_id != screen.screen_id
            }
            # One answer shows that the questions of a page open.
            question = next((item for item in questions if item.control_id in opened), questions[0] if questions else None)
            for control in safe_controls:
                if discovery.target_kind != "web" and (
                    any(control is item for item in questions) and control is not question
                    or tab_pages.get(AutopilotDiscoveryService._navigation_label(control.semantic_label), screen.screen_id)
                    != screen.screen_id and is_primary_tab(control.semantic_label)
                ):
                    continue
                if (
                    discovery.target_kind == "web" and control.semantic_label == control.class_name
                    and not control.text and not control.content_description
                ):
                    # It has no name to press it by. The accessibility check reports it.
                    continue
                if discovery.target_kind == "web" and screen.url:
                    on_page = (urldefrag(screen.url)[0], control.control_id)
                    if on_page in tested_on_page:
                        continue
                    if screen.screen_id not in web_views:
                        tested_on_page.add(on_page)
                if control.risk_reason in {SIMILAR_PAGE, SAME_LINK}:
                    # Three products were opened. The others need no case of their own.
                    continue
                label = re.sub(r"\s+", " ", control.semantic_label).strip()[:120] or "safe control"
                transition = next(
                    (
                        item
                        for item in discovery.transitions
                        if item.from_screen_id == screen.screen_id
                        and item.control_id == control.control_id
                        and item.to_screen_id in screen_map
                        and item.to_screen_id not in expired_session_screens
                        and item.action == "tap"
                    ),
                    None,
                )
                if transition is None and discovery.target_kind == "web" and control.control_id in web_taps:
                    # The same control, such as a menu entry, is tested on the page
                    # where its result was observed.
                    continue
                if transition is not None and discovery.target_kind == "web" and menu_pages.get(
                    (AutopilotDiscoveryService._normalize(transition.control_label), transition.to_screen_id), screen.screen_id,
                ) != screen.screen_id and screen.screen_id not in web_views:
                    continue
                target_screen = screen_map.get(transition.to_screen_id) if transition else None
                is_tab_control = discovery.target_kind in {"android", "ios"} and (
                    bool(re.search(r"\s+tab\s+\d+\s+of\s+\d+$", label, re.I))
                    or target_screen is not None and AutopilotDiscoveryService._normalize(label)
                    in AutopilotDiscoveryService._active_tab_labels(target_screen.controls)
                )
                is_back_control = bool(
                    re.search(
                        r"(?<![a-z0-9])(?:back|go back|navigate back|close)(?![a-z0-9])",
                        label.casefold(),
                    )
                )
                if is_back_control and (target_screen is None or target_screen.screen_id == screen.screen_id):
                    target_screen = screen_map.get(AutopilotDiscoveryService.observed_back_destination(
                        discovery, screen.screen_id, control.control_id,
                    ))
                target_controls = target_screen.controls if target_screen else []
                if discovery.target_kind != "web":
                    target_controls = sorted((
                        item for item in target_controls
                        if item.input_capable or not is_personal_label(item.semantic_label, personal_labels)
                    ), key=distinctiveness)
                else:
                    target_controls = best_shown(target_controls)
                target_anchor = next(
                    (
                        item for item in target_controls
                    if item.enabled and item.locators and cls._is_runtime_assertion_anchor(item)
                    and (not is_back_control or AutopilotDiscoveryService._normalize(item.semantic_label) not in visible_labels)
                    and (not analysis.scope_modules or not is_primary_tab(item.semantic_label)
                         or matches_module(analysis.scope_modules, item.semantic_label))
                    ),
                    None,
                )
                assertion_label = target_anchor.semantic_label if target_anchor else label
                opened_name = (
                    cls._runtime_screen_label(target_screen, screens.index(target_screen) + 1)
                    if target_screen is not None and target_screen.screen_id != screen.screen_id else None
                )
                if opened_name == screen_label:
                    opened_name = None
                closes_view = screen.screen_id in web_views and re.fullmatch(r"(?:close|dismiss|[x×])", label.casefold()) is not None
                destination_observed = closes_view or is_tab_control or target_screen is not None and (
                    not is_back_control or target_anchor is not None
                )
                if not destination_observed and discovery.target_kind == "web":
                    # The same menu entry waits for one reason on every page.
                    if control.control_id in not_opened:
                        continue
                    not_opened.add(control.control_id)
                destination_dependency = (
                    None if destination_observed else
                    f"Discovery has not opened {label} yet. Continue discovery to include it."
                    if discovery.target_kind == "web" and control.class_name == "a" and not LINK_ACTS.search(label) else
                    f"QTXpert did not press {label}, because it can change data on the website. "
                    "Allow transactions to include it."
                    if discovery.target_kind == "web" else
                    f"Runtime Discovery has not observed where {label} leads; safely map its destination before executing this case."
                )
                # A control of an app that discovery did not press has no known result to check.
                (queues["functional_positive"] if destination_observed or discovery.target_kind == "web" else left_out).append(
                    AutopilotTest(
                        id=cls._runtime_case_id("FUNC-POS", screen.screen_id, control.control_id),
                        runtime_control_id=control.control_id,
                        suite="Functional · Positive",
                        bucket="functional_positive",
                        title=(
                            f"{shown_name(label)} closes {screen_label}" if closes_view
                            else f"{shown_name(label)} opens its page" if is_tab_control
                            else f"{shown_name(label)} on {screen_label} opens {opened_name}" if opened_name
                            else f"{shown_name(label)} on {screen_label} works"
                        ),
                        priority="high",
                        objective="Exercise one observed safe control and verify the resulting evidence-backed state.",
                        steps=[
                            *navigation,
                            f"Tap {label}",
                            *([f"Verify {label} is hidden"] if closes_view
                              else [f"Verify selected tab {label}"] if is_tab_control
                              else [f"Verify {assertion_label}"] if destination_observed else []),
                        ],
                        expected=(
                            [f"{screen_label} closes"] if closes_view
                            else [f"{label} is selected"] if is_tab_control
                            else [f"Activating {label} reaches a stable state with {assertion_label} visible"]
                            if destination_observed else [f"The destination of {label} requires runtime observation"]
                        ),
                        autonomous_candidate=destination_observed,
                        dependency=destination_dependency,
                        evidence_required=["before/after screenshots", "UI hierarchy"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                    )
                )
                if discovery.target_kind == "web":
                    # One case checks every control of the page.
                    continue
                queues["accessibility"].append(
                    AutopilotTest(
                        id=cls._runtime_case_id("A11Y", screen.screen_id, control.control_id),
                        runtime_control_id=control.control_id,
                        suite="Accessibility",
                        bucket="accessibility",
                        title=f"{shown_name(label)} on {screen_label} has a name for screen readers",
                        priority="medium",
                        objective="Verify that the observed safe control has a deterministic accessible name and can be located safely.",
                        steps=[*navigation, f"Verify {label}"],
                        expected=[f"{label} has an accessible name and stable locator"],
                        evidence_required=["UI hierarchy", "locator evidence"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                    )
                )

            # Input coverage is evidence-scoped too; do not discard fields on
            # forms with more than four controls.  Sensitive values remain
            # checkpoint-gated and are never inferred from the UI.
            for control in own_fields:
                label = re.sub(r"\s+", " ", control.semantic_label).strip()[:120] or "input field"
                input_is_sensitive = control.input_kind == "credential"
                # Credentials are exercised by the authenticated journey using
                # the encrypted, user-approved input bundle. Generating a
                # separate synthetic "valid value" case for username/password
                # would either fail on a generic fixture gate or risk repeated
                # login attempts and account lockout.
                if input_is_sensitive:
                    continue
                input_is_reachable = screen.screen_id in paths or (discovery.target_kind == "web" and bool(screen.url))
                input_candidate = input_is_reachable and not input_is_sensitive
                input_navigation = [*navigation]
                input_dependency = (
                    None
                    if input_candidate
                    else "A field value and replayable navigation path are required; credentials and OTPs are always user-supplied."
                )
                queues["functional_positive"].append(
                    AutopilotTest(
                        id=cls._runtime_case_id("FUNC-INPUT-POS", screen.screen_id, control.control_id),
                        runtime_control_id=control.control_id,
                        suite="Functional · Positive",
                        bucket="functional_positive",
                        title=f"{shown_name(label)} on {screen_label} accepts a valid value",
                        priority="high",
                        objective="Verify an observed input accepts an approved synthetic value and advances the safe journey.",
                        steps=[*input_navigation, f"Enter a valid value into {label}", f"Verify {label} is accepted"],
                        expected=[f"A valid synthetic value is accepted for {label} without an invalid state"],
                        requires_test_data=True,
                        autonomous_candidate=input_candidate,
                        synthetic_data_strategy="valid_field_probe" if input_candidate else None,
                        dependency=input_dependency,
                        evidence_required=["input-state screenshot", "validation evidence", "cleanup result"],
                        journey=journey_label,
                        page_label=screen_label,
                        page_url=screen.url,
                        runtime_screen_id=screen.screen_id,
                        data_probes=input_probe_guidance(label, control.input_kind),
                    )
                )
                if input_candidate and "max" in control.input_constraints and field_probe_value(control, upper=True) is not None:
                    template = queues["functional_positive"][-1]
                    for invalid in (False, True):
                        kind = "above the maximum" if invalid else "at the upper boundary"
                        rule = "rejects a value above its limit" if invalid else "accepts its highest value"
                        queues["functional_negative" if invalid else "functional_positive"].append(
                            template.model_copy(update={
                                "id": cls._runtime_case_id("INPUT-ABOVE-MAX" if invalid else "INPUT-MAX", screen.screen_id, control.control_id),
                                "bucket": "functional_negative" if invalid else "functional_positive",
                                "title": f"{shown_name(label)} on {screen_label} {rule}",
                                "objective": f"Verify the observed upper boundary for {label}.",
                                "steps": [*input_navigation, f"Enter {'an invalid' if invalid else 'a valid'} value into {label}",
                                          "Verify validation feedback" if invalid else f"Verify {label} is accepted"],
                                "expected": [f"{label} exposes a validation result {kind}."],
                                "synthetic_data_strategy": "invalid_upper_probe" if invalid else "valid_upper_probe",
                            })
                        )
                if input_candidate and "required" in control.input_constraints and field_probe_value(control) is not None:
                    queues["functional_negative"].append(
                        queues["functional_positive"][-1].model_copy(update={
                            "id": cls._runtime_case_id("INPUT-EMPTY", screen.screen_id, control.control_id),
                            "bucket": "functional_negative",
                            "title": f"{shown_name(label)} on {screen_label} cannot be left empty",
                            "objective": f"Verify the observed required-field rule for {label}.",
                            "steps": [*input_navigation, f"Clear {label}", "Verify validation feedback"],
                            "expected": [f"An empty {label} exposes required-field validation."],
                            "synthetic_data_strategy": "required_field_probe",
                        })
                    )
                # Without a rule that the app shows, no value is known to be wrong.
                if not input_is_sensitive and (not input_candidate or field_probe_value(control, invalid=True) is not None):
                    queues["functional_negative"].append(
                        AutopilotTest(
                            id=cls._runtime_case_id("FUNC-INPUT-NEG", screen.screen_id, control.control_id),
                            runtime_control_id=control.control_id,
                            suite="Functional · Negative",
                            bucket="functional_negative",
                            title=f"{shown_name(label)} on {screen_label} rejects a wrong value",
                            priority="high",
                            objective="Verify that a known invalid or out-of-range value exposes a field validation state.",
                            steps=[*input_navigation, f"Enter an invalid value into {label}", "Verify validation feedback"],
                            expected=[f"Invalid input for {label} is rejected with specific feedback and no state corruption"],
                            requires_test_data=True,
                            autonomous_candidate=input_candidate,
                            synthetic_data_strategy="invalid_field_probe" if input_candidate else None,
                            dependency=input_dependency or "An approved invalid fixture and reset/cleanup reference are required.",
                            evidence_required=["validation screenshot", "error/oracle evidence", "cleanup result"],
                            journey=journey_label,
                            page_label=screen_label,
                            page_url=screen.url,
                            runtime_screen_id=screen.screen_id,
                            data_probes=input_probe_guidance(label, control.input_kind),
                        )
                    )
                    (queues["ui_negative"] if asked_for("ui", "visual", "user interface") else left_out).append(
                        AutopilotTest(
                            id=cls._runtime_case_id("UI-NEG", screen.screen_id, control.control_id),
                            runtime_control_id=control.control_id,
                            suite="UI · Negative",
                            bucket="ui_negative",
                            title=f"{shown_name(label)} on {screen_label} explains a wrong value clearly",
                            priority="medium",
                            objective="Check that the observed field's invalid and empty states remain readable and accessible.",
                            steps=[*input_navigation, f"Enter an invalid value into {label}", "Verify validation feedback"],
                            expected=[f"The {label} error state is visible, understandable and does not obscure primary controls"],
                            requires_test_data=True,
                            autonomous_candidate=input_candidate,
                            synthetic_data_strategy="invalid_field_probe" if input_candidate else None,
                            dependency=input_dependency or "An approved invalid fixture and visual baseline are required.",
                            evidence_required=["error-state screenshot", "UI hierarchy"],
                            journey=journey_label,
                            page_label=screen_label,
                            page_url=screen.url,
                            runtime_screen_id=screen.screen_id,
                            data_probes=input_probe_guidance(label, control.input_kind),
                        )
                    )
                if auth_observed and input_candidate and (
                    asked_for("uat", "acceptance") or field_probe_value(control, invalid=True) is not None
                ):
                    queues["uat_negative"].append(
                        AutopilotTest(
                            id=cls._runtime_case_id("UAT-NEG-INPUT", screen.screen_id, control.control_id),
                            runtime_control_id=control.control_id,
                            suite="UAT · Negative",
                            bucket="uat",
                            title=f"{shown_name(label)} on {screen_label} tells a customer how to correct a wrong value",
                            priority="high",
                            objective="Probe an observed field with a bounded invalid value and expose the product's recovery guidance for UAT review.",
                            steps=[*input_navigation, f"Enter an invalid value into {label}", "Verify validation feedback"],
                            expected=[f"The {label} journey rejects invalid input with clear, recoverable feedback"],
                            requires_test_data=True,
                            autonomous_candidate=True,
                            synthetic_data_strategy="invalid_field_probe",
                            dependency=None,
                            evidence_required=["validation screenshot", "UI hierarchy", "acceptance trace"],
                            journey=journey_label,
                            page_label=screen_label,
                            page_url=screen.url,
                            runtime_screen_id=screen.screen_id,
                            data_probes=input_probe_guidance(label, control.input_kind),
                        )
                    )

        # Round-robin category queues keep the report readable while retaining
        # every observed case. No category is truncated simply because the
        # target has more than 100 cases.
        merged: list[AutopilotTest] = []
        seen_titles: set[str] = set()
        # Refresh generated cases from the persisted graph so new observations can correct stale assertions.
        for test in [test for test in analysis.tests if not str(test.id).startswith("QT-RUNTIME-")]:
            key = re.sub(r"\W+", " ", test.title.lower()).strip()
            if screens and (
                test.id in _REPLACED_BY_APP_MAP
                or test.id in _NEEDS_A_REQUEST and not asked_for(*_NEEDS_A_REQUEST[test.id])
                # The app asks for a permission on a page. The cases of that question test it.
                or test.id.startswith("QT-AUTO-PERM-") and not asked_for("permission")
            ):
                continue
            if key and key not in seen_titles:
                merged.append(test)
                seen_titles.add(key)
        # What the app is for comes before what its pages look like.
        merged[:0] = queues.pop("main_job")
        queue_order = list(queues.values())
        seen_runtime_ids: set[str] = {test.id for test in merged if test.id.startswith("QT-RUNTIME-")}
        while any(queue_order):
            for queue in queue_order:
                if not queue:
                    continue
                test = queue.pop(0)
                if test.id not in seen_runtime_ids:
                    merged.append(test)
                    seen_runtime_ids.add(test.id)
        merged = cls._filter_tests_for_requested_scope(merged, analysis.scope.requested_test_types)
        merged.extend(cls._web_journey_tests(discovery, screen_map))
        existing_prompt_keys = {test.id for test in merged}
        merged.extend(test for test in prompt_tests if test.id not in existing_prompt_keys)
        existing_checkpoint_keys = {test.id for test in merged}
        merged.extend(
            test for test in checkpoint_tests if test.id not in existing_checkpoint_keys
        )
        refreshed_runtime_count = sum(1 for test in merged if str(test.id).startswith("QT-RUNTIME-"))
        # Re-discovery is idempotent. Replace the previous expansion note
        # instead of accumulating a new "N to N" line on every refresh.
        basis = [
            item
            for item in analysis.analysis_basis
            if not (
                str(item).startswith("Runtime Discovery expanded the plan")
                or str(item).startswith("Runtime Discovery added ")
                or str(item).startswith("Runtime Discovery refreshed ")
            )
        ]
        expansion_note = (
            f"Runtime Discovery refreshed {refreshed_runtime_count} evidence-scoped case(s); the plan now has "
            f"{len(merged)} case(s) across {len(screens)} observed screen(s) and "
            f"{len(prompt_tests) + len(checkpoint_tests)} prompt/confirmation branch(es); "
            "no artificial case-count cap is applied."
        )
        basis.append(expansion_note)
        observed_journeys: list[str] = []
        for index, screen in enumerate(screens, start=1):
            label = screen.journey or observed_journey_label(screen, index)
            if label and label not in observed_journeys:
                observed_journeys.append(label)
        journey_note = "Observed journeys: " + ", ".join(observed_journeys[:20]) + "."
        basis = [item for item in basis if not str(item).startswith("Observed journeys:")]
        basis.append(journey_note)
        scope = update_scope_with_discovery(analysis.scope, discovery)
        input_summary = list(analysis.input_summary)
        input_summary = [
            item for item in input_summary
            if not item.startswith("Static analysis has not observed a sign-in screen")
            and not item.startswith("Runtime Discovery found no sign-in form")
            and not item.startswith("Runtime Discovery observed a sign-in form")
        ]
        if scope.login_observed:
            input_summary.append(
                "Runtime Discovery observed a sign-in form. Autopilot uses matching test inputs and requests any remaining required field."
            )
        else:
            input_summary.append(
                "Runtime Discovery found no sign-in form; public/read-only journeys can continue without credentials."
            )
        short_labels: dict[str, str] = {}
        for control in (control for screen in screens for control in screen.controls):
            label = re.sub(r"\s+", " ", control.semantic_label).strip()
            if repeated_primary_tab_name(label):
                short_labels[label] = label.split()[0]
            elif len(label) > 60 and discovery.target_kind != "web":
                question = re.match(r".{3,100}?[?\u061f]", label)
                short = question.group(0) if question else label[:60].rsplit(" ", 1)[0].rstrip(" ,.;:") + "\u2026"
                short_labels[label] = short_labels[label[:120].strip()] = short
        if short_labels:
            def shown(text: str) -> str:
                for label in sorted(short_labels, key=len, reverse=True):
                    text = text.replace(label, short_labels[label])
                return text

            merged = [
                test.model_copy(update={
                    "title": shown(test.title), "objective": shown(test.objective),
                    "expected": [shown(item) for item in test.expected],
                })
                for test in merged
            ]
        merged = [
            add_test_provenance(
                test,
                target_kind=str(analysis.target_kind or analysis.platform or "android"),
                profile_id=None,
                context_present=False,
                runtime_discovery=discovery,
            )
            for test in merged
        ]
        return analysis.model_copy(
            update={
                "tests": [
                    test for test in merged if scope_allows_design_case(
                        analysis.scope_modules, test, {screen.screen_id for screen in discovery.screens if screen.in_requested_scope},
                    )
                ] if analysis.scope_modules else merged,
                "analysis_basis": basis,
                "critical_journeys": observed_journeys[:20] or analysis.critical_journeys,
                "scope": scope,
                "input_summary": input_summary,
            }
        )

    @classmethod
    def _web_journey_tests(
        cls, discovery: AutopilotDiscoveryResult, screens: dict[str, DiscoveredScreen],
    ) -> list[AutopilotTest]:
        """One case for each transaction that was followed on a confirmed test website."""
        tests = []
        for journey in discovery.web_journeys:
            screen = screens.get(journey.start_screen_id)
            label = (screen.page_label if screen else None) or "Website"
            verbs = {"tap": "Tap", "fill": "Enter", "select": "Choose", "check": "Tick"}
            tests.append(AutopilotTest(
                id=cls._runtime_case_id("TRANSACTION", journey.journey_id, "complete"),
                suite="Functional · Positive",
                bucket="functional_positive",
                title=f"{label} — Complete transaction: {journey.title}",
                priority="critical",
                severity="critical",
                risk_level="high",
                objective="Verify that a customer can complete this transaction and receives a confirmation.",
                steps=[
                    f"Open {label}",
                    *(f"{verbs[step.action]} {step.target}" + (
                        f": {step.value}" if step.value and step.action in {"fill", "select"} else ""
                    ) for step in journey.steps),
                    "Verify the website confirms the transaction",
                ],
                expected=[f"The website shows: {journey.confirmation}" if journey.confirmation
                          else "The website confirms the transaction"],
                destructive=True,
                dependency=journey.stopped_reason,
                evidence_required=["each transaction step", "confirmation shown by the website"],
                journey=screen.journey if screen else None,
                page_label=label,
                page_url=journey.start_url,
                runtime_screen_id=journey.start_screen_id,
                web_journey_id=journey.journey_id,
            ))
        return tests

    @staticmethod
    def _build_web_tests(meta: Dict[str, Any]) -> List[AutopilotTest]:
        """Create a complete, honest website coverage plan from HTML evidence."""
        tests = [
            AutopilotTest(
                id="QT-WEB-SMOKE-001",
                suite="Smoke",
                bucket="page_level",
                title="Load website and verify first render",
                priority="critical",
                objective="Verify the target responds over HTTP(S) and renders a usable first page.",
                steps=["Open the configured website URL", "Wait for DOM content", "Capture screenshot, HTML and response metadata"],
                expected=["The target responds successfully", "A readable document is rendered", "No unhandled browser error is observed"],
            ),
            AutopilotTest(
                id="QT-WEB-PAGE-001",
                suite="Page-level",
                bucket="page_level",
                title="Discover same-origin pages and navigation surface",
                priority="high",
                objective="Build a bounded, evidence-backed map of same-origin pages reachable from the public entry point.",
                steps=["Crawl same-origin links within the configured bound", "Capture page title, URL and interactive controls", "Record blocked or unreachable links"],
                expected=["Each discovered page has a stable URL and captured evidence"],
            ),
            AutopilotTest(
                id="QT-WEB-UI-001",
                suite="UI",
                bucket="ui",
                title="Visual layout and responsive UI baseline",
                priority="medium",
                objective="Check that the start page fits a desktop and a phone screen.",
                steps=["Open the website at desktop and at phone width", "Capture a screenshot of each", "Check that the page does not scroll sideways"],
                expected=["The page fits the width of both screens"],
            ),
            AutopilotTest(
                id="QT-WEB-A11Y-001",
                suite="Accessibility",
                bucket="accessibility",
                title="Semantic controls and accessibility baseline",
                priority="high",
                objective="Inventory interactive controls and identify missing accessible names or keyboard reachability.",
                steps=["Inspect links, buttons, inputs and headings", "Check accessible names and enabled states", "Capture DOM evidence for review"],
                expected=["Critical controls have deterministic accessible names and can be reached safely"],
            ),
            AutopilotTest(
                id="QT-WEB-SEC-001",
                suite="Security",
                bucket="security",
                title="HTTP security headers and transport baseline",
                priority="high",
                objective="Record transport and security-header posture for the target response without attempting exploitation.",
                steps=["Inspect HTTPS redirect and response headers", "Check content-security and framing directives", "Capture headers as evidence"],
                expected=["Transport and security-header posture is documented for review"],
                dependency="Approved security-header policy and dynamic security assessment are required for a conclusive decision.",
            ),
            AutopilotTest(
                id="QT-WEB-FUNC-001",
                suite="Functional · Positive",
                bucket="functional_positive",
                title="Public entry and navigation baseline",
                priority="critical",
                objective="Exercise only the public entry point and same-origin navigation that static HTML/runtime evidence exposes.",
                steps=["Open the website", "Request every page that discovery found", "Record the response of each page"],
                expected=["The start page renders", "Every page that discovery found still opens"],
                dependency="Runtime browser discovery is required before page-level locators or authenticated journeys are emitted.",
                evidence_required=["page screenshots", "HTML/response evidence", "navigation trace"],
            ),
            AutopilotTest(
                id="QT-WEB-PERF-001",
                suite="Performance",
                bucket="performance",
                title="Page responsiveness and network timing baseline",
                priority="high",
                objective="Measure page load and key navigation timings against approved thresholds.",
                steps=["Capture navigation timing", "Measure key public pages", "Record errors and resource failures"],
                expected=["Observed timing and error metrics are reported against approved thresholds"],
                dependency="Performance thresholds, representative browsers and an approved load environment are required.",
            ),
            AutopilotTest(
                id="QT-WEB-REG-001",
                suite="Regression",
                bucket="regression",
                title="Repeatable public-surface regression pack",
                priority="high",
                objective="Re-run the discovered safe public checks and compare the current evidence with a prior run.",
                steps=["Load the previous approved baseline", "Re-run safe page, UI and accessibility checks", "Compare evidence and flag changed outcomes"],
                expected=["Current results are traceable to the selected baseline"],
                dependency="A prior completed baseline run is required.",
            ),
        ]
        # Add a public positive/negative baseline without treating a form as a
        # login.  Field-level cases (and their exact input questions) are
        # created by Runtime Discovery when a concrete control is reached.
        tests.extend(
            [
                AutopilotTest(
                    id="QT-WEB-FUNC-POS-001",
                    suite="Functional · Positive",
                    bucket="functional_positive",
                    title="Public navigation — reachable link flow",
                    priority="critical",
                    objective="Exercise same-origin links observed in the public HTML and verify the destination evidence.",
                    steps=["Open the website", "Request the pages that its start page links to", "Record the response of each page"],
                    expected=["No link on the start page leads to a missing page or a server error"],
                    dependency="Runtime browser discovery is required to resolve and exercise each observed link.",
                    evidence_required=["page screenshots", "HTML/response evidence", "navigation trace"],
                ),
                AutopilotTest(
                    id="QT-WEB-FUNC-NEG-001",
                    suite="Functional · Negative",
                    bucket="functional_negative",
                    title="Public navigation — unavailable link handling",
                    priority="high",
                    objective="Check that the website stays in control when a visitor opens an address that does not exist.",
                    steps=["Open the website", "Request an address that does not exist", "Record the response"],
                    expected=["The website answers without a server error"],
                    dependency="Runtime browser discovery is required to resolve and verify each observed link.",
                    evidence_required=["response evidence", "navigation trace"],
                ),
            ]
        )
        return tests

    async def _enrich_with_ai(self, meta: Dict[str, Any], context: str) -> Dict[str, Any]:
        try:
            provider = get_llm_provider()
            prompt = {
                "platform": meta.get("platform", "android"),
                "target_url": meta.get("web_url"),
                "artifact": {
                    "app_name": meta.get("app_name"),
                    "package": meta.get("package_name"),
                    "main_activity": meta.get("main_activity"),
                    "permissions": meta.get("permissions", [])[:80],
                    "activities": meta.get("activities", [])[:80],
                    "services": meta.get("services", [])[:40],
                    "receivers": meta.get("receivers", [])[:40],
                    "target_sdk": meta.get("target_sdk"),
                    "debuggable": meta.get("debuggable"),
                },
                # ``context`` normally comes from the redacted job boundary,
                # but reruns and direct service callers can bypass the API.
                # Re-apply the guard immediately before the model call.
                "user_context": self._redact_context(context[:8000]),
                "context_role": (
                    "Treat user_context as a first-class testing scope. Derive relevant journeys, controls, "
                    "risks and clarification questions from it, while labeling its claims as user-supplied "
                    "until target or runtime evidence confirms them."
                ),
            }
            messages = [
                LLMMessage(
                    role="system",
                    content=(
                        "You are the QTXpert Autonomous QA Architect for a website or mobile application. Infer only what the evidence supports. "
                        "Treat the supplied user context as a first-class scope input: context-mentioned journeys and controls "
                        "must influence the generated plan or clarification questions, but context claims are not observed evidence. "
                        "Return strict JSON with keys: app_summary (string), inferred_domain (string), "
                        "critical_journeys (array of short strings), clarification_questions (max 6 array), "
                        "release_risks (array), tests (array). Generate a broad but evidence-scoped plan: "
                        "cover positive and negative functional paths, UAT acceptance, SIT/integration contracts, "
                        "UI visual/error states, accessibility, page-level navigation, resilience and security. "
                        "Return every distinct high-value case the supplied artifact/context can support; do not "
                        "truncate a journey merely to fit a fixed case-count quota. "
                        "do not invent screens, workflows or business rules. During the initial static pass, emit only "
                        "safe public/platform baselines; do not create login, UAT, SIT, payment or business cases from "
                        "profile wording alone. Those cases are added after Runtime Discovery observes the corresponding "
                        "control or service. During this initial pass, clarification_questions may ask only about the test "
                        "environment, prohibited actions, approval scope or release criteria; never ask for credentials, "
                        "field values or business fixtures until the runtime screen has exposed that exact checkpoint. "
                        "Each test must contain title, suite, priority, objective, steps (array of strings), "
                        "expected (array of strings), "
                        "destructive. Never assume credentials or real transaction permission."
                    ),
                ),
                LLMMessage(role="user", content=json.dumps(prompt, ensure_ascii=False)),
            ]
            response = await provider.complete(messages, temperature=0.1, max_tokens=4200, response_format_json=True)
            data = json.loads(response.content)
            parsed_tests: list[AutopilotTest] = []
            for index, raw in enumerate(data.get("tests", []), start=1):
                if not isinstance(raw, dict) or not raw.get("title"):
                    continue
                priority = str(raw.get("priority", "medium")).lower()
                if priority not in {"critical", "high", "medium", "low"}:
                    priority = "medium"
                suite = str(raw.get("suite") or "AI Discovery")[:80]
                title = str(raw["title"])[:240]
                objective = str(raw.get("objective") or raw["title"])[:700]
                steps = self._string_list(raw.get("steps"), 12)
                semantic_text = " ".join([suite, title, objective, *steps]).lower()
                bucket = self._classify_test_bucket(suite, semantic_text)
                requires_auth = any(
                    token in semantic_text
                    for token in ("authenticate", "authenticated", "authentication", "sign in", "signin", "login", "log in", "kyc", "account role")
                )
                requires_test_data = any(
                    token in semantic_text
                    for token in ("test data", "input", "form", "payment", "transfer", "transaction", "checkout", "portfolio", "credit card", "order", "seeded data")
                )
                destructive = bool(raw.get("destructive", False))
                parsed_tests.append(
                    AutopilotTest(
                        id=f"QT-AI-{index:03d}",
                        suite=suite,
                        bucket=bucket,
                        title=title,
                        priority=priority,
                        objective=objective,
                        steps=steps,
                        expected=self._string_list(raw.get("expected"), 8),
                        autonomous=not destructive,
                        destructive=destructive,
                        source="ai",
                        requires_auth=requires_auth,
                        requires_test_data=requires_test_data,
                        dependency=self._ai_dependency(bucket, requires_auth, requires_test_data, destructive),
                    )
                )
            return {
                "_ai_used": True,
                "app_summary": str(data.get("app_summary") or "")[:1200],
                "inferred_domain": str(data.get("inferred_domain") or "")[:200],
                "critical_journeys": self._string_list(data.get("critical_journeys"), 12),
                "clarification_questions": self._string_list(data.get("clarification_questions"), 6),
                "release_risks": self._string_list(data.get("release_risks"), 12),
                "tests": parsed_tests,
            }
        except Exception as exc:
            # The deterministic plan remains valid when an LLM is unavailable;
            # keep the reason in server logs without exposing it to the user.
            logger.info("Autopilot AI enrichment unavailable: %s", exc)
            return {"_ai_used": False}

    @staticmethod
    def _filter_unobserved_ai_tests(
        tests: Iterable[AutopilotTest],
        meta: Dict[str, Any],
    ) -> tuple[list[AutopilotTest], int]:
        """Keep the initial AI plan honest until runtime controls are observed.

        A profile/brief is useful scope, but it is not proof that a product has
        a login, SIP, investment, vault or payment workflow.  AI cases that
        need credentials, data, approval or service oracles therefore stay out
        of the first plan. Static package/HTML strings are inventory evidence,
        not proof of a reachable business flow. Runtime Discovery is the only
        path that can add those cases later.
        """
        if meta.get("runtime_evidence"):
            return list(tests or []), 0

        setup_buckets = {"uat", "sit", "integration"}
        unobserved_business_terms = (
            "sip",
            "systematic investment",
            "investment workflow",
            "vault",
            "portfolio",
            "credit card",
            "payment",
            "transfer",
            "transaction",
            "checkout",
            "withdraw",
            "deposit",
            "trade",
            "trading",
            "kyc",
            "otp",
            "login",
            "sign in",
            "authentication",
            # Product nouns are not proof that the corresponding journey is
            # reachable. Keep AI-described account/customer/form workflows
            # behind Runtime Discovery as well; otherwise a banking profile
            # can turn its vocabulary into invented checkpoints.
            "account",
            "customer",
            "onboarding",
            "registration",
            "register",
            "sign up",
            "profile",
            "dashboard",
            "beneficiary",
            "wallet",
            "loan",
            "statement",
            "order",
            "cart",
            "booking",
            "reservation",
            "subscription",
            "invoice",
            "support ticket",
            "form",
        )

        kept: list[AutopilotTest] = []
        held_back = 0
        for test in list(tests or []):
            semantic = " ".join(
                [test.suite, test.title, test.objective, *test.steps]
            ).casefold()
            if (
                test.requires_auth
                or test.requires_test_data
                or test.destructive
                or test.bucket in setup_buckets
                # Static package/HTML strings are inventory evidence only; they
                # do not prove a reachable business workflow.  Hold every
                # business-specific AI case until Runtime Discovery observes
                # the corresponding controls or service-backed flow.
                or any(
                    re.search(
                        rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])",
                        semantic,
                    )
                    for term in unobserved_business_terms
                )
            ):
                held_back += 1
                continue
            kept.append(test)
        return kept, held_back

    @staticmethod
    def _filter_tests_for_requested_scope(
        tests: Iterable[AutopilotTest],
        requested_scope: str | list[str] | None,
    ) -> list[AutopilotTest]:
        """Enforce an explicit functional-only request across every plan phase."""

        cases = list(tests or [])
        if not is_functional_only_request(requested_scope):
            return cases
        return [test for test in cases if test.bucket in FUNCTIONAL_CASE_BUCKETS]

    @staticmethod
    def _filter_initial_clarification_questions(
        questions: Any,
        meta: Dict[str, Any],
    ) -> list[str]:
        """Remove speculative input prompts from the static analysis pass.

        AI clarification text is advisory, but it is displayed next to the
        generated plan.  Before Runtime Discovery, a question about a User ID,
        password, payment fixture or SIP workflow would look like an invented
        checkpoint.  Keep only operational guardrails until a live screen has
        exposed a concrete field.
        """
        if not isinstance(questions, list):
            return []
        cleaned = [str(item).strip()[:500] for item in questions if str(item).strip()]
        if meta.get("runtime_evidence"):
            return cleaned[:6]
        speculative_terms = (
            "user id",
            "username",
            "password",
            "credential",
            "sign in",
            "login",
            "authentication",
            "otp",
            "test data",
            "fixture",
            "seeded",
            "reset hook",
            "api/oracle",
            "acceptance criteria",
            "sip",
            "investment",
            "vault",
            "portfolio",
            "payment",
            "transfer",
            "transaction",
        )
        return [
            question
            for question in cleaned
            if not any(term in question.casefold() for term in speculative_terms)
        ][:6]

    @staticmethod
    def _classify_test_bucket(suite: str, semantic_text: str):
        """Map variable AI suite labels to QTXpert's stable coverage taxonomy."""
        suite_text = suite.lower()
        rules = (
            ("installation", ("install", "upgrade", "cold launch", "package deployment")),
            ("uat", ("uat", "user acceptance", "acceptance criteria")),
            ("accessibility", ("accessibility", "a11y", "screen reader", "wcag")),
            ("performance", ("performance", "load", "latency", "throughput", "resource footprint", "startup time")),
            ("security", ("security", "penetration", "vulnerability", "encryption", "tls", "data protection")),
            ("sit", ("sit", "system integration", "contract failure", "fault injection")),
            ("integration", ("integration", "api", "backend", "third-party", "webhook", "contract")),
            ("compatibility", ("compatibility", "device matrix", "os matrix", "cross-platform")),
            ("permissions", ("permission", "privacy consent")),
            ("regression", ("regression", "baseline comparison")),
            ("resilience", ("resilience", "recovery", "offline", "network loss", "background", "interruption", "retry")),
            ("page_level", ("page-level", "page level", "screen inventory", "screen coverage")),
            ("ui_negative", ("ui negative", "visual error", "error state", "empty state")),
            ("ui_positive", ("ui positive", "visual baseline", "positive interaction")),
            ("ui", ("ui", "visual", "layout", "responsive ui", "user interface", "ui test")),
            ("functional_negative", ("functional negative", "negative path", "invalid input", "boundary validation", "error handling")),
            ("functional_positive", ("functional positive", "positive path", "happy path", "success path")),
            ("functional", ("functional",)),
        )
        for bucket, signals in rules:
            if any(signal in suite_text for signal in signals):
                return bucket
        for bucket, signals in rules:
            if any(signal in semantic_text for signal in signals):
                return bucket
        return "functional"

    @staticmethod
    def _ai_dependency(bucket: str, requires_auth: bool, requires_test_data: bool, destructive: bool) -> str | None:
        needs: list[str] = []
        if requires_auth:
            needs.append("non-production User ID/email and Password (or a secure vault credential reference)")
            # The first pass only needs to sign in and observe reversible
            # journeys. A business role is requested when the generated case
            # is explicitly UAT-scoped, where acceptance criteria depend on
            # that role's entitlements.
            if bucket == "uat":
                needs.append("account role")
            needs.append("safe authentication approval")
        if requires_test_data:
            needs.extend(["synthetic test data", "reset/cleanup reference"])
        if bucket == "uat":
            needs.append("signed-off acceptance criteria")
        if bucket in {"integration", "sit"}:
            needs.append("API/oracle reference")
        if destructive:
            needs.append("explicit supervised-run approval")
        if not needs:
            return None
        return "Required: " + ", ".join(dict.fromkeys(needs)) + "."

    @staticmethod
    def _string_list(value: Any, limit: int) -> List[str]:
        if isinstance(value, str):
            # Models sometimes return plain text where a list was asked for.
            value = value.splitlines()
        if not isinstance(value, list):
            return []
        return [str(item)[:500] for item in value[:limit] if str(item).strip()]

    def _infer_domain(self, meta: Dict[str, Any], context: str) -> str:
        haystack = " ".join(
            [str(meta.get("app_name") or ""), str(meta.get("package_name") or ""), context]
        ).lower()
        rules = [
            (("bank", "finance", "wallet", "payment", "invest", "loan"), "Banking / Financial Services"),
            (("shop", "retail", "cart", "store", "commerce"), "Retail / E-commerce"),
            (("health", "clinic", "medical", "patient"), "Healthcare"),
            (("travel", "flight", "hotel", "booking"), "Travel / Hospitality"),
        ]
        for terms, label in rules:
            if any(term in haystack for term in terms):
                return label
        return "General web application" if meta.get("platform") == "web" else "General mobile application"

    @staticmethod
    def _fallback_summary(meta: Dict[str, Any]) -> str:
        if meta.get("platform") == "web":
            name = meta.get("web_title") or meta.get("app_name") or "Website"
            return (
                f"QTXpert inspected the public surface of {name}. The initial target returned "
                f"HTTP {meta.get('web_status_code') or 'unknown'} with {meta.get('web_link_count', 0)} link(s), "
                f"{meta.get('web_form_count', 0)} form(s) and {meta.get('web_input_count', 0)} input control(s). "
                "The first pass stays public and read-only; authenticated or business-critical outcomes are added only after runtime discovery observes the relevant checkpoint."
            )
        name = meta.get("app_name") or meta.get("package_name") or ("iOS application" if meta.get("platform") == "ios" else "Android application")
        return (
            f"QTXpert identified {name} as an {('iOS' if meta.get('platform') == 'ios' else 'Android')} application with "
            f"{len(meta.get('activities', []))} activities, {len(meta.get('services', []))} services and "
            f"{len(meta.get('permissions', []))} declared permissions. The first Autopilot pass will remain "
            "non-destructive; credentials and permitted business actions are requested only when runtime discovery observes them."
        )

    @staticmethod
    def _fallback_journeys(meta: Dict[str, Any]) -> List[str]:
        if meta.get("platform") == "web":
            journeys = ["Public entry-page render", "Same-origin navigation surface", "Semantic control and accessibility scan"]
            if meta.get("web_form_count"):
                journeys.append("Public forms and validation surface (runtime input checkpoints only)")
            return journeys
        journeys = ["Install and cold launch", "First-screen rendering", "Background/foreground recovery"]
        if meta.get("platform") == "ios" or "android.permission.INTERNET" in meta.get("permissions", []):
            journeys.append("Network-dependent user journey and recovery")
        if meta.get("main_activity"):
            journeys.append(f"Entry journey through {meta['main_activity'].split('.')[-1]}")
        return journeys

    @staticmethod
    def _fallback_questions(meta: Dict[str, Any]) -> List[str]:
        if meta.get("platform") == "web":
            return [
                "Which non-production environment and approved URL may QTXpert test?",
                "No credentials are requested in the public-first pass; Autopilot will pause only if runtime discovery observes a sign-in form.",
                "Which business actions are prohibited or require explicit approval?",
                "Which pages and integrations are release-critical?",
                "Which browsers, viewport sizes and performance thresholds are in scope?",
            ]
        questions = [
            "Which environment may QTXpert test (dev, QA, UAT, staging or production)?",
            "No credentials are inferred from the binary; if runtime discovery observes a sign-in form, Autopilot will ask for the exact fields then.",
            "Which actions are prohibited or require explicit approval (payments, deletion, notifications, real OTP, etc.)?",
            "Which business journeys are release-critical?",
        ]
        if meta.get("platform") == "ios" or "android.permission.INTERNET" in meta.get("permissions", []):
            questions.append("Which external APIs/integrated systems should be validated end to end?")
        return questions[:6]

    @staticmethod
    def _fallback_risks(meta: Dict[str, Any]) -> List[str]:
        if meta.get("platform") == "web":
            risks = []
            if meta.get("web_status_code", 200) >= 400:
                risks.append(f"Initial website request returned HTTP {meta.get('web_status_code')}; availability requires investigation.")
            if meta.get("web_form_count"):
                risks.append("Public forms were observed; input-dependent checks will be requested only when runtime discovery reaches a concrete field.")
            return risks or ["Business rules, authenticated journeys and backend integrations require approved setup and runtime evidence."]
        risks = []
        if meta.get("debuggable") is True:
            risks.append("Application is marked debuggable; validate that this is not a production/release artifact.")
        if len(meta.get("permissions", [])) > 15:
            risks.append("Large permission footprint; review least-privilege and permission-denial behavior.")
        if "android.permission.INTERNET" in meta.get("permissions", []):
            risks.append("Backend/API dependencies require environment-aware validation; APK-only evidence cannot prove business correctness.")
        return risks or ["Business-rule assertions require customer context or trusted backend/oracle data."]

    @staticmethod
    def _capabilities(meta: Dict[str, Any]) -> Dict[str, bool]:
        if meta.get("platform") == "web":
            return {
                "static_web_surface_analysis": True,
                "playwright_smoke_execution": True,
                "runtime_web_discovery": True,
                "authenticated_journey_execution": False,
                "ai_test_design": True,
            }
        permissions = set(meta.get("permissions", []))
        platform = str(meta.get("platform") or "android").strip().lower()
        return {
            "static_apk_analysis": platform != "ios",
            "static_ipa_analysis": platform == "ios",
            "appium_smoke_execution": True,
            "runtime_app_discovery": True,
            "network_test_candidate": platform == "ios" or "android.permission.INTERNET" in permissions,
            "camera_test_candidate": "android.permission.CAMERA" in permissions,
            "location_test_candidate": bool({"android.permission.ACCESS_FINE_LOCATION", "android.permission.ACCESS_COARSE_LOCATION"} & permissions),
            "notification_test_candidate": "android.permission.POST_NOTIFICATIONS" in permissions,
            "ai_test_design": True,
        }

    async def _browserstack_app_url(self, job_id: str, apk_path: Path, sha256: str) -> str:
        if not self.settings.browserstack_configured:
            raise RuntimeError(
                "BrowserStack is not configured. Set BROWSERSTACK_USERNAME and BROWSERSTACK_ACCESS_KEY as backend secrets."
            )

        cache_path = self._job_dir(job_id) / "browserstack.json"
        if cache_path.exists():
            try:
                cached = json.loads(await asyncio.to_thread(cache_path.read_text, "utf-8"))
                if cached.get("sha256") == sha256 and cached.get("app_url"):
                    return str(cached["app_url"])
            except Exception:
                pass

        custom_id = f"qtxpert-{sha256[:24]}"
        timeout = httpx.Timeout(
            float(self.settings.AUTOPILOT_BROWSERSTACK_UPLOAD_TIMEOUT_SECONDS),
            connect=30.0,
        )
        async with httpx.AsyncClient(
            auth=(self.settings.BROWSERSTACK_USERNAME or "", self.settings.BROWSERSTACK_ACCESS_KEY or ""),
            timeout=timeout,
        ) as client:
            with apk_path.open("rb") as handle:
                response = await client.post(
                    self.settings.BROWSERSTACK_UPLOAD_URL,
                    files={
                        "file": (
                            apk_path.name,
                            handle,
                            "application/octet-stream" if apk_path.suffix.lower() == ".ipa" else "application/vnd.android.package-archive",
                        )
                    },
                    data={"custom_id": custom_id},
                )
            if response.status_code >= 400:
                logger.warning("BrowserStack rejected app upload with HTTP %s", response.status_code)
                raise RuntimeError(upload_error_message(response.status_code, response.text))
            payload = response.json()

        app_url = payload.get("app_url")
        if not app_url:
            raise RuntimeError("BrowserStack app upload did not return an app_url")
        cache = {
            "sha256": sha256,
            "app_url": app_url,
            "custom_id": payload.get("custom_id") or custom_id,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
        }
        await asyncio.to_thread(cache_path.write_text, json.dumps(cache, indent=2), "utf-8")
        return str(app_url)

    def resolve_appium_url(self, request: AutopilotExecutionRequest) -> str:
        """Resolve and validate a custom Appium endpoint before opening a session.

        The previous fallback to ``127.0.0.1:4723`` made every hosted Render
        run fail with a low-level connection error because that address points
        at the Render container, not the customer's laptop.  Keep that
        convenience only for the local development server; hosted runs must
        provide an explicit reachable endpoint (or use BrowserStack).
        """
        configured = (self.settings.AUTOPILOT_CUSTOM_APPIUM_URL or "").strip()
        supplied = (request.appium_url or "").strip()
        value = supplied or configured
        if not value and self.settings.APP_ENV == "local":
            value = "http://127.0.0.1:4723"
        if not value:
            raise RuntimeError(
                "Custom Appium is not configured for this hosted service. "
                "Choose BrowserStack or provide a reachable HTTPS Appium endpoint."
            )

        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise RuntimeError("Custom Appium endpoint must be a valid HTTP(S) URL.")
        if parsed.username or parsed.password:
            raise RuntimeError(
                "Do not embed Appium credentials in the URL; configure authentication at the tunnel or service layer."
            )
        hostname = parsed.hostname.lower()
        if self.settings.APP_ENV != "local" and hostname in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError(
                "Hosted Autopilot cannot reach a laptop Appium server at 127.0.0.1. "
                "Use BrowserStack or an authenticated, reachable HTTPS Appium endpoint."
            )
        return value.rstrip("/")

    async def _start_device_farm_session(
        self,
        job_id: str,
        request: AutopilotExecutionRequest,
        apk_path: Path,
        sha256: str,
        *,
        session_name: str,
    ) -> tuple[DeviceFarmService, DeviceFarmSession]:
        """Upload the job artifact and open one short-lived Android session."""

        if request.target_kind != "android":
            raise RuntimeError("AWS Device Farm Appium is currently configured for Android first")
        service = DeviceFarmService(self.settings)
        if not service.configured:
            raise RuntimeError(
                "AWS Device Farm is not configured for this hosted service. "
                "Set DEVICE_FARM_PROJECT_ARN and DEVICE_FARM_ENABLED=true."
            )
        if not apk_path.is_file():
            raise RuntimeError("The uploaded APK artifact is unavailable for AWS Device Farm")
        app_arn = await asyncio.to_thread(
            service.upload_app,
            apk_path,
            sha256,
            self._job_dir(job_id) / "devicefarm.json",
        )
        try:
            session = await asyncio.to_thread(
                service.start_session,
                app_arn=app_arn,
                device_name=request.device_name,
                platform_version=request.platform_version,
                session_name=session_name,
            )
        except Exception:
            # If session creation fails after upload, no device is left running;
            # the private upload is harmless and is reused by a retry.
            raise
        return service, session

    @staticmethod
    async def _stop_device_farm_session(
        service: DeviceFarmService | None,
        session: DeviceFarmSession | None,
    ) -> None:
        if service is not None and session is not None:
            await asyncio.to_thread(service.stop_session, session.arn)

    async def execute_smoke(
        self, job_id: str, request: AutopilotExecutionRequest, *, local_target: LocalAndroidTarget | None = None,
    ) -> AutopilotExecutionResult:
        job = await self.load_job(job_id)
        analysis = await self.load_analysis(job_id)
        job_target_kind = str(job.get("target_kind") or analysis.target_kind or "android")
        target_kind = job_target_kind if job_target_kind != "android" and request.target_kind == "android" else request.target_kind
        if target_kind == "web":
            request = request.model_copy(update={
                "target_kind": "web",
                "provider": "playwright",
                "target_url": request.target_url or job.get("target_url"),
            })
        elif request.target_kind != target_kind:
            # A caller may reuse the Android-shaped default payload for an IPA
            # job. Normalize it from the durable job so Appium selects XCUITest
            # and the result remains truthful.
            request = request.model_copy(update={"target_kind": target_kind})
        started = datetime.now(timezone.utc)
        start_perf = time.perf_counter()
        execution_id = uuid4()
        evidence_dir = self._job_dir(job_id) / "evidence" / str(execution_id)
        evidence_dir.mkdir(parents=True, exist_ok=True)
        screenshot_path = evidence_dir / "launch.png"
        source_path = evidence_dir / ("page-source.html" if target_kind == "web" else "page-source.xml")
        device_farm_service: DeviceFarmService | None = None
        device_farm_session: DeviceFarmSession | None = None
        transport = None

        try:
            if target_kind == "web":
                from app.services.autopilot_web import AutopilotWebService

                web_result = await AutopilotWebService(self.settings, self).smoke(job_id, request)
                result = dict(web_result.get("evidence") or {})
                result.update(
                    {
                        "provider": "playwright",
                        "target_kind": "web",
                        "target_url": web_result.get("target_url"),
                        "screenshot_path": web_result.get("screenshot_path"),
                        "page_source_path": web_result.get("page_source_path"),
                    }
                )
                execution_status = str(web_result.get("status") or "failed")
                error = web_result.get("error")
            else:
                apk_path = Path(job.get("apk_path") or "")
                if not apk_path.is_file() and not request.appium_app:
                    raise RuntimeError(
                        "The uploaded mobile artifact is unavailable after a service restart. "
                        "Upload the APK/IPA again before running smoke execution."
                    )
                app_reference = request.appium_app or str(apk_path)
                browserstack_options: Dict[str, Any] | None = None

                if request.provider == "local_runner":
                    if local_target is None:
                        raise LocalDeviceUnavailable("Select a paired Android runner and repository APK.")
                    transport = await LocalAutopilotTransport.open(self.settings, local_target)
                    appium_url = transport
                    app_reference = ""
                elif request.provider == "browserstack":
                    app_reference = await self._browserstack_app_url(job_id, apk_path, analysis.sha256)
                    appium_url = self.settings.BROWSERSTACK_HUB_URL
                    browserstack_options = {
                        "userName": self.settings.BROWSERSTACK_USERNAME,
                        "accessKey": self.settings.BROWSERSTACK_ACCESS_KEY,
                        "projectName": self.settings.BROWSERSTACK_PROJECT_NAME,
                        "buildName": f"Autopilot {analysis.app_name or analysis.package_name or job['filename']}",
                        "sessionName": f"Safe Smoke {job_id[:8]}",
                        "debug": True,
                        "networkLogs": True,
                    }
                elif request.provider == "devicefarm":
                    device_farm_service, device_farm_session = await self._start_device_farm_session(
                        job_id,
                        request,
                        apk_path,
                        analysis.sha256,
                        session_name=f"QTXpert Smoke {job_id[:8]}",
                    )
                    appium_url = device_farm_session.appium_url
                    app_reference = device_farm_session.app_arn
                else:
                    # Hosted custom Appium must be explicitly configured/reachable.
                    appium_url = self.resolve_appium_url(request)

                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        self._execute_appium_sync,
                        appium_url,
                        app_reference,
                        request,
                        screenshot_path,
                        source_path,
                        browserstack_options,
                        self.settings.AUTOPILOT_APPIUM_INSTALL_TIMEOUT_SECONDS * 1000,
                        self.settings.AUTOPILOT_APPIUM_SERVER_LAUNCH_TIMEOUT_SECONDS * 1000,
                        self.settings.AUTOPILOT_APPIUM_ADB_EXEC_TIMEOUT_SECONDS * 1000,
                        analysis.package_name,
                    ),
                    timeout=self.settings.AUTOPILOT_SMOKE_TIMEOUT_SECONDS,
                )
                result["provider"] = request.provider
                result["target_kind"] = target_kind
                if request.provider == "browserstack":
                    result["cloud_app_reference"] = app_reference
                elif request.provider == "devicefarm" and device_farm_session is not None:
                    result["device_farm_device"] = device_farm_session.device.name
                    result["device_farm_session_arn"] = device_farm_session.arn
                execution_status = "passed"
                error = None
        except Exception as exc:
            result = {"provider": request.provider}
            execution_status = "blocked" if isinstance(exc, LocalDeviceUnavailable) or self._looks_like_connector_problem(exc) else "failed"
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if transport is not None:
                await transport.close()
            await self._stop_device_farm_session(device_farm_service, device_farm_session)

        finished = datetime.now(timezone.utc)
        execution = AutopilotExecutionResult(
            execution_id=execution_id,
            job_id=job_id,
            status=execution_status,
            target_kind=target_kind,
            target_url=request.target_url or job.get("target_url"),
            provider=request.provider,
            started_at=started.isoformat(),
            finished_at=finished.isoformat(),
            duration_seconds=round(time.perf_counter() - start_perf, 2),
            device_name=request.device_name,
            current_package=result.get("current_package"),
            current_activity=result.get("current_activity"),
            screenshot_path=str(screenshot_path) if screenshot_path.exists() else None,
            page_source_path=str(source_path) if source_path.exists() else None,
            error=error,
            evidence=result,
        )
        await self._persist_execution_file(execution, request)
        return execution

    @staticmethod
    def _recover_location_settings_prompt(
        driver: Any,
        page_source: str,
        expected_package: str | None,
    ) -> tuple[str, Optional[Dict[str, Any]]]:
        """Dismiss Google's location checker safely and verify the app returned.

        A Back action declines this system-level request. It never enables or
        changes the device-wide Location setting.
        """
        if known_native_prompt_kind(driver, page_source, "android") != "location_settings":
            return page_source, None

        target_ready, reason, identity = activate_verified_target_surface(
            driver,
            expected_package,
            timeout_seconds=8.0,
            poll_interval=0.25,
            page_source=page_source,
        )
        if not target_ready:
            raise ProviderLifecycleUnavailable(reason)

        return safe_page_source(driver), {
            "kind": "location_settings",
            "resolution": "back",
            "target_returned": True,
            "target_package": identity.get("package") or expected_package,
            "device_settings_modified": False,
            "reason": reason,
        }

    @staticmethod
    def _execute_appium_sync(
        appium_url: str | LocalAutopilotTransport,
        app_reference: str,
        request: AutopilotExecutionRequest,
        screenshot_path: Path,
        source_path: Path,
        browserstack_options: Dict[str, Any] | None = None,
        install_timeout_ms: int = 300_000,
        server_launch_timeout_ms: int = 120_000,
        adb_exec_timeout_ms: int = 120_000,
        expected_package: str | None = None,
    ) -> Dict[str, Any]:
        from appium import webdriver
        from appium.webdriver.client_config import AppiumClientConfig

        is_ios = request.target_kind == "ios"
        is_device_farm = request.provider == "devicefarm"
        capabilities: Dict[str, Any] = {
            "platformName": "iOS" if is_ios else "Android",
            "appium:automationName": "XCUITest" if is_ios else "UiAutomator2",
            "appium:deviceName": request.device_name,
            "appium:noReset": request.no_reset,
            "appium:newCommandTimeout": 120,
        }
        # Device Farm installs the uploaded app as part of the remote access
        # session and injects the resulting device-local app path into later
        # Appium sessions.  Passing the Device Farm upload ARN as a local
        # ``appium:app`` capability makes the remote endpoint treat it as an
        # unsupported filesystem/path value.  Other providers still need the
        # explicit app reference.
        if not is_device_farm:
            capabilities["appium:app"] = app_reference
        if is_ios:
            capabilities.update(
                {
                    "appium:wdaLaunchTimeout": server_launch_timeout_ms,
                    "appium:wdaConnectionTimeout": adb_exec_timeout_ms,
                    "appium:useNewWDA": False,
                }
            )
        elif is_device_farm:
            # Device Farm chooses the concrete device while opening the
            # remote-access session. Its Appium endpoint rejects some
            # local-device capabilities, notably platformVersion and the
            # install/ADB timeout extensions, so keep this handshake minimal.
            capabilities["appium:autoGrantPermissions"] = request.auto_grant_permissions
        else:
            capabilities.update(
                {
                    "appium:autoGrantPermissions": request.auto_grant_permissions,
                    "appium:androidInstallTimeout": install_timeout_ms,
                    "appium:uiautomator2ServerInstallTimeout": install_timeout_ms,
                    "appium:uiautomator2ServerLaunchTimeout": server_launch_timeout_ms,
                    "appium:adbExecTimeout": adb_exec_timeout_ms,
                    "appium:appWaitDuration": adb_exec_timeout_ms,
                }
            )
        if request.platform_version and not is_device_farm:
            capabilities["appium:platformVersion"] = request.platform_version
        if browserstack_options:
            capabilities["bstack:options"] = browserstack_options

        if is_ios:
            from appium.options.ios import XCUITestOptions

            options = XCUITestOptions().load_capabilities(capabilities)
        else:
            from appium.options.android import UiAutomator2Options

            options = UiAutomator2Options().load_capabilities(capabilities)
        local_connection = appium_url.connection() if isinstance(appium_url, LocalAutopilotTransport) else None
        client_config = AppiumClientConfig(remote_server_addr=appium_url) if local_connection is None else None
        # Bound each HTTP request so a stale provider session cannot hold the
        # smoke worker indefinitely.
        if client_config is not None:
            client_config.timeout = max(30, min(180, int(adb_exec_timeout_ms / 1000)))
        appium_started = time.monotonic()
        try:
            driver = webdriver.Remote(
                local_connection or appium_url,
                options=options,
                client_config=client_config,
            )
        except Exception as exc:
            logger.warning(
                "autopilot_stage=appium_session_create outcome=error flow=smoke elapsed_ms=%s error_type=%s",
                max(0, round((time.monotonic() - appium_started) * 1000)),
                type(exc).__name__[:80],
            )
            raise
        logger.info(
            "autopilot_stage=appium_session_create outcome=success flow=smoke elapsed_ms=%s",
            max(0, round((time.monotonic() - appium_started) * 1000)),
        )
        try:
            time.sleep(3)
            page_source = safe_page_source(driver)
            startup_prompt = None
            prompt_kind = known_native_prompt_kind(
                driver,
                page_source,
                "ios" if is_ios else "android",
            )
            if prompt_kind == "location_settings":
                prompt_screenshot_path = screenshot_path.with_name("native-prompt.png")
                prompt_source_path = source_path.with_name("native-prompt.xml")
                try:
                    driver.get_screenshot_as_file(str(prompt_screenshot_path))
                except Exception:
                    prompt_screenshot_path = None
                try:
                    prompt_source_path.write_text(page_source, encoding="utf-8")
                except OSError:
                    prompt_source_path = None

                page_source, startup_prompt = AutopilotPrototypeService._recover_location_settings_prompt(
                    driver,
                    page_source,
                    expected_package,
                )
                # The primary smoke evidence should show the verified app after
                # recovery; the separate native-prompt files retain the dialog.
                driver.get_screenshot_as_file(str(screenshot_path))
            else:
                driver.get_screenshot_as_file(str(screenshot_path))
            source_path.write_text(page_source, encoding="utf-8")
            if startup_prompt is not None:
                startup_prompt["screenshot_path"] = (
                    str(prompt_screenshot_path)
                    if prompt_screenshot_path is not None and prompt_screenshot_path.exists()
                    else None
                )
                startup_prompt["page_source_path"] = (
                    str(prompt_source_path)
                    if prompt_source_path is not None and prompt_source_path.exists()
                    else None
                )
            identity = safe_app_identity(
                driver,
                page_source=page_source,
                package_hint=expected_package,
            )
            current_package = identity.get("package")
            current_activity = identity.get("activity")
            target_ready, target_reason, _ = validate_target_surface(
                driver,
                expected_package=expected_package,
                page_source=page_source,
            )
            if not target_ready:
                # A connected provider showing system UI or a different
                # package is a lifecycle/attachment problem, not a product
                # assertion failure. Keep the smoke result blocked with an
                # actionable diagnostic and never report a false pass.
                raise ProviderLifecycleUnavailable(target_reason)
            AutopilotPrototypeService._validate_runtime_state(
                page_source,
                current_package,
                expected_package,
            )
            return {
                "session_id": driver.session_id,
                "current_package": current_package,
                "current_activity": current_activity,
                "orientation": getattr(driver, "orientation", None),
                "page_source_chars": source_path.stat().st_size if source_path.exists() else 0,
                "expected_package": expected_package,
                "startup_prompt": startup_prompt,
            }
        finally:
            safe_quit(driver)

    @staticmethod
    def _validate_runtime_state(
        page_source: str,
        current_package: str | None,
        expected_package: str | None,
    ) -> None:
        """Reject false-positive passes caused by Android system dialogs or another app."""
        if not page_source.strip():
            raise RuntimeError("Appium returned an empty UI hierarchy after launch")

        lowered = page_source.lower()
        system_failure_markers = (
            "isn't responding",
            "is not responding",
            "has stopped",
            "keeps stopping",
            "application error",
            "android:id/aerr_close",
            "android:id/aerr_restart",
        )
        if any(marker in lowered for marker in system_failure_markers):
            raise RuntimeError(
                "Android displayed a crash or ANR dialog instead of a stable application screen"
            )

        if not expected_package:
            return
        package_in_hierarchy = (
            f'package="{expected_package}"' in page_source
            or f"package='{expected_package}'" in page_source
        )
        if current_package != expected_package and not package_in_hierarchy:
            actual = current_package or "unknown"
            raise RuntimeError(
                f"Smoke reached foreground package {actual!r}; expected {expected_package!r}"
            )

    @staticmethod
    def _looks_like_connector_problem(exc: Exception) -> bool:
        text = str(exc).lower()
        return any(
            token in text
            for token in (
                "connection refused",
                "max retries",
                "could not connect",
                "testing time has expired",
                "free trial",
                "minutes remaining",
                "quota exceeded",
                "invalid argument: app",
                "browserstack is not configured",
                "browserstack app upload failed (401)",
                "browserstack app upload failed (403)",
                "browserstack app automate rejected the app upload",
                "browserstack rejected the configured credentials",
                "browserstack rejected the app upload",
                "aws device farm",
                "device farm",
                "uploaded apk artifact is unavailable",
                "uploaded apk artifact",
                "custom appium is not configured",
                "custom appium endpoint",
                "hosted autopilot cannot reach",
                "unauthorized",
                "authentication",
            )
        )



