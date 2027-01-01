"""Evidence-led executive reporting for Autopilot.

The report deliberately distinguishes static APK evidence, runtime evidence and
user-supplied context. A missing measurement is never converted into a passing
claim, which keeps the release recommendation safe for regulated applications.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable, Optional
from uuid import UUID

from app.schemas.autopilot import (
    AutopilotAnalysis,
    AutopilotApplicationOverview,
    AutopilotDiscoveryResult,
    AutopilotExecutionRecord,
    AutopilotReportCheck,
    AutopilotReportEvidenceAsset,
    AutopilotReportMetrics,
    AutopilotReportRisk,
    AutopilotSuiteResult,
    AutopilotTestAuditReport,
)
from app.services.android_security import android_security_findings
from app.services.autopilot_scope import requested_journey_names


def _contains(context: str, *terms: str) -> bool:
    value = context.lower()
    return any(term.lower() in value for term in terms)


def _names_regulator(context: str) -> bool:
    # Whole words only: "sca" is also inside "scan" and "scale".
    return bool(re.search(r"\b(?:cbuae|sca)\b", context, re.IGNORECASE))


def _unique(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def _report_evidence_assets(
    suite: Optional[AutopilotSuiteResult],
    executions: list[AutopilotExecutionRecord],
) -> list[AutopilotReportEvidenceAsset]:
    """Collect opaque, durable evidence links for the report view.

    Worker-local paths are intentionally ignored. Only UUID-shaped repository
    references created by the evidence persistence boundary are exposed.
    """

    assets: list[AutopilotReportEvidenceAsset] = []
    # Cases that looked at the same page share one stored copy.
    seen: set[tuple[str, str]] = set()

    def add(
        raw: object,
        *,
        filename: object,
        kind: object,
        bucket: object = None,
        test_id: object = None,
        title: object = None,
        scope: str = "test",
    ) -> None:
        if not raw:
            return
        try:
            asset_id = UUID(str(raw))
        except (TypeError, ValueError, AttributeError):
            return
        key = str(asset_id)
        if (key, str(test_id or "")) in seen or not test_id and any(key == other for other, _ in seen):
            return
        seen.add((key, str(test_id or "")))
        normalized_kind = str(kind or "other")
        if normalized_kind not in {"screenshot", "page_source", "video", "other"}:
            normalized_kind = "other"
        normalized_scope = scope if scope in {"test", "suite", "smoke"} else "test"
        assets.append(
            AutopilotReportEvidenceAsset(
                asset_id=asset_id,
                filename=str(filename or f"evidence-{key}"),
                kind=normalized_kind,
                bucket=str(bucket) if bucket else None,
                test_id=str(test_id) if test_id else None,
                title=str(title) if title else None,
                scope=normalized_scope,
            )
        )

    if suite is not None:
        for test in suite.tests:
            raw_assets = (test.evidence or {}).get("evidence_assets")
            if not isinstance(raw_assets, list):
                continue
            for item in raw_assets:
                if not isinstance(item, dict):
                    continue
                add(
                    item.get("asset_id"),
                    filename=item.get("filename"),
                    kind=item.get("kind"),
                    bucket=test.bucket,
                    test_id=test.test_id,
                    title=test.title,
                    scope="test",
                )
    for execution in executions:
        evidence = execution.evidence or {}
        for key, kind, fallback in (
            ("screenshot_asset_id", "screenshot", "launch.png"),
            ("page_source_asset_id", "page_source", "page-source"),
        ):
            add(
                evidence.get(key),
                filename=fallback,
                kind=kind,
                scope="smoke",
            )
    return assets


def _context_application_name(context: str) -> Optional[str]:
    for line in context.splitlines():
        normalized = line.strip().lstrip("-* ")
        if normalized.lower().startswith(("application:", "name:")):
            value = normalized.split(":", 1)[1].strip()
            value = value.split("(", 1)[0].strip()
            return value or None
    return None


def _reported_issues(context: str) -> list[str]:
    """Extract explicitly reported status lines without treating them as facts."""
    markers = (
        "critical defect",
        "security status",
        "performance status",
        "current status",
        "timeout",
        "rounding",
        "peak concurrency",
        "payment-gateway",
        "penetration",
        "encryption",
        "pass rate",
        "defect count",
        "test environment",
    )
    issues: list[str] = []
    for line in context.splitlines():
        cleaned = line.strip().lstrip("-* ")
        if cleaned and any(marker in cleaned.lower() for marker in markers):
            issues.append(cleaned[:500])
    return _unique(issues)[:12]


def _metrics(
    analysis: AutopilotAnalysis,
    suite: Optional[AutopilotSuiteResult],
    executions: list[AutopilotExecutionRecord],
    defect_count: int | None = None,
) -> AutopilotReportMetrics:
    designed = len(analysis.tests)
    executed: Optional[int] = None
    passed = failed = blocked = skipped = 0
    environments: list[str] = []

    if suite is not None:
        statuses = [test.status for test in suite.tests]
        # Blocked cases may never have started (for example, when the target
        # app failed to launch). Do not present them as executed. Older stored
        # suite rows may have a default zero counter, so infer only from
        # outcomes that prove a runtime attempt occurred.
        executed = suite.executed_count or statuses.count("passed") + statuses.count("failed")
        passed = suite.passed_count or statuses.count("passed")
        failed = suite.failed_count or statuses.count("failed")
        blocked = statuses.count("blocked")
        skipped = suite.skipped_count or statuses.count("skipped")
        environments.append(f"{suite.provider} · {suite.device_name}")
    elif executions:
        executed = len(executions)
        passed = sum(item.status == "passed" for item in executions)
        failed = sum(item.status == "failed" for item in executions)
        blocked = sum(item.status == "blocked" for item in executions)
        environments.extend(f"{item.provider} · {item.device_name}" for item in executions)

    # Keep the denominator tied to the complete designed scope. Dividing by
    # only the cases that happened to execute makes a partially blocked run
    # look healthier than it is (for example, 10/11 executed vs. 10/42 planned).
    pass_rate = round((passed / designed) * 100, 1) if designed else None
    evidence_state = (
        "Runtime suite evidence is available."
        if suite is not None and executed
        else "The suite completed without an executed case; release evidence is incomplete."
        if suite is not None
        else "Smoke execution evidence is available."
        if executions
        else "Runtime execution has not been recorded; release evidence is incomplete."
    )
    # A failed test is not automatically a defect. The report route supplies
    # the count of explicitly logged records; callers without persistence keep
    # the metric unknown rather than inferring defects from failures.
    return AutopilotReportMetrics(
        designed_test_cases=designed,
        executed_test_cases=executed,
        passed_count=passed,
        failed_count=failed,
        blocked_count=blocked,
        skipped_count=skipped,
        pass_rate=pass_rate,
        defect_count=defect_count,
        environment=_unique(environments),
        evidence_state=evidence_state,
    )


def _last_run_at(
    suite: Optional[AutopilotSuiteResult],
    executions: list[AutopilotExecutionRecord],
) -> Optional[str]:
    """Return the most recent completed execution timestamp, if any."""

    timestamps: list[str] = []
    if suite is not None and suite.finished_at:
        timestamps.append(str(suite.finished_at))
    timestamps.extend(str(item.finished_at) for item in executions if item.finished_at)
    return max(timestamps) if timestamps else None


def _application_overview(analysis: AutopilotAnalysis, context: str) -> AutopilotApplicationOverview:
    regulators = [name for name in ("CBUAE", "SCA") if re.search(rf"\b{name}\b", context, re.IGNORECASE)]
    features: list[str] = []
    feature_terms = (
        ("UAE PASS authentication", ("uae pass", "uaepass")),
        ("Digital KYC onboarding", ("digital kyc", "kyc", "onboarding")),
        ("Automated risk profiling", ("risk profiling", "suitability")),
        ("Managed portfolios (Saver, Flex and Growth)", ("saver", "flex", "growth", "portfolio")),
        ("Investnation Credit Card", ("credit card", "credit limit")),
    )
    for label, terms in feature_terms:
        if _contains(context, *terms):
            features.append(label)
    requested_modules = requested_journey_names(context)
    if requested_modules:
        features.insert(
            0,
            "User-stated modules (runtime confirmation pending): " + " · ".join(requested_modules[:12]),
        )
    publisher = "Finance House" if _contains(context, "finance house") else "Not specified"
    platform = str(analysis.target_kind or analysis.platform or "android")
    platform_label = {"android": "Android", "ios": "iOS", "web": "Web"}.get(platform, platform.title())
    observed_name = analysis.app_name or _context_application_name(context) or f"{platform_label} application"
    # Keep the APK-observed name while making the executive-facing label
    # unambiguous when the supplied context identifies the publisher. This is
    # a label composition only; package/version remain evidence from the APK.
    display_name = observed_name
    if publisher != "Not specified" and publisher.lower() not in observed_name.lower():
        display_name = f"{observed_name} by {publisher}"
    return AutopilotApplicationOverview(
        name=display_name,
        publisher=publisher,
        platform=platform_label,
        package_name=analysis.package_name or (analysis.target_url or "Not identified"),
        version=analysis.version_name or analysis.version_code or "Not identified",
        target_market="UAE residents and investors" if _contains(context, "uae") else "Not specified",
        regulatory_bodies=regulators or ["Not specified"],
        core_features=features or ["Business capabilities not described in the supplied context"],
    )


def _journey_checks(
    analysis: AutopilotAnalysis, suite: Optional[AutopilotSuiteResult],
) -> list[AutopilotReportCheck]:
    """One line for each part of this app that the suite tested, worst result first."""
    if suite is None:
        return []
    known = {test.id: test.journey for test in analysis.tests}
    results: dict[str, list[str]] = {}
    for test in suite.tests:
        journey = test.journey or known.get(test.test_id) or test.bucket.replace("_", " ").capitalize()
        results.setdefault(journey, []).append(test.status)
    checks: list[AutopilotReportCheck] = []
    for index, (journey, statuses) in enumerate(results.items(), start=1):
        counts = {name: statuses.count(name) for name in ("passed", "failed", "blocked", "skipped")}
        status = (
            "fail" if counts["failed"] else "warning" if counts["blocked"]
            else "pass" if counts["passed"] else "not_assessed"
        )
        checks.append(AutopilotReportCheck(
            key=f"journey_{index}", title=journey, status=status,
            summary=", ".join(f"{count} {name}" for name, count in counts.items() if count) + ".",
            evidence=["Autopilot test results"],
            recommendation=None if status == "pass" else "Review the results that did not pass, then run them again.",
        ))
    order = {"fail": 0, "warning": 1, "not_assessed": 2, "pass": 3}
    return sorted(checks, key=lambda check: order[check.status])


def _functional_checks(
    analysis: AutopilotAnalysis, context: str, has_runtime: bool, suite: Optional[AutopilotSuiteResult] = None,
) -> list[AutopilotReportCheck]:
    checks: list[AutopilotReportCheck] = _journey_checks(analysis, suite) if has_runtime else []
    areas = (
        ("onboarding", "Onboarding, UAE PASS and digital KYC", ("uae pass", "uaepass", "kyc", "onboarding")),
        ("portfolio", "Portfolio engine and risk profiling", ("portfolio", "risk profiling", "saver", "flex", "growth")),
        ("credit_card", "Investnation Credit Card integration", ("credit card", "credit limit")),
    )
    # These areas belong to one product. Leave them out for every other app.
    areas = tuple(area for area in areas if _contains(context, *area[2]))
    if not has_runtime and not areas:
        areas = (("core_journeys", "Core journeys", ()),)
    for key, title, _terms in areas:
        if not has_runtime:
            checks.append(
                AutopilotReportCheck(
                    key=key,
                    title=title,
                    status="pending",
                    summary="Pending — execution is yet to be completed.",
                    dependency="Execution is yet to be completed.",
                    evidence=[],
                    recommendation="Will populate after the Autopilot run.",
                )
            )
            continue
        checks.append(
            AutopilotReportCheck(
                key=key,
                title=title,
                status="warning",
                summary="The journey is in scope, but the latest runtime evidence did not prove it end to end.",
                evidence=["Business context supplied by the user"],
                recommendation="Provide non-production credentials, test data and backend/oracle assertions before release sign-off.",
            )
        )
    return checks


def _nonfunctional_checks(analysis: AutopilotAnalysis, discovery: Optional[AutopilotDiscoveryResult], has_runtime: bool) -> list[AutopilotReportCheck]:
    if not has_runtime:
        pending_controls = (
            ("performance", "Performance and peak concurrency", "Approved load/performance execution is required."),
            ("mobile_footprint", "Mobile footprint and device compatibility", "Real-device matrix evidence is required."),
            ("security", "Security guardrails and package posture", "Dynamic security evidence is required."),
        )
        return [
            AutopilotReportCheck(
                key=key,
                title=title,
                status="pending",
                summary="Pending — execution is yet to be completed.",
                dependency=dependency,
                evidence=[],
                recommendation="Will populate after the Autopilot run.",
            )
            for key, title, dependency in pending_controls
        ]

    platform = str(analysis.target_kind or analysis.platform or "android")
    platform_label = {"android": "Android", "ios": "iOS", "web": "Web"}.get(platform, platform.title())
    artifact_label = "APK manifest" if platform == "android" else "IPA metadata" if platform == "ios" else "website surface"
    weak_settings = android_security_findings(analysis.security_settings) if platform == "android" else []
    security_status = (
        "fail" if platform == "android" and analysis.debuggable is True else "warning" if weak_settings else "pending"
    )
    security_summary = (
        "The APK is marked debuggable; this is a release blocker unless an approved exception exists."
        if analysis.debuggable is True
        else f"{'. '.join(weak_settings)}. Dynamic security testing has not been done."
        if weak_settings
        else f"{artifact_label} was inventoried; dynamic penetration, encryption and secret-storage verification are not proven by static analysis."
    )
    footprint_evidence = (
        [f"Android manifest inventory: {len(analysis.permissions)} permissions, {len(analysis.activities)} activities"]
        if platform == "android"
        else [f"{platform_label} package metadata and static artifact inventory"]
        if platform == "ios"
        else ["HTTP/HTML website surface inventory"]
    )
    return [
        AutopilotReportCheck(
            key="performance",
            title="Performance and peak concurrency",
            status="pending",
            summary=f"{artifact_label} analysis and a safe run do not measure concurrency, gateway latency or sustained performance.",
            dependency="Approved load/performance execution is required.",
            evidence=["No load-test result is attached to this Autopilot job"],
            recommendation="Run an approved load profile and capture p95/p99 latency, error rate and payment-gateway timings.",
        ),
        AutopilotReportCheck(
            key="mobile_footprint",
            title="Mobile footprint and device compatibility",
            status="pending" if not discovery else "warning",
            summary=f"Static {artifact_label.lower()} metadata is available; memory, battery, startup and cross-device coverage require runtime measurements.",
            dependency="Real-device matrix evidence is required." if not discovery else None,
            evidence=footprint_evidence
            + ([f"Runtime discovery captured {discovery.screen_count} screen(s)"] if discovery else []),
            recommendation="Execute the release matrix on supported iOS/Android real devices and capture resource telemetry.",
        ),
        AutopilotReportCheck(
            key="security",
            title="Security guardrails and package posture",
            status=security_status,
            summary=security_summary,
            dependency="Dynamic security evidence is required." if security_status != "fail" else None,
            evidence=[f"Static {artifact_label} inspection"] + (["Debuggable flag is true"] if analysis.debuggable is True else []) + weak_settings,
            recommendation="Run approved dynamic security testing and verify TLS, key storage, logging redaction and least-privilege permissions.",
        ),
    ]


def _compliance_checks(context: str, has_runtime: bool) -> list[AutopilotReportCheck]:
    logging_title = f"{'CBUAE/SCA audit' if _names_regulator(context) else 'Audit'} logging and traceability"
    if not has_runtime:
        return [
            AutopilotReportCheck(
                key=key,
                title=title,
                status="pending",
                summary="Pending — execution is yet to be completed.",
                dependency="Execution and compliance evidence are required.",
                evidence=[],
                recommendation="Will populate after the Autopilot run.",
            )
            for key, title in (
                ("regulatory_logging", logging_title),
                ("data_residency", "Data residency and cross-border processing"),
            )
        ]

    in_scope = _names_regulator(context) or _contains(context, "regulatory", "data residency")
    status = "pending" if in_scope else "not_assessed"
    evidence = ["Regulatory scope is named in the supplied context"] if in_scope else ["No regulatory scope supplied"]
    return [
        AutopilotReportCheck(
            key="regulatory_logging",
            title=logging_title,
            status=status,
            summary="The APK cannot prove immutable audit logs, retention, clock synchronization, privileged-access review or regulator-ready traceability.",
            dependency="Backend audit logs and residency evidence are required." if status == "pending" else None,
            evidence=evidence,
            recommendation="Attach backend audit-log samples, retention policy, access reviews and evidence of tamper protection.",
        ),
        AutopilotReportCheck(
            key="data_residency",
            title="Data residency and cross-border processing",
            status=status,
            summary="Data residency, processing locations, subprocessors and transfer controls require infrastructure and legal evidence outside the APK.",
            dependency="Backend audit logs and residency evidence are required." if status == "pending" else None,
            evidence=evidence,
            recommendation="Document data residency requirements, hosting regions, cross-border transfer controls and deletion/retention behavior.",
        ),
    ]


def _coverage_is_conclusive(
    analysis: AutopilotAnalysis,
    suite: Optional[AutopilotSuiteResult],
) -> bool:
    """Require every generated coverage bucket to have passed runtime evidence."""

    if suite is None or suite.status != "passed" or not suite.executed_count:
        return False
    if suite.deferred_count or suite.failed_count or suite.skipped_count:
        return False
    if any(test.status != "passed" for test in suite.tests):
        return False

    planned = {test.id for test in analysis.tests}
    checked = {test.test_id for test in suite.tests if test.status == "passed"}
    return bool(planned) and planned.issubset(checked)


def build_test_audit_report(
    analysis: AutopilotAnalysis,
    context: str,
    *,
    discovery: Optional[AutopilotDiscoveryResult] = None,
    suite: Optional[AutopilotSuiteResult] = None,
    executions: Optional[list[AutopilotExecutionRecord]] = None,
    defect_count: int | None = None,
    pending_reason: str | None = None,
) -> AutopilotTestAuditReport:
    executions = executions or []
    metrics = _metrics(analysis, suite, executions, defect_count)
    evidence_assets = _report_evidence_assets(suite, executions)
    # A smoke execution is runtime evidence even when a previously attempted
    # suite contains zero executable cases. Keep the report from reverting to
    # its pre-run placeholder state in that situation.
    has_runtime = bool(metrics.executed_test_cases) or bool(executions)
    last_run_at = _last_run_at(suite, executions)
    functional = _functional_checks(analysis, context, has_runtime, suite)
    nonfunctional = _nonfunctional_checks(analysis, discovery, has_runtime)
    compliance = _compliance_checks(context, has_runtime)
    reported_issues = _reported_issues(context) if has_runtime else []
    coverage_conclusive = _coverage_is_conclusive(analysis, suite)

    risks: list[AutopilotReportRisk] = []
    if analysis.debuggable is True:
        risks.append(
            AutopilotReportRisk(
                risk_id="R-AUTO-001",
                title="Debuggable release artifact",
                severity="critical",
                likelihood="high",
                impact="critical",
                evidence="APK manifest reports android:debuggable=true.",
                mitigation="Produce a signed release artifact with debuggable disabled or record an approved exception.",
            )
        )
    weak_settings = android_security_findings(analysis.security_settings)
    if weak_settings:
        risks.append(
            AutopilotReportRisk(
                risk_id="R-AUTO-008",
                title="Weak Android security settings",
                severity="high",
                likelihood="medium",
                impact="high",
                evidence=". ".join(weak_settings) + ".",
                mitigation="Allow only https, trust only the system certificates in release builds, and limit what Android backs up.",
            )
        )
    if metrics.executed_test_cases is None:
        risks.append(
            AutopilotReportRisk(
                risk_id="R-AUTO-002",
                title="Runtime release evidence is incomplete",
                severity="high",
                likelihood="high",
                impact="high",
                status="pending_validation",
                evidence="No smoke or safe-suite execution is recorded for this job.",
                mitigation="Run the safe smoke and approved functional suite on a real-device target, then attach evidence.",
            )
        )
    if metrics.failed_count:
        risks.append(
            AutopilotReportRisk(
                risk_id="R-AUTO-003",
                title="Runtime failures require triage",
                severity="critical" if metrics.failed_count > 0 else "high",
                likelihood="high",
                impact="high",
                evidence=f"{metrics.failed_count} executed test(s) reported failed.",
                mitigation="Block release until failures are triaged, fixed or formally accepted by the release authority.",
            )
        )
    if defect_count:
        risks.append(
            AutopilotReportRisk(
                risk_id="R-AUTO-007",
                title="Logged defects require triage",
                severity="critical" if metrics.failed_count else "high",
                likelihood="high" if metrics.failed_count else "medium",
                impact="high",
                evidence=f"{defect_count} defect record(s) were explicitly logged from execution evidence.",
                mitigation="Assign each defect to an owner, link the external tracker issue when configured, and resolve or formally accept before release.",
            )
        )
    if metrics.blocked_count:
        risks.append(
            AutopilotReportRisk(
                risk_id="R-AUTO-004",
                title="Tests blocked by environment or guardrails",
                severity="high",
                likelihood="medium",
                impact="high",
                status="pending_validation",
                evidence=f"{metrics.blocked_count} executed test(s) were blocked.",
                mitigation="Restore the test target or provide approved test data; do not count blocked cases as passes.",
            )
        )
    if _names_regulator(context) or _contains(context, "data residency"):
        risks.append(
            AutopilotReportRisk(
                risk_id="R-AUTO-005",
                title="Regulatory evidence is not attached",
                severity="high",
                likelihood="medium",
                impact="critical",
                status="pending_validation",
                evidence="Regulatory scope is supplied, but audit-log and residency evidence are outside APK analysis.",
                mitigation="Complete the compliance evidence pack and obtain Compliance/Legal sign-off before production release.",
            )
        )
    if reported_issues:
        risks.append(
            AutopilotReportRisk(
                risk_id="R-AUTO-006",
                title="Context-reported production concerns require validation",
                severity="high",
                likelihood="medium",
                impact="high",
                status="pending_validation",
                evidence="; ".join(reported_issues[:3]),
                mitigation="Convert each reported concern into an executable, evidence-linked test and obtain owner sign-off.",
            )
        )

    # Before a completed run, the report is a roadmap rather than a finding
    # register. Do not expose static guesses or context-only risks as conclusive
    # release evidence.
    if not has_runtime:
        risks = []

    if pending_reason or not has_runtime or suite is None:
        recommendation = "PENDING"
        rationale = pending_reason or "The release decision is pending until the test run concludes."
    elif metrics.failed_count or metrics.blocked_count or analysis.debuggable is True:
        recommendation = "NO_GO"
        rationale = "Do not release: one or more release-blocking findings exist."
    elif not coverage_conclusive:
        recommendation = "PENDING"
        rationale = "Decision pending: the complete functional, UAT and generated coverage buckets are not conclusively evidenced."
    elif any(check.status in {"pending", "fail"} for check in compliance):
        recommendation = "GO_WITH_CONDITIONS"
        rationale = "Runtime evidence is positive, but regulatory and non-functional evidence must be completed and approved."
    else:
        recommendation = "GO_WITH_CONDITIONS"
        rationale = "The available evidence supports a conditional release; retain the listed guardrails and monitoring actions."

    if not has_runtime:
        findings = ["Pending — execution is yet to be completed."]
        recommendations = ["Run Autopilot execution to populate metrics, findings, risk decisions and evidence."]
        evidence = ["Pending — runtime evidence is not available."]
    else:
        findings = [metrics.evidence_state]
        if analysis.debuggable is True:
            findings.append("Critical: the uploaded build is debuggable.")
        if metrics.failed_count:
            findings.append(f"{metrics.failed_count} failed execution result(s) require triage.")
        if defect_count:
            findings.append(f"{defect_count} defect record(s) are linked to execution evidence.")
        if discovery:
            findings.append(f"Runtime discovery observed {discovery.screen_count} screen(s) and {discovery.control_count} control(s).")
        if reported_issues:
            findings.append("The context contains reported status/issue inputs; they are shown as unverified until evidence is attached.")

        recommendations = [
            "Run the bounded safe smoke and autonomous safe suite on an approved real-device target.",
            "Supply non-production credentials, representative data and explicit approval boundaries for authenticated or financial journeys.",
            "Attach backend/API, performance, security and compliance evidence before the release decision is changed to GO.",
        ]
        platform = str(analysis.target_kind or analysis.platform or "android")
        if platform == "android":
            static_evidence = [
                f"Static APK analysis: SHA-256 {analysis.sha256}",
                f"Manifest inventory: {len(analysis.permissions)} permission(s), {len(analysis.activities)} activity(ies), {len(analysis.services)} service(s)",
            ]
        elif platform == "ios":
            static_evidence = [f"Static IPA analysis: SHA-256 {analysis.sha256}", f"IPA archive inventory: {analysis.file_count} file(s)"]
        else:
            static_evidence = [f"Website target analysis: {analysis.target_url or 'URL not recorded'}", f"HTML surface inventory: {analysis.file_count} resource(s)"]
        evidence = [*static_evidence, metrics.evidence_state]
        if evidence_assets:
            video_count = sum(asset.kind == "video" for asset in evidence_assets)
            evidence.append(
                f"Durable evidence assets: {len(evidence_assets)}"
                + (f" ({video_count} functional video)" if video_count else "")
            )

    return AutopilotTestAuditReport(
        generated_at=datetime.now(timezone.utc).isoformat(),
        recommendation=recommendation,
        rationale=rationale,
        last_run_at=last_run_at,
        executive_findings=_unique(findings),
        reported_issues=reported_issues,
        application_overview=_application_overview(analysis, context),
        metrics=metrics,
        functional_testing=functional,
        non_functional_testing=nonfunctional,
        compliance_verification=compliance,
        risk_matrix=risks,
        recommendations=recommendations,
        evidence=evidence,
        evidence_assets=evidence_assets,
        # Older analysis snapshots deserialize with an empty default scope;
        # keep their report layout unchanged until a new scope is compiled.
        scope=(
            analysis.scope
            if analysis.scope.summary or analysis.scope.sources or analysis.scope.scope_sections
            else None
        ),
    )




