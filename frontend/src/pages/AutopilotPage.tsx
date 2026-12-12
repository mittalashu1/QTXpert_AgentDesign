import { ChangeEvent, Fragment, type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  Accordion, AccordionDetails, AccordionSummary, Alert, Box, Button, Card, CardContent, Checkbox, Chip, CircularProgress, Dialog, DialogActions,
  DialogContent, DialogTitle, Divider, FormControl, FormControlLabel, Grid, InputLabel,
  IconButton, MenuItem, Paper, Select, Stack, Switch, Table, TableBody, TableCell, TableContainer,
  TableHead, TableRow, Tab, Tabs, TextField, Tooltip, Typography,
} from "@mui/material";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import CloudUploadOutlinedIcon from "@mui/icons-material/CloudUploadOutlined";
import DownloadOutlinedIcon from "@mui/icons-material/DownloadOutlined";
import PlayArrowRoundedIcon from "@mui/icons-material/PlayArrowRounded";
import SecurityOutlinedIcon from "@mui/icons-material/SecurityOutlined";
import AccountTreeOutlinedIcon from "@mui/icons-material/AccountTreeOutlined";
import BugReportOutlinedIcon from "@mui/icons-material/BugReportOutlined";
import FolderOutlinedIcon from "@mui/icons-material/FolderOutlined";
import TravelExploreOutlinedIcon from "@mui/icons-material/TravelExploreOutlined";
import SmartToyOutlinedIcon from "@mui/icons-material/SmartToyOutlined";
import FactCheckOutlinedIcon from "@mui/icons-material/FactCheckOutlined";
import CloseRoundedIcon from "@mui/icons-material/CloseRounded";
import InfoOutlinedIcon from "@mui/icons-material/InfoOutlined";
import ExpandMoreRoundedIcon from "@mui/icons-material/ExpandMoreRounded";
import CheckCircleRoundedIcon from "@mui/icons-material/CheckCircleRounded";
import { apiClient } from "@/services/apiClient";
import { autopilotDefectsApi, documentIntelligenceApi, localRunnersApi, uploadsApi } from "@/services/api";
import { DocumentContext } from "@/types/domain";
import { useSelectedProject } from "@/hooks/useSelectedProject";
import RepositoryDocumentsPicker from "@/components/RepositoryDocumentsPicker";
import RepositoryAssetPicker from "@/components/RepositoryAssetPicker";
import LocalRunnerPairing from "@/components/LocalRunnerPairing";
import { repositoryAssetExtension, useRepositoryAssets } from "@/components/repositoryAssets";
import DefectLogDialog, { type DefectSubmission } from "@/components/DefectLogDialog";
import type { Defect } from "@/types/domain";

const AUTOPILOT_KEEPALIVE_INTERVAL_MS = 60_000;
let activeAutopilotKeepaliveRuns = 0;
let autopilotKeepaliveTimer: number | null = null;

function startAutopilotKeepalive(): () => void {
  activeAutopilotKeepaliveRuns += 1;
  if (autopilotKeepaliveTimer === null) {
    autopilotKeepaliveTimer = window.setInterval(() => {
      if (activeAutopilotKeepaliveRuns === 0) return;
      // Keep free Render instances awake while a long Autopilot request is in flight.
      void apiClient.get("/health/live", { timeout: 10_000 }).catch(() => undefined);
    }, AUTOPILOT_KEEPALIVE_INTERVAL_MS);
  }

  let stopped = false;
  return () => {
    if (stopped) return;
    stopped = true;
    activeAutopilotKeepaliveRuns = Math.max(0, activeAutopilotKeepaliveRuns - 1);
    if (activeAutopilotKeepaliveRuns === 0 && autopilotKeepaliveTimer !== null) {
      window.clearInterval(autopilotKeepaliveTimer);
      autopilotKeepaliveTimer = null;
    }
  };
}


type TestBucket =
  | "installation" | "page_level" | "functional" | "functional_positive" | "functional_negative"
  | "uat" | "ui" | "ui_positive" | "ui_negative" | "accessibility" | "integration" | "sit" | "performance" | "security" | "compatibility" | "resilience"
  | "permissions" | "regression";
type TestBucketFilter = "all" | TestBucket | "functional_all" | "uat_sit" | "ui_accessibility" | "runtime_guardrails";
type TargetKind = "android" | "ios" | "web";
type Provider = "browserstack" | "devicefarm" | "appium" | "playwright" | "local_runner";
type SuiteMode = "functional" | "safe_navigation" | "full_uat";
type RunMode = SuiteMode | "safe_smoke";
type AndroidProvider = "local_runner" | "browserstack";
type ExecutionTarget = {
  target_kind: TargetKind; target_url: string | null;
  provider: AndroidProvider | "playwright"; local_runner_id: string | null;
  device_name: string; platform_version: string | null; no_reset: boolean; auto_grant_permissions: boolean;
};
const DEFAULT_CLOUD_DEVICES = {
  android: { name: "Google Pixel 8", version: "14.0" },
  ios: { name: "iPhone 15", version: "17" },
};
type WorkflowPhase =
  | "draft" | "preflight" | "context_ready" | "plan_pending_review" | "plan_approved"
  | "exploring" | "cases_pending_review" | "cases_approved" | "execution_ready"
  | "running" | "completed" | "partial" | "blocked" | "failed";
type TestCase = {
  id: string; suite: string; title: string; priority: "critical" | "high" | "medium" | "low";
  objective: string; steps: string[]; expected: string[]; autonomous: boolean;
  destructive: boolean; source: "deterministic" | "ai"; bucket?: TestBucket;
  requires_auth?: boolean; requires_test_data?: boolean; dependency?: string | null;
  autonomous_candidate?: boolean; synthetic_data_strategy?: string | null;
  evidence_required?: string[];
  journey?: string | null; page_label?: string | null; page_url?: string | null;
  data_probes?: Array<{ kind: "positive" | "negative" | "boundary"; label: string; guidance: string }>;
  provenance?: Array<{ kind: ScopeSource["kind"]; label: string; reference?: string | null; observed: boolean; confidence?: number; source_id?: string | null }>;
};
type Analysis = {
  job_id: string; filename: string; status: string; platform?: TargetKind; target_kind?: TargetKind; target_url?: string | null; app_name?: string; package_name?: string;
  version_name?: string; version_code?: string; min_sdk?: string; target_sdk?: string;
  main_activity?: string; activities: string[]; services: string[]; receivers: string[];
  permissions: string[]; file_count: number; size_bytes: number; sha256: string;
  debuggable?: boolean; inferred_domain: string; app_summary: string; critical_journeys: string[];
  clarification_questions: string[]; tests: TestCase[]; release_risks: string[]; scope_modules?: string[];
  warnings: string[]; capabilities: Record<string, boolean>;
  coverage_counts?: Record<string, number>; generation_policy?: string[]; input_summary?: string[];
  context_considered?: boolean; ai_enrichment_used?: boolean; analysis_basis?: string[];
  document_asset_ids?: string[]; document_analysis_run_id?: string | null;
  scope?: AutopilotScope;
  checkpoint_stage?: string; input_requests?: AutopilotInputRequest[];
  phase?: WorkflowPhase; generation_plan?: GenerationPlan | null; application_map?: ApplicationMap | null;
  context_pack_version?: string; case_reviews?: Record<string, string>;
};
type ProviderStatus = {
  browserstack_configured: boolean;
  device_farm_configured: boolean;
  device_farm_region?: string | null;
  device_farm_device_name?: string | null;
  device_farm_reason?: string | null;
  device_farm_trial_minutes_remaining?: number | null;
  device_farm_trial_minutes_total?: number | null;
  device_farm_trial_minutes_checked_at?: string | null;
  device_farm_trial_minutes_error?: string | null;
  full_uat_sandbox_verified?: boolean;
  custom_appium_available: boolean;
  playwright_available?: boolean;
  custom_appium_reason?: string | null;
  custom_appium_url?: string | null;
  recommended_provider: Provider;
};
type AnalysisJob = {
  job_id: string; filename: string; status: "uploaded" | "analyzing" | "waiting_for_input" | "analyzed" | "failed" | "superseded";
  target_kind?: TargetKind; target_url?: string | null; profile_id?: string; report_tab_key?: string; surface_key?: string; surface_identity?: string; surface_version?: number; repository_asset_id?: string | null; stage: string; progress: number; context?: string; document_asset_ids?: string[]; document_analysis_run_id?: string | null; artifact_available?: boolean; error?: string; analysis?: Analysis | null;
  checkpoint_stage?: string; checkpoint_message?: string | null; input_requests?: AutopilotInputRequest[];
  phase?: WorkflowPhase; phase_updated_at?: string | null; generation_plan?: GenerationPlan | null;
  application_map?: ApplicationMap | null; case_reviews?: Record<string, string>;
  saved_run_instructions?: string | null; profile_context?: string;
};
type ReportCheckStatus = "pass" | "fail" | "warning" | "pending" | "not_assessed";
type ReportCheck = {
  key: string; title: string; status: ReportCheckStatus; summary: string;
  dependency?: string | null; evidence: string[]; recommendation?: string | null;
};
type ReportRisk = {
  risk_id: string; title: string; severity: "critical" | "high" | "medium" | "low";
  likelihood: "high" | "medium" | "low"; impact: "critical" | "high" | "medium" | "low";
  status: "open" | "mitigated" | "pending_validation" | "accepted";
  evidence: string; mitigation: string;
};
type BusinessFinding = {
  id: string; title: string; detail: string; question: string; evidence_asset_ids: string[];
  answer?: { expected_behavior: string; visible_text: string } | null;
};
type AuditReport = {
  schema_version: string; generated_at: string; report_title: string; prepared_for: string; role: string;
  recommendation: "GO" | "GO_WITH_CONDITIONS" | "NO_GO" | "PENDING"; rationale: string; last_run_at: string | null; executive_findings: string[]; reported_issues: string[];
  application_overview: {
    name: string; publisher: string; platform: string; package_name: string; version: string;
    target_market: string; regulatory_bodies: string[]; core_features: string[];
  };
  metrics: {
    designed_test_cases: number; executed_test_cases: number | null; passed_count: number; failed_count: number;
    blocked_count: number; skipped_count: number; pass_rate: number | null; defect_count: number | null;
    environment: string[]; evidence_state: string;
  };
  functional_testing: ReportCheck[]; non_functional_testing: ReportCheck[]; compliance_verification: ReportCheck[];
  risk_matrix: ReportRisk[]; recommendations: string[]; evidence: string[]; scope?: AutopilotScope | null;
  business_findings?: BusinessFinding[];
  evidence_assets?: Array<{ asset_id: string; filename: string; kind: "screenshot" | "page_source" | "video" | "other"; bucket?: TestBucket | null; test_id?: string | null; title?: string | null; scope?: "test" | "suite" | "smoke" }>;
};
type Execution = {
  execution_id?: string; job_id?: string; device_name?: string; started_at?: string; finished_at?: string;
  status: "passed" | "failed" | "blocked"; target_kind?: TargetKind; target_url?: string | null; provider: Provider;
  duration_seconds: number; current_package?: string; current_activity?: string;
  screenshot_asset_id?: string; page_source_asset_id?: string; error?: string; evidence: Record<string, unknown>;
};
type ExecutionRequest = {
  target_kind?: TargetKind; target_url?: string | null; provider: Provider; appium_url?: string | null; device_name: string;
  platform_version?: string | null; appium_app?: string | null; no_reset: boolean; auto_grant_permissions: boolean;
};
type ExecutionRecord = Execution & { execution_id: string; job_id: string; created_at: string; request: ExecutionRequest };
type Locator = { strategy: "accessibility_id" | "id" | "xpath" | "css"; value: string; confidence: number };
type DiscoveredControl = {
  control_id: string; semantic_label: string; class_name: string; text: string;
  content_description: string; resource_id: string; bounds: string; clickable: boolean;
  enabled: boolean; input_capable: boolean; input_kind?: string | null; risk: "safe" | "review" | "blocked";
  risk_reason?: string | null; locators: Locator[];
};
type DiscoveredScreen = {
  screen_id: string; fingerprint: string; package_name?: string; activity_name?: string;
  url?: string | null; title?: string | null; journey?: string | null; page_label?: string | null;
  screenshot_path?: string; page_source_path?: string; screenshot_asset_id?: string | null;
  page_source_asset_id?: string | null; controls: DiscoveredControl[];
};
type RuntimePrompt = {
  prompt_id: string; kind: string; title?: string | null; observation_ref?: string | null;
  choices: Array<{
    key: string; label: string; decision: "allow" | "deny" | "other";
    outcome_status: "observed" | "planned" | "unavailable"; resulting_screen_id?: string | null;
    locators?: Locator[];
  }>;
};
type Discovery = {
  job_id: string; status: "completed" | "partial" | "blocked" | "failed";
  started_at?: string; finished_at?: string;
  target_kind?: TargetKind; target_url?: string | null; provider: Provider; duration_seconds: number; device_name: string;
  local_runner_id?: string | null;
  observe_only: boolean; screen_count: number; control_count: number; safe_control_count: number;
  transaction_journey_mapping_requested?: boolean;
  blocked_control_count: number; actions_attempted: number; stop_reason: string;
  target_ready?: boolean | null; interactive_surface_ready?: boolean | null; checkpoint_message?: string | null;
  target_identity?: string | null; target_activity?: string | null; target_identity_reason?: string | null;
  exploration_cursor?: string | null; can_continue?: boolean; unvisited_edge_count?: number;
  last_attempt_status?: "completed" | "partial" | "blocked" | "failed" | null; last_attempt_reason?: string | null; last_attempt_at?: string | null;
  last_attempt_screens?: DiscoveredScreen[];
  screens: DiscoveredScreen[]; transitions?: unknown[]; runtime_prompts?: RuntimePrompt[]; input_requests?: AutopilotInputRequest[]; warnings: string[]; error?: string | null;
};
type AutomationTest = {
  test_id: string; title: string; suite: string; priority: "critical" | "high" | "medium" | "low";
  readiness: "executable" | "discovery_required" | "approval_required";
  bucket?: TestBucket; requires_auth?: boolean; requires_test_data?: boolean;
  autonomous_candidate?: boolean; synthetic_data_strategy?: string | null;
  dependency?: string | null; promoted_by_discovery: boolean; readiness_reason?: string | null;
  journey?: string | null; page_label?: string | null; page_url?: string | null;
};
type AutomationBundle = {
  job_id: string; schema_version: string; discovery_used: boolean; promoted_count: number;
  executable_count: number; discovery_required_count: number; approval_required_count: number;
  bucket_counts?: Record<string, number>; setup_provided_count?: number;
  setup_missing_fields?: string[]; tests: AutomationTest[];
};
type SuiteTestResult = {
  test_id: string; title: string; status: "passed" | "failed" | "blocked" | "skipped";
  bucket?: TestBucket; readiness?: "executable" | "discovery_required" | "approval_required" | null;
  dependency?: string | null; duration_seconds: number; error?: string | null;
  evidence?: Record<string, unknown>;
  journey?: string | null; page_label?: string | null; page_url?: string | null;
};
type SuiteRunStatus = {
  run_id: string; status: "queued" | "running" | "completed" | "failed";
  activity?: "discovery" | "execution";
  updated_at: string; completed_cases: number; remaining_cases: number; error?: string | null;
};
type SuiteResult = {
  job_id: string; status: "passed" | "failed" | "partial" | "blocked";
  execution_mode?: SuiteMode;
  target_kind?: TargetKind; target_url?: string | null; provider: Provider; duration_seconds: number; selected_count: number;
  executed_count: number; deferred_count?: number; passed_count: number; failed_count: number; skipped_count: number;
  promoted_count: number; bucket_counts?: Record<string, number>; error?: string | null; tests: SuiteTestResult[];
};

type ProfileOption = {
  id: string; name: string; description: string; brief_context: string;
};
type ScopeSource = {
  source_id?: string; kind: "profile" | "user_context" | "document" | "internet" | "target" | "runtime" | "system";
  label: string; reference?: string | null; summary: string; observed: boolean; confidence?: number;
  trust_level?: "high" | "medium" | "low"; used?: boolean; influenced_plan_items?: string[]; influenced_test_ids?: string[];
  retrieved_at?: string | null;
};
type ScopeSection = { key: string; title: string; summary: string; source: ScopeSource["kind"]; source_refs: string[]; status: "planned" | "observed" | "deferred" | "not_applicable"; requested: boolean; editable: boolean };
type AutopilotScope = {
  schema_version: string; summary: string; target: string;
  functional_scope: string[]; non_functional_scope: string[]; requested_test_types: string[]; change_impact: string[];
  document_sections: ScopeSection[]; scope_sections: ScopeSection[]; requested_journeys?: ScopeSection[]; sources: ScopeSource[]; authentication_gate: string; runtime_observed: boolean; login_observed: boolean; editable: boolean;
};
type GenerationPlanItem = {
  id: string; title: string; description: string; test_type: string;
  status: "planned" | "running" | "completed" | "blocked" | "skipped";
  source_refs: string[]; requirement_refs: string[]; risk: "critical" | "high" | "medium" | "low";
  estimated_case_count: number; expected_output: string; actual_output?: string | null;
  agent: string; depends_on: string[]; approval_required: boolean; editable: boolean;
};
type GenerationPlan = {
  schema_version: string; plan_id: string; job_id: string; version: number;
  status: "draft" | "pending_review" | "approved" | "superseded"; target_kind: TargetKind;
  summary: string; items: GenerationPlanItem[]; requested_test_types: string[];
  context_source_count: number; document_section_count: number; runtime_gate: string;
  approval_required: boolean; editable: boolean; generated_at: string;
};
type ApplicationMap = {
  schema_version: string; map_id: string; job_id: string; target_kind: TargetKind;
  target_identity?: string | null; version: number; generated_at: string; login_observed: boolean;
  screens: DiscoveredScreen[]; transitions: Array<{
    from_screen_id: string; to_screen_id: string; control_id: string; control_label: string;
    action: string; duplicate_state?: boolean; observation_ref?: string | null;
  }>;
  controls_count: number; authentication_boundaries: string[]; validation_behaviors: string[];
  observation_refs: string[]; confidence: number; coverage_notes: string[];
};
type DuplicateResponse = {
  job_id: string; candidate_count: number; existing_count: number;
  duplicates: Record<string, { status: "unique" | "similar" | "duplicate" | "unknown"; existing_id?: string | null; similarity?: number; reason?: string }>;
  counts: { unique: number; similar: number; duplicate: number };
};
type ContextResponse = { context: string; source: "default" | "ai" | "fallback"; profile_id?: string; warning?: string | null; scope?: AutopilotScope; research_sources?: ScopeSource[] };
type ReportTab = {
  report_tab_key?: string; surface_key: string; surface_identity: string; profile_id: string; target_kind: TargetKind;
  target_url?: string | null; filename: string; latest_job_id: string; latest_status: string;
  surface_version?: number; version_count?: number; latest_created_at: string; latest_updated_at: string; is_current: boolean;
};
type AutopilotInputRequest = {
  key: string; label: string; category: "credential" | "environment" | "test_data" | "approval" | "acceptance" | "integration";
  reason: string; required_for: string[]; sensitive: boolean; status: "pending" | "provided" | "validated" | "skipped" | "saved" | "random"; reference_present: boolean;
  source?: "plan" | "runtime"; screen_id?: string | null; control_id?: string | null; field_type?: string | null; input_hint?: "username" | "password" | "otp" | "text" | null; locator?: string | null;
  question?: string | null; placeholder?: string | null; format_hint?: string | null; credential_bundle?: boolean;
  journey?: string | null; page_label?: string | null; page_url?: string | null; field_label?: string | null;
  screenshot_asset_id?: string | null; page_source_asset_id?: string | null;
  probe_guidance?: Array<{ kind: "positive" | "negative" | "boundary"; label: string; guidance: string }>;
};
type InputDecision = "provide" | "skip" | "reuse" | "random";
type RandomSpec = { kind: "number" | "digits" | "text" | "email" | "phone" | "date" | "amount"; length: number; minimum?: number; maximum?: number; seed?: string };
type InputDraft = { decision: InputDecision | "keep"; value: string; username: string; password: string; save_for_reuse: boolean; random_spec: RandomSpec };
type SavedInput = { key: string; job_id?: string | null; label: string; category: AutopilotInputRequest["category"]; decision: InputDecision; save_for_reuse: boolean; has_value: boolean; generator_kind?: RandomSpec["kind"] | null; source?: "plan" | "runtime" | "user"; created_at?: string | null; updated_at?: string | null; expires_at?: string | null };
type SetupProfile = {
  job_id: string; credential_reference: string; account_role: string; environment_name: string;
  environment_url: string; test_data_reference: string; reset_hook_reference: string;
  acceptance_criteria_reference: string; api_oracle_reference: string; navigation_notes: string;
  safe_authentication_approved: boolean; approved_test_ids: string[]; runtime_input_references: Record<string, string>; updated_at?: string | null;
  preferred_execution_mode: RunMode; reuse_existing_test_data: boolean;
  provided_fields: string[]; missing_fields: string[]; input_requests: AutopilotInputRequest[]; runtime_input_requests?: AutopilotInputRequest[];
  input_decisions?: Record<string, InputDecision>; saved_inputs?: SavedInput[]; skipped_input_keys?: string[]; random_input_keys?: string[];
  checkpoint_stage: string; checkpoint_message?: string | null; last_validated_at?: string | null;
};

function emptySetup(jobId = ""): SetupProfile {
  return {
    job_id: jobId, credential_reference: "", account_role: "", environment_name: "",
    environment_url: "", test_data_reference: "", reset_hook_reference: "",
    acceptance_criteria_reference: "", api_oracle_reference: "", navigation_notes: "",
    safe_authentication_approved: false, approved_test_ids: [], runtime_input_references: {}, preferred_execution_mode: "functional", reuse_existing_test_data: true, input_decisions: {}, saved_inputs: [], skipped_input_keys: [], random_input_keys: [], provided_fields: [], missing_fields: [], input_requests: [], runtime_input_requests: [],
    checkpoint_stage: "input_collection", checkpoint_message: null, last_validated_at: null,
  };
}

const DEFAULT_RANDOM_SPEC: RandomSpec = { kind: "text", length: 12, minimum: 0, maximum: 100000, seed: "" };

function editableCheckpointRequests(requests: AutopilotInputRequest[]): AutopilotInputRequest[] {
  if (!requests.some((item) => item.key === "credential_reference" && item.credential_bundle)) return requests;
  return requests.filter((item) => item.key === "credential_reference" || item.category !== "credential" || item.input_hint === "otp");
}

function buildInputDrafts(profile: SetupProfile | null | undefined): Record<string, InputDraft> {
  const requests = editableCheckpointRequests([...(profile?.input_requests || []), ...(profile?.runtime_input_requests || [])]);
  const decisions = profile?.input_decisions || {};
  const saved = new Map((profile?.saved_inputs || []).map((item) => [item.key, item]));
  return Object.fromEntries(requests.map((request) => {
    const prior = decisions[request.key];
    const savedRecord = saved.get(request.key);
    let decision: InputDraft["decision"] = "provide";
    if (prior === "skip") decision = "skip";
    else if (prior === "random" || request.status === "random") decision = "random";
    else if (request.status === "provided" && request.category !== "approval") decision = "keep";
    return [request.key, {
      decision,
      value: "",
      username: "",
      password: "",
      save_for_reuse: savedRecord?.save_for_reuse ?? (request.category === "credential" && request.input_hint !== "otp"),
      random_spec: { ...DEFAULT_RANDOM_SPEC, kind: savedRecord?.generator_kind || "text" },
    } satisfies InputDraft];
  }));
}

const DEFAULT_PROFILE_ID = "uae_fintech";
const DEFAULT_PROFILE_OPTIONS: ProfileOption[] = [
  {
    id: "uae_fintech", name: "UAE Digital Banking & Wealth",
    description: "UAE banking and wealth QA, regulated journeys and CBUAE/SCA evidence.",
    brief_context: "Act as a UAE Digital Banking and Wealth QA Lead and Compliance Auditor for the {platform} product. Validate applicable onboarding/eKYC, UAE PASS, authentication, risk profiling, accounts, portfolios, cards, payments and customer journeys. Assess CBUAE/SCA-aligned controls, auditability, security, resilience, performance and data residency. Use only non-production data; keep money movement, OTP and destructive actions approval-gated. Produce an evidence-led executive Test and Audit Report. Unknown features, metrics, defects and compliance claims remain pending until observed or evidenced.",
  },
  {
    id: "payments_cards", name: "Payments & Cards",
    description: "Wallets, cards, checkout, transaction integrity and fraud controls.",
    brief_context: "Act as a Payments QA Lead for the {platform} product. Validate wallet and card lifecycle, checkout, authentication, ledger/settlement consistency, refunds, limits, fraud and abuse controls. Use non-production data and keep money movement, OTP and irreversible actions approval-gated. Capture device, API, audit-log and transaction evidence for an executive release report. Unknown metrics, defects and security/compliance claims remain pending.",
  },
  {
    id: "healthcare_regulated", name: "Healthcare & Regulated Data",
    description: "Patient journeys, privacy, consent, access control and regulated data handling.",
    brief_context: "Act as a Healthcare QA and Privacy Auditor for the {platform} product. Validate identity, consent, patient/provider journeys, sensitive-data handling, access control, audit trails and retention/deletion safeguards. Use synthetic data only; keep clinical, payment and destructive actions approval-gated. Produce an evidence-led release report. Unknown metrics, defects, privacy and regulatory claims remain pending until evidenced.",
  },
  {
    id: "ecommerce_marketplace", name: "E-commerce & Marketplace",
    description: "Catalog, search, cart, checkout, orders, delivery and refunds.",
    brief_context: "Act as an E-commerce QA Lead for the {platform} product. Validate catalog/search, account, cart, checkout, payment hand-off, order state, delivery, returns and refunds across the approved device matrix. Use non-production products and payment data; keep purchases, refunds and destructive actions approval-gated. Report observed evidence only and mark missing metrics, defects and compliance controls as pending validation.",
  },
  {
    id: "general_mobile", name: "General Mobile Application",
    description: "A neutral profile for applications without a specialised industry scope.",
    brief_context: "Act as a Senior QA Lead for the {platform} product. Discover critical user journeys, navigation, permissions, resilience, accessibility, integrations and security guardrails. Use non-production data; keep authentication, payments and destructive actions approval-gated. Create an evidence-led executive release report. Unknown metrics, defects and compliance claims remain pending until supported by evidence.",
  },
  {
    id: "custom", name: "Custom profile",
    description: "Start with a short neutral brief and tailor it in the context editor.",
    brief_context: "Act as a Senior QA Lead for the {platform} product. Focus on critical journeys, risk controls, integrations, security, performance and release evidence. Use non-production data and keep authentication, money movement and irreversible actions approval-gated. Add product-specific details below; unknown metrics, defects and compliance claims remain pending until supported by evidence.",
  },
];
function contextForProfile(profile: ProfileOption, applicationName?: string | null, target: TargetKind = "android", targetUrl?: string | null) {
  const application = applicationName?.trim() || "[TO CONFIRM]";
  const label = target === "ios" ? "iOS" : target === "web" ? "Web" : "Android";
  const brief = profile.brief_context
    .replace(/\{platform\}/gi, label)
    .replace(/Android/gi, label)
    .replace(/mobile application/gi, `${label} application`)
    .replace(/APK/gi, target === "ios" ? "IPA" : target === "web" ? "website" : "APK");
  let safeTargetUrl = "";
  if (target === "web" && targetUrl?.trim()) {
    try {
      const parsed = new URL(targetUrl.trim());
      safeTargetUrl = `${parsed.origin}${parsed.pathname}`;
    } catch {
      safeTargetUrl = targetUrl.trim().split(/[?#]/, 1)[0];
    }
  }
  const targetUrlLine = target === "web" ? `\nTarget URL: ${safeTargetUrl || "[TO CONFIRM]"}` : "";
  return `Profile category: ${profile.name}\nApplication: ${application}\nTarget: ${label}${targetUrlLine}\n${brief}`;
}
function contextForTarget(profile: ProfileOption, target: TargetKind, applicationName?: string | null, targetUrl?: string | null) {
  return contextForProfile(profile, applicationName, target, targetUrl);
}

function profileIdFromContext(value: string, profiles: ProfileOption[]) {
  const marker = value.match(/^Profile category:\s*(.+)$/im)?.[1]?.trim().toLowerCase();
  if (marker) {
    const match = profiles.find((profile) => profile.name.toLowerCase() === marker);
    if (match) return match.id;
  }
  // Older jobs predate the profile marker. Recognise the original UAE
  // fintech context so the selector remains truthful after a page refresh.
  const lowered = value.toLowerCase();
  if (["cbuae", "sca", "uae pass", "investnation", "finance house"].some((term) => lowered.includes(term))) {
    return DEFAULT_PROFILE_ID;
  }
  return "custom";
}

const DEFAULT_AUTOPILOT_CONTEXT = contextForProfile(DEFAULT_PROFILE_OPTIONS[0]);
const DEFAULT_RUN_INSTRUCTIONS = [
  "Modules: All",
  "Execution scope: Full functional regression",
  "Cover positive, negative and boundary cases within the selected modules. Follow both choices on prompts.",
  "Sign-in: Test the available methods, valid and invalid inputs, and session handling where applicable.",
  "Applications and transactions: Complete available UAT journeys end to end and verify their outcomes.",
  "Use supplied or saved Test Data first. Generate other test values when appropriate. Record blockers and continue the remaining journeys.",
].join("\n");

const priorityColor: Record<TestCase["priority"], "error" | "warning" | "info" | "default"> = {
  critical: "error", high: "warning", medium: "info", low: "default",
};
const TEST_BUCKETS: TestBucket[] = [
  "installation", "page_level", "functional", "functional_positive", "functional_negative", "uat", "ui", "ui_positive", "ui_negative", "accessibility",
  "integration", "sit", "performance", "security", "compatibility", "resilience",
  "permissions", "regression",
];
const COVERAGE_BUCKET_GROUPS: Record<Exclude<TestBucketFilter, "all" | TestBucket>, TestBucket[]> = {
  functional_all: ["functional", "functional_positive", "functional_negative"],
  uat_sit: ["uat", "sit", "integration"],
  ui_accessibility: ["ui", "ui_positive", "ui_negative", "accessibility"],
  runtime_guardrails: ["installation", "page_level", "performance", "security", "compatibility", "resilience", "permissions", "regression"],
};
const COVERAGE_GROUP_LABELS: Record<Exclude<TestBucketFilter, "all" | TestBucket>, string> = {
  functional_all: "Functional journeys",
  uat_sit: "UAT / SIT",
  ui_accessibility: "UI & accessibility",
  runtime_guardrails: "Runtime & guardrails",
};
const testBucketLabel: Record<TestBucket, string> = {
  installation: "Installation", page_level: "Page-level", functional: "Functional",
  functional_positive: "Functional · Positive", functional_negative: "Functional · Negative",
  uat: "UAT", ui: "UI", ui_positive: "UI · Positive", ui_negative: "UI · Negative", accessibility: "Accessibility", integration: "Integration", sit: "SIT / Integration",
  performance: "Performance", security: "Security", compatibility: "Compatibility",
  resilience: "Resilience", permissions: "Permissions", regression: "Regression",
};
function normalizedBucket(test: Pick<TestCase, "bucket"> | Pick<AutomationTest, "bucket"> | Pick<SuiteTestResult, "bucket">): TestBucket {
  return test.bucket && TEST_BUCKETS.includes(test.bucket) ? test.bucket : "functional";
}
function testModeLabel(test: TestCase) {
  if (test.destructive) return "Approval required";
  if (test.autonomous_candidate) return "First-pass candidate";
  if (test.requires_auth || test.requires_test_data || test.dependency) return "Setup required";
  return "Autonomous-safe";
}
const riskColor: Record<DiscoveredControl["risk"], "success" | "warning" | "error"> = {
  safe: "success", review: "warning", blocked: "error",
};
const readinessColor: Record<AutomationTest["readiness"], "success" | "warning" | "default"> = {
  executable: "success", discovery_required: "default", approval_required: "warning",
};
const reportStatusColor: Record<ReportCheckStatus, "success" | "error" | "warning" | "info" | "default"> = {
  pass: "success", fail: "error", warning: "warning", pending: "info", not_assessed: "default",
};
const reportRiskColor: Record<ReportRisk["severity"], "error" | "warning" | "info" | "default"> = {
  critical: "error", high: "error", medium: "warning", low: "info",
};

function reportStatusLabel(status: string) {
  return status.replaceAll("_", " ").toUpperCase();
}

function formatBytes(value: number) {
  if (value < 1024 * 1024) return `${Math.max(1, value / 1024).toFixed(0)} KB`;
  return `${(value / 1024 / 1024).toFixed(1)} MB`;
}
function readableError(error: unknown, fallback: string) {
  const candidate = error as { response?: { data?: { detail?: unknown } }; message?: unknown };
  if (typeof candidate?.response?.data?.detail === "string") return candidate.response.data.detail;
  if (candidate?.response?.data?.detail && typeof candidate.response.data.detail === "object") {
    const detail = candidate.response.data.detail as { message?: unknown };
    if (typeof detail.message === "string") return detail.message;
  }
  if (error instanceof Error && error.message) return error.message;
  if (typeof candidate?.message === "string") return candidate.message;
  return fallback;
}

function duplicateReportTabDetails(error: unknown) {
  const candidate = error as { response?: { status?: number; data?: { detail?: unknown } } };
  const detail = candidate?.response?.data?.detail;
  if (candidate?.response?.status !== 409 || !detail || typeof detail !== "object") return null;
  const value = detail as { code?: unknown; message?: unknown; existing_job_id?: unknown; existing_created_at?: unknown };
  if (value.code !== "duplicate_surface") return null;
  return {
    message: typeof value.message === "string" ? value.message : "This profile, target and build already have a result.",
    existingJobId: typeof value.existing_job_id === "string" ? value.existing_job_id : "",
    createdAt: typeof value.existing_created_at === "string" ? value.existing_created_at : "",
  };
}

function contextForEditor(value: string) {
  // The API stores a bounded effective context that may include selected
  // repository excerpts. Keep those excerpts out of the editable brief so a
  // rerun does not append the same documents twice or expose their full text
  // in the profile editor.
  return value.split("\n\nSelected repository documentation:")[0]?.trim() || value;
}

function inputCategoryLabel(category: AutopilotInputRequest["category"]) {
  return {
    credential: "Authentication",
    environment: "Environment",
    test_data: "Test data",
    approval: "Approval",
    acceptance: "UAT acceptance",
    integration: "Integration oracle",
  }[category];
}

function workflowPhaseLabel(phase: WorkflowPhase) {
  return phase.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function discoveryVerifiedForExecution(discovery: Discovery | null | undefined) {
  return Boolean(
    discovery
    && discovery.target_ready === true
    && discovery.interactive_surface_ready !== false
    && (discovery.status === "completed" || discovery.status === "partial")
    && discovery.last_attempt_status !== "blocked"
    && discovery.last_attempt_status !== "failed",
  );
}

function hasExecutableAppConfirmationBranches(tests: TestCase[] | undefined) {
  return Boolean(tests?.some((test) => (
    test.id.startsWith("QT-RUNTIME-CHECKPOINT-")
    && test.autonomous_candidate === true
    && !test.destructive
  )));
}

function discoverySupportsPromptReplay(discovery: Discovery | null | undefined, tests?: TestCase[]) {
  // Replay any observed prompt branch, including deterministic app-level
  // confirmation cases. A native permission dialog can be replayed even when
  // the app shell remains on a splash screen.
  return Boolean(
    discovery
    && discovery.target_ready === true
    && (discovery.status === "completed" || discovery.status === "partial")
    && discovery.last_attempt_status !== "blocked"
    && discovery.last_attempt_status !== "failed"
    && (
      discovery.runtime_prompts?.some((prompt) => prompt.choices.some((choice) => (
        choice.decision !== "other"
        && choice.outcome_status !== "unavailable"
        && (choice.locators?.length || 0) > 0
      )))
      || hasExecutableAppConfirmationBranches(tests)
    )
  );
}

function isBlockingCheckpoint(request: AutopilotInputRequest) {
  if (request.status !== "pending") return false;
  // The only automatic pause is a real live authentication/sensitive-field
  // checkpoint. UAT acceptance, oracle, fixture and reset references remain
  // visible as deferred follow-ups while safe observed coverage proceeds.
  return (request.category === "credential" && (request.key === "credential_reference" || request.source === "runtime"))
    || request.category === "approval"
    || (request.source === "runtime" && request.sensitive);
}

function concreteCheckpointRequests(requests: AutopilotInputRequest[] | undefined) {
  // A legacy static snapshot may contain speculative plan dependencies even
  // though the target has never been invoked. Do not resurrect that old
  // questionnaire after a refresh; runtime evidence (or a page-scoped
  // credential bundle) is the source of truth for the first checkpoint.
  return (requests || []).filter((request) => request.source === "runtime" || (
    request.key === "credential_reference" && Boolean(request.screen_id || request.page_label || request.journey)
  ));
}

function requestDependentTitles(request: AutopilotInputRequest, tests: TestCase[]) {
  const location = [request.journey, request.page_label, request.field_label].filter(Boolean).join(" · ");
  if (location) return [location];
  return request.required_for.map((id) => {
    const test = tests.find((item) => item.id === id);
    return test ? test.title : id;
  });
}

class TerminalAutopilotJobError extends Error {
  readonly terminal = true;
}

function ReportChecksTable({ checks }: { checks: ReportCheck[] }) {
  return <TableContainer sx={{ mt: 1.5, maxHeight: 360 }}><Table stickyHeader size="small"><TableHead><TableRow><TableCell>Control area</TableCell><TableCell>Status</TableCell><TableCell>Evidence-led assessment</TableCell><TableCell>Next action</TableCell></TableRow></TableHead><TableBody>{checks.map((check) => { const pending = check.status === "pending"; return <TableRow key={check.key} hover><TableCell sx={{ minWidth: 210 }}><Typography variant="body2" fontWeight={700}>{check.title}</Typography></TableCell><TableCell><Chip size="small" label={reportStatusLabel(check.status)} color={reportStatusColor[check.status]} variant="outlined" /></TableCell><TableCell sx={{ minWidth: 300 }}><Typography variant="body2">{pending ? (check.dependency || "Execution is yet to be completed.") : check.summary}</Typography>{!pending && check.evidence.map((item) => <Typography key={item} variant="caption" color="text.secondary" display="block">• {item}</Typography>)}</TableCell><TableCell sx={{ minWidth: 280 }}><Typography variant="caption" color="text.secondary">{pending ? "Pending" : check.recommendation || "—"}</Typography></TableCell></TableRow>; })}</TableBody></Table></TableContainer>;
}

function ReportRiskTable({ risks }: { risks: ReportRisk[] }) {
  if (risks.length === 0) return <Alert severity="success" sx={{ mt: 1.5 }}>No open risks were derived from the available evidence.</Alert>;
  return <TableContainer sx={{ mt: 1.5, maxHeight: 360 }}><Table stickyHeader size="small"><TableHead><TableRow><TableCell>Risk</TableCell><TableCell>Severity</TableCell><TableCell>Likelihood / impact</TableCell><TableCell>Evidence and mitigation</TableCell></TableRow></TableHead><TableBody>{risks.map((risk) => <TableRow key={risk.risk_id} hover><TableCell sx={{ minWidth: 220 }}><Typography variant="body2" fontWeight={700}>{risk.title}</Typography><Typography variant="caption" color="text.secondary">{risk.risk_id} · {reportStatusLabel(risk.status)}</Typography></TableCell><TableCell><Chip size="small" label={risk.severity.toUpperCase()} color={reportRiskColor[risk.severity]} variant="outlined" /></TableCell><TableCell>{risk.likelihood.toUpperCase()} / {risk.impact.toUpperCase()}</TableCell><TableCell sx={{ minWidth: 340 }}><Typography variant="caption" display="block">{risk.evidence}</Typography><Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .5 }}>Mitigation: {risk.mitigation}</Typography></TableCell></TableRow>)}</TableBody></Table></TableContainer>;
}

function reportTargetLabel(targetKind: TargetKind) {
  return targetKind === "web" ? "Web" : targetKind === "ios" ? "iOS" : "Android";
}

function reportIdentityLabel(surface: ReportTab) {
  if (surface.target_kind === "web") return surface.surface_identity || "Website";
  return surface.filename || `${reportTargetLabel(surface.target_kind)} build`;
}

function reportTabKey(surface: ReportTab) {
  return surface.report_tab_key || `${surface.surface_key}:${surface.surface_version || surface.version_count || 1}:${surface.latest_job_id}`;
}

function ReportTabs({ reportTabs, profiles, activeReportTabKey, loading, disabled, onSelect }: {
  reportTabs: ReportTab[];
  profiles: ProfileOption[];
  activeReportTabKey: string;
  loading: boolean;
  disabled: boolean;
  onSelect: (reportTab: ReportTab) => void;
}) {
  if (reportTabs.length === 0) return null;
  const activeReportTab = reportTabs.find((reportTab) => reportTabKey(reportTab) === activeReportTabKey)
    ?? reportTabs.find((reportTab) => reportTab.surface_key === activeReportTabKey)
    ?? reportTabs[0];
  const selectedReportTabKey = reportTabKey(activeReportTab);
  const activeProfileName = profiles.find((profile) => profile.id === activeReportTab.profile_id)?.name || activeReportTab.profile_id;
  return <Box sx={{ mb: 2 }}>
    <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between">
      <Box>
        <Typography variant="subtitle2" fontWeight={800}>Report tabs</Typography>
        <Typography variant="caption" color="text.secondary">Each tab is isolated by profile, application target and build or URL.</Typography>
      </Box>
      {loading && <CircularProgress size={16} aria-label="Loading report views" />}
    </Stack>
    <Tabs
      value={selectedReportTabKey}
      onChange={(_, value: string) => {
        const selected = reportTabs.find((reportTab) => reportTabKey(reportTab) === value);
        if (selected) onSelect(selected);
      }}
      variant="scrollable"
      scrollButtons="auto"
      allowScrollButtonsMobile
      aria-label="Test and Audit Report tabs"
      sx={{ mt: .75, minHeight: 48, "& .MuiTab-root": { minHeight: 48, alignItems: "flex-start", textAlign: "left", textTransform: "none", px: 1.5, py: 1 } }}
    >
      {reportTabs.map((reportTab) => {
        const targetLabel = reportTargetLabel(reportTab.target_kind);
        const identity = reportIdentityLabel(reportTab);
        const profileName = profiles.find((profile) => profile.id === reportTab.profile_id)?.name || reportTab.profile_id;
        return <Tab
          key={reportTabKey(reportTab)}
          value={reportTabKey(reportTab)}
          disabled={disabled}
          aria-label={`${profileName} · ${targetLabel} · ${identity}`}
          title={`${profileName} · ${targetLabel} · ${identity}`}
          label={<Stack spacing={.1} sx={{ minWidth: 0, maxWidth: { xs: 170, sm: 230 } }}>
            <Typography variant="body2" fontWeight={700} noWrap>{profileName}</Typography>
            <Typography variant="caption" color="text.secondary" noWrap>{targetLabel} · {identity}{(reportTab.surface_version ?? 0) > 1 ? ` · v${reportTab.surface_version}` : ""}</Typography>
          </Stack>}
        />;
      })}
    </Tabs>
    <Stack direction={{ xs: "column", sm: "row" }} spacing={{ xs: .25, sm: 1 }} sx={{ mt: .75, minWidth: 0 }}>
      <Typography variant="caption" color="text.secondary" sx={{ flexShrink: 0 }}>Active report</Typography>
      <Typography variant="caption" color="text.secondary" noWrap sx={{ overflow: "hidden", textOverflow: "ellipsis" }} title={`${activeProfileName} · ${reportTargetLabel(activeReportTab.target_kind)} · ${reportIdentityLabel(activeReportTab)}`}>
        {activeProfileName} · {reportTargetLabel(activeReportTab.target_kind)} · {reportIdentityLabel(activeReportTab)}{(activeReportTab.surface_version ?? 0) > 1 ? ` · v${activeReportTab.surface_version}` : ""}
      </Typography>
    </Stack>
  </Box>;
}

function RuntimeScreenPreview({ screen }: { screen: DiscoveredScreen }) {
  const [imageUrl, setImageUrl] = useState("");
  useEffect(() => {
    let active = true;
    let objectUrl = "";
    if (!screen.screenshot_asset_id) { setImageUrl(""); return () => { active = false; }; }
    uploadsApi.download(screen.screenshot_asset_id).then((response) => {
      if (!active) return;
      objectUrl = URL.createObjectURL(response.data);
      setImageUrl(objectUrl);
    }).catch(() => { if (active) setImageUrl(""); });
    return () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [screen.screenshot_asset_id]);
  return <Card variant="outlined" sx={{ height: "100%" }}><CardContent>
    <Box sx={{ height: 220, display: "flex", alignItems: "center", justifyContent: "center", bgcolor: "action.hover", borderRadius: 2, overflow: "hidden" }}>
      {imageUrl ? <Box component="img" src={imageUrl} alt={screen.screen_id} sx={{ width: "100%", height: "100%", objectFit: "contain" }} /> : <Typography variant="caption" color="text.secondary">Screenshot evidence pending</Typography>}
    </Box>
    <Stack direction="row" spacing={.75} alignItems="center" sx={{ mt: 1 }}>
      <Typography variant="subtitle2" fontWeight={800}>{screen.page_label || screen.title || screen.journey || "Observed page"}</Typography>
      {screen.journey && <Chip size="small" label={screen.journey} color="primary" variant="outlined" />}
    </Stack>
    <Typography variant="caption" color="text.secondary" display="block" noWrap title={screen.url || screen.activity_name || screen.package_name || ""}>
      {screen.activity_name || screen.package_name || "Observed target surface"}
    </Typography>
    <Stack direction="row" spacing={.75} sx={{ mt: 1 }}><Chip size="small" label={screen.controls.length + " controls"} variant="outlined" />{screen.page_source_asset_id && <Chip size="small" label="UI hierarchy saved" color="success" variant="outlined" />}</Stack>
  </CardContent></Card>;
}

function checkpointIsCredential(request: AutopilotInputRequest) {
  return request.category === "credential"
    || request.field_type === "credential"
    || Boolean(request.credential_bundle)
    || (request.sensitive && ["username", "password", "otp"].includes(request.input_hint || ""));
}

function checkpointProbeGuidance(request: AutopilotInputRequest) {
  if (!checkpointIsCredential(request)) return request.probe_guidance || [];
  return [
    { kind: "positive", label: "Sign-in", guidance: "Use only your approved non-production account. Autopilot never generates or guesses credentials." },
    { kind: "negative", label: "Not probed", guidance: "Invalid credentials are not guessed or submitted, to avoid account lockout." },
    { kind: "boundary", label: "Not probed", guidance: "Password and lockout boundaries require an approved test account and explicit test policy." },
  ];
}

function checkpointFormatHint(request: AutopilotInputRequest) {
  if (checkpointIsCredential(request)) {
    return "This is sign-in data. It is never randomized or sent to an AI model; provided values are encrypted and excluded from reports, screenshots and logs.";
  }
  return request.format_hint || request.reason;
}

function CheckpointEvidencePreview({ request }: { request: AutopilotInputRequest }) {
  const [imageUrl, setImageUrl] = useState("");
  useEffect(() => {
    let active = true;
    let objectUrl = "";
    if (!request.screenshot_asset_id) {
      setImageUrl("");
      return () => { active = false; };
    }
    uploadsApi.download(request.screenshot_asset_id).then((response) => {
      if (!active) return;
      objectUrl = URL.createObjectURL(response.data);
      setImageUrl(objectUrl);
    }).catch(() => { if (active) setImageUrl(""); });
    return () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [request.screenshot_asset_id]);
  if (!request.screenshot_asset_id) return null;
  return <Box sx={{ mt: 1.25, p: 1, borderRadius: 1.5, bgcolor: "background.paper", border: "1px solid", borderColor: "divider" }}>
    <Typography variant="caption" fontWeight={800} color="text.secondary" display="block">Observed screen</Typography>
    <Box sx={{ mt: .75, height: 180, display: "flex", alignItems: "center", justifyContent: "center", bgcolor: "action.hover", borderRadius: 1, overflow: "hidden" }}>
      {imageUrl ? <Box component="img" src={imageUrl} alt={request.page_label || request.journey || "Observed screen"} sx={{ width: "100%", height: "100%", objectFit: "contain" }} /> : <Typography variant="caption" color="text.secondary">Loading screenshot evidence…</Typography>}
    </Box>
    <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .5 }}>Use this page preview to confirm the field before entering a value.</Typography>
  </Box>;
}

type SuiteEvidenceAsset = { asset_id: string; filename?: string; kind?: string };

function evidenceAssetLabel(kind?: string) {
  if (kind === "video") return "Functional video";
  if (kind === "screenshot") return "Screenshot";
  if (kind === "page_source") return "UI hierarchy";
  return "Evidence";
}

function suiteEvidenceAssets(test: SuiteTestResult): SuiteEvidenceAsset[] {
  const raw = test.evidence?.evidence_assets;
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((item) => {
    if (typeof item !== "object" || item === null) return [];
    const candidate = item as Record<string, unknown>;
    if (typeof candidate.asset_id !== "string" || !candidate.asset_id) return [];
    return [{
      asset_id: candidate.asset_id,
      filename: typeof candidate.filename === "string" ? candidate.filename : undefined,
      kind: typeof candidate.kind === "string" ? candidate.kind : undefined,
    }];
  });
}

function suiteDefectEvidenceLabels(test: SuiteTestResult) {
  return suiteEvidenceAssets(test).map((asset) => evidenceAssetLabel(asset.kind));
}

function suiteDefectDescription(test: SuiteTestResult, result: SuiteResult, target: TargetKind, provider: Provider) {
  const assets = suiteDefectEvidenceLabels(test);
  return [
    `Observed failure in Autopilot test ${test.test_id}: ${test.title}`,
    `Failure: ${test.error || "The safe-suite runner returned a failed status without a message."}`,
    `Bucket: ${test.bucket ? testBucketLabel[test.bucket] : "Unspecified"}`,
    `Target: ${target} · ${provider}`,
    `Suite status: ${result.status.toUpperCase()} · ${result.duration_seconds}s`,
    `Evidence captured: ${assets.length ? assets.join(", ") : "None"}.`,
  ].join("\n");
}

type ResultSectionProps = {
  id: string;
  title: string;
  description?: string;
  icon: ReactNode;
  action?: ReactNode;
  expanded: boolean;
  onExpandedChange: (expanded: boolean) => void;
  children: ReactNode;
};

function ResultSection({ id, title, description, icon, action, expanded, onExpandedChange, children }: ResultSectionProps) {
  return <Accordion id={id} data-autopilot-section={id} className="autopilot-glass" variant="outlined" expanded={expanded} onChange={(_, nextExpanded) => onExpandedChange(nextExpanded)} sx={{ borderRadius: "16px !important", overflow: "hidden", "&::before": { display: "none" }, "&.Mui-expanded": { my: 0 }, scrollMarginTop: 16 }}>
    <AccordionSummary expandIcon={<ExpandMoreRoundedIcon />} aria-controls={`${id}-content`} id={`${id}-header`} sx={{ px: { xs: 1.25, md: 1.75 }, minHeight: 60, "&.Mui-expanded": { minHeight: 60 }, "& .MuiAccordionSummary-content, & .MuiAccordionSummary-content.Mui-expanded": { my: .8 } }}>
      <Stack direction="row" spacing={.9} alignItems="center" sx={{ minWidth: 0, flex: 1 }}>
        <Box sx={{ width: 34, height: 34, flexShrink: 0, display: "grid", placeItems: "center", borderRadius: 1.5, bgcolor: "var(--design-primary-soft)", color: "primary.main" }}>{icon}</Box>
        <Box sx={{ minWidth: 0, flex: 1 }}><Typography variant="subtitle2" fontWeight={800} noWrap>{title}</Typography>{description && <Typography variant="caption" color="text.secondary" noWrap title={description} sx={{ display: "block" }}>{description}</Typography>}</Box>
        {action && <Box sx={{ flexShrink: 0, mr: .5 }}>{action}</Box>}
      </Stack>
    </AccordionSummary>
    <AccordionDetails id={`${id}-content`} sx={{ px: { xs: 1.25, md: 1.75 }, pt: 0, pb: 1.5 }}>{children}</AccordionDetails>
  </Accordion>;
}

function ResultDisclosure({ id, title, meta, children }: { id: string; title: string; meta?: string; children: ReactNode }) {
  return <Box component="details" id={id} data-autopilot-section={id} sx={{ mt: 1, p: 1.1, border: "1px solid", borderColor: "divider", borderRadius: 2, bgcolor: "background.paper", scrollMarginTop: 16, "& > summary::-webkit-details-marker": { display: "none" } }}>
    <Stack component="summary" direction="row" spacing={.75} alignItems="center" sx={{ cursor: "pointer", listStyle: "none" }}><Typography variant="subtitle2" fontWeight={800} sx={{ flex: 1 }}>{title}</Typography>{meta && <Chip size="small" label={meta} variant="outlined" />}<ExpandMoreRoundedIcon fontSize="small" color="action" /></Stack>
    <Box sx={{ pt: 1 }}>{children}</Box>
  </Box>;
}

export default function AutopilotPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { selectedProjectId, selectedProject } = useSelectedProject();
  const [file, setFile] = useState<File | null>(null);
  const [selectedDocumentAssetIds, setSelectedDocumentAssetIds] = useState<string[]>([]);
  const [documentAnalysisRunId, setDocumentAnalysisRunId] = useState("");
  const [selectedUploadId, setSelectedUploadId] = useState("");
  const [targetKind, setTargetKind] = useState<TargetKind>("android");
  const [targetUrl, setTargetUrl] = useState("");
  const [profiles, setProfiles] = useState<ProfileOption[]>(DEFAULT_PROFILE_OPTIONS);
  const [profileId, setProfileId] = useState(DEFAULT_PROFILE_ID);
  const [context, setContext] = useState(DEFAULT_AUTOPILOT_CONTEXT);
  const [contextSource, setContextSource] = useState<"default" | "ai" | "fallback" | "custom">("default");
  const [contextScope, setContextScope] = useState<AutopilotScope | null>(null);
  const [contextBusy, setContextBusy] = useState(false);
  const [contextNotice, setContextNotice] = useState("");
  const [analysis, setAnalysis] = useState<Analysis | null>(null);
  const [resultSections, setResultSections] = useState<Record<string, boolean>>({});
  useEffect(() => { setResultSections({}); }, [analysis?.job_id]);
  const [generationPlan, setGenerationPlan] = useState<GenerationPlan | null>(null);
  const [applicationMap, setApplicationMap] = useState<ApplicationMap | null>(null);
  const [contextSources, setContextSources] = useState<ScopeSource[]>([]);
  const [duplicateAnalysis, setDuplicateAnalysis] = useState<DuplicateResponse | null>(null);
  const [workflowBusy, setWorkflowBusy] = useState(false);
  const [planEditOpen, setPlanEditOpen] = useState(false);
  const [planDraft, setPlanDraft] = useState<GenerationPlan | null>(null);
  const [report, setReport] = useState<AuditReport | null>(null);
  const [businessDraft, setBusinessDraft] = useState<{ jobId: string; findingId: string; expected: string; visibleText: string } | null>(null);
  const [businessBusy, setBusinessBusy] = useState(false);
  const [execution, setExecution] = useState<Execution | null>(null);
  const [executionHistory, setExecutionHistory] = useState<ExecutionRecord[]>([]);
  const [discovery, setDiscovery] = useState<Discovery | null>(null);
  const [automation, setAutomation] = useState<AutomationBundle | null>(null);
  const [suite, setSuite] = useState<SuiteResult | null>(null);
  const [suiteDefects, setSuiteDefects] = useState<Defect[]>([]);
  const [defectTarget, setDefectTarget] = useState<SuiteTestResult | null>(null);
  const [defectError, setDefectError] = useState("");
  const [defectBusy, setDefectBusy] = useState(false);
  const [setup, setSetup] = useState<SetupProfile | null>(null);
  const [setupDraft, setSetupDraft] = useState<SetupProfile>(emptySetup());
  const [runInstructions, setRunInstructions] = useState(DEFAULT_RUN_INSTRUCTIONS);
  const instructionsJobId = useRef<string | null>(null);
  const activeProjectId = useRef(selectedProjectId);
  const [saveInitialInputsForReuse, setSaveInitialInputsForReuse] = useState(true);
  const [reuseExistingTestData, setReuseExistingTestData] = useState(true);
  const [inputDrafts, setInputDrafts] = useState<Record<string, InputDraft>>({});
  const [setupOpen, setSetupOpen] = useState(false);
  const [scopeExpanded, setScopeExpanded] = useState(true);
  // Keep the first checkpoint focused on the concrete live gate (normally
  // sign-in). Plan-level UAT/SIT references remain available behind an
  // explicit disclosure once the autonomous first pass has mapped the target.
  const [showAdvancedSetup, setShowAdvancedSetup] = useState(false);
  const [focusedCheckpointKey, setFocusedCheckpointKey] = useState<string | null>(null);
  const [checkpointStep, setCheckpointStep] = useState(0);
  const [setupBusy, setSetupBusy] = useState(false);
  const [resumeBusy, setResumeBusy] = useState(false);
  const executionProviders = useQuery({
    queryKey: ["autopilot-providers"],
    queryFn: () => apiClient.get<ProviderStatus>("/autopilot/providers").then((response) => response.data),
  });
  const [reportTabs, setReportTabs] = useState<ReportTab[]>([]);
  const [reportTabsLoading, setReportTabsLoading] = useState(false);
  const [activeReportTabKey, setActiveReportTabKey] = useState("");
  const [duplicatePrompt, setDuplicatePrompt] = useState<{ message: string; existingJobId: string; createdAt: string } | null>(null);
  const [deleteReportOpen, setDeleteReportOpen] = useState(false);
  const [deleteReportBusy, setDeleteReportBusy] = useState(false);
  const [androidProvider, setAndroidProvider] = useState<AndroidProvider | "">("");
  const [pairedDeviceValue, setPairedDeviceValue] = useState("");
  const [cloudDevices, setCloudDevices] = useState(DEFAULT_CLOUD_DEVICES);
  const localRunners = useQuery({
    queryKey: ["paired-runners", selectedProjectId],
    queryFn: () => localRunnersApi.list(selectedProjectId!).then((response) => response.data),
    enabled: Boolean(selectedProjectId),
    refetchInterval: androidProvider === "local_runner" ? 15000 : false,
  });
  const [busy, setBusy] = useState(false);
  const [analysisProgress, setAnalysisProgress] = useState(0);
  const [analysisStage, setAnalysisStage] = useState("");
  const [artifactAvailable, setArtifactAvailable] = useState(true);
  const [smokeBusy, setSmokeBusy] = useState(false);
  const [discoveryBusy, setDiscoveryBusy] = useState(false);
  const [discoveryError, setDiscoveryError] = useState("");
  const [suiteSubmitting, setSuiteBusy] = useState(false);
  const [suiteRequest, setSuiteRequest] = useState<{ jobId: string; runId: string } | null>(null);
  const [suiteProgress, setSuiteProgress] = useState<(SuiteRunStatus & { jobId: string }) | null>(null);
  const suiteBusy = suiteSubmitting || Boolean(suiteProgress && suiteProgress.jobId === analysis?.job_id);
  const [runSafeSmokeOnly, setRunSafeSmokeOnly] = useState(false);
  const runMode: RunMode = runSafeSmokeOnly ? "safe_smoke" : "functional";
  const [error, setError] = useState("");
  const [testBucketFilter, setTestBucketFilter] = useState<TestBucketFilter>("all");
  const [suiteOutcomeFilter, setSuiteOutcomeFilter] = useState<"all" | "passed" | "failed" | "incomplete">("all");
  const [journeyFilter, setJourneyFilter] = useState("all");

  useEffect(() => {
    // Keep first-time setup discoverable, but collapse it once a run is loaded
    // so returning users land on the evidence overview instead of a long form.
    setScopeExpanded(!analysis?.job_id);
  }, [analysis?.job_id]);

  useEffect(() => {
    if (!setup || setup.job_id !== analysis?.job_id) return;
    setRunSafeSmokeOnly(setup.preferred_execution_mode === "safe_smoke");
    setReuseExistingTestData(setup.reuse_existing_test_data);
  }, [analysis?.job_id, setup?.job_id, setup?.preferred_execution_mode, setup?.reuse_existing_test_data]);

  const clearRunState = useCallback((options: { clearSurface?: boolean } = {}) => {
    // A refresh or project/surface change must not keep rendering an analysis
    // that belongs to an earlier job. Clear every derived result together so
    // a partial network response cannot leave a mixed old/new dashboard.
    setAnalysis(null);
    setGenerationPlan(null);
    setApplicationMap(null);
    setContextSources([]);
    setDuplicateAnalysis(null);
    setPlanEditOpen(false);
    setPlanDraft(null);
    setReport(null);
    setExecution(null);
    setExecutionHistory([]);
    setDiscovery(null);
    setDiscoveryError("");
    setAutomation(null);
    setSuite(null);
    setSuiteDefects([]);
    setDefectTarget(null);
    setDefectError("");
    setSetup(null);
    setSetupDraft(emptySetup());
    setShowAdvancedSetup(false);
    setInputDrafts({});
    setCheckpointStep(0);
    setArtifactAvailable(true);
    setAnalysisProgress(0);
    setAnalysisStage("");
    setTestBucketFilter("all");
    setSuiteOutcomeFilter("all");
    setJourneyFilter("all");
    setContextNotice("");
    setContextScope(null);
    setError("");
    if (options.clearSurface) {
      setReportTabs([]);
      setActiveReportTabKey("");
    }
  }, []);

  const selectedProfile = useMemo(
    () => profiles.find((profile) => profile.id === profileId) ?? DEFAULT_PROFILE_OPTIONS[0],
    [profileId, profiles],
  );
  const mobileAssets = useRepositoryAssets({
    projectId: selectedProjectId,
    extensions: ["apk", "ipa"],
    excludeCategories: ["autopilot_evidence", "execution_evidence"],
    excludeSourceModules: ["autopilot_evidence", "execution_report"],
    cacheKey: "autopilot-mobile-assets",
  });
  const storedApks = mobileAssets.assets;
  const repositoryLoading = mobileAssets.isLoading || mobileAssets.isFetching;

  const refreshProfiles = useCallback(async () => {
    try {
      const response = await apiClient.get<ProfileOption[]>("/autopilot/profiles", { timeout: 15000 });
      if (response.data.length > 0) setProfiles(response.data);
    } catch {
      // The local catalog is intentionally kept as a safe fallback for older
      // deployments while the backend rolls forward.
    }
  }, []);

  const refreshReportTabs = useCallback(async (projectId: string) => {
    if (!projectId) { setReportTabs([]); setActiveReportTabKey(""); return false; }
    setReportTabsLoading(true);
    // Do not leave tabs from the previous project/surface visible while the
    // replacement list is in flight. A failed request therefore cannot make
    // stale reports look current after a browser refresh.
    setReportTabs([]);
    setActiveReportTabKey("");
    try {
      let response;
      try {
        response = await apiClient.get<ReportTab[]>("/autopilot/report-tabs", { timeout: 15000 });
      } catch (error) {
        // Keep compatibility with deployments that have not rolled out the
        // report-tab alias yet; the response shape remains compatible.
        if ((error as { response?: { status?: number } })?.response?.status !== 404) throw error;
        response = await apiClient.get<ReportTab[]>("/autopilot/surfaces", { timeout: 15000 });
      }
      setReportTabs(response.data);
      const keys = response.data.map(reportTabKey);
      setActiveReportTabKey((current) => current && keys.includes(current) ? current : (keys[0] || ""));
      return true;
    } catch {
      setReportTabs([]);
      setActiveReportTabKey("");
      return false;
    } finally { setReportTabsLoading(false); }
  }, []);

  const refreshAutomation = useCallback(async (jobId: string) => {
    try { setAutomation((await apiClient.get<AutomationBundle>(`/autopilot/${jobId}/automation`, { timeout: 15000 })).data); }
    catch { setAutomation(null); }
  }, []);

  const refreshReport = useCallback(async (jobId: string) => {
    if (!jobId) { setReport(null); return; }
    try {
      setReport((await apiClient.get<AuditReport>(`/autopilot/${jobId}/report`, { timeout: 20000 })).data);
    } catch {
      // A report is derived data; keep the analysis visible if an older
      // deployment cannot serve the new endpoint yet.
      setReport(null);
    }
  }, []);

  const refreshSuiteDefects = useCallback(async (jobId: string) => {
    if (!jobId) { setSuiteDefects([]); return; }
    try {
      setSuiteDefects((await autopilotDefectsApi.list(jobId)).data);
    } catch {
      // Older deployments do not have the defect skeleton yet. Keep the
      // execution result visible and let the logging action surface a clear
      // error when the user tries to save a defect.
      setSuiteDefects([]);
    }
  }, []);

  const refreshExecutionHistory = useCallback(async (jobId: string) => {
    if (!jobId) { setExecutionHistory([]); return; }
    try {
      const response = await apiClient.get<ExecutionRecord[]>(`/autopilot/${jobId}/executions`, { timeout: 15000 });
      setExecutionHistory(response.data);
      if (response.data.length > 0) setExecution(response.data[0]);
    } catch {
      // Keep the current result visible when an older deployment or transient
      // database outage cannot serve the history endpoint.
      setExecutionHistory([]);
    }
  }, []);

  const refreshWorkflow = useCallback(async (jobId: string) => {
    if (!jobId) {
      setGenerationPlan(null);
      setApplicationMap(null);
      setContextSources([]);
      setDuplicateAnalysis(null);
      return;
    }
    const results = await Promise.allSettled([
      apiClient.get<GenerationPlan>(`/autopilot/${jobId}/plan`, { timeout: 15000 }),
      apiClient.get<ApplicationMap>(`/autopilot/${jobId}/application-map`, { timeout: 15000 }),
      apiClient.get<ScopeSource[]>(`/autopilot/${jobId}/context-sources`, { timeout: 15000 }),
      apiClient.get<DuplicateResponse>(`/autopilot/${jobId}/duplicates`, { timeout: 20000 }),
    ]);
    const [planResult, mapResult, sourcesResult, duplicatesResult] = results;
    if (planResult.status === "fulfilled") setGenerationPlan(planResult.value.data);
    else if (!analysis?.generation_plan) setGenerationPlan(null);
    if (mapResult.status === "fulfilled") setApplicationMap(mapResult.value.data);
    else if (!analysis?.application_map) setApplicationMap(null);
    if (sourcesResult.status === "fulfilled") setContextSources(sourcesResult.value.data);
    else if (!analysis?.scope?.sources?.length) setContextSources([]);
    if (duplicatesResult.status === "fulfilled") setDuplicateAnalysis(duplicatesResult.value.data);
    else setDuplicateAnalysis(null);
  }, [analysis?.application_map, analysis?.generation_plan, analysis?.scope?.sources?.length]);

  useEffect(() => {
    void refreshProfiles();
  }, [refreshProfiles]);
  useEffect(() => {
    setActiveReportTabKey("");
    void refreshReportTabs(selectedProjectId);
  }, [refreshReportTabs, selectedProjectId]);
  useEffect(() => {
    clearRunState({ clearSurface: true });
    activeProjectId.current = selectedProjectId;
    instructionsJobId.current = null;
    setRunInstructions(DEFAULT_RUN_INSTRUCTIONS);
    setFile(null);
    setTargetUrl("");
    setTargetKind("android");
    setProfileId(DEFAULT_PROFILE_ID);
    setContext(DEFAULT_AUTOPILOT_CONTEXT);
    setContextSource("default");
    setPairedDeviceValue("");
    setSelectedUploadId("");
    setSelectedDocumentAssetIds([]);
    setDocumentAnalysisRunId("");
  }, [clearRunState, selectedProjectId]);

  useEffect(() => {
    const runId = searchParams.get("document_run") || "";
    if (!selectedProjectId || !runId) return;
    let active = true;
    const attachBaseline = async () => {
      try {
        const response = await documentIntelligenceApi.context(runId);
        const baseline: DocumentContext = response.data;
        if (!active || baseline.project_id !== selectedProjectId) return;
        setDocumentAnalysisRunId(baseline.run_id);
        setSelectedDocumentAssetIds(baseline.asset_ids);
        // Keep the editable brief compact. The full, bounded baseline is
        // rebuilt server-side from document_analysis_run_id when analysis
        // starts, so shortening the preview never drops evidence.
        const contextPreview = baseline.context.length > 8000
          ? `${baseline.context.slice(0, 7999).trimEnd()}…`
          : baseline.context;
        setContext(contextPreview);
        const profileMap: Record<string, string> = {
          banking: "uae_fintech",
          retail: "ecommerce_marketplace",
          saas: "custom",
          government: "custom",
          general: "general_mobile",
        };
        setProfileId(profileMap[baseline.profile] || profileIdFromContext(baseline.context, profiles));
        setContextSource("custom");
        setContextNotice("Document Intelligence baseline attached. It will scope analysis and remain linked to the resulting evidence.");
      } catch (err) {
        if (active) setError(readableError(err, "Unable to attach the Document Intelligence baseline"));
      }
    };
    void attachBaseline();
    return () => { active = false; };
  }, [profiles, searchParams, selectedProjectId]);

  const applyJob = useCallback((job: AnalysisJob) => {
    if (activeProjectId.current !== selectedProjectId) return;
    setAnalysisProgress(job.progress); setAnalysisStage(job.stage);
    if (instructionsJobId.current !== job.job_id) {
      instructionsJobId.current = job.job_id;
      // The job exposes only planning text; the submitted values stay in Test Data.
      setRunInstructions(job.saved_run_instructions ?? DEFAULT_RUN_INSTRUCTIONS);
    }
    if (job.target_kind) setTargetKind(job.target_kind);
    if (job.target_url !== undefined) setTargetUrl(job.target_url || "");
    if (job.profile_id) setProfileId(job.profile_id);
    if (job.report_tab_key) setActiveReportTabKey(job.report_tab_key);
    else if (job.surface_key) setActiveReportTabKey(`${job.surface_key}:${job.surface_version || 1}:${job.job_id}`);
    if (job.repository_asset_id) setSelectedUploadId(job.repository_asset_id);
    if (job.context !== undefined) {
      const editableContext = job.profile_context ?? contextForEditor(job.context);
      const contextPreview = editableContext.length > 8000
        ? `${editableContext.slice(0, 7999).trimEnd()}…`
        : editableContext;
      const profile = profiles.find((item) => item.id === job.profile_id) ?? DEFAULT_PROFILE_OPTIONS[0];
      setContext(contextPreview || contextForTarget(profile, job.target_kind ?? "android", job.filename, job.target_url));
      if (!job.profile_id) setProfileId(profileIdFromContext(contextPreview, profiles));
      setContextSource(contextPreview ? "custom" : "default");
    }
    if (job.document_asset_ids) setSelectedDocumentAssetIds(job.document_asset_ids);
    else if (job.analysis?.document_asset_ids) setSelectedDocumentAssetIds(job.analysis.document_asset_ids);
    if (job.document_analysis_run_id) setDocumentAnalysisRunId(job.document_analysis_run_id);
    else if (job.analysis?.document_analysis_run_id) setDocumentAnalysisRunId(job.analysis.document_analysis_run_id);
    setGenerationPlan(job.generation_plan || job.analysis?.generation_plan || null);
    setApplicationMap(job.application_map || job.analysis?.application_map || null);
    if (job.analysis?.scope?.sources) setContextSources(job.analysis.scope.sources);
    setArtifactAvailable(job.artifact_available !== false);
    if (job.status === "failed") {
      // A failed/latest job has no valid report. Remove any prior completed
      // result before surfacing its actionable error so a refresh cannot make
      // old evidence appear to belong to this failure.
      setAnalysis(null);
      setReport(null);
      setExecution(null);
      setExecutionHistory([]);
      setDiscovery(null);
      setAutomation(null);
      setSuite(null);
      setSetup(null);
      setSetupDraft(emptySetup(job.job_id));
      setInputDrafts({});
      setSetupOpen(false);
      if (job.error) setError(job.error);
      return;
    }
    if (["analyzed", "waiting_for_input", "superseded"].includes(job.status) && job.analysis) {
      setAnalysis(job.analysis);
      // The job-status response already carries the checkpoint requests. Seed
      // the editable setup state immediately so a slow setup request cannot
      // leave the user looking at an empty checkpoint panel.
      if (job.status === "waiting_for_input") {
        const jobRequests = job.input_requests || [];
        const requests = concreteCheckpointRequests(jobRequests.length > 0 ? jobRequests : job.analysis.input_requests);
        if (requests.length > 0) {
          const checkpointSetup = {
            ...emptySetup(job.job_id),
            checkpoint_stage: job.checkpoint_stage || "input_collection",
            checkpoint_message: job.checkpoint_message || "Analysis paused safely. Review the required inputs before continuing.",
            input_requests: requests,
          };
          setSetup((current) => current?.job_id === job.job_id && current.input_requests.length > 0 ? current : checkpointSetup);
          setSetupDraft((current) => current.job_id === job.job_id && current.input_requests.length > 0 ? current : checkpointSetup);
          // A rerun can arrive while the previous report's draft values are
          // still in memory. Replace them for this job instead of letting old
          // keys suppress or contaminate the new checkpoint form.
          setInputDrafts(buildInputDrafts(checkpointSetup));
        }
      }
       void refreshExecutionHistory(job.analysis.job_id);
       void refreshReport(job.analysis.job_id);
    }
  }, [profiles, refreshExecutionHistory, refreshReport, selectedProjectId]);
  const pollAnalysis = useCallback(async (jobId: string) => {
    const deadline = Date.now() + 20 * 60 * 1000;
    let transientFailures = 0;
    while (Date.now() < deadline) {
      await new Promise((resolve) => window.setTimeout(resolve, 2000));
      try {
        const job = (await apiClient.get<AnalysisJob>(`/autopilot/jobs/${jobId}`, { timeout: 15000 })).data;
        transientFailures = 0;
        // Clear a temporary connection notice as soon as the saved job is
        // reachable again. A failed job still sets its own actionable error.
        setError("");
        applyJob(job);
        if (job.status === "failed") throw new TerminalAutopilotJobError(job.error || "Autopilot analysis failed");
        if (["analyzed", "waiting_for_input", "superseded"].includes(job.status) && job.analysis) return job;
      } catch (err) {
        if (err instanceof TerminalAutopilotJobError) throw err;
        const status = (err as { response?: { status?: number } })?.response?.status;
        const retryable = !status || status === 408 || status === 425 || status === 429 || status >= 500;
        if (!retryable) throw err;
        transientFailures += 1;
        // Render instance replacement, cold starts and short network blips
        // must not discard a job that is persisted in the database.
        setError(`Temporary connection interruption while checking analysis status. Retrying (${transientFailures})…`);
        await new Promise((resolve) => window.setTimeout(resolve, Math.min(10000, 2000 + transientFailures * 1000)));
      }
    }
    throw new Error("Analysis is still running after 20 minutes. The job is saved; retry status shortly.");
  }, [applyJob]);

  useEffect(() => {
    let active = true;
    const restore = async () => {
      if (!selectedProjectId) return;
      // Start every restore from an empty derived state. If the latest-job
      // request returns null (or Neon is temporarily unavailable), the user
      // sees a clean pending view instead of the previous job's report.
      clearRunState({ clearSurface: true });
      try {
        await refreshReportTabs(selectedProjectId);
        const job = (await apiClient.get<AnalysisJob | null>("/autopilot/jobs/latest", { timeout: 15000 })).data;
        if (!active) return;
        if (!job) {
          setBusy(false);
          return;
        }
        applyJob(job);
        if (job.status === "uploaded" || job.status === "analyzing") {
          setBusy(true);
          await pollAnalysis(job.job_id);
          if (active) setBusy(false);
        }
      } catch (err) {
        if (active) {
          clearRunState({ clearSurface: true });
          setBusy(false);
          setError(readableError(err, "Unable to restore the latest Autopilot analysis"));
        }
      }
    };
    void restore();
    return () => { active = false; };
  }, [selectedProjectId, applyJob, clearRunState, pollAnalysis, refreshReportTabs]);

  useEffect(() => {
    let active = true;
    if (!analysis?.job_id) { setDiscovery(null); setAutomation(null); setSuite(null); setSetup(null); setReport(null); return; }
    Promise.allSettled([
      apiClient.get<Discovery | null>(`/autopilot/${analysis.job_id}/discovery`, { timeout: 15000 }),
      apiClient.get<AutomationBundle>(`/autopilot/${analysis.job_id}/automation`, { timeout: 15000 }),
      apiClient.get<SuiteResult | null>(`/autopilot/${analysis.job_id}/suite`, { timeout: 15000 }),
      apiClient.get<SetupProfile>("/autopilot/" + analysis.job_id + "/setup", { timeout: 15000 }),
      apiClient.get<AuditReport>(`/autopilot/${analysis.job_id}/report`, { timeout: 20000 }),
    ]).then(([discoveryResult, automationResult, suiteResult, setupResult, reportResult]) => {
      if (!active) return;
      const savedDiscovery = discoveryResult.status === "fulfilled" ? discoveryResult.value.data : null;
      setDiscovery(savedDiscovery);
      if (savedDiscovery?.provider === "local_runner" && savedDiscovery.local_runner_id) {
        setAndroidProvider("local_runner");
        setPairedDeviceValue(`${savedDiscovery.local_runner_id}/${savedDiscovery.device_name}`);
      } else if (savedDiscovery?.provider === "browserstack" && savedDiscovery.target_kind !== "ios") {
        setAndroidProvider("browserstack");
      }
      setAutomation(automationResult.status === "fulfilled" ? automationResult.value.data : null);
      setSuite(suiteResult.status === "fulfilled" ? suiteResult.value.data : null);
      const resolvedSetup = setupResult.status === "fulfilled"
        ? setupResult.value.data
        : {
            ...emptySetup(analysis.job_id),
            checkpoint_stage: analysis.checkpoint_stage || "input_collection",
            checkpoint_message: "Analysis paused safely. Review the required inputs before continuing.",
            input_requests: analysis.input_requests || [],
          };
      // Older jobs and a briefly unavailable setup read can return a valid
      // profile shell without copying the request list from the job manifest.
      // Keep the job's pending requests as a safe fallback so the banner and
      // dialog never disappear while the durable setup is being rehydrated.
      const analysisRequests = concreteCheckpointRequests(analysis.input_requests);
      const resolvedWithFallback = resolvedSetup.input_requests.length > 0 || (resolvedSetup.runtime_input_requests || []).length > 0 || analysisRequests.length === 0
        ? resolvedSetup
        : { ...resolvedSetup, input_requests: analysisRequests, missing_fields: analysisRequests.map((item) => item.label) };
      setSetup(resolvedWithFallback);
      // setupDraft drives both the banner and the dialog. Keep it in sync with
      // the durable setup response instead of leaving the initial empty form in
      // place (which previously hid all required inputs).
      setSetupDraft(resolvedWithFallback);
      setInputDrafts(buildInputDrafts(resolvedWithFallback));
      const pending = [...(resolvedWithFallback.input_requests || []), ...(resolvedWithFallback.runtime_input_requests || [])]
        .filter(isBlockingCheckpoint);
      // A checkpoint can be returned as a terminal/analyzed job after a
      // restart or an older deployment has normalized its stage. The pending
      // request itself is the source of truth, so do not hide the dialog just
      // because the stage label was not persisted on that response.
      if (pending.length > 0) {
        const firstPending = [...(resolvedWithFallback.input_requests || []), ...(resolvedWithFallback.runtime_input_requests || [])].findIndex(isBlockingCheckpoint);
        setCheckpointStep(firstPending >= 0 ? firstPending : 0);
      }
      setReport(reportResult.status === "fulfilled" ? reportResult.value.data : null);
      void refreshSuiteDefects(analysis.job_id);
    });
    return () => { active = false; };
  }, [analysis?.job_id, analysis?.checkpoint_stage, analysis?.input_requests, refreshSuiteDefects]);

  useEffect(() => {
    if (!analysis?.job_id) {
      setGenerationPlan(null);
      setApplicationMap(null);
      setContextSources([]);
      setDuplicateAnalysis(null);
      return;
    }
    void refreshWorkflow(analysis.job_id);
  }, [analysis?.job_id, refreshWorkflow]);

  useEffect(() => {
    const jobId = analysis?.job_id;
    if (!jobId) return;
    let watching = true;
    let timer: number | undefined;
    let observedActive = suiteRequest?.jobId === jobId;
    let lastCompleted = 0;
    let connectionFailures = 0;
    const check = async () => {
      try {
        const { data: run } = await apiClient.get<SuiteRunStatus | null>(`/autopilot/${jobId}/suite/run`, { timeout: 15000 });
        if (!watching) return;
        connectionFailures = 0;
        if (run?.status === "queued" || run?.status === "running") {
          observedActive = true;
          setSuiteProgress({ ...run, jobId });
          if (run.completed_cases > lastCompleted) {
            const { data } = await apiClient.get<SuiteResult | null>(`/autopilot/${jobId}/suite`, { timeout: 15000 });
            if (!watching) return;
            setSuite(data);
            lastCompleted = run.completed_cases;
          }
          timer = window.setTimeout(check, 8000);
        } else if (observedActive) {
          const [result, job] = await Promise.allSettled([
            apiClient.get<SuiteResult | null>(`/autopilot/${jobId}/suite`, { timeout: 15000 }),
            apiClient.get<AnalysisJob>(`/autopilot/jobs/${jobId}`, { timeout: 15000 }),
          ]);
          if (!watching) return;
          if (result.status !== "fulfilled") throw result.reason;
          setSuiteProgress(null);
          setSuiteRequest((current) => current?.jobId === jobId ? null : current);
          setSuite(result.value.data);
          if (job.status === "fulfilled") applyJob(job.value.data);
          if (run?.error) setError(run.error);
          await Promise.all([refreshSuiteDefects(jobId), refreshReport(jobId), refreshWorkflow(jobId)]);
        }
      } catch {
        if (watching && observedActive) {
          connectionFailures += 1;
          timer = window.setTimeout(check, Math.min(30000, 5000 * connectionFailures));
        }
      }
    };
    void check();
    return () => { watching = false; window.clearTimeout(timer); };
  }, [analysis?.job_id, suiteRequest, applyJob, refreshSuiteDefects, refreshReport, refreshWorkflow]);

  const stats = useMemo(() => analysis ? {
    tests: analysis.tests.length,
    journeys: new Set(analysis.tests.map((test) => test.journey?.trim()).filter(Boolean)).size,
    autonomous: analysis.tests.filter((test) => test.autonomous).length,
    critical: analysis.tests.filter((test) => ["critical", "high"].includes(test.priority)).length,
    buckets: new Set(analysis.tests.map((test) => normalizedBucket(test))).size,
  } : null, [analysis]);
  const bucketCounts = useMemo(() => {
    const counts: Partial<Record<TestBucket, number>> = {};
    for (const test of analysis?.tests ?? []) {
      const bucket = normalizedBucket(test);
      counts[bucket] = (counts[bucket] || 0) + 1;
    }
    return counts;
  }, [analysis]);
  const suiteOutcomeByTestId = useMemo(
    () => new Map((suite?.tests || []).map((test) => [test.test_id, test])),
    [suite],
  );
  const testPlanSummary = useMemo(() => {
    const counts = bucketCounts;
    const sum = (buckets: TestBucket[]) => buckets.reduce((total, bucket) => total + (counts[bucket] || 0), 0);
    return [
      { label: "Functional journeys", value: sum(COVERAGE_BUCKET_GROUPS.functional_all), detail: "Core flows and positive/negative paths", filter: "functional_all" as const },
      { label: "UAT / SIT", value: sum(COVERAGE_BUCKET_GROUPS.uat_sit), detail: "Business acceptance and service boundaries", filter: "uat_sit" as const },
      { label: "UI & accessibility", value: sum(COVERAGE_BUCKET_GROUPS.ui_accessibility), detail: "Visual, interaction and inclusive behavior", filter: "ui_accessibility" as const },
      { label: "Runtime & guardrails", value: sum(COVERAGE_BUCKET_GROUPS.runtime_guardrails), detail: "Platform, resilience, security and regression checks", filter: "runtime_guardrails" as const },
    ];
  }, [bucketCounts]);
  const visibleTests = useMemo(
    () => analysis?.tests.filter((test) => {
      const bucket = normalizedBucket(test);
      const groupedBuckets = testBucketFilter !== "all" && testBucketFilter in COVERAGE_BUCKET_GROUPS
        ? COVERAGE_BUCKET_GROUPS[testBucketFilter as keyof typeof COVERAGE_BUCKET_GROUPS]
        : null;
      const matchesBucket = testBucketFilter === "all" || (groupedBuckets ? groupedBuckets.includes(bucket) : bucket === testBucketFilter);
      if (!matchesBucket || suiteOutcomeFilter === "all" || !suite) return matchesBucket;
      const result = suiteOutcomeByTestId.get(test.id);
      if (suiteOutcomeFilter === "passed" || suiteOutcomeFilter === "failed") return result?.status === suiteOutcomeFilter;
      return result?.status !== "passed" && result?.status !== "failed";
    }) ?? [],
    [analysis, suite, suiteOutcomeByTestId, suiteOutcomeFilter, testBucketFilter],
  );
  const journeyOptions = useMemo(
    () => Array.from(new Set(visibleTests.map((test) => test.journey || "General coverage"))).sort((left, right) => left.localeCompare(right)),
    [visibleTests],
  );
  const journeyGroups = useMemo(() => {
    const groups = new Map<string, TestCase[]>();
    for (const test of visibleTests) {
      const journey = test.journey || "General coverage";
      if (journeyFilter !== "all" && journey !== journeyFilter) continue;
      const current = groups.get(journey) || [];
      current.push(test);
      groups.set(journey, current);
    }
    return Array.from(groups.entries());
  }, [visibleTests, journeyFilter]);
  const selectedStoredApk = useMemo(() => storedApks.find((asset) => asset.id === selectedUploadId) ?? null, [storedApks, selectedUploadId]);
  const selectedApplicationName = selectedStoredApk?.filename?.replace(/\.(apk|ipa)$/i, "")
    || file?.name?.replace(/\.(apk|ipa)$/i, "")
    || analysis?.app_name
    || null;
  const discoveredRows = useMemo(() => discovery?.screens.flatMap((screen) => screen.controls.map((control) => ({ screen, control }))) ?? [], [discovery]);

  const resetResult = () => { clearRunState(); setSetupOpen(false); };
  const resetRunInstructions = () => {
    instructionsJobId.current = null;
    setRunInstructions(DEFAULT_RUN_INSTRUCTIONS);
  };
  const onFile = (event: ChangeEvent<HTMLInputElement>) => {
    const selected = event.target.files?.[0] ?? null;
    setFile(selected);
    if (selected) {
      if (instructionsJobId.current) resetRunInstructions();
      setSelectedUploadId("");
      const nextTarget = /\.ipa$/i.test(selected.name) ? "ios" : "android";
      setTargetKind(nextTarget);
      setTargetUrl("");
      // A newly selected build defines a new analysis surface. Rebuild the
      // brief immediately so an older job's application name/platform cannot
      // leak into the next run; the user can still edit it afterwards.
      setContext(contextForTarget(selectedProfile, nextTarget, selected.name.replace(/\.(apk|ipa)$/i, "")));
      setContextSource("default");
    }
    resetResult();
  };
  const selectProfile = (nextProfileId: string) => {
    const nextProfile = profiles.find((profile) => profile.id === nextProfileId) ?? DEFAULT_PROFILE_OPTIONS[0];
    // A report is evidence for the context used by its job. Clear an older
    // result when the governing profile changes so it cannot be mistaken for
    // an assessment of the newly selected scope.
    resetResult();
    setProfileId(nextProfile.id);
    setContext(contextForTarget(nextProfile, targetKind, selectedApplicationName, targetUrl));
    setContextSource("default");
    setContextNotice(`${nextProfile.name} brief applied. You can edit it before starting the run.`);
    setError("");
  };
  const resetToDefaultBrief = () => {
    setRunInstructions(DEFAULT_RUN_INSTRUCTIONS);
    setContext(contextForTarget(selectedProfile, targetKind, selectedApplicationName, targetUrl));
    setContextSource("default");
    setContextNotice("");
    setContextScope(null);
  };
  const generateContext = async (mode: "generate" | "improve") => {
    setContextBusy(true); setContextNotice(""); setError("");
    try {
      const response = await apiClient.post<ContextResponse>("/autopilot/context/generate", {
        mode,
        profile_id: profileId,
        current_context: context,
        application_name: selectedApplicationName,
        package_name: analysis?.package_name || null,
        platform: targetKind === "web" ? "Web" : targetKind === "ios" ? "iOS" : "Android",
        target_url: targetKind === "web" ? targetUrl.trim() || null : null,
        build_name: selectedStoredApk?.filename || file?.name || null,
        observed_metadata: {
          ...(selectedStoredApk ? {
            filename: selectedStoredApk.filename,
            size_bytes: selectedStoredApk.size_bytes,
            sha256: selectedStoredApk.sha256,
            extension: selectedStoredApk.extension,
          } : {}),
          ...(analysis ? {
            observed_app_name: analysis.app_name,
            observed_package_name: analysis.package_name,
            observed_summary: analysis.app_summary,
            permissions: analysis.permissions.slice(0, 80),
            activities: analysis.activities.slice(0, 80),
            critical_journeys: analysis.critical_journeys.slice(0, 20),
          } : {}),
        },
        focus: `${selectedProfile.name} release readiness, functional QA and evidence-led reporting`,
        use_internet: true,
        document_asset_ids: selectedDocumentAssetIds,
        document_analysis_run_id: documentAnalysisRunId || undefined,
      }, { timeout: 90000 });
      resetResult();
      setContext(response.data.context);
      setProfileId(response.data.profile_id || profileId);
      setContextSource(response.data.source);
      setContextScope(response.data.scope || null);
      const referenceNotice = response.data.research_sources?.length
        ? ` ${response.data.research_sources.length} public reference signal${response.data.research_sources.length === 1 ? "" : "s"} added as hypotheses.`
        : "";
      setContextNotice(response.data.warning || ((response.data.source === "ai" ? "AI-generated context applied. Review it before analysis." : "Safe fallback context applied.") + referenceNotice));
    } catch (err) {
      setError(readableError(err, "Context generation failed"));
    } finally { setContextBusy(false); }
  };
  const analyze = async (surfaceAction: "ask" | "new" | "override" = "ask") => {
    const isWebsite = targetKind === "web";
    if ((!isWebsite && !file && !selectedUploadId) || (isWebsite && !targetUrl.trim()) || !selectedProjectId) {
      setError(isWebsite ? "Enter a website URL before starting Autopilot." : "Select a project and APK/IPA before starting Autopilot.");
      return;
    }
    const selectedTarget = executionPayload(targetKind, isWebsite ? targetUrl.trim() : null);
    const targetIssue = analysisTargetIssue(selectedTarget);
    if (!selectedTarget || targetIssue) {
      setError(targetIssue || "Choose an execution provider.");
      return;
    }
    const instructions = runInstructions.trim();
    // Do not carry the previous completed progress into a new run. The old
    // value made a fresh analysis render as “complete · 100%” while the
    // background job was still being queued/read.
    setAnalysisProgress(3); setAnalysisStage("queued");
    setBusy(true); setError(""); setContextNotice(""); setSetupOpen(false); setExecution(null); setExecutionHistory([]); setDiscovery(null); setAutomation(null); setSuite(null); setReport(null);
    const stopKeepalive = startAutopilotKeepalive();
    try {
      let response;
      if (selectedUploadId && !isWebsite) {
        response = await apiClient.post<AnalysisJob>("/autopilot/analyze-existing", {
          upload_id: selectedUploadId, context, profile_id: profileId, surface_action: surfaceAction,
          document_asset_ids: selectedDocumentAssetIds, document_analysis_run_id: documentAnalysisRunId || undefined,
          run_instructions: instructions, save_initial_inputs_for_reuse: saveInitialInputsForReuse,
          reuse_existing_test_data: reuseExistingTestData,
          execution_mode: runMode,
        }, { timeout: 300000 });
      } else {
        const form = new FormData();
        if (isWebsite) form.append("target_url", targetUrl.trim());
        else form.append("file", file as File);
        form.append("context", context); form.append("profile_id", profileId);
        form.append("surface_action", surfaceAction);
        form.append("document_asset_ids", JSON.stringify(selectedDocumentAssetIds));
        form.append("run_instructions", instructions || "\n");
        form.append("save_initial_inputs_for_reuse", String(saveInitialInputsForReuse));
        form.append("reuse_existing_test_data", String(reuseExistingTestData));
        form.append("execution_mode", runMode);
        if (documentAnalysisRunId) form.append("document_analysis_run_id", documentAnalysisRunId);
        response = await apiClient.post<AnalysisJob>("/autopilot/analyze", form, { headers: { "Content-Type": "multipart/form-data" }, timeout: 300000 });
        if (!isWebsite) {
          // Repository refresh is convenience metadata; a successful analysis
          // must remain usable if the list endpoint has a transient failure.
          try { await mobileAssets.refetch(); } catch { /* keep the analysis result */ }
        }
      }
      applyJob(response.data);
      const completed = await pollAnalysis(response.data.job_id);
      await Promise.all([
        continueFirstPass(completed, selectedTarget),
        refreshReportTabs(selectedProjectId),
        refreshAutomation(response.data.job_id),
        refreshReport(response.data.job_id),
        refreshWorkflow(response.data.job_id),
      ]);
    } catch (err) {
      const duplicate = duplicateReportTabDetails(err);
      if (duplicate && surfaceAction === "ask") {
        setDuplicatePrompt(duplicate);
      } else {
        setError(readableError(err, "Autopilot analysis failed"));
      }
    }
    finally { stopKeepalive(); setBusy(false); }
  };

  const selectReportTab = async (reportTab: ReportTab) => {
    if (busy || !selectedProjectId || reportTab.latest_job_id === analysis?.job_id) return;
    resetRunInstructions();
    setFile(null);
    setBusy(true); setError(""); resetResult(); setActiveReportTabKey(reportTabKey(reportTab));
    try {
      const job = (await apiClient.get<AnalysisJob>(`/autopilot/jobs/${reportTab.latest_job_id}`, { timeout: 20000 })).data;
      applyJob(job);
      if (job.status === "uploaded" || job.status === "analyzing") await pollAnalysis(job.job_id);
    } catch (err) {
      setError(readableError(err, "Unable to open this report tab"));
    } finally { setBusy(false); }
  };

  const executionPayload = (
    kind = analysis?.target_kind || targetKind,
    url: string | null = analysis?.target_url || targetUrl.trim(),
  ): ExecutionTarget | null => {
    const common = {
      target_kind: kind,
      target_url: kind === "web" ? url : null,
      no_reset: false,
      auto_grant_permissions: false,
    };
    if (kind === "web") {
      return { ...common, provider: "playwright", local_runner_id: null, device_name: "Chromium (headless)", platform_version: null };
    }
    const provider = kind === "ios" ? "browserstack" : androidProvider;
    if (!provider) return null;
    if (provider === "local_runner") {
      return { ...common, provider, local_runner_id: selectedPairedDevice?.runnerId ?? null, device_name: selectedPairedDevice?.serial ?? "", platform_version: null };
    }
    const device = cloudDevices[kind];
    return { ...common, provider, local_runner_id: null, device_name: device.name.trim(), platform_version: device.version.trim() || null };
  };

  const executionTargetIssue = (target: ExecutionTarget | null) => {
    if (!target) return "Choose Local Runner or BrowserStack to start.";
    if (target.provider === "local_runner") {
      if (localRunners.isPending) return "Checking paired Android devices…";
      if (localRunners.isError) return "Could not load paired devices. Refresh the device list.";
      if (!pairedRunners.length) return "No local runner is paired to this project.";
      if (!onlineRunners.length) return "The local runner for this project is offline.";
      if (!onlineAndroidRunners.length) return "Update the online runner to a version with Android Autopilot support.";
      if (!pairedDevices.length) return "Connect an Android device to the online runner.";
      if (!target.local_runner_id) return pairedDeviceValue
        ? "The selected Android device is unavailable. Choose an online device."
        : "Choose a paired Android device.";
    }
    if (target.provider === "browserstack") {
      if (executionProviders.isPending) return "Checking BrowserStack availability…";
      if (executionProviders.isError) return "Could not check BrowserStack. Retry the connection check.";
      if (!executionProviders.data?.browserstack_configured) return "BrowserStack is not configured on this server.";
      if (!target.device_name) return "Enter a BrowserStack device name.";
    }
    return null;
  };
  const analysisTargetIssue = (target: ExecutionTarget | null) =>
    target?.provider === "local_runner" ? null : executionTargetIssue(target);
  const openSetup = (requestKey?: string) => {
    if (!analysis) return;
    const sourceSetup = setup?.job_id === analysis.job_id
      ? setup
      : setupDraft.job_id === analysis.job_id
        ? setupDraft
        : null;
    const sourceRequests = sourceSetup
      ? [...(sourceSetup.input_requests || []), ...(sourceSetup.runtime_input_requests || [])]
      : [];
    const baseSetup = sourceSetup && sourceRequests.length > 0 ? sourceSetup : {
      ...emptySetup(analysis.job_id),
      ...(sourceSetup || {}),
      checkpoint_stage: analysis.checkpoint_stage || "input_collection",
      checkpoint_message: "Analysis paused safely. Review the required inputs before continuing.",
      input_requests: concreteCheckpointRequests(analysis.input_requests),
      missing_fields: concreteCheckpointRequests(analysis.input_requests).map((item) => item.label),
      runtime_input_requests: [],
    };
    const nextSetup = {
      ...baseSetup,
      approved_test_ids: [...baseSetup.approved_test_ids],
      runtime_input_references: { ...(baseSetup.runtime_input_references || {}) },
      provided_fields: [...baseSetup.provided_fields],
      missing_fields: [...baseSetup.missing_fields],
      input_requests: [...baseSetup.input_requests],
      runtime_input_requests: [...(baseSetup.runtime_input_requests || [])],
    };
    setSetupDraft(nextSetup);
    setInputDrafts(buildInputDrafts(nextSetup));
    const nextRequests = editableCheckpointRequests([...(nextSetup.input_requests || []), ...(nextSetup.runtime_input_requests || [])]);
    const requestedIndex = requestKey
      ? nextRequests.findIndex((item) => item.key === requestKey)
      : -1;
    const requested = requestedIndex >= 0 ? nextRequests[requestedIndex] : null;
    const firstPending = nextRequests.findIndex(isBlockingCheckpoint);
    // A case-level Resolve action must open the exact observed field even
    // when it is an optional follow-up. Otherwise the dialog hides it behind
    // the advanced section and appears to ask for unrelated generic setup.
    const focusedOptional = Boolean(requested && !isBlockingCheckpoint(requested));
    // A row-level Resolve action should open the exact observed field without
    // also expanding the separate advanced-reference form. The full optional
    // list remains available when the user opens the checkpoint generally.
    const openAdvanced = !focusedOptional && (requested ? false : firstPending < 0);
    const visibleRequests = focusedOptional
      ? [...nextRequests.filter(isBlockingCheckpoint), requested!]
      : openAdvanced ? nextRequests : nextRequests.filter(isBlockingCheckpoint);
    setFocusedCheckpointKey(focusedOptional ? requestKey! : null);
    const visibleIndex = requested
      ? visibleRequests.findIndex((item) => item.key === requestKey)
      : firstPending >= 0 ? visibleRequests.findIndex((item) => isBlockingCheckpoint(item)) : -1;
    setShowAdvancedSetup(openAdvanced);
    setCheckpointStep(visibleIndex >= 0 ? visibleIndex : 0);
    setSetupOpen(true);
  };
  const saveSetup = async () => {
    if (!analysis) return;
    if (suiteBusy || discoveryBusy || resumeBusy || setupBusy) {
      setContextNotice("Wait for the active Autopilot device work to finish before saving or resuming a checkpoint.");
      return;
    }
    const checkpointRequestMap = new Map(
      [...(setupDraft.input_requests || []), ...(setupDraft.runtime_input_requests || [])].map((item) => [item.key, item]),
    );
    const visibleSubmissionKeys = new Set(checkpointRequests.map((request) => request.key));
    const missingCredential = Object.entries(inputDrafts).find(([key, draft]) => {
      const request = checkpointRequestMap.get(key);
      return visibleSubmissionKeys.has(key) && request?.credential_bundle
        && draft.decision === "provide" && (!draft.username.trim() || !draft.password);
    });
    if (missingCredential) {
      const request = checkpointRequestMap.get(missingCredential[0]);
      setError(`Enter both the UAT user ID/email and password for ${request?.label || "the sign-in account"}, or choose Skip.`);
      const step = [...checkpointRequestMap.keys()].indexOf(missingCredential[0]);
      if (step >= 0) setCheckpointStep(step);
      setSetupOpen(true);
      return;
    }
    // Authentication permission is intentionally separate from the secret
    // itself. Do not translate an unchecked switch into "Skip" and resume a
    // journey that will immediately rediscover the same login screen. The
    // credentials may already be encrypted in the checkpoint store; ask for
    // the explicit approval in this dialog instead of creating a loop.
    const approvalCheckpointPending = [...checkpointRequestMap.values()].some(
      (request) => request.category === "approval"
        && request.key === "safe_authentication_approved"
        && request.status === "pending",
    );
    if (approvalCheckpointPending && !setupDraft.safe_authentication_approved) {
      setError("Your sign-in is saved securely. Turn on ‘Allow Autopilot to sign in’ to continue, or close this checkpoint to leave authenticated cases pending.");
      const step = [...checkpointRequestMap.keys()].indexOf("safe_authentication_approved");
      if (step >= 0) setCheckpointStep(step);
      setSetupOpen(true);
      return;
    }
    const authenticationApprovalSubmitted = approvalCheckpointPending && setupDraft.safe_authentication_approved;
    setSetupBusy(true); setError("");
    const stopKeepalive = startAutopilotKeepalive();
    try {
      const payload = {
        credential_reference: setupDraft.credential_reference,
        account_role: setupDraft.account_role,
        environment_name: setupDraft.environment_name,
        environment_url: setupDraft.environment_url,
        test_data_reference: setupDraft.test_data_reference,
        reset_hook_reference: setupDraft.reset_hook_reference,
        acceptance_criteria_reference: setupDraft.acceptance_criteria_reference,
        api_oracle_reference: setupDraft.api_oracle_reference,
        navigation_notes: setupDraft.navigation_notes,
        preferred_execution_mode: runMode,
        reuse_existing_test_data: reuseExistingTestData,
        safe_authentication_approved: setupDraft.safe_authentication_approved,
        approved_test_ids: setupDraft.approved_test_ids,
        runtime_input_references: setupDraft.runtime_input_references || {},
        input_submissions: Object.entries(inputDrafts).filter(([key, draft]) => {
          if (!visibleSubmissionKeys.has(key) || draft.decision === "keep") return false;
          const request = checkpointRequestMap.get(key);
          // Approval is a boolean checkpoint.  It deliberately has no value
          // field, so keep its decision in the encrypted-input boundary only
          // as metadata and let the setup flag carry the actual approval.
          if (request?.category === "approval") return true;
          return draft.decision !== "provide"
            || Boolean(request?.credential_bundle ? draft.username.trim() && draft.password : draft.value.trim());
        }).map(([key, draft]) => ({
          key,
          // The setup switch is the source of truth for this non-value
          // checkpoint; never let a stale draft default accidentally approve
          // authentication when the switch is off.
          decision: checkpointRequestMap.get(key)?.category === "approval"
            ? (setupDraft.safe_authentication_approved ? "provide" : "skip")
            : draft.decision,
          ...(draft.decision === "provide" && checkpointRequestMap.get(key)?.category !== "approval" ? {
            value: checkpointRequestMap.get(key)?.credential_bundle
              ? JSON.stringify({ username: draft.username.trim(), password: draft.password })
              : draft.value,
          } : {}),
          save_for_reuse: draft.decision === "provide" || draft.decision === "random" ? draft.save_for_reuse : false,
          ...(draft.decision === "random" ? { random_spec: draft.random_spec } : {}),
        })),
      };
      const response = await apiClient.put<SetupProfile>("/autopilot/" + analysis.job_id + "/setup", payload, { timeout: 120000 });
      // Keep the pre-save checkpoint in a local value. React state updates
      // below are asynchronous, but this flag tells the resume request that a
      // prior discovery stopped on sign-in and must be replayed with the newly
      // saved credentials.
      const priorAuthCheckpoint = [...checkpointRequestMap.values()].some(
        (item) => item.category === "credential" && isBlockingCheckpoint(item),
      );
      const submittedCredential = payload.input_submissions.some(
        (item) => checkpointRequestMap.get(item.key)?.category === "credential"
          && (item.decision === "provide" || item.decision === "reuse"),
      );
      setSetup(response.data);
      const allPending = [...(response.data.input_requests || []), ...(response.data.runtime_input_requests || [])]
        .filter((item) => item.status === "pending");
      const pending = allPending.filter(isBlockingCheckpoint);
      const responsePendingAuth = pending.some(
        (item) => item.category === "credential" && item.source === "runtime",
      );
      const responsePendingPermission = pending.some(
        (item) => item.category === "approval" && item.key === "safe_authentication_approved",
      );
      setSetupDraft(response.data);
      // The API never returns credential values. Keep any values the user has
      // just entered in memory while the server is asking for the separate
      // approval decision, so a partial save cannot look like a failed save
      // or force the user to type the credentials again. Values are discarded
      // when the dialog closes or the target changes and are never persisted
      // in React state beyond this active checkpoint.
      const nextInputDrafts = buildInputDrafts(response.data);
      if (responsePendingAuth) {
        const responseRequests = new Map(
          [...(response.data.input_requests || []), ...(response.data.runtime_input_requests || [])]
            .map((item) => [item.key, item]),
        );
        for (const [key, draft] of Object.entries(inputDrafts)) {
          const request = responseRequests.get(key);
          if (!request?.credential_bundle || request.status !== "pending" || draft.decision !== "provide") continue;
          if (!draft.username.trim() && !draft.password) continue;
          nextInputDrafts[key] = {
            ...(nextInputDrafts[key] || { ...draft, random_spec: { ...draft.random_spec } }),
            decision: "provide",
            username: draft.username,
            password: draft.password,
            save_for_reuse: draft.save_for_reuse,
          };
        }
      }
      setInputDrafts(nextInputDrafts);
      if (responsePendingAuth || responsePendingPermission || (Boolean(discovery) && pending.length > 0 && !priorAuthCheckpoint)) {
        // A discovered sign-in (or a later discovered field) is a hard
        // checkpoint. Keep the dialog open when only part of it was supplied.
        const firstPending = [...(response.data.input_requests || []), ...(response.data.runtime_input_requests || [])].findIndex(isBlockingCheckpoint);
        setCheckpointStep(firstPending >= 0 ? firstPending : 0);
        setSetupDraft((current) => ({ ...current, input_requests: response.data.input_requests || [], missing_fields: response.data.missing_fields }));
        setContextNotice(
          responsePendingPermission && !responsePendingAuth
            ? "Sign-in saved securely. Allow Autopilot to sign in below to continue."
            : `${pending.length} setup item${pending.length === 1 ? "" : "s"} still required. Complete the highlighted checkpoint inputs to continue.`,
        );
        return;
      }
      if (allPending.length > 0) {
        // With no live field checkpoint yet, continue into discovery. The
        // remaining static references (role, fixture, reset hook, oracle) are
        // requested after the target has revealed its actual screens.
        setContextNotice("Setup saved. Runtime Discovery will inspect the target first and request any remaining field inputs afterward.");
      }
      setSetupOpen(false);
      await refreshAutomation(analysis.job_id);
      setResumeBusy(true);
      try {
        const selectedTarget = executionPayload();
        const targetIssue = executionTargetIssue(selectedTarget);
        if (!selectedTarget || targetIssue) {
          setContextNotice(targetIssue || "Choose an execution provider to continue.");
          return;
        }
        const pendingAuthCheckpoint = priorAuthCheckpoint || responsePendingAuth;
        const runRuntimeDiscovery = !discovery || pendingAuthCheckpoint || submittedCredential || authenticationApprovalSubmitted || (
          discovery.status === "partial" && /auth|sign-in|credentials/i.test(discovery.stop_reason)
            && !/rejected the saved UAT sign-in details/i.test(discovery.stop_reason)
        );
        if (runRuntimeDiscovery) setDiscoveryBusy(true);
        const previousDiscoveryStartedAt = discovery?.started_at;
        let resumedDiscovery: Discovery | null = runRuntimeDiscovery ? null : discovery;
        const resumeResponse = await apiClient.post<AnalysisJob>(
          `/autopilot/${analysis.job_id}/resume`,
          {
            confirm_saved_inputs: true,
            // The first checkpoint chains into discovery. Once a screen map
            // already exists, keep it and validate the newly supplied field
            // inputs instead of launching a duplicate discovery run.
            // A discovery that stopped on a sign-in screen must be resumed
            // with the newly saved values. Reusing the prior map without a
            // second pass would leave the user in the login checkpoint loop.
            run_runtime_discovery: runRuntimeDiscovery,
            discovery_provider: selectedTarget.provider,
            discovery_local_runner_id: selectedTarget.local_runner_id,
            discovery_device_name: selectedTarget.device_name,
            discovery_platform_version: selectedTarget.platform_version,
            discovery_auto_grant_permissions: selectedTarget.auto_grant_permissions,
            auto_run_safe_suite: false,
            include_transaction_journeys: selectedTarget.target_kind !== "web" && !runSafeSmokeOnly,
          },
          { timeout: 120000 },
        );
        applyJob(resumeResponse.data);
        if (resumeResponse.data.status === "waiting_for_input") {
          // A concurrent discovery update or a stale browser tab can reveal a
          // newly required field after the setup PUT succeeds. Keep the
          // checkpoint visible instead of sending the user back to the main
          // "Analyze stored APK" action, which otherwise looks like a loop.
          setSetupOpen(true);
          setContextNotice(
            "Autopilot found additional setup inputs. Review the highlighted fields and save again to continue.",
          );
          return;
        }
        if (resumeResponse.data.status === "uploaded" || resumeResponse.data.status === "analyzing") {
          await pollAnalysis(analysis.job_id);
        }
        // Keep the foreground poll and heartbeat alive for the bounded discovery window.
        // This lets the user see the map as soon as it completes.
        const discoveryDeadline = Date.now() + 660000;
        let discoveryReady = false;
        while (Date.now() < discoveryDeadline) {
          try {
            const discoveryResponse = await apiClient.get<Discovery | null>(`/autopilot/${analysis.job_id}/discovery`, { timeout: 15000 });
            const nextDiscovery = discoveryResponse.data;
            const freshDiscovery = !runRuntimeDiscovery || Boolean(
              nextDiscovery?.started_at && (!previousDiscoveryStartedAt
                || Date.parse(nextDiscovery.started_at) > Date.parse(previousDiscoveryStartedAt)),
            );
            if (nextDiscovery && freshDiscovery) {
              resumedDiscovery = nextDiscovery;
              setDiscovery(nextDiscovery);
              discoveryReady = true;
              break;
            }
          } catch { /* background job is still running; retry */ }
          await new Promise((resolve) => window.setTimeout(resolve, 10000));
        }
        let latestPending = false;
        try {
          const latestSetup = (await apiClient.get<SetupProfile>(`/autopilot/${analysis.job_id}/setup`, { timeout: 15000 })).data;
          setSetup(latestSetup);
          setSetupDraft(latestSetup);
          setInputDrafts(buildInputDrafts(latestSetup));
          const latestRequests = [...(latestSetup.input_requests || []), ...(latestSetup.runtime_input_requests || [])];
          const pendingLatest = latestRequests.filter(isBlockingCheckpoint);
          latestPending = pendingLatest.length > 0;
          if (latestPending) {
            const firstPending = latestRequests.findIndex(isBlockingCheckpoint);
            setCheckpointStep(firstPending >= 0 ? firstPending : 0);
            setSetupOpen(true);
            setContextNotice(
              "Runtime checkpoint found. Review the exact field or setup item observed on the target before dependent cases continue.",
            );
          }
        } catch { /* keep the saved checkpoint visible */ }
        await refreshAutomation(analysis.job_id);
        await refreshReport(analysis.job_id);
        await refreshWorkflow(analysis.job_id);
        if (discoveryVerifiedForExecution(resumedDiscovery)) {
          if (!runSafeSmokeOnly) await runSuite(analysis.job_id, { target: selectedTarget });
          else if (!latestPending) await runSmoke(analysis.job_id, selectedTarget);
        } else if (!runSafeSmokeOnly && discoverySupportsPromptReplay(resumedDiscovery, analysis.tests)) {
          await runSuite(analysis.job_id, { bucket: "permissions", target: selectedTarget });
        }
        if (!discoveryReady && !latestPending) setContextNotice("Setup validated. Runtime Discovery is continuing in the background; refresh this tab to see its evidence.");
      } finally {
        setResumeBusy(false);
        setDiscoveryBusy(false);
      }
    } catch (err) { setError(readableError(err, "Test setup could not be saved")); }
    finally { stopKeepalive(); setSetupBusy(false); }
  };
  const updateSetup = (field: keyof SetupProfile, value: string | boolean) => setSetupDraft((current) => ({ ...current, [field]: value }));
  const updateRuntimeReference = (key: string, value: string) => setSetupDraft((current) => ({
    ...current,
    runtime_input_references: { ...(current.runtime_input_references || {}), [key]: value },
  }));
  const updateInputDraft = (key: string, patch: Partial<InputDraft>) => setInputDrafts((current) => ({
    ...current,
    [key]: { ...(current[key] || { decision: "provide", value: "", username: "", password: "", save_for_reuse: false, random_spec: { ...DEFAULT_RANDOM_SPEC } }), ...patch },
  }));

  const runtimeTestData = (useCurrentInstructions: boolean) => ({
    run_instructions: useCurrentInstructions ? runInstructions.trim() : undefined,
    reuse_existing_test_data: reuseExistingTestData,
    save_initial_inputs_for_reuse: saveInitialInputsForReuse,
  });

  const refreshSavedRunInstructions = async (jobId: string) => {
    try {
      const { data: job } = await apiClient.get<AnalysisJob>(`/autopilot/jobs/${jobId}`);
      if (instructionsJobId.current === jobId && typeof job.saved_run_instructions === "string") {
        setRunInstructions(job.saved_run_instructions);
      }
    } catch { /* A queued run does not depend on refreshing the editor. */ }
  };

  const runDiscovery = async (
    requestedJobId?: unknown,
    continuationToken?: string,
    selectedTarget = executionPayload(),
    useCurrentInstructions = true,
  ) => {
    const jobId = typeof requestedJobId === "string" ? requestedJobId : analysis?.job_id;
    if (!jobId) return;
    const targetIssue = executionTargetIssue(selectedTarget);
    if (!selectedTarget || targetIssue) {
      setContextNotice(targetIssue || "Choose an execution provider.");
      return;
    }
    if (suiteBusy || discoveryBusy || resumeBusy) {
      setContextNotice("Wait for the active Autopilot device work to finish before starting Runtime Discovery.");
      return;
    }
    setDiscoveryBusy(true); setDiscoveryError(""); setError("");
    const stopKeepalive = startAutopilotKeepalive();
    const testDataOptions = runtimeTestData(useCurrentInstructions);
    try {
      if (!runSafeSmokeOnly && !continuationToken) {
        const { data } = await apiClient.post<SuiteRunStatus>(`/autopilot/${jobId}/suite/start`, {
          ...selectedTarget,
          ...testDataOptions,
          execution_mode: "functional",
          include_deferred: true,
          run_all_eligible: true,
          discover_first: true,
        }, { timeout: 20000 });
        setContextNotice("");
        setSuiteProgress({ ...data, jobId });
        setSuiteRequest({ jobId, runId: data.run_id });
        if (useCurrentInstructions) void refreshSavedRunInstructions(jobId);
        return;
      }
      let cursor = continuationToken;
      let discovered: Discovery;
      let previousPass: Discovery | undefined;
      const visitedCursors = new Set<string>();
      do {
        if (cursor) visitedCursors.add(cursor);
        const response = await apiClient.post<Discovery>(`/autopilot/${jobId}/discover`, {
          ...selectedTarget,
          ...(!cursor ? testDataOptions : {}),
          ...(cursor ? { continuation_token: cursor } : {}),
          include_transaction_journeys: selectedTarget.target_kind !== "web" && !runSafeSmokeOnly,
          max_screens: 120,
          max_actions: 300,
        }, { timeout: 660000 });
        discovered = response.data;
        setDiscovery(discovered);
        const mappedMore = !previousPass
          || discovered.screen_count > previousPass.screen_count
          || discovered.control_count > previousPass.control_count
          || (discovered.transitions?.length || 0) > (previousPass.transitions?.length || 0);
        previousPass = discovered;
        cursor = mappedMore && discovered.can_continue && !runSafeSmokeOnly
          ? discovered.exploration_cursor || undefined : undefined;
        if (cursor) setContextNotice(`Mapped ${discovered.screen_count} screens. Continuing the crawl from saved coverage.`);
      } while (cursor && !visitedCursors.has(cursor));
      let latestJob: AnalysisJob;
      try {
        latestJob = (await apiClient.get<AnalysisJob>(`/autopilot/jobs/${jobId}`, { timeout: 15000 })).data;
        applyJob(latestJob);
        if (useCurrentInstructions && !continuationToken && typeof latestJob.saved_run_instructions === "string") {
          setRunInstructions(latestJob.saved_run_instructions);
        }
      } catch {
        setContextNotice("Discovery returned, but Autopilot could not refresh the saved run status. Retry when the status is available.");
        return;
      }
      let checkpointPending = Boolean(
        (discovered.input_requests || []).some(isBlockingCheckpoint),
      );
      try {
        const nextSetup = (await apiClient.get<SetupProfile>(`/autopilot/${jobId}/setup`, { timeout: 15000 })).data;
        setSetup(nextSetup);
        setSetupDraft(nextSetup);
        setInputDrafts(buildInputDrafts(nextSetup));
        const nextRequests = [...(nextSetup.input_requests || []), ...(nextSetup.runtime_input_requests || [])];
        const firstPending = nextRequests.findIndex(isBlockingCheckpoint);
        if (firstPending >= 0) setCheckpointStep(firstPending);
        // Discovery describes the observed fields before saved-value
        // resolution. The refreshed setup is authoritative: stale "pending"
        // flags must not open an empty dialog for already-saved credentials.
        checkpointPending = nextRequests.some(isBlockingCheckpoint);
      } catch { /* discovery evidence remains visible */ }
      await refreshAutomation(jobId);
      await refreshReport(jobId);
      await refreshWorkflow(jobId);
      const verifiedDiscovery = discoveryVerifiedForExecution(discovered);
      const promptReplayAvailable = discoverySupportsPromptReplay(discovered, latestJob.analysis?.tests);
      const latestPhase = latestJob.phase || latestJob.analysis?.phase;
      if ((!verifiedDiscovery && !promptReplayAvailable) || latestPhase === "blocked" || latestJob.status === "failed") {
        const reason = discovered.checkpoint_message
          || discovered.last_attempt_reason
          || discovered.target_identity_reason
          || discovered.error
          || latestJob.checkpoint_message
          || "The uploaded app was not verified in the foreground.";
        setContextNotice(
          discovered.target_ready === true && discovered.interactive_surface_ready === false
            ? `Operator checkpoint: Runtime Discovery attached to the app but did not reach an interactive screen. Resolve the app startup/device state, then retry. No functional test batch was launched. ${reason}`
            : `Runtime Discovery did not verify the selected app, so no test batch was launched. ${reason}`,
        );
        return;
      }
      if (checkpointPending) {
        setContextNotice(
          "Autopilot will run the available cases. Review required inputs for the remaining journeys.",
        );
      }
      if (latestJob.analysis?.scope_modules?.length && !latestJob.analysis.tests.length) {
        setContextNotice("No executable journey was observed for the requested modules. Review the findings for this run.");
        return;
      }
      if (runSafeSmokeOnly) {
        if (verifiedDiscovery) await runSmoke(jobId, selectedTarget, Boolean(latestJob.analysis?.scope_modules?.length));
      } else if (verifiedDiscovery) {
        await runSuite(jobId, { target: selectedTarget });
      } else if (promptReplayAvailable) {
        await runSuite(jobId, { target: selectedTarget, bucket: "permissions" });
      }
    } catch (err) { setDiscoveryError(readableError(err, "Runtime discovery failed")); }
    finally { stopKeepalive(); setDiscoveryBusy(false); }
  };
  const continueFirstPass = async (job: AnalysisJob, selectedTarget: ExecutionTarget) => {
    const analysis = job.analysis;
    if (!analysis || job.status === "superseded") return;
    const requests = concreteCheckpointRequests(job.input_requests?.length ? job.input_requests : analysis.input_requests);
    if (job.status === "waiting_for_input" && requests.some(isBlockingCheckpoint)) return;
    const phase = job.phase || analysis.phase;
    const plan = job.generation_plan || analysis.generation_plan;
    const planPending = phase === "plan_pending_review" || plan?.status === "pending_review";
    const readyForDiscovery = job.checkpoint_stage === "ready_for_discovery"
      || analysis.checkpoint_stage === "ready_for_discovery" || job.stage === "ready_for_discovery";
    if (!readyForDiscovery && !planPending && phase !== "plan_approved" && plan?.status !== "approved") return;
    if (selectedTarget.provider === "local_runner" && executionTargetIssue(selectedTarget)) {
      setContextNotice("Analysis is ready. Continue with discovery once your local Android device is online.");
      return;
    }
    if (planPending) {
      const approved = await apiClient.post<GenerationPlan>(`/autopilot/${job.job_id}/plan/approve`, {}, { timeout: 20000 });
      setGenerationPlan(approved.data);
    }
    await runDiscovery(job.job_id, undefined, selectedTarget, false);
  };
  const approvePlanAndDiscover = async (requestedJobId?: unknown) => {
    const jobId = typeof requestedJobId === "string" ? requestedJobId : analysis?.job_id;
    if (!jobId) return;
    setWorkflowBusy(true); setError("");
    try {
      const response = await apiClient.post<GenerationPlan>(`/autopilot/${jobId}/plan/approve`, {}, { timeout: 20000 });
      setGenerationPlan(response.data);
      setContextNotice("Plan approved. Runtime Discovery is mapping the target and will keep the evidence linked to this plan.");
      await runDiscovery(jobId);
    } catch (err) {
      setError(readableError(err, "The generation plan could not be approved"));
    } finally { setWorkflowBusy(false); }
  };
  const openPlanEditor = () => {
    if (!generationPlan) return;
    setPlanDraft({ ...generationPlan, items: generationPlan.items.map((item) => ({ ...item, source_refs: [...item.source_refs], requirement_refs: [...item.requirement_refs], depends_on: [...item.depends_on] })) });
    setPlanEditOpen(true);
  };
  const savePlanRevision = async () => {
    if (!analysis || !planDraft) return;
    setWorkflowBusy(true); setError("");
    try {
      const response = await apiClient.put<GenerationPlan>(`/autopilot/${analysis.job_id}/plan`, {
        summary: planDraft.summary,
        items: planDraft.items,
        requested_test_types: planDraft.requested_test_types,
      }, { timeout: 30000 });
      setGenerationPlan(response.data);
      setPlanEditOpen(false);
      setContextNotice(`Plan v${response.data.version} saved. Approve it to begin Runtime Discovery.`);
      await refreshWorkflow(analysis.job_id);
    } catch (err) { setError(readableError(err, "The generation plan could not be saved")); }
    finally { setWorkflowBusy(false); }
  };
  const reviewCase = async (caseId: string, decision: "approve" | "defer" | "skip") => {
    if (!analysis) return;
    try {
      await apiClient.patch(`/autopilot/${analysis.job_id}/cases/${encodeURIComponent(caseId)}/review`, { decision }, { timeout: 20000 });
      setAnalysis((current) => current ? { ...current, case_reviews: { ...(current.case_reviews || {}), [caseId]: decision } } : current);
      setContextNotice(`Case ${caseId} marked ${decision}. Approve the reviewed suite when it is ready for Test Design and execution.`);
      await refreshWorkflow(analysis.job_id);
    } catch (err) { setError(readableError(err, "The case review could not be saved")); }
  };
  const approveCases = async (requestedJobId?: string): Promise<boolean> => {
    const jobId = requestedJobId || analysis?.job_id;
    if (!jobId) return false;
    setWorkflowBusy(true); setError("");
    try {
      const response = await apiClient.post<{ persisted_count: number; message: string }>(
        `/autopilot/${jobId}/cases/approve`,
        { approve_all: true, case_ids: [] },
        { timeout: 60000 },
      );
      setContextNotice(response.data.message || `${response.data.persisted_count} cases are now available in Test Design.`);
      setAnalysis((current) => current?.job_id === jobId ? { ...current, phase: "cases_approved", case_reviews: Object.fromEntries(current.tests.map((test) => [test.id, "approve"])) } : current);
      await refreshWorkflow(jobId);
      await refreshAutomation(jobId);
      await refreshReport(jobId);
      return true;
    } catch (err) { setError(readableError(err, "The generated cases could not be approved")); return false; }
    finally { setWorkflowBusy(false); }
  };
  const runSuite = async (
    requestedJobId?: unknown,
    options: { target?: ExecutionTarget; bucket?: TestBucket; scopedSmoke?: boolean } = {},
  ) => {
    const jobId = typeof requestedJobId === "string" ? requestedJobId : analysis?.job_id;
    if (!jobId) return;
    const selectedTarget = options.target || executionPayload();
    const targetIssue = executionTargetIssue(selectedTarget);
    if (!selectedTarget || targetIssue) {
      setContextNotice(targetIssue || "Choose an execution provider.");
      return;
    }
    if (suiteBusy) {
      setContextNotice("An execution batch is already using this target. Wait for it to finish before starting another batch.");
      return;
    }
    const executionMode: SuiteMode = options.scopedSmoke ? "safe_navigation" : "functional";
    setSuiteBusy(true); setError("");
    const stopKeepalive = startAutopilotKeepalive();
    try {
      const [jobResponse, discoveryResponse] = await Promise.all([
        apiClient.get<AnalysisJob>(`/autopilot/jobs/${jobId}`, { timeout: 15000 }),
        apiClient.get<Discovery | null>(`/autopilot/${jobId}/discovery`, { timeout: 15000 }),
      ]);
      const latestJob = jobResponse.data;
      const latestDiscovery = discoveryResponse.data;
      if (analysis?.job_id === jobId) applyJob(latestJob);
      const latestDiscoveryReady = discoveryVerifiedForExecution(latestDiscovery);
      const phase = latestJob.phase || latestJob.analysis?.phase || "context_ready";
      const previousSuite = phase === "blocked" && selectedTarget.provider === "local_runner" && latestDiscoveryReady
        ? (await apiClient.get<SuiteResult | null>(`/autopilot/${jobId}/suite`, { timeout: 15000 })).data
        : null;
      const retryingLocalSuite = previousSuite?.provider === "local_runner"
        && previousSuite.status === "blocked" && previousSuite.executed_count === 0;
      const promptOnly = options.bucket === "permissions"
        && discoverySupportsPromptReplay(latestDiscovery, latestJob.analysis?.tests);
      if ((!latestDiscoveryReady && !promptOnly) || (phase === "blocked" && !retryingLocalSuite)) {
        const reason = latestDiscovery?.last_attempt_reason
          || latestDiscovery?.target_identity_reason
          || latestDiscovery?.error
          || latestJob.checkpoint_message
          || "The uploaded app was not verified in the foreground.";
        setContextNotice(`Case execution is waiting for Runtime Discovery to verify the selected target. ${reason}`);
        return;
      }
      const runnablePhases: WorkflowPhase[] = ["cases_approved", "execution_ready", "completed", "partial", "failed"];
      if (phase === "cases_pending_review") {
        if (!(await approveCases(jobId))) return;
      } else if (phase === "running") {
        setContextNotice("An execution batch is already running for this app. I did not start a duplicate batch.");
        return;
      } else if (!runnablePhases.includes(phase) && !retryingLocalSuite) {
        setContextNotice(`Execution is waiting for Autopilot to reach case review. Current phase: ${workflowPhaseLabel(phase)}.`);
        return;
      }
      // Approval failures stop here; they never fall through to suite submission.

      const response = await apiClient.post<SuiteRunStatus>(`/autopilot/${jobId}/suite/start`, {
        ...selectedTarget,
        ...(!options.target ? runtimeTestData(true) : {}),
        ...(options.scopedSmoke ? { max_tests: 1 } : {}),
        buckets: options.bucket && !promptOnly ? [options.bucket] : [],
        include_deferred: true,
        prompt_only: promptOnly,
        execution_mode: executionMode,
        run_all_eligible: !options.scopedSmoke && !promptOnly,
      }, { timeout: 20000 });
      setSuiteProgress({ ...response.data, jobId });
      setSuiteRequest({ jobId, runId: response.data.run_id });
      if (!options.target) void refreshSavedRunInstructions(jobId);
    } catch (err) { setError(readableError(err, "Autopilot suite execution failed")); }
    finally { stopKeepalive(); setSuiteBusy(false); }
  };
  const downloadSuiteEvidence = async (asset: SuiteEvidenceAsset) => {
    try {
      const response = await uploadsApi.download(asset.asset_id);
      const objectUrl = window.URL.createObjectURL(response.data);
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = asset.filename || `autopilot-${asset.asset_id}.bin`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(objectUrl);
    } catch (err) {
      setError(readableError(err, "Evidence download failed"));
    }
  };
  const submitSuiteDefect = async (payload: DefectSubmission) => {
    if (!analysis || !defectTarget) return;
    setDefectBusy(true); setDefectError("");
    try {
      await autopilotDefectsApi.create(analysis.job_id, {
        test_id: defectTarget.test_id,
        title: payload.title,
        description: payload.description,
        severity: payload.severity,
        integration_provider: payload.integration_provider,
      });
      setDefectTarget(null);
      setDefectError("");
      await refreshSuiteDefects(analysis.job_id);
      await refreshReport(analysis.job_id);
    } catch (err) {
      setDefectError(readableError(err, "The defect could not be saved"));
    } finally { setDefectBusy(false); }
  };
  const runSmoke = async (
    requestedJobId?: string,
    selectedTarget = executionPayload(),
    scoped = Boolean(analysis?.scope_modules?.length),
  ) => {
    const jobId = requestedJobId || analysis?.job_id;
    if (!jobId || !runSafeSmokeOnly) return;
    const targetIssue = executionTargetIssue(selectedTarget);
    if (!selectedTarget || targetIssue) {
      setContextNotice(targetIssue || "Choose an execution provider.");
      return;
    }
    if (scoped) {
      await runSuite(jobId, { target: selectedTarget, scopedSmoke: true });
      return;
    }
    setSmokeBusy(true); setError("");
    const stopKeepalive = startAutopilotKeepalive();
    try {
      setExecution((await apiClient.post<Execution>(`/autopilot/${jobId}/smoke`, { ...selectedTarget, auto_grant_permissions: true }, { timeout: 660000 })).data);
      await refreshExecutionHistory(jobId);
      await refreshReport(jobId);
    }
    catch (err) { setError(readableError(err, "Smoke execution failed")); }
    finally { stopKeepalive(); setSmokeBusy(false); }
  };

  const rerunSmoke = async (executionId: string) => {
    if (!analysis || !runSafeSmokeOnly) return;
    setSmokeBusy(true); setError("");
    const stopKeepalive = startAutopilotKeepalive();
    try {
      const response = await apiClient.post<Execution>(
        `/autopilot/${analysis.job_id}/executions/${executionId}/rerun`,
        {},
        { timeout: 660000 },
      );
      setExecution(response.data);
      await refreshExecutionHistory(analysis.job_id);
      await refreshReport(analysis.job_id);
    } catch (err) { setError(readableError(err, "Smoke rerun failed")); }
    finally { stopKeepalive(); setSmokeBusy(false); }
  };

  const rerunAnalysis = async (setupAction: "reuse" | "fresh" = "fresh") => {
    if (!analysis || !selectedProjectId) return;
    const selectedTarget = executionPayload(targetKind, targetKind === "web" ? targetUrl.trim() : "");
    const targetIssue = analysisTargetIssue(selectedTarget);
    if (!selectedTarget || targetIssue) {
      setError(targetIssue || "Choose an execution provider.");
      return;
    }
    setAnalysisProgress(3); setAnalysisStage("queued");
    setBusy(true); setError(""); setSetupOpen(false); setExecution(null); setExecutionHistory([]); setReport(null);
    const stopKeepalive = startAutopilotKeepalive();
    try {
      const response = await apiClient.post<AnalysisJob>(
        `/autopilot/${analysis.job_id}/rerun-analysis`,
        {
          upload_id: selectedUploadId || undefined, profile_id: profileId, surface_action: "new",
          setup_action: setupAction, reuse_existing_test_data: setupAction === "reuse",
          save_initial_inputs_for_reuse: saveInitialInputsForReuse,
          run_instructions: runInstructions.trim(), context,
          execution_mode: runMode, target_url: targetKind === "web" ? targetUrl.trim() || undefined : undefined,
          document_asset_ids: selectedDocumentAssetIds, document_analysis_run_id: documentAnalysisRunId || undefined,
        },
        { timeout: 300000 },
      );
      // Keep the last completed analysis visible while the replacement job
      // is being persisted/polled. The new result replaces it atomically.
      setDiscovery(null); setAutomation(null); setSuite(null);
      applyJob(response.data);
      const completed = await pollAnalysis(response.data.job_id);
      await Promise.all([
        continueFirstPass(completed, selectedTarget),
        refreshReportTabs(selectedProjectId),
        refreshAutomation(response.data.job_id),
        refreshReport(response.data.job_id),
        refreshWorkflow(response.data.job_id),
      ]);
    } catch (err) { setError(readableError(err, "Autopilot rerun failed")); }
    finally { stopKeepalive(); setBusy(false); }
  };

  const startRerun = () => void rerunAnalysis(reuseExistingTestData ? "reuse" : "fresh");

  const saveBusinessAnswer = async () => {
    if (!businessDraft?.expected.trim() || businessDraft.jobId !== analysis?.job_id) return;
    const draft = businessDraft;
    setBusinessBusy(true);
    setError("");
    try {
      await apiClient.put(`/autopilot/${draft.jobId}/findings/${draft.findingId}`, {
        expected_behavior: draft.expected.trim(), visible_text: draft.visibleText.trim(),
      });
      setBusinessDraft(null);
      await refreshReport(draft.jobId);
      await refreshAutomation(draft.jobId);
    } catch (err) {
      setError(readableError(err, "The business answer could not be saved"));
    } finally {
      setBusinessBusy(false);
    }
  };

  const deleteReport = async () => {
    const jobId = analysis?.job_id;
    if (!jobId || !selectedProjectId) return;
    setDeleteReportBusy(true); setError("");
    try {
      await apiClient.delete(`/autopilot/${jobId}/report`, { timeout: 30000 });
      setDeleteReportOpen(false);
      clearRunState({ clearSurface: true });
      resetRunInstructions();
      setContextNotice("Report deleted. The original APK/IPA, documents and evidence uploads remain in the repository.");
      await refreshReportTabs(selectedProjectId);
    } catch (err) {
      setError(readableError(err, "The Test & Audit Report could not be deleted"));
    } finally { setDeleteReportBusy(false); }
  };

  const pairedRunners = (localRunners.data ?? []).filter((runner) => ["active", "online"].includes(runner.status));
  const onlineRunners = pairedRunners.filter((runner) => runner.status === "online");
  const onlineAndroidRunners = onlineRunners.filter((runner) => runner.autopilot_android && runner.platforms.includes("android"));
  const pairedDevices = onlineAndroidRunners.flatMap((runner) => runner.devices.map((serial) => ({
    runnerId: runner.id, serial, value: `${runner.id}/${serial}`, label: `${runner.name} · ${serial}`,
  })));
  const selectedPairedDevice = pairedDevices.find((device) => device.value === pairedDeviceValue)
    ?? (pairedDevices.length === 1 ? pairedDevices[0] : undefined);
  const activeTargetKind = analysis?.target_kind || targetKind;
  const currentExecutionTarget = executionPayload();
  const startExecutionTarget = executionPayload(targetKind, targetUrl.trim());
  const startTargetIssue = executionTargetIssue(startExecutionTarget);
  const startAnalysisIssue = analysisTargetIssue(startExecutionTarget);
  const runtimeTargetIssue = executionTargetIssue(currentExecutionTarget);
  const deviceWorkBusy = busy || resumeBusy || discoveryBusy || suiteBusy || smokeBusy;
  const executionUnavailable = deviceWorkBusy || Boolean(runtimeTargetIssue) || !artifactAvailable;
  const canContinueDiscovery = Boolean(discovery?.can_continue && discovery.exploration_cursor
    && discovery.provider === currentExecutionTarget?.provider && discovery.device_name === currentExecutionTarget.device_name
    && (discovery.local_runner_id ?? null) === currentExecutionTarget.local_runner_id
    && Boolean(discovery.transaction_journey_mapping_requested) === !runSafeSmokeOnly);
  const reportPending = report?.recommendation === "PENDING";
  const effectivePlan = generationPlan || analysis?.generation_plan || null;
  const effectiveApplicationMap = applicationMap || analysis?.application_map || null;
  const workflowPhase: WorkflowPhase = analysis?.phase
    || (effectivePlan?.status === "pending_review" ? "plan_pending_review" : effectivePlan?.status === "approved" ? "plan_approved" : "context_ready");
  const planAwaitingApproval = effectivePlan?.status === "pending_review" || workflowPhase === "plan_pending_review";
  const casesRunnable = Boolean(
    analysis
    && !planAwaitingApproval
    && !executionUnavailable
    && analysis.tests.length > 0
    && discoveryVerifiedForExecution(discovery)
  );
  const casesNeedInteractiveSurface = Boolean(
    discovery?.target_ready === true && discovery.interactive_surface_ready === false
  );
  const casesAwaitingApproval = Boolean(analysis && !["blocked", "failed"].includes(workflowPhase) && (workflowPhase === "cases_pending_review" || (effectiveApplicationMap && !["cases_approved", "execution_ready", "running", "completed", "partial"].includes(workflowPhase))));
  const reviewedCaseCount = analysis
    ? analysis.tests.filter((test) => analysis.case_reviews?.[test.id] === "approve").length
    : 0;
  const usedContextSourceCount = contextSources.filter((source) => source.used !== false).length;
  const unusedContextSourceCount = Math.max(0, contextSources.length - usedContextSourceCount);
  const contextBadge = analysis?.context_considered === true
    ? { label: "Profile context considered", color: "success" as const }
    : analysis?.context_considered === false
      ? { label: "Context not supplied", color: "warning" as const }
      : { label: "Context provenance unavailable", color: "default" as const };
  const aiBadge = analysis?.ai_enrichment_used === true
    ? { label: "AI enrichment used", color: "primary" as const }
    : analysis?.ai_enrichment_used === false
      ? { label: "Deterministic fallback", color: "default" as const }
      : { label: "AI provenance unavailable", color: "default" as const };
  const setupCandidates = analysis
    ? [setup, setupDraft].filter((candidate): candidate is SetupProfile => candidate?.job_id === analysis.job_id)
    : [];
  const activeSetup = setupCandidates.find((candidate) => (candidate.input_requests || []).length > 0 || (candidate.runtime_input_requests || []).length > 0)
    || setupCandidates[0]
    || emptySetup(analysis?.job_id || "");
  const allCheckpointRequests = editableCheckpointRequests([
    ...((activeSetup.input_requests || []).length > 0 ? activeSetup.input_requests : concreteCheckpointRequests(analysis?.input_requests)),
    ...(activeSetup.runtime_input_requests || []),
  ]);
  const pendingInputRequests = allCheckpointRequests.filter((item) => item.status === "pending");
  const pendingCheckpointRequests = pendingInputRequests.filter(isBlockingCheckpoint);
  const deferredInputRequests = pendingInputRequests.filter((item) => !isBlockingCheckpoint(item));
  const focusedOptionalRequest = focusedCheckpointKey
    ? allCheckpointRequests.find((item) => item.key === focusedCheckpointKey)
    : null;
  const checkpointRequests = showAdvancedSetup
    ? allCheckpointRequests
    : focusedOptionalRequest && !isBlockingCheckpoint(focusedOptionalRequest)
      ? [...allCheckpointRequests.filter(isBlockingCheckpoint), focusedOptionalRequest]
      : allCheckpointRequests.filter(isBlockingCheckpoint);
  const runtimeInputRequests = activeSetup.runtime_input_requests || [];
  const runtimePendingCount = runtimeInputRequests.filter((item) => item.status === "pending").length;
  const runtimeSyntheticCount = runtimeInputRequests.filter((item) => item.category === "test_data" && item.status === "random").length;
  const activeCheckpointIndex = checkpointRequests.length > 0
    ? Math.min(Math.max(checkpointStep, 0), checkpointRequests.length - 1)
    : 0;
  const activeCheckpointRequest = checkpointRequests[activeCheckpointIndex] || null;
  const activeCheckpointDraft = activeCheckpointRequest
    ? inputDrafts[activeCheckpointRequest.key] || { decision: "provide" as InputDecision, value: "", username: "", password: "", save_for_reuse: false, random_spec: { ...DEFAULT_RANDOM_SPEC } }
    : null;
  const activeCheckpointSaved = activeCheckpointRequest
    ? (setupDraft.saved_inputs || []).find((item) => item.key === activeCheckpointRequest.key)
    : null;
  const checkpointWaiting = Boolean(analysis && pendingCheckpointRequests.length > 0);
  const requestForTest = (test: Pick<TestCase, "id" | "journey" | "page_label" | "page_url"> | AutomationTest) => {
    const testId = "id" in test ? test.id : test.test_id;
    const requests = allCheckpointRequests;
    // Prefer a request explicitly linked by the compiler. Runtime field
    // requests use screen identifiers instead, so fall back to the observed
    // journey/page and finally to the first pending request. The helper keeps
    // every Resolve action deterministic without inventing a checkpoint.
    return requests.find((item) => item.required_for.includes(testId))
      || requests.find((item) => item.status === "pending" && item.journey && item.journey === test.journey && item.page_label === test.page_label)
      || requests.find((item) => item.status === "pending" && item.page_label && item.page_label === test.page_label)
      || null;
  };
  const analysisButtonLabel = checkpointWaiting
    ? "Review required inputs"
    : busy
      ? "Inspecting target…"
      : resumeBusy
        ? "Resuming Autopilot…"
        : "Start Autopilot";

  const targetIsSelected = targetKind === "web" ? Boolean(targetUrl.trim()) : Boolean(file || selectedUploadId);
  const targetName = targetKind === "web"
    ? analysis?.target_url || targetUrl || "Add a website URL"
    : selectedApplicationName || analysis?.filename || `Choose an ${targetKind === "ios" ? "iOS IPA" : "Android APK"}`;
  const hasOutcomeMetrics = Boolean(suite || (report && !reportPending));
  const passedCaseCount = suite?.passed_count ?? (reportPending ? null : report?.metrics.passed_count ?? null);
  const failedCaseCount = suite?.failed_count ?? (reportPending ? null : report?.metrics.failed_count ?? null);
  const incompleteCaseCount = stats && passedCaseCount !== null && failedCaseCount !== null
    ? Math.max(0, stats.tests - passedCaseCount - failedCaseCount)
    : null;
  const confidencePercent = effectiveApplicationMap
    ? Math.round(Math.max(0, Math.min(1, effectiveApplicationMap.confidence)) * 100)
    : null;
  const journeyPreview = analysis?.tests.reduce((groups, test) => {
    const journey = test.journey || "General coverage";
    groups.set(journey, (groups.get(journey) || 0) + 1);
    return groups;
  }, new Map<string, number>());
  const visibleJourneyPreview = [...(journeyPreview || new Map<string, number>()).entries()]
    .sort((left, right) => right[1] - left[1] || left[0].localeCompare(right[0]))
    .slice(0, 4);
  const autopilotStages = [
    { label: "Intake", icon: <FolderOutlinedIcon />, complete: targetIsSelected },
    { label: "Discover", icon: <TravelExploreOutlinedIcon />, complete: discovery?.status === "completed" || discovery?.status === "partial" },
    { label: "Plan", icon: <AccountTreeOutlinedIcon />, complete: Boolean(effectivePlan && ["approved", "completed"].includes(effectivePlan.status)) || ["plan_approved", "cases_pending_review", "cases_approved", "execution_ready", "running", "completed", "partial"].includes(workflowPhase) },
    { label: "Generate", icon: <AutoAwesomeIcon />, complete: Boolean(analysis?.tests.length) },
    { label: "Execute", icon: <PlayArrowRoundedIcon />, complete: Boolean(execution || suite || (report?.metrics.executed_test_cases || 0) > 0) },
    { label: "Report", icon: <FactCheckOutlinedIcon />, complete: Boolean(report && report.recommendation !== "PENDING") },
  ];
  const activeStageIndex = Math.max(0, autopilotStages.findIndex((stage) => !stage.complete));
  const scrollToSection = (sectionId: string) => {
    const target = document.getElementById(sectionId);
    const accordionIds: string[] = [];
    let ancestor = target;
    while (ancestor) {
      if (ancestor.tagName === "DETAILS") (ancestor as HTMLDetailsElement).open = true;
      const accordionId = ancestor.dataset.autopilotSection;
      if (accordionId) accordionIds.push(accordionId);
      ancestor = ancestor.parentElement;
    }
    if (accordionIds.length) setResultSections((current) => accordionIds.reduce((next, id) => ({ ...next, [id]: true }), current));
    window.requestAnimationFrame(() => window.requestAnimationFrame(() => document.getElementById(sectionId)?.scrollIntoView({ behavior: "smooth", block: "start" })));
  };
  const openCaseOutcome = (filter: "all" | "passed" | "failed" | "incomplete") => {
    setTestBucketFilter("all");
    setJourneyFilter("all");
    if (filter !== "all" && !suite) {
      setSuiteOutcomeFilter("all");
      scrollToSection("autopilot-report");
      return;
    }
    setSuiteOutcomeFilter(filter);
    scrollToSection("autopilot-test-coverage");
  };
  const openCoverageGroup = (filter: Exclude<TestBucketFilter, "all" | TestBucket>) => {
    setTestBucketFilter(filter);
    setJourneyFilter("all");
    setSuiteOutcomeFilter("all");
    scrollToSection("autopilot-test-coverage");
  };
  const openJourneyCases = (journey: string) => {
    setTestBucketFilter("all");
    setSuiteOutcomeFilter("all");
    setJourneyFilter(journey);
    scrollToSection("autopilot-test-coverage");
  };
  const openScopeSetup = () => {
    setScopeExpanded(true);
    scrollToSection("autopilot-scope");
  };

  return <Stack spacing={1.2} className="qtxpert-autopilot" sx={{
    position: "relative",
    isolation: "isolate",
    pb: 2.5,
    "&::before": {
      content: "\"\"", position: "absolute", zIndex: -1, top: -28, left: -28, right: -28,
      height: 480, pointerEvents: "none", background: "var(--design-atmosphere)",
    },
    "& .autopilot-glass": {
      borderColor: "var(--design-border)",
      background: "var(--design-surface-translucent)",
      backdropFilter: "none",
      WebkitBackdropFilter: "none",
      boxShadow: "var(--design-card-shadow)",
    },
    "& .autopilot-compact .MuiCardContent-root": { p: { xs: 1.2, md: 1.5 }, "&:last-child": { pb: { xs: 1.2, md: 1.5 } } },
    "@media (prefers-reduced-motion: reduce)": { "& *": { scrollBehavior: "auto !important", transition: "none !important" } },
  }}>
    <Paper component="section" aria-labelledby="autopilot-page-title" className="autopilot-glass" variant="outlined" sx={{
      position: "relative", overflow: "hidden", p: { xs: 1.6, sm: 2.2, lg: 2.8 },
      borderRadius: { xs: 3, md: 4 },
      background: "var(--design-hero-gradient)",
      minHeight: { xs: 188, md: 202 },
    }}>
      <Box aria-hidden="true" sx={{ position: "absolute", inset: 0, overflow: "hidden", pointerEvents: "none" }}>
        <Box sx={{ position: "absolute", width: 390, height: 390, right: { xs: -170, md: 120 }, top: -255, borderRadius: "50%", background: "var(--design-hero-accent-gradient)" }} />
        <Box sx={{ position: "absolute", inset: "auto 0 0", height: 1, background: "linear-gradient(90deg, transparent, var(--design-primary-line), transparent)" }} />
      </Box>
      <Grid container alignItems="center" spacing={1.5} sx={{ position: "relative", zIndex: 1 }}>
        <Grid item xs={12} md={7}>
          <Stack spacing={.8} sx={{ maxWidth: 680 }}>
            <Chip size="small" icon={<AutoAwesomeIcon />} label="QTXPERT · AUTONOMOUS TESTING" color="primary" variant="outlined" sx={{ alignSelf: "flex-start", bgcolor: "var(--design-surface-translucent)", fontWeight: 800, letterSpacing: ".06em" }} />
            <Typography id="autopilot-page-title" component="h1" variant="h2" sx={{ fontWeight: 800, letterSpacing: "-.045em", lineHeight: 1.05 }}>Autopilot <AutoAwesomeIcon aria-hidden="true" sx={{ fontSize: ".62em", color: "primary.main", verticalAlign: "middle" }} /></Typography>
            <Typography variant="body1" color="text.secondary" sx={{ maxWidth: 520 }}>From idea to impact. Powered by AI.</Typography>
            <Stack direction="row" spacing={.8} useFlexGap flexWrap="wrap" sx={{ pt: .3 }}>
              <Button size="small" variant="contained" startIcon={<PlayArrowRoundedIcon />} onClick={() => analysis ? scrollToSection("autopilot-test-coverage") : openScopeSetup()}>
                {analysis ? "View test plan" : "Set up Autopilot"}
              </Button>
              <Button size="small" variant="outlined" startIcon={<AutoAwesomeIcon />} onClick={() => { openScopeSetup(); void generateContext(context.trim() ? "improve" : "generate"); }} disabled={contextBusy || busy} sx={{ bgcolor: "var(--design-surface-translucent)" }}>
                {contextBusy ? "Improving scope…" : "Improve with AI"}
              </Button>
              <Chip size="small" label={busy ? "Analyzing" : checkpointWaiting ? "Input needed" : analysis ? workflowPhaseLabel(workflowPhase) : targetIsSelected ? "Ready to start" : "Choose a target"} color={busy ? "info" : checkpointWaiting || planAwaitingApproval ? "warning" : workflowPhase === "completed" ? "success" : "default"} variant="outlined" sx={{ alignSelf: "center", bgcolor: "var(--design-surface-translucent)" }} />
            </Stack>
          </Stack>
        </Grid>
        <Grid item xs={12} md={5}>
          <Box aria-hidden="true" sx={{ minHeight: { xs: 76, md: 138 }, position: "relative", display: "flex", alignItems: "center", justifyContent: { xs: "flex-start", md: "flex-end" } }}>
            <Box sx={{ position: "absolute", right: { xs: "auto", md: 140 }, left: { xs: 0, md: "auto" }, top: "50%", transform: "translateY(-50%)", width: { xs: 88, md: 128 }, height: { xs: 88, md: 128 }, display: "grid", placeItems: "center", borderRadius: "50%", border: "1px solid", borderColor: "var(--design-border-strong)", background: "var(--design-hero-orb-gradient)", boxShadow: "var(--design-hero-shadow)", backdropFilter: "none", WebkitBackdropFilter: "none" }}>
              <Box sx={{ width: { xs: 54, md: 76 }, height: { xs: 54, md: 76 }, display: "grid", placeItems: "center", borderRadius: "50%", border: "1px solid", borderColor: "var(--design-border-strong)", color: "primary.main", bgcolor: "var(--design-surface-translucent)", boxShadow: "var(--design-card-shadow)" }}><SmartToyOutlinedIcon sx={{ fontSize: { xs: 34, md: 46 } }} /></Box>
            </Box>
            <Paper variant="outlined" sx={{ position: "relative", zIndex: 1, mr: { md: .5 }, ml: { xs: 11, md: 0 }, p: 1.2, maxWidth: 238, borderRadius: 2.5, bgcolor: "var(--design-surface-translucent)", borderColor: "var(--design-border-strong)" }}>
              <Stack direction="row" spacing={.7} alignItems="center"><SmartToyOutlinedIcon color="primary" fontSize="small" /><Typography variant="body2" fontWeight={800}>Your quality copilot</Typography></Stack>
              <Typography variant="caption" color="text.secondary" sx={{ display: "block", mt: .35 }}>{analysis ? aiBadge.label : "Ready when you are."}</Typography>
              <Typography variant="caption" color="text.secondary" sx={{ display: "block" }} noWrap>{analysis ? `${stats?.tests ?? 0} test cases · ${contextSources.filter((source) => source.used !== false).length} context sources` : "Grounded in your target and project context"}</Typography>
            </Paper>
          </Box>
        </Grid>
      </Grid>
    </Paper>

    <Paper component="section" aria-label="Autopilot workflow" className="autopilot-glass" variant="outlined" sx={{ p: { xs: 1, md: 1.25 }, borderRadius: 3 }}>
      <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between" sx={{ mb: .8 }}>
        <Typography variant="subtitle2" fontWeight={800}>Your Autopilot journey</Typography>
        <Typography variant="caption" color="text.secondary">Progress updates from observed evidence</Typography>
      </Stack>
      <Grid container spacing={.8}>
        {autopilotStages.map((stage, index) => {
          const isActive = index === activeStageIndex && !stage.complete;
          return <Grid item xs={6} sm={4} md key={stage.label}>
            <Box sx={{ minHeight: 54, p: .8, display: "flex", alignItems: "center", gap: .8, border: "1px solid", borderColor: isActive ? "primary.light" : "var(--design-border)", borderRadius: 2, bgcolor: isActive ? "var(--design-primary-soft)" : "var(--design-surface-subtle)", boxShadow: isActive ? "var(--design-card-shadow)" : "none" }}>
              <Box sx={{ width: 34, height: 34, flexShrink: 0, display: "grid", placeItems: "center", borderRadius: "50%", color: stage.complete ? "success.main" : isActive ? "primary.main" : "text.secondary", bgcolor: stage.complete ? "var(--design-healthy-soft)" : isActive ? "var(--design-surface)" : "var(--design-surface-subtle)" }}>
                {stage.complete ? <CheckCircleRoundedIcon fontSize="small" /> : stage.icon}
              </Box>
              <Box sx={{ minWidth: 0 }}><Typography variant="caption" color="text.secondary">0{index + 1}</Typography><Typography variant="body2" fontWeight={800} noWrap>{stage.label}</Typography></Box>
              {isActive && <Chip size="small" color={busy ? "info" : "primary"} label={busy ? "Working" : "Next"} sx={{ ml: "auto", height: 22, fontSize: 10 }} />}
            </Box>
          </Grid>;
        })}
      </Grid>
    </Paper>

    <Grid container spacing={1.1}>
      <Grid item xs={12} md={4}>
        <Card className="autopilot-glass autopilot-compact" variant="outlined" sx={{ height: "100%", borderRadius: 3 }}>
          <CardContent>
            <Stack direction="row" justifyContent="space-between" alignItems="center" spacing={1}>
              <Stack direction="row" spacing={.7} alignItems="center"><FolderOutlinedIcon color="primary" fontSize="small" /><Typography variant="subtitle2" fontWeight={800}>Active session</Typography></Stack>
              <Tooltip title="Edit the profile, target, build, test brief and supporting documents"><Button size="small" onClick={openScopeSetup}>{scopeExpanded ? "Setup open" : "Edit"}</Button></Tooltip>
            </Stack>
            <Typography variant="body1" fontWeight={800} noWrap title={targetName} sx={{ mt: .7 }}>{targetName}</Typography>
            <Typography variant="caption" color="text.secondary" noWrap>{selectedProject?.name || "Selected project"} · {profiles.find((profile) => profile.id === profileId)?.name || selectedProfile.name}</Typography>
            <Stack direction="row" spacing={.6} useFlexGap flexWrap="wrap" sx={{ mt: 1 }}>
              <Chip size="small" label={activeTargetKind === "ios" ? "iOS" : activeTargetKind === "web" ? "Web" : "Android"} variant="outlined" />
              <Chip size="small" label={busy ? "Analyzing" : checkpointWaiting ? `${pendingCheckpointRequests.length} input${pendingCheckpointRequests.length === 1 ? "" : "s"} needed` : report?.recommendation || (analysis ? workflowPhaseLabel(workflowPhase) : targetIsSelected ? "Ready to analyze" : "Target needed")} color={busy ? "info" : checkpointWaiting || planAwaitingApproval ? "warning" : report?.recommendation === "GO" ? "success" : "default"} variant="outlined" />
            </Stack>
          </CardContent>
        </Card>
      </Grid>
      <Grid item xs={12} md={4}>
        <Card className="autopilot-glass autopilot-compact" variant="outlined" sx={{ height: "100%", borderRadius: 3 }}>
          <CardContent>
            <Stack direction="row" justifyContent="space-between" alignItems="center"><Stack direction="row" spacing={.7} alignItems="center"><AccountTreeOutlinedIcon color="primary" fontSize="small" /><Typography variant="subtitle2" fontWeight={800}>Coverage at a glance</Typography></Stack><Button size="small" onClick={() => scrollToSection("autopilot-test-coverage")} disabled={!analysis}>View all</Button></Stack>
            <Grid container spacing={.6} sx={{ mt: .35 }}>
              {([
                { label: "Planned", value: stats?.tests ?? 0, filter: "all" },
                { label: "Passed", value: passedCaseCount ?? "—", filter: "passed" },
                { label: "Failed", value: failedCaseCount ?? "—", filter: "failed" },
                { label: "Not complete", value: incompleteCaseCount ?? "—", filter: "incomplete" },
              ] as const).map(({ label, value, filter }) => <Grid item xs={3} key={label}>
                <Button fullWidth disabled={!analysis || (filter !== "all" && !hasOutcomeMetrics)} onClick={() => openCaseOutcome(filter)} title={`Open ${String(label).toLowerCase()} test cases`} sx={{ p: .7, minWidth: 0, minHeight: 54, borderRadius: 1.5, bgcolor: "var(--design-surface-subtle)", display: "flex", flexDirection: "column", alignItems: "flex-start", justifyContent: "center", textTransform: "none", color: "text.primary", "&:hover .autopilot-metric-value": { textDecoration: "underline" } }}>
                  <Typography variant="caption" color="text.secondary" noWrap>{label}</Typography><Typography className="autopilot-metric-value" variant="h6" fontWeight={800} lineHeight={1.1}>{value}</Typography>
                </Button>
              </Grid>)}
            </Grid>
            <Stack direction="row" spacing={.6} useFlexGap flexWrap="wrap" sx={{ mt: .9 }}>
              {analysis ? <>
                <Button size="small" variant="text" onClick={() => { setJourneyFilter("all"); setSuiteOutcomeFilter("all"); scrollToSection("autopilot-test-coverage"); }} title="Open the planned journeys">{stats?.journeys ?? 0} journeys</Button>
                <Button size="small" variant="text" onClick={() => scrollToSection("autopilot-runtime-discovery")} disabled={!discovery} title="Open observed screens">{discovery?.screen_count ?? 0} screens</Button>
              </> : <Typography variant="caption" color="text.secondary">Your test coverage will appear here after analysis.</Typography>}
            </Stack>
          </CardContent>
        </Card>
      </Grid>
      <Grid item xs={12} md={4}>
        <Card className="autopilot-glass autopilot-compact" variant="outlined" sx={{ height: "100%", borderRadius: 3 }}>
          <CardContent>
            <Stack direction="row" spacing={.7} alignItems="center"><SmartToyOutlinedIcon color="primary" fontSize="small" /><Typography variant="subtitle2" fontWeight={800}>AI assistant</Typography><Chip size="small" label={analysis?.ai_enrichment_used ? "AI enriched" : analysis ? "Evidence-based" : "Ready"} color={analysis?.ai_enrichment_used ? "primary" : "default"} variant="outlined" sx={{ ml: "auto" }} /></Stack>
            <Typography variant="body2" color="text.secondary" sx={{ mt: .8, display: "-webkit-box", WebkitBoxOrient: "vertical", WebkitLineClamp: 2, overflow: "hidden", minHeight: 38 }}>
              {analysis?.app_summary || "Autopilot will map the supplied target, use your chosen context, and distinguish observed evidence from assumptions."}
            </Typography>
            <Stack direction="row" spacing={.6} alignItems="center" sx={{ mt: .6 }}>
              <Chip size="small" label={analysis ? contextBadge.label : `Context: ${contextSource}`} color={analysis?.context_considered ? "success" : "default"} variant="outlined" />
              <Tooltip title="Improve the brief using the selected profile, target, project documents and available public signals."><InfoOutlinedIcon sx={{ fontSize: 16, color: "text.secondary" }} /></Tooltip>
            </Stack>
          </CardContent>
        </Card>
      </Grid>
    </Grid>

    <Grid container spacing={1.1}>
      <Grid item xs={12} lg={6}>
        <Card className="autopilot-glass autopilot-compact" variant="outlined" sx={{ height: "100%", borderRadius: 3 }}>
          <CardContent>
            <Stack direction="row" justifyContent="space-between" alignItems="center"><Stack direction="row" spacing={.7} alignItems="center"><FactCheckOutlinedIcon color="primary" fontSize="small" /><Typography variant="subtitle2" fontWeight={800}>Generated test plan</Typography></Stack><Stack direction="row" spacing={.5} alignItems="center">{effectivePlan?.editable && <Button size="small" onClick={openPlanEditor} disabled={workflowBusy || discoveryBusy}>Edit plan</Button>}<Button size="small" onClick={() => openCaseOutcome("all")} disabled={!analysis}>View cases</Button></Stack></Stack>
            {visibleJourneyPreview.length ? <Stack spacing={.55} sx={{ mt: .8 }}>{visibleJourneyPreview.map(([journey, count]) => <Stack key={journey} direction="row" spacing={.8} alignItems="center" sx={{ p: .35, pl: .6, borderRadius: 1.5, bgcolor: "var(--design-surface-subtle)" }}><AccountTreeOutlinedIcon sx={{ fontSize: 16, color: "primary.main" }} /><Button size="small" variant="text" onClick={() => openJourneyCases(journey)} title={`Show ${journey} test cases`} sx={{ flex: 1, minWidth: 0, justifyContent: "flex-start", textTransform: "none", fontWeight: 700 }}><Typography variant="caption" fontWeight={700} noWrap>{journey}</Typography></Button><Button size="small" variant="text" onClick={() => openJourneyCases(journey)} title={`Show ${count} ${count === 1 ? "case" : "cases"} in ${journey}`} sx={{ minWidth: 0, px: .5, height: 24 }}>{count} {count === 1 ? "case" : "cases"}</Button></Stack>)}</Stack> : <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1 }}>Journeys appear here when Autopilot analyzes the target.</Typography>}
          </CardContent>
        </Card>
      </Grid>
      <Grid item xs={12} sm={6} lg={3}>
        <Card className="autopilot-glass autopilot-compact" variant="outlined" sx={{ height: "100%", borderRadius: 3 }}>
          <CardContent>
            <Stack direction="row" spacing={.7} alignItems="center"><AutoAwesomeIcon color="primary" fontSize="small" /><Typography variant="subtitle2" fontWeight={800}>Discovery confidence</Typography></Stack>
            <Stack direction="row" spacing={1.2} alignItems="center" sx={{ mt: 1 }}>
              <Box sx={{ position: "relative", display: "inline-flex" }}><CircularProgress variant="determinate" value={confidencePercent ?? 0} size={56} thickness={5} sx={{ color: confidencePercent === null ? "divider" : "primary.main" }} /><Box sx={{ position: "absolute", inset: 0, display: "grid", placeItems: "center" }}><Typography variant="caption" fontWeight={800}>{confidencePercent === null ? "—" : `${confidencePercent}%`}</Typography></Box></Box>
              <Box><Typography variant="caption" color="text.secondary" display="block">Observed map</Typography><Typography variant="body2" fontWeight={800}>{effectiveApplicationMap ? `${effectiveApplicationMap.screens.length} screens · ${effectiveApplicationMap.controls_count} controls` : "Waiting for discovery"}</Typography></Box>
            </Stack>
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .8 }}>{effectiveApplicationMap ? "Confidence is based on the observed application map." : "We show a score only after runtime evidence exists."}</Typography>
          </CardContent>
        </Card>
      </Grid>
      <Grid item xs={12} sm={6} lg={3}>
        <Card className="autopilot-glass autopilot-compact" variant="outlined" sx={{ height: "100%", borderRadius: 3 }}>
          <CardContent>
            <Stack direction="row" spacing={.7} alignItems="center"><PlayArrowRoundedIcon color="primary" fontSize="small" /><Typography variant="subtitle2" fontWeight={800}>Next actions</Typography></Stack>
            <Stack spacing={.55} sx={{ mt: .8 }}>
              <Button size="small" variant="outlined" onClick={openScopeSetup} startIcon={<AutoAwesomeIcon />}>{analysis ? "Refine scope" : "Choose target"}</Button>
              {analysis?.checkpoint_stage === "ready_for_discovery" && currentExecutionTarget?.provider === "local_runner" && runtimeTargetIssue && (
                <Typography variant="caption" color="text.secondary">Analysis is ready. {runtimeTargetIssue}</Typography>
              )}
              {analysis && planAwaitingApproval && <Button size="small" variant="contained" onClick={() => { void approvePlanAndDiscover(); }} disabled={workflowBusy || discoveryBusy || executionUnavailable} startIcon={<TravelExploreOutlinedIcon />}>Approve &amp; discover</Button>}
              {analysis && !planAwaitingApproval && <>
                <Button size="small" variant="contained" onClick={() => runSafeSmokeOnly ? void runSmoke() : void runSuite()} disabled={runSafeSmokeOnly ? executionUnavailable || !discoveryVerifiedForExecution(discovery) : !casesRunnable} startIcon={deviceWorkBusy ? <CircularProgress size={14} color="inherit" /> : <PlayArrowRoundedIcon />}>
                  {runSafeSmokeOnly ? "Run smoke check" : "Run all eligible cases"}
                </Button>
                {!runSafeSmokeOnly && discoverySupportsPromptReplay(discovery, analysis.tests) && <Button size="small" variant="outlined" onClick={() => void runSuite(analysis.job_id, { bucket: "permissions" })} disabled={executionUnavailable} startIcon={<PlayArrowRoundedIcon />}>Run prompt branches</Button>}
              </>}
            </Stack>
          </CardContent>
        </Card>
      </Grid>
    </Grid>

    <Accordion id="autopilot-scope" className="autopilot-glass" variant="outlined" expanded={scopeExpanded} onChange={(_, expanded) => setScopeExpanded(expanded)} sx={{ borderRadius: "16px !important", overflow: "hidden", "&::before": { display: "none" }, scrollMarginTop: 16 }}>
      <AccordionSummary expandIcon={<ExpandMoreRoundedIcon />} aria-controls="autopilot-scope-content" id="autopilot-scope-header" sx={{ px: { xs: 1.25, md: 1.75 }, minHeight: 58, "& .MuiAccordionSummary-content": { my: .8 } }}>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ minWidth: 0, flex: 1 }}>
          <Box sx={{ width: 36, height: 36, display: "grid", placeItems: "center", borderRadius: 1.5, bgcolor: "var(--design-primary-soft)", color: "primary.main" }}><FolderOutlinedIcon fontSize="small" /></Box>
          <Box sx={{ minWidth: 0, flex: 1 }}><Typography variant="subtitle2" fontWeight={800}>Target &amp; scope</Typography><Typography variant="caption" color="text.secondary" noWrap>{selectedProfile.name} · {activeTargetKind === "ios" ? "iOS" : activeTargetKind === "web" ? "Web" : "Android"} · {targetName}</Typography></Box>
          <Chip size="small" label={targetIsSelected ? "Target selected" : "Setup needed"} color={targetIsSelected ? "success" : "warning"} variant="outlined" sx={{ mr: 1 }} />
        </Stack>
      </AccordionSummary>
      <AccordionDetails id="autopilot-scope-content" sx={{ px: { xs: 1.25, md: 1.75 }, pt: 0, pb: 1.5 }}>
    <Paper variant="outlined" sx={{ p: { xs: 1.25, md: 1.5 }, borderRadius: 2, bgcolor: "var(--design-surface-subtle)" }}>
      <Box sx={{ mb: 1.75 }}>
        <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5} alignItems={{ sm: "center" }} justifyContent="space-between">
          <Box>
            <Typography variant="overline" color="primary" fontWeight={800} letterSpacing={1}>1 · Scope</Typography>
            <Typography variant="body2" color="text.secondary">Choose a domain profile; Autopilot uses it to focus coverage and reporting.</Typography>
          </Box>
          <Chip size="small" label={`Profile: ${selectedProfile.name}`} color="primary" variant="outlined" />
        </Stack>
        <Grid container spacing={1.25} alignItems="center" sx={{ mt: .25 }}>
          <Grid item xs={12} md={5}>
            <FormControl fullWidth size="small" disabled={busy || contextBusy}>
              <InputLabel id="autopilot-profile-label">Profile category</InputLabel>
              <Select labelId="autopilot-profile-label" label="Profile category" value={selectedProfile.id} onChange={(event) => selectProfile(event.target.value)}>
                {profiles.map((profile) => <MenuItem key={profile.id} value={profile.id}>{profile.name}</MenuItem>)}
              </Select>
            </FormControl>
          </Grid>
          <Grid item xs={12} md={7}>
            <Typography variant="body2" color="text.secondary">{selectedProfile.description}</Typography>
          </Grid>
        </Grid>
      </Box>
      <Grid container spacing={1.25} sx={{ mb: 1.5 }}>
        <Grid item xs={12} md={4}>
          <FormControl fullWidth size="small" disabled={busy || contextBusy}>
            <InputLabel id="autopilot-target-label">Target type</InputLabel>
            <Select labelId="autopilot-target-label" label="Target type" value={targetKind} onChange={(event) => {
               const next = event.target.value as TargetKind;
               setTargetKind(next);
               setFile(null); setSelectedUploadId(""); resetResult();
               if (instructionsJobId.current) resetRunInstructions();
               // Switching target starts a new surface. Always replace the
               // old target identity in the brief instead of carrying a
               // previously loaded APK/URL context into this run.
               setContext(contextForTarget(selectedProfile, next, null, next === "web" ? targetUrl : null));
               setContextSource("default");
            }}>
              <MenuItem value="web">Web</MenuItem>
              <MenuItem value="android">Android</MenuItem>
              <MenuItem value="ios">iOS</MenuItem>
            </Select>
          </FormControl>
        </Grid>
        {targetKind === "web" && <Grid item xs={12} md={8}><TextField fullWidth size="small" label="Website URL" placeholder="https://qa.example.com" value={targetUrl} disabled={busy} onChange={(event) => {
          const nextUrl = event.target.value;
          setTargetUrl(nextUrl);
          if (contextSource === "default" || instructionsJobId.current) {
            setContext(contextForTarget(selectedProfile, "web", null, nextUrl));
            setContextSource("default");
          }
          if (instructionsJobId.current) resetRunInstructions();
          resetResult();
        }} helperText="Use a reachable non-production URL; credentials stay in approved setup references." /></Grid>}
        {targetKind === "android" && <Grid item xs={12} md={8}>
          <TextField select fullWidth size="small" id="autopilot-execution-provider" label="Execution provider"
            value={androidProvider} disabled={deviceWorkBusy} SelectProps={{ displayEmpty: true }} InputLabelProps={{ shrink: true }}
            onChange={(event) => {
              setAndroidProvider(event.target.value as AndroidProvider);
              setError("");
            }}>
            <MenuItem value="" disabled>Choose a provider</MenuItem>
            <MenuItem value="local_runner">Local Runner</MenuItem>
            <MenuItem value="browserstack">BrowserStack</MenuItem>
          </TextField>
        </Grid>}
        {targetKind === "ios" && <Grid item xs={12} md={8}>
          <TextField fullWidth size="small" label="Execution provider" value="BrowserStack" InputProps={{ readOnly: true }} />
        </Grid>}
        {startExecutionTarget?.provider === "local_runner" && <Grid item xs={12} md={8}>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1}>
            <TextField select fullWidth size="small" id="autopilot-local-device" label="Android device"
              value={selectedPairedDevice?.value ?? pairedDeviceValue} disabled={deviceWorkBusy}
              onChange={(event) => { setPairedDeviceValue(event.target.value); setError(""); }}>
              <MenuItem value="" disabled>Choose a paired device</MenuItem>
              {pairedDeviceValue && !selectedPairedDevice && <MenuItem value={pairedDeviceValue} disabled>{pairedDeviceValue.split("/").pop()} (offline)</MenuItem>}
              {pairedDevices.map((device) => <MenuItem key={device.value} value={device.value}>{device.label}</MenuItem>)}
            </TextField>
            <Button size="small" sx={{ whiteSpace: "nowrap" }} disabled={deviceWorkBusy} onClick={() => void localRunners.refetch()}>Refresh devices</Button>
          </Stack>
        </Grid>}
        {targetKind !== "web" && startExecutionTarget?.provider === "browserstack" && <Grid item xs={12} md={8}>
          <Box component="details">
            <Typography component="summary" variant="body2" sx={{ cursor: "pointer" }}>
              BrowserStack device · {cloudDevices[targetKind].name || "Choose a device"}{cloudDevices[targetKind].version ? ` · ${cloudDevices[targetKind].version}` : ""}
            </Typography>
            <Stack direction={{ xs: "column", sm: "row" }} spacing={1} sx={{ mt: 1 }}>
              <TextField fullWidth size="small" label="Device name" value={cloudDevices[targetKind].name} disabled={deviceWorkBusy}
                onChange={(event) => setCloudDevices((current) => ({ ...current, [targetKind]: { ...current[targetKind], name: event.target.value } }))} />
              <TextField fullWidth size="small" label="OS version" value={cloudDevices[targetKind].version} disabled={deviceWorkBusy}
                onChange={(event) => setCloudDevices((current) => ({ ...current, [targetKind]: { ...current[targetKind], version: event.target.value } }))} />
            </Stack>
          </Box>
        </Grid>}
      </Grid>
      <Grid container spacing={2}>
        <Grid item xs={12} md={5}><Stack spacing={1.25}>
          {targetKind !== "web" && <RepositoryAssetPicker
            projectId={selectedProjectId}
            value={selectedUploadId}
            assets={storedApks}
            assetsLoading={repositoryLoading}
            assetsError={mobileAssets.isError}
            extensions={["apk", "ipa"]}
            cacheKey="autopilot-mobile-assets"
            label="Existing APK / IPA from repository"
            emptyLabel="Upload a new build"
            helperText="Choose a build already stored for this project, or upload a new one below."
            onChange={(value, selected) => {
               setSelectedUploadId(value);
               if (selected) {
                 setFile(null);
                 const nextTarget = repositoryAssetExtension(selected) === "ipa" ? "ios" : "android";
                 setTargetKind(nextTarget);
                 setContext(contextForTarget(selectedProfile, nextTarget, selected.filename.replace(/\.(apk|ipa)$/i, "")));
                 setContextSource("default");
               }
              if (!analysis) resetResult(); else setError("");
            }}
            disabled={busy || contextBusy}
            onOpenRepository={() => navigate("/test-data/documents")}
          />}
           {targetKind !== "web" && (selectedStoredApk ? <Box sx={{ border: "1px solid", borderColor: "primary.main", borderRadius: 2, p: 1.5, bgcolor: "action.hover" }}><Stack direction="row" spacing={1} alignItems="center"><FolderOutlinedIcon color="primary" fontSize="small" /><Box sx={{ minWidth: 0 }}><Typography variant="body2" fontWeight={800} noWrap>{selectedStoredApk.filename}</Typography><Typography variant="caption" color="text.secondary">Stored {selectedStoredApk.extension.toUpperCase()} · {formatBytes(selectedStoredApk.size_bytes)}</Typography></Box></Stack><Button size="small" sx={{ mt: .75 }} onClick={() => navigate("/test-data/documents")}>Open repository</Button></Box>
           : <Box sx={{ border: "1px dashed", borderColor: file ? "primary.main" : "divider", borderRadius: 2, p: 1.75, textAlign: "center", bgcolor: "action.hover" }}><CloudUploadOutlinedIcon sx={{ fontSize: 32, color: "primary.main" }} /><Typography variant="body2" fontWeight={700} display="block">{file?.name || `Choose a ${targetKind === "ios" ? "iOS IPA" : "Android APK"}`}</Typography>{file && <Typography variant="caption" color="text.secondary">{formatBytes(file.size)}</Typography>}<Box sx={{ mt: 1 }}><Button component="label" variant="outlined" disabled={busy}>Choose build<input hidden type="file" accept=".apk,.ipa,application/vnd.android.package-archive,application/octet-stream" onChange={onFile} /></Button></Box></Box>)}
        </Stack></Grid>
        <Grid item xs={12} md={7}>
          <TextField fullWidth multiline minRows={6} maxRows={12} inputProps={{ maxLength: 8000, spellCheck: false }}
            label="Run instructions" autoComplete="off" disabled={deviceWorkBusy}
            placeholder="Edit the brief to describe what Autopilot should test."
            value={runInstructions} onChange={(event) => setRunInstructions(event.target.value)}
            helperText="Change Modules: All to a name such as Modules: Login. Add optional UAT inputs on separate lines, for example User ID: …, Password: …, Login data: Member number = …, or Test data: Search term = …." />
          {!!analysis?.scope_modules?.length && <Typography variant="body2" sx={{ mt: .75 }}>
            Last run scope · {analysis.scope_modules.join(", ")} only
          </Typography>}
          {setup?.job_id === analysis?.job_id && !!setup?.saved_inputs?.some((item) => item.job_id === setup.job_id && item.has_value) &&
            <Button size="small" onClick={() => navigate("/test-data/uploads")}>Open Test Data</Button>}
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} sx={{ mt: 1 }}>
            <Button size="small" variant="outlined" onClick={resetToDefaultBrief} disabled={busy || contextBusy}>Reset to default brief</Button>
            <Button size="small" variant="outlined" onClick={() => void generateContext(context.trim() ? "improve" : "generate")} disabled={contextBusy} startIcon={contextBusy ? <CircularProgress size={14} /> : <AutoAwesomeIcon />}>{contextBusy ? "Writing context…" : context.trim() ? "Improve with AI" : "Generate with AI"}</Button>
            <Chip size="small" label={`Context: ${contextSource}`} color={contextSource === "ai" ? "primary" : "default"} variant="outlined" />
          </Stack>
          {contextNotice && <Alert severity="info" sx={{ mt: 1.5 }}>{contextNotice}</Alert>}
          {contextScope && <Card variant="outlined" sx={{ mt: 1.5, bgcolor: "action.hover" }}><CardContent sx={{ p: 1.25, "&:last-child": { pb: 1.25 } }}>
            <Stack direction="row" spacing={.75} alignItems="center" justifyContent="space-between">
              <Box><Typography variant="subtitle2" fontWeight={800}>Scope preview</Typography><Typography variant="caption" color="text.secondary">This is the short coverage plan created from your brief, documents and public signals.</Typography></Box>
              <Tooltip title={contextScope.authentication_gate}><InfoOutlinedIcon fontSize="small" color="action" /></Tooltip>
            </Stack>
            <Typography variant="body2" sx={{ mt: .75 }}>{contextScope.summary}</Typography>
            <Stack direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .75 }}>{[...contextScope.functional_scope, ...contextScope.non_functional_scope].slice(0, 8).map((item) => <Chip key={item} size="small" label={item} variant="outlined" />)}</Stack>
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .75 }}>Requested: {contextScope.requested_test_types.join(" · ") || "Core journeys"} · Documents: {contextScope.document_sections.length} · Public signals: {contextScope.sources.filter((item) => item.kind === "internet").length}</Typography>
          </CardContent></Card>}
           <Tooltip title="The target and brief guide coverage. Claims stay separate from observed evidence; missing metrics remain pending." placement="bottom-start"><Typography variant="caption" color="text.secondary" sx={{ display: "block", mt: 1, cursor: "help", textDecoration: "underline", textDecorationStyle: "dotted" }}>How this run is scoped</Typography></Tooltip>
          <Stack sx={{ mt: 1 }} spacing={.25}>
            <Box>
              <FormControlLabel control={<Checkbox size="small" checked={reuseExistingTestData} disabled={deviceWorkBusy} onChange={(event) => setReuseExistingTestData(event.target.checked)} />} label="Use saved Test Data" />
              <FormControlLabel control={<Checkbox size="small" checked={saveInitialInputsForReuse} disabled={deviceWorkBusy} onChange={(event) => setSaveInitialInputsForReuse(event.target.checked)} />} label="Save other inputs to Test Data" />
            </Box>
            <FormControlLabel control={<Checkbox size="small" checked={runSafeSmokeOnly} disabled={deviceWorkBusy} onChange={(event) => setRunSafeSmokeOnly(event.target.checked)} />} label="Run safe smoke only" />
            <Typography variant="caption" color="text.secondary" sx={{ pl: 4 }}>Leave unchecked to run every eligible case.</Typography>
          </Stack>
          {startTargetIssue && <Alert severity="info" sx={{ mt: 1 }} action={
            startExecutionTarget?.provider === "local_runner"
              ? localRunners.isSuccess && !pairedRunners.length && selectedProjectId
                ? <LocalRunnerPairing key={selectedProjectId} projectId={selectedProjectId} projectName={selectedProject?.name} />
                : <Button size="small" color="inherit" onClick={() => navigate("/execution")}>Test Execution</Button>
              : startExecutionTarget?.provider === "browserstack" && executionProviders.isError
                ? <Button size="small" color="inherit" onClick={() => void executionProviders.refetch()}>Retry</Button>
                : undefined
          }>
            {startTargetIssue}
            {startExecutionTarget?.provider === "local_runner" && " You can start analysis now and continue to device discovery when ready."}
          </Alert>}
          <Stack direction={{ xs: "column", sm: "row" }} spacing={2} alignItems={{ sm: "center" }} sx={{ mt: 2 }}>
            <Button disabled={!targetIsSelected || deviceWorkBusy || !selectedProjectId || (!checkpointWaiting && Boolean(startAnalysisIssue))} onClick={checkpointWaiting ? () => openSetup() : () => void analyze()} variant="contained" size="large" startIcon={busy || resumeBusy ? <CircularProgress size={18} color="inherit" /> : <AutoAwesomeIcon />}>{analysisButtonLabel}</Button>
            {analysis && <Button disabled={deviceWorkBusy || !selectedProjectId || Boolean(startAnalysisIssue)} onClick={startRerun} variant="outlined" size="large">Rerun this analysis</Button>}
          </Stack>
        </Grid>
      </Grid>
      <RepositoryDocumentsPicker
        projectId={selectedProjectId}
        selectedIds={selectedDocumentAssetIds}
        onSelectionChange={setSelectedDocumentAssetIds}
        sourceModule="autopilot"
        title="Supporting project documents (optional)"
        description="Reuse requirements, API contracts, test plans and other repository documents as bounded context for this Autopilot run."
        compact
        onOpenRepository={() => navigate("/test-data/documents")}
      />
      {resumeBusy && <Alert severity="info" sx={{ mt: 1.5 }}>Inputs saved. Autopilot is resuming this analysis now; Runtime Discovery will start automatically when validation completes.</Alert>}
      {documentAnalysisRunId && <Alert severity="info" sx={{ mt: 1.5 }}>
        Document Intelligence baseline attached. Static document findings guide coverage; runtime pass/fail is established only after execution.
      </Alert>}
    {busy && <Box sx={{ mt: 2 }}><Box sx={{ height: 4, borderRadius: 2, overflow: "hidden", bgcolor: "action.hover" }}><Box sx={{ height: "100%", width: `${Math.min(99, Math.max(3, analysisProgress))}%`, bgcolor: "primary.main", transition: "width .4s ease" }} /></Box><Typography variant="caption" color="text.secondary">{analysisStage === "complete" ? "finalizing" : analysisStage.replaceAll("_", " ")} · {Math.min(99, Math.max(3, analysisProgress))}%</Typography></Box>}
    </Paper>
      </AccordionDetails>
    </Accordion>

    {!analysis && <Alert severity="info" action={<Button color="inherit" size="small" onClick={openScopeSetup}>Choose target</Button>}>
      Start with a website URL or an app build. Autopilot will add coverage and evidence here as it progresses.
    </Alert>}

    {reportTabs.length > 0 && !report && <Card variant="outlined" sx={{ borderRadius: 3 }}><CardContent>
      <Typography variant="h6" fontWeight={800}>Test &amp; Audit Report</Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mt: .35, mb: 1.5 }}>Choose a report tab to reopen its isolated analysis and evidence.</Typography>
      <ReportTabs reportTabs={reportTabs} profiles={profiles} activeReportTabKey={activeReportTabKey} loading={reportTabsLoading} disabled={busy} onSelect={(reportTab) => { void selectReportTab(reportTab); }} />
    </CardContent></Card>}

    {error && <Alert severity="error">{error}</Alert>}

    {analysis && pendingCheckpointRequests.length > 0 && <Alert
      severity="warning"
      action={<Button color="inherit" size="small" onClick={() => openSetup()} disabled={suiteBusy || resumeBusy || discoveryBusy}>Review inputs</Button>}
    >
      Analysis is paused for {pendingCheckpointRequests.length} required input{pendingCheckpointRequests.length === 1 ? "" : "s"}.
      Provide, skip, reuse or generate the non-production data before dependent tests continue.
    </Alert>}

    {analysis && stats && <>
            {report && <ResultSection
        id="autopilot-report"
        title={report.report_title}
        description={`${report.role} · ${report.prepared_for} · ${report.last_run_at ? new Date(report.last_run_at).toLocaleString() : "Awaiting execution"}`}
        icon={<FactCheckOutlinedIcon fontSize="small" />}
        action={<Chip size="small" label={`RELEASE: ${report.recommendation.replaceAll("_", "-")}`} color={report.recommendation === "NO_GO" ? "error" : reportPending ? "info" : "warning"} sx={{ fontWeight: 800 }} />}
        expanded={resultSections["autopilot-report"] || false}
        onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-report": expanded }))}
      >
        <CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
          <Stack direction="row" justifyContent="flex-end" sx={{ mb: .5 }}>
            <Tooltip title="Delete this report"><IconButton size="small" color="error" aria-label="Delete this Test and Audit Report" onClick={() => setDeleteReportOpen(true)} disabled={busy || deleteReportBusy}><CloseRoundedIcon /></IconButton></Tooltip>
          </Stack>
          <ReportTabs reportTabs={reportTabs} profiles={profiles} activeReportTabKey={activeReportTabKey} loading={reportTabsLoading} disabled={busy} onSelect={(reportTab) => { void selectReportTab(reportTab); }} />
          <Alert severity={report.recommendation === "NO_GO" ? "error" : reportPending ? "info" : "warning"} sx={{ mt: 2 }}><b>{report.recommendation.replaceAll("_", "-")}</b> — {report.rationale}</Alert>
          {reportPending ? <ResultDisclosure id="autopilot-report-pending" title="Assessment status" meta="Pending"><Typography variant="body2" color="text.secondary">Run outcomes appear in the coverage summary after execution.</Typography></ResultDisclosure>
            : <Button sx={{ mt: 1.5 }} onClick={() => scrollToSection("autopilot-test-coverage")}>View cases and outcomes</Button>}
          {(report.evidence_assets || []).length > 0 && <Box component="details" id="autopilot-report-evidence" data-autopilot-section="autopilot-report-evidence" sx={{ mt: 1.5, p: 1.25, border: "1px solid", borderColor: "divider", borderRadius: 2, bgcolor: "action.hover", scrollMarginTop: 16, "& > summary::-webkit-details-marker": { display: "none" } }}>
            <Stack component="summary" direction="row" spacing={.75} alignItems="center" sx={{ cursor: "pointer", listStyle: "none" }}><Typography variant="subtitle2" fontWeight={800} sx={{ flex: 1 }}>Evidence</Typography><Chip size="small" label={`${(report.evidence_assets || []).length} assets`} variant="outlined" /><ExpandMoreRoundedIcon fontSize="small" color="action" /></Stack>
            <Stack id="autopilot-report-evidence-list" direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .9, scrollMarginTop: 16 }}>
              {(report.evidence_assets || []).map((asset) => <Button key={asset.asset_id} size="small" variant="outlined" startIcon={<DownloadOutlinedIcon />} onClick={() => { void downloadSuiteEvidence(asset); }} title={asset.title || asset.filename}>{evidenceAssetLabel(asset.kind)}{asset.bucket ? ` · ${testBucketLabel[asset.bucket]}` : ""}</Button>)}
            </Stack>
          </Box>}
          {report.scope && <Button size="small" sx={{ mt: 1 }} onClick={() => scrollToSection("autopilot-scope-summary")}>Review scope and sources</Button>}
          {!reportPending && report.executive_findings.length > 0 && <ResultDisclosure id="autopilot-report-findings" title="Executive findings" meta={`${report.executive_findings.length} findings`}><Stack spacing={.5}>{report.executive_findings.map((finding) => <Typography key={finding} variant="body2">• {finding}</Typography>)}</Stack></ResultDisclosure>}
          {report.reported_issues.length > 0 && <ResultDisclosure id="autopilot-report-reported-issues" title="Reported issues" meta="Unverified"><Alert severity="warning"><b>Context-reported status (unverified):</b><Stack spacing={.25} sx={{ mt: .5 }}>{report.reported_issues.map((issue) => <Typography key={issue} variant="body2">• {issue}</Typography>)}</Stack></Alert></ResultDisclosure>}
          {!reportPending && <>
            <ResultDisclosure id="autopilot-report-application" title="Application overview">
              <Grid container spacing={1.5}>
                <Grid item xs={6} md={3}><Typography variant="caption" color="text.secondary">Application</Typography><Typography fontWeight={700}>{report.application_overview.name}</Typography></Grid>
                <Grid item xs={6} md={3}><Typography variant="caption" color="text.secondary">Publisher</Typography><Typography fontWeight={700}>{report.application_overview.publisher}</Typography></Grid>
                <Grid item xs={6} md={3}><Typography variant="caption" color="text.secondary">Package / version</Typography><Typography variant="body2" sx={{ wordBreak: "break-all" }}>{report.application_overview.package_name} · {report.application_overview.version}</Typography></Grid>
                <Grid item xs={6} md={3}><Typography variant="caption" color="text.secondary">Regulatory scope</Typography><Typography variant="body2">{report.application_overview.regulatory_bodies.join(", ")}</Typography></Grid>
                <Grid item xs={12}><Typography variant="caption" color="text.secondary">Core capabilities</Typography><Typography variant="body2">{report.application_overview.core_features.join(" · ")}</Typography></Grid>
              </Grid>
            </ResultDisclosure>
            {!!report.business_findings?.length && <ResultDisclosure id="autopilot-business-findings" title="Findings and business feedback"
              meta={`${report.business_findings.filter((item) => !item.answer).length} need review`}>
              <Stack spacing={1.25}>
                {report.business_findings.map((finding) => (
                  <Paper key={finding.id} variant="outlined" sx={{ p: 1.25 }}>
                    <Typography fontWeight={700}>{finding.title}</Typography>
                    <Typography variant="body2" color="text.secondary">{finding.detail}</Typography>
                    {!!finding.evidence_asset_ids.length && (
                      <Button size="small" onClick={() => void downloadSuiteEvidence({ asset_id: finding.evidence_asset_ids[0] })}>
                        Download evidence
                      </Button>
                    )}
                    {finding.answer ? (
                      <Typography variant="body2" sx={{ mt: 1 }}>Expected behavior · {finding.answer.expected_behavior}</Typography>
                    ) : <Typography variant="body2" sx={{ mt: 1 }}>{finding.question}</Typography>}
                    {businessDraft?.jobId === analysis.job_id && businessDraft.findingId === finding.id ? (
                      <Stack spacing={1} sx={{ mt: 1 }}>
                        <TextField size="small" label="Expected behavior" multiline minRows={2} value={businessDraft.expected}
                          inputProps={{ maxLength: 1500 }}
                          onChange={(event) => setBusinessDraft({ ...businessDraft, expected: event.target.value })} />
                        <TextField size="small" label="Exact text to verify (optional)" value={businessDraft.visibleText}
                          inputProps={{ maxLength: 240 }}
                          onChange={(event) => setBusinessDraft({ ...businessDraft, visibleText: event.target.value })} />
                        <Stack direction="row" spacing={1}>
                          <Button size="small" variant="contained" onClick={() => void saveBusinessAnswer()}
                            disabled={businessBusy || !businessDraft.expected.trim()}>Save answer</Button>
                          <Button size="small" onClick={() => setBusinessDraft(null)} disabled={businessBusy}>Cancel</Button>
                        </Stack>
                      </Stack>
                    ) : (
                      <Button size="small" onClick={() => setBusinessDraft({
                        jobId: analysis.job_id, findingId: finding.id,
                        expected: finding.answer?.expected_behavior || "", visibleText: finding.answer?.visible_text || "",
                      })}>{finding.answer ? "Edit answer" : "Add expected behavior"}</Button>
                    )}
                  </Paper>
                ))}
              </Stack>
            </ResultDisclosure>}
            <ResultDisclosure id="autopilot-report-functional" title="Functional checks" meta={`${report.functional_testing.length} checks`}><ReportChecksTable checks={report.functional_testing} /></ResultDisclosure>
            <ResultDisclosure id="autopilot-report-quality" title="Quality checks" meta={`${report.non_functional_testing.length} checks`}><ReportChecksTable checks={report.non_functional_testing} /></ResultDisclosure>
            <ResultDisclosure id="autopilot-report-compliance" title="Audit and compliance" meta={`${report.compliance_verification.length} checks`}><ReportChecksTable checks={report.compliance_verification} /></ResultDisclosure>
            <ResultDisclosure id="autopilot-report-risks" title="Risk matrix" meta={`${report.risk_matrix.length} risks`}><ReportRiskTable risks={report.risk_matrix} /></ResultDisclosure>
            <ResultDisclosure id="autopilot-report-recommendations" title="Recommended next steps" meta={`${report.recommendations.length} items`}><Stack spacing={.5}>{report.recommendations.map((item) => <Typography key={item} variant="body2">• {item}</Typography>)}</Stack></ResultDisclosure>
            <ResultDisclosure id="autopilot-report-basis" title="Evidence basis" meta={`${report.evidence.length} sources`}><Typography variant="body2" color="text.secondary">{report.evidence.join(" · ")}</Typography></ResultDisclosure>
          </>}
        </CardContent>
      </ResultSection>}

{analysis.warnings.length > 0 && <Alert severity="warning">{analysis.warnings.join(" ")}</Alert>}
      <ResultSection
        id="autopilot-app-intelligence"
        title="Application details & guardrails"
        description={`${analysis.app_name || "Application"} · ${analysis.inferred_domain} · ${analysis.version_name || "version not identified"}`}
        icon={<AccountTreeOutlinedIcon fontSize="small" />}
        action={<Chip size="small" label="Review details" variant="outlined" />}
        expanded={resultSections["autopilot-app-intelligence"] || false}
        onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-app-intelligence": expanded }))}
      >
        <Grid container spacing={2}>
         <Grid item xs={12} lg={8}><Card variant="outlined" sx={{ height: "100%" }}><CardContent><Stack direction="row" spacing={1} alignItems="center"><AccountTreeOutlinedIcon color="primary" /><Typography variant="h6" fontWeight={800}>Application intelligence</Typography></Stack><Typography sx={{ mt: 1.5 }}>{analysis.app_summary}</Typography><Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" sx={{ mt: 1.5 }}><Chip size="small" label={contextBadge.label} color={contextBadge.color} variant="outlined" /><Chip size="small" label={aiBadge.label} color={aiBadge.color} variant="outlined" /></Stack>{analysis.analysis_basis && analysis.analysis_basis.length > 0 && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1 }}>Basis: {analysis.analysis_basis.join(" · ")}</Typography>}<Divider sx={{ my: 2 }} /><Grid container spacing={2}><Grid item xs={6} md={4}><Typography variant="caption" color="text.secondary">Application</Typography><Typography fontWeight={700}>{analysis.app_name || "Unknown"}</Typography></Grid><Grid item xs={6} md={4}><Typography variant="caption" color="text.secondary">Domain</Typography><Typography fontWeight={700}>{analysis.inferred_domain}</Typography></Grid><Grid item xs={6} md={4}><Typography variant="caption" color="text.secondary">Version</Typography><Typography fontWeight={700}>{analysis.version_name || "—"}</Typography></Grid><Grid item xs={12} md={6}><Typography variant="caption" color="text.secondary">Package</Typography><Typography sx={{ wordBreak: "break-all" }}>{analysis.package_name || "—"}</Typography></Grid><Grid item xs={12} md={6}><Typography variant="caption" color="text.secondary">Main activity</Typography><Typography sx={{ wordBreak: "break-all" }}>{analysis.main_activity || "—"}</Typography></Grid></Grid></CardContent></Card></Grid>
        <Grid item xs={12} lg={4}><Card variant="outlined" sx={{ height: "100%" }}><CardContent><Stack direction="row" spacing={1} alignItems="center"><SecurityOutlinedIcon color="primary" /><Typography variant="h6" fontWeight={800}>Guardrails</Typography></Stack><Stack spacing={1} sx={{ mt: 1.5 }}><Chip label="Safe discovery: enabled" color="success" variant="outlined" /><Chip label="Transactions / destructive actions: blocked" color="warning" variant="outlined" /><Chip label={`Debuggable: ${analysis.debuggable === true ? "YES" : analysis.debuggable === false ? "No" : "Unknown"}`} variant="outlined" /></Stack></CardContent></Card></Grid>
      </Grid>
      </ResultSection>      {analysis.scope && (analysis.scope.summary || analysis.scope.sources.length > 0 || analysis.scope.scope_sections.length > 0) && <ResultSection id="autopilot-scope-summary" title="Scope & sources" description={analysis.scope.summary || "Review functional scope, quality checks, documents and context used."} icon={<FactCheckOutlinedIcon fontSize="small" />} action={<Chip size="small" label={`${analysis.scope.sources.length} sources · ${analysis.scope.document_sections.length} document sections`} variant="outlined" />} expanded={resultSections["autopilot-scope-summary"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-scope-summary": expanded }))}><CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
        <Stack direction={{ xs: "column", sm: "row" }} spacing={1} justifyContent="space-between" alignItems={{ sm: "center" }}>
          <Box>
            <Typography variant="h6" fontWeight={800}>What Autopilot will check</Typography>
            <Typography variant="body2" color="text.secondary">Review the scope, documents and context used.</Typography>
          </Box>
          <Stack direction="row" spacing={.75} alignItems="center">
            <Chip size="small" label={analysis.scope.login_observed ? "Sign-in observed" : analysis.scope.runtime_observed ? "Public surface" : "Awaiting runtime"} color={analysis.scope.login_observed ? "warning" : analysis.scope.runtime_observed ? "success" : "default"} variant="outlined" />
            <Tooltip title={analysis.scope.authentication_gate} placement="left"><InfoOutlinedIcon fontSize="small" color="action" /></Tooltip>
          </Stack>
        </Stack>
        
        <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .5 }}>Update Testing context and run Improve with AI to refresh.</Typography>
        <Grid container spacing={1.25} sx={{ mt: .25 }}>
          <Grid item xs={12} md={6}><Box sx={{ p: 1.25, height: "100%", bgcolor: "action.hover", borderRadius: 1.5 }}>
            <Typography variant="subtitle2" fontWeight={800}>Functional coverage</Typography>
            <Stack direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .75 }}>{analysis.scope.functional_scope.map((item) => <Chip key={item} size="small" label={item} variant="outlined" />)}</Stack>
          </Box></Grid>
          <Grid item xs={12} md={6}><Box sx={{ p: 1.25, height: "100%", bgcolor: "action.hover", borderRadius: 1.5 }}>
            <Typography variant="subtitle2" fontWeight={800}>Quality coverage</Typography>
            <Stack direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .75 }}>{analysis.scope.non_functional_scope.map((item) => <Chip key={item} size="small" label={item} variant="outlined" />)}</Stack>
          </Box></Grid>
        </Grid>
        <Stack spacing={.75} sx={{ mt: 1.25 }}>
          <Typography variant="caption" color="text.secondary"><b>Requested focus:</b> {analysis.scope.requested_test_types.join(" · ") || "Core journeys"}</Typography>
          {(analysis.scope.requested_journeys || []).length > 0 && <Stack direction="row" spacing={.75} alignItems="center">
            <Typography variant="caption" color="text.secondary"><b>Requested journeys:</b></Typography>
            <Tooltip
              placement="right"
              title={<Box>{(analysis.scope.requested_journeys || []).map((journey) => <Typography key={journey.key} variant="caption" display="block"><b>{journey.title}</b> · {journey.status === "observed" ? "observed" : "awaiting discovery"}</Typography>)}</Box>}
            >
              <Chip
                size="small"
                label={`${(analysis.scope.requested_journeys || []).length} in brief · ${(analysis.scope.requested_journeys || []).filter((item) => item.status === "observed").length} observed`}
                color={(analysis.scope.requested_journeys || []).some((item) => item.status !== "observed") ? "warning" : "success"}
                variant="outlined"
              />
            </Tooltip>
          </Stack>}
          <Typography variant="caption" color="text.secondary"><b>Change focus:</b> {analysis.scope.change_impact.join(" · ")}</Typography>
          <Tooltip title={<Box>{analysis.scope.sources.slice(0, 8).map((source) => <Typography key={`${source.kind}-${source.reference}`} variant="caption" display="block"><b>{source.label}</b>{source.summary ? ` — ${source.summary}` : ""}</Typography>)}</Box>} placement="right"><Button size="small">View source trail</Button></Tooltip>
        </Stack>
      </CardContent></ResultSection>}<ResultSection id="autopilot-test-coverage" title="Test coverage plan" description="Cases by journey and test type, with filters, review and input links." icon={<BugReportOutlinedIcon fontSize="small" />} expanded={resultSections["autopilot-test-coverage"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-test-coverage": expanded }))}><CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
        <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" sx={{ mt: 1.5 }}>
          <Chip size="small" label="All cases" color={testBucketFilter === "all" ? "primary" : "default"} variant={testBucketFilter === "all" ? "filled" : "outlined"} onClick={() => { setTestBucketFilter("all"); setSuiteOutcomeFilter("all"); setJourneyFilter("all"); }} />
          {Object.prototype.hasOwnProperty.call(COVERAGE_GROUP_LABELS, testBucketFilter) && <Chip size="small" label={`Coverage: ${COVERAGE_GROUP_LABELS[testBucketFilter as keyof typeof COVERAGE_GROUP_LABELS]}`} color="primary" variant="outlined" onDelete={() => setTestBucketFilter("all")} />}
          {TEST_BUCKETS.filter((bucket) => bucketCounts[bucket]).map((bucket) => (
            <Chip
              key={bucket}
              size="small"
              label={testBucketLabel[bucket]}
              color={testBucketFilter === bucket ? "primary" : "default"}
              variant={testBucketFilter === bucket ? "filled" : "outlined"}
              onClick={() => setTestBucketFilter(bucket)}
            />
          ))}
          {suiteOutcomeFilter !== "all" && <Chip size="small" label={`Outcome: ${suiteOutcomeFilter === "incomplete" ? "not complete" : suiteOutcomeFilter}`} color="info" variant="outlined" onDelete={() => setSuiteOutcomeFilter("all")} />}
          {journeyOptions.length > 0 && <FormControl size="small" sx={{ minWidth: 190 }}>
            <InputLabel id="autopilot-journey-filter-label">Journey</InputLabel>
            <Select labelId="autopilot-journey-filter-label" label="Journey" value={journeyOptions.includes(journeyFilter) ? journeyFilter : "all"} onChange={(event) => setJourneyFilter(event.target.value)}>
              <MenuItem value="all">All journeys</MenuItem>
              {journeyOptions.map((journey) => <MenuItem key={journey} value={journey}>{journey}</MenuItem>)}
            </Select>
          </FormControl>}
        </Stack>
        <Tooltip title="Generated cases are plans until run. Sign-in secrets are stored separately and never sent to the model."><InfoOutlinedIcon sx={{ mt: 1, fontSize: 18, color: "text.secondary" }} /></Tooltip>
        <Box sx={{ mt: 1.5, p: 1.5, border: "1px solid", borderColor: "divider", borderRadius: 2, bgcolor: "action.hover" }}>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1} justifyContent="space-between" alignItems={{ sm: "center" }}>
            <Box>
              <Typography variant="subtitle2" fontWeight={800}>Plan at a glance</Typography>
              <Typography variant="caption" color="text.secondary">The plan is generated from the selected profile, target evidence and optional documents. Execution status is reported separately.</Typography>
            </Box>
            <Chip size="small" label={analysis.ai_enrichment_used ? "AI-enriched plan" : "Evidence/rules baseline"} color={analysis.ai_enrichment_used ? "primary" : "default"} variant="outlined" />
           </Stack>
           {effectivePlan && <Box sx={{ mt: 1.25, p: 1.25, border: "1px solid", borderColor: planAwaitingApproval ? "warning.light" : "divider", borderRadius: 1.5, bgcolor: "background.paper" }}>
             <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between">
               <Box sx={{ minWidth: 0 }}>
                 <Stack direction="row" spacing={.75} alignItems="center" useFlexGap flexWrap="wrap">
                   <Typography variant="body2" fontWeight={800}>Generation plan v{effectivePlan.version}</Typography>
                   <Chip size="small" label={workflowPhaseLabel(workflowPhase)} color={planAwaitingApproval ? "warning" : "success"} variant="outlined" />
                 </Stack>
                 <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .35 }}>Selected coverage areas for this run. Current case totals and outcomes appear above.</Typography>
               </Box>
               <Stack direction="row" spacing={.75} flexShrink={0}>
                 {effectivePlan.editable && <Button size="small" variant="text" onClick={openPlanEditor} disabled={workflowBusy || discoveryBusy}>Edit plan</Button>}
                 {planAwaitingApproval && <Button size="small" variant="contained" onClick={() => { void approvePlanAndDiscover(); }} disabled={workflowBusy || discoveryBusy || executionUnavailable} startIcon={workflowBusy ? <CircularProgress size={14} color="inherit" /> : <TravelExploreOutlinedIcon />}>{workflowBusy ? "Approving…" : "Approve & discover"}</Button>}
               </Stack>
             </Stack>
             <Stack direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .9 }}>
               <Button size="small" variant="text" onClick={openPlanEditor} disabled={!effectivePlan.editable || workflowBusy || discoveryBusy}>{effectivePlan.items.filter((item) => item.status !== "skipped").length} scope areas · edit</Button>
               
               <Tooltip title={effectivePlan.runtime_gate}><InfoOutlinedIcon sx={{ fontSize: 16, color: "text.secondary" }} /></Tooltip>
             </Stack>
             <Stack spacing={.45} sx={{ mt: .9 }}>
               {effectivePlan.items.slice(0, 8).map((item) => <Stack key={item.id} direction="row" spacing={.75} alignItems="center" sx={{ minWidth: 0 }}>
                 <Chip size="small" label={item.status === "skipped" ? "Skipped" : item.status.replaceAll("_", " ")} color={item.status === "skipped" ? "default" : item.status === "completed" ? "success" : "info"} variant="outlined" sx={{ minWidth: 74 }} />
                 <Typography variant="caption" fontWeight={700} noWrap sx={{ minWidth: 0, flex: 1 }}>{item.title}</Typography>
                 
               </Stack>)}
               {effectivePlan.items.length > 8 && <Button size="small" variant="text" onClick={openPlanEditor} disabled={!effectivePlan.editable || workflowBusy || discoveryBusy}>+{effectivePlan.items.length - 8} more scope areas · edit</Button>}
             </Stack>
           </Box>}
           <Grid container spacing={1} sx={{ mt: .25 }}>
            {testPlanSummary.map((item) => <Grid item xs={6} md={3} key={item.label}>
              <Box sx={{ p: 1, height: "100%", borderRadius: 1.5, bgcolor: "background.paper" }}>
                <Typography variant="caption" color="text.secondary" display="block">{item.label}</Typography>
                 <Button size="small" onClick={() => openCoverageGroup(item.filter)} title={`Show ${item.label.toLowerCase()} cases`} sx={{ p: 0, minWidth: 0, display: "block", fontSize: "1.25rem", fontWeight: 800, lineHeight: 1.25 }}>{item.value}</Button>
                <Typography variant="caption" color="text.secondary">{item.detail}</Typography>
              </Box>
            </Grid>)}
          </Grid>
          {analysis.input_summary && analysis.input_summary.length > 0 && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1 }}>
            Inputs inferred from this plan: {analysis.input_summary.join(" · ")}
          </Typography>}
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} sx={{ mt: 1 }}>
            <Typography variant="caption" color="text.secondary">
              Input checkpoint: {pendingCheckpointRequests.length ? `${pendingCheckpointRequests.length} live item${pendingCheckpointRequests.length === 1 ? "" : "s"} pending` : "no blocking items"}.
              {pendingCheckpointRequests.length
                ? ` ${pendingCheckpointRequests.slice(0, 3).map((item) => item.label).join(" · ")}${pendingCheckpointRequests.length > 3 ? " · …" : ""}`
                : casesRunnable
                  ? " Eligible cases can run now."
                  : casesNeedInteractiveSurface
                    ? discoverySupportsPromptReplay(discovery, analysis?.tests)
                      ? " The app screen is noninteractive. Run prompt branches to replay observed system and app confirmation choices; other screen-based cases remain blocked."
                      : " Runtime Discovery needs an interactive app surface before screen-based cases can run."
                    : " Case execution is waiting for target, provider or case readiness."
              }
            </Typography>
            {(pendingCheckpointRequests.length > 0 || deferredInputRequests.length > 0) && <Button size="small" variant="text" onClick={() => openSetup()}>Review field data</Button>}
          </Stack>
            {deferredInputRequests.length > 0 && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .5 }}>
             {deferredInputRequests.length} observed field/reference item{deferredInputRequests.length === 1 ? " is" : "s are"} optional follow-up. Bounded synthetic probes run first; a value is requested only when a field cannot be validated automatically.
           </Typography>}
         </Box>
         <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between" sx={{ mt: 1.25 }}>
           <Stack direction="row" spacing={.6} useFlexGap flexWrap="wrap" alignItems="center">
             {contextSources.length > 0 && <Chip size="small" label={`${usedContextSourceCount} source${usedContextSourceCount === 1 ? "" : "s"} used${unusedContextSourceCount ? ` · ${unusedContextSourceCount} not used` : ""}`} color="primary" variant="outlined" />}
             {duplicateAnalysis && <Tooltip title="Compared generated cases with the shared Test Design library before hand-off."><Chip size="small" label={`${duplicateAnalysis.counts.duplicate + duplicateAnalysis.counts.similar} duplicate/similar`} color={duplicateAnalysis.counts.duplicate > 0 ? "warning" : "default"} variant="outlined" /></Tooltip>}
             {reviewedCaseCount > 0 && <Chip size="small" label={`${reviewedCaseCount}/${stats.tests} cases reviewed`} color="success" variant="outlined" />}
             <Tooltip title="Sources include the profile, user context, attached document sections, public research hypotheses and runtime observations. Raw document bodies and secrets stay out of this panel."><InfoOutlinedIcon sx={{ fontSize: 16, color: "text.secondary" }} /></Tooltip>
           </Stack>
           {casesAwaitingApproval && <Button size="small" variant="contained" color="success" onClick={() => { void approveCases(); }} disabled={workflowBusy} startIcon={workflowBusy ? <CircularProgress size={14} color="inherit" /> : <FactCheckOutlinedIcon />}>{workflowBusy ? "Saving cases…" : "Approve cases for Test Design"}</Button>}
         </Stack>
         <TableContainer sx={{ mt: 1.5, maxHeight: 460 }}>
           <Table stickyHeader size="small">
             <TableHead><TableRow>
              <TableCell>Test</TableCell><TableCell>Bucket</TableCell><TableCell>Priority</TableCell>
              <TableCell>Source</TableCell><TableCell>Execution state</TableCell><TableCell align="right">Review</TableCell>
             </TableRow></TableHead>
            <TableBody>
              {journeyGroups.map(([journey, tests]) => <Fragment key={`journey-group-${journey}`}>
                <TableRow key={`journey-${journey}`} sx={{ bgcolor: "action.hover" }}>
                  <TableCell colSpan={6} sx={{ py: .75 }}>
                    <Stack direction="row" spacing={1} alignItems="center">
                      <Typography variant="subtitle2" fontWeight={800}>{journey}</Typography>
                      <Chip size="small" label={`${tests.length} case${tests.length === 1 ? "" : "s"}`} variant="outlined" />
                      <Tooltip title="Journey names come from observed page titles, activities and controls. They are not inferred from URL paths alone.">
                        <InfoOutlinedIcon sx={{ fontSize: 16, color: "text.secondary" }} />
                      </Tooltip>
                    </Stack>
                  </TableCell>
                </TableRow>
                {tests.map((test) => {
                  const bucket = normalizedBucket(test);
                  const setupRequired = Boolean(!test.autonomous_candidate && (test.requires_auth || test.requires_test_data || test.dependency));
                  const probes = test.data_probes || [];
                  const setupRequest = setupRequired ? requestForTest(test) : null;
                  const runResult = suiteOutcomeByTestId.get(test.id);
                  const runStatusLabel = suite
                    ? runResult ? (runResult.status === "blocked" || runResult.status === "skipped" ? "Not complete" : runResult.status) : "Not run"
                    : testModeLabel(test);
                  const runStatusColor = !suite ? (test.destructive ? "warning" : setupRequired ? "info" : "success")
                    : runResult?.status === "passed" ? "success"
                      : runResult?.status === "failed" ? "error"
                        : runResult ? "warning" : "default";
                  return <TableRow key={test.id} hover>
                    <TableCell sx={{ minWidth: 320 }}>
                      <Stack direction="row" spacing={.5} alignItems="flex-start">
                        <Box sx={{ minWidth: 0 }}>
                          <Typography fontWeight={700} variant="body2">{test.title}</Typography>
                          <Typography variant="caption" color="text.secondary" display="block">{test.page_label ? `${test.page_label} · ` : ""}{test.id}</Typography>
                          <Typography variant="caption" color="text.secondary" display="block">{test.objective}</Typography>
                        </Box>
                        {probes.length > 0 && <Tooltip title={<Box>{probes.map((probe) => <Typography key={probe.kind} variant="caption" display="block"><b>{probe.label}:</b> {probe.guidance}</Typography>)}</Box>} placement="right">
                          <IconButton size="small" aria-label={`Data probes for ${test.title}`} sx={{ p: .25 }}><InfoOutlinedIcon sx={{ fontSize: 16 }} /></IconButton>
                        </Tooltip>}
                      </Stack>
                    </TableCell>
                    <TableCell><Chip size="small" label={testBucketLabel[bucket]} variant="outlined" /></TableCell>
                    <TableCell><Chip size="small" label={test.priority.toUpperCase()} color={priorityColor[test.priority]} variant="outlined" /></TableCell>
                    <TableCell>
                      <Stack direction="row" spacing={.5} alignItems="center">
                        <Typography variant="caption">{test.source === "ai" ? "AI" : "RULE"}</Typography>
                        {(test.provenance || []).length > 0 && <Tooltip title={<Box>{(test.provenance || []).map((item) => <Typography key={`${item.kind}-${item.reference}`} variant="caption" display="block"><b>{item.label}</b>{item.observed ? " · observed" : " · scope"}</Typography>)}</Box>}><InfoOutlinedIcon sx={{ fontSize: 15, color: "text.secondary" }} /></Tooltip>}
                      </Stack>
                    </TableCell>
                      <TableCell sx={{ minWidth: 250 }}>
                       <Chip size="small" label={runStatusLabel} color={runStatusColor} variant="outlined" />
                       {(runResult?.error || runResult?.dependency || test.dependency) && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .5 }}>{runResult?.error || runResult?.dependency || test.dependency}</Typography>}
                       {setupRequired && <Button size="small" sx={{ mt: .5 }} onClick={() => openSetup(setupRequest?.key)}>{setupRequest ? "Resolve input" : "Review setup"}</Button>}
                     </TableCell>
                     <TableCell align="right" sx={{ minWidth: 108 }}>
                       <Stack direction="row" spacing={.25} justifyContent="flex-end">
                         <Tooltip title="Include this grounded case in the approved suite"><IconButton size="small" color={(analysis.case_reviews || {})[test.id] === "approve" ? "success" : "default"} aria-label={`Approve ${test.title}`} onClick={() => { void reviewCase(test.id, "approve"); }}><FactCheckOutlinedIcon fontSize="small" /></IconButton></Tooltip>
                         <Tooltip title="Defer this case until its setup or evidence is ready"><IconButton size="small" color={(analysis.case_reviews || {})[test.id] === "defer" ? "warning" : "default"} aria-label={`Defer ${test.title}`} onClick={() => { void reviewCase(test.id, "defer"); }}><InfoOutlinedIcon fontSize="small" /></IconButton></Tooltip>
                       </Stack>
                     </TableCell>
                   </TableRow>;
                })}
              </Fragment>)}
            </TableBody>
          </Table>
        </TableContainer>
       </CardContent></ResultSection>

       <ResultSection id="autopilot-runtime-discovery" title="Runtime discovery" description={"Observed screens, controls and navigation evidence."} icon={<TravelExploreOutlinedIcon fontSize="small" />} action={discovery && <Chip size="small" label={discovery.status.toUpperCase()} color={discovery.status === "completed" ? "success" : discovery.status === "failed" || discovery.status === "blocked" ? "warning" : "default"} variant="outlined" />} expanded={resultSections["autopilot-runtime-discovery"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, ["autopilot-runtime-discovery"]: expanded }))}><CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
        <Stack direction={{ xs: "column", md: "row" }} justifyContent="space-between" spacing={2} alignItems={{ md: "center" }}>
          <Box>
            <Stack direction="row" spacing={1} alignItems="center"><TravelExploreOutlinedIcon color="primary" /><Typography variant="h6" fontWeight={800}>Runtime discovery</Typography></Stack>
            <Typography variant="body2" color="text.secondary" sx={{ mt: .5 }}>Map screens and controls on the selected execution target.</Typography>
          </Box>
          <Button variant="contained" startIcon={discoveryBusy ? <CircularProgress size={16} color="inherit" /> : <TravelExploreOutlinedIcon />}
            disabled={executionUnavailable || workflowBusy} onClick={planAwaitingApproval ? approvePlanAndDiscover : runDiscovery}>
            {discoveryBusy ? "Discovering…" : planAwaitingApproval ? "Approve & run discovery" : "Run discovery"}
          </Button>
        </Stack>
        {runtimeTargetIssue && <Alert severity="info" sx={{ mt: 2 }} action={<Button size="small" onClick={openScopeSetup}>Edit target</Button>}>
          {runtimeTargetIssue}
        </Alert>}
        {!artifactAvailable && <Alert severity="warning" sx={{ mt: 2 }}>
          The saved build is unavailable. Select a build from the repository and rerun the analysis.
        </Alert>}
        {discoveryError && <Alert severity="error" sx={{ mt: 2 }} onClose={() => setDiscoveryError("")}>{discoveryError}</Alert>}
        {canContinueDiscovery && discovery?.exploration_cursor && (
          <Alert severity="info" sx={{ mt: 2 }} action={
            <Button
              size="small"
              disabled={executionUnavailable || planAwaitingApproval}
              onClick={() => void runDiscovery(discovery.job_id, discovery.exploration_cursor || undefined)}
            >
              Continue discovery
            </Button>
          }>
            {discovery.unvisited_edge_count
              ? `${discovery.unvisited_edge_count} candidate controls remain in the saved Android crawl.`
              : "The Android crawl can continue from its saved progress."}
          </Alert>
        )}
        {discovery && <><Grid container spacing={1.5} sx={{ mt: 1 }}>{[["Controls", discovery.control_count], ["Replayable controls", discovery.safe_control_count], ["Blocked", discovery.blocked_control_count], ["Actions", discovery.actions_attempted]].map(([label, value]) => <Grid item xs={6} sm={4} md key={String(label)}><Button fullWidth onClick={() => scrollToSection(label === "Screens" ? "autopilot-runtime-screens" : "autopilot-runtime-controls")} disabled={label === "Screens" ? discovery.screens.length === 0 : discoveredRows.length === 0} title={`Open discovered ${String(label).toLowerCase()}`} sx={{ p: 1.25, minHeight: 62, bgcolor: "action.hover", borderRadius: 2, display: "flex", flexDirection: "column", alignItems: "flex-start", textTransform: "none", color: "text.primary", "&:hover .autopilot-metric-value": { textDecoration: "underline" } }}><Typography variant="caption" color="text.secondary">{label}</Typography><Typography className="autopilot-metric-value" variant="h6" fontWeight={800}>{value}</Typography></Button></Grid>)}</Grid><Alert severity={discovery.status === "completed" ? "success" : discovery.status === "blocked" ? "warning" : discovery.status === "failed" ? "error" : "info"} sx={{ mt: 2 }}>Discovery: <b>{discovery.status.toUpperCase()}</b> · {discovery.stop_reason}{discovery.error ? ` · ${discovery.error}` : ""}</Alert>{discovery.target_ready === false && <Alert severity="warning" sx={{ mt: 1.25 }}><b>Target not attached.</b> The provider did not expose the uploaded application, so no new coverage was generated. {discovery.target_identity_reason || discovery.error || "Check the app package/activity or the device session and retry."}</Alert>}{discovery.target_ready === true && discovery.interactive_surface_ready === false && <Alert severity="warning" action={<Button color="inherit" size="small" disabled={discoveryBusy} onClick={() => void runDiscovery()}>Retry discovery</Button>} sx={{ mt: 1.25 }}><b>Operator checkpoint.</b> {discovery.checkpoint_message || "The app is attached but has not reached an interactive page. Check the app startup/device state, then retry. No functional journeys were inferred."}</Alert>}{discovery.last_attempt_status && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .75 }}>The previous evidence map is retained. Latest Runtime Discovery attempt: {discovery.last_attempt_status}{discovery.last_attempt_reason ? ` · ${discovery.last_attempt_reason}` : ""}</Typography>}{(discovery.runtime_prompts || []).length > 0 && <Alert severity="info" sx={{ mt: 1.25 }}>
          <b>Observed prompt branches.</b>{" "}
          {(discovery.runtime_prompts || []).map((prompt) =>
            `${prompt.title || prompt.kind}: ${prompt.choices.map((choice) => `${choice.label} (${choice.outcome_status})`).join(", ") || "no deterministic choices captured"}`
          ).join(" · ")} Separate allow/deny cases are added to the test plan; only outcomes actually traversed are marked observed.
        </Alert>}{(discovery.screens.length > 0 || (discovery.last_attempt_screens || []).length > 0) && <ResultDisclosure id="autopilot-runtime-screens" title="Screenshots" meta="View captured screens">
            {discovery.screens.length > 0 && <Grid container spacing={1.5} sx={{ mt: .25 }}>{discovery.screens.map((screen) => <Grid item xs={12} sm={6} lg={4} key={screen.screen_id}><RuntimeScreenPreview screen={screen} /></Grid>)}</Grid>}
            {(discovery.last_attempt_screens || []).length > 0 && <><Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1.25 }}>Latest attempt</Typography><Grid container spacing={1.5} sx={{ mt: .25 }}>{discovery.last_attempt_screens!.map((screen) => <Grid item xs={12} sm={6} lg={4} key={`latest-${screen.screen_id}`}><RuntimeScreenPreview screen={screen} /></Grid>)}</Grid></>}
          </ResultDisclosure>}{discoveredRows.length > 0 && <TableContainer id="autopilot-runtime-controls" sx={{ mt: 2, maxHeight: 400, scrollMarginTop: 16 }}><Table stickyHeader size="small"><TableHead><TableRow><TableCell>Journey / page</TableCell><TableCell>Control</TableCell><TableCell>Risk</TableCell><TableCell>Best locator</TableCell><TableCell>Confidence</TableCell></TableRow></TableHead><TableBody>{discoveredRows.map(({ screen, control }) => { const locator = control.locators[0]; return <TableRow key={`${screen.screen_id}-${control.control_id}`} hover><TableCell><Typography variant="body2" fontWeight={700}>{screen.page_label || screen.title || screen.journey || "Observed page"}</Typography><Typography variant="caption" color="text.secondary">{screen.journey || "Observed journey"} · {screen.screen_id}</Typography></TableCell><TableCell><Typography variant="body2" fontWeight={700}>{control.semantic_label}</Typography><Typography variant="caption" color="text.secondary">{control.class_name.split(".").pop() || control.class_name}</Typography></TableCell><TableCell><Chip size="small" label={control.risk} color={riskColor[control.risk]} variant="outlined" /></TableCell><TableCell sx={{ maxWidth: 320 }}><Typography variant="caption" sx={{ wordBreak: "break-all" }}>{locator ? `${locator.strategy}: ${locator.value}` : "No deterministic locator"}</Typography></TableCell><TableCell>{locator ? `${Math.round(locator.confidence * 100)}%` : "—"}</TableCell></TableRow>; })}</TableBody></Table></TableContainer>}</>}
        {discovery && (discovery.warnings || []).length > 0 && <Box component="details" sx={{ mt: 1 }}><Typography component="summary" variant="caption" sx={{ cursor: "pointer" }}>Discovery details</Typography>{discovery.warnings.map((warning, index) => <Typography key={index} variant="caption" display="block" sx={{ mt: .5 }}>{warning}</Typography>)}</Box>}
      </CardContent></ResultSection>

      <ResultSection id="autopilot-automation" title="Automation & execution readiness" description="Resolve case inputs and run the suite." icon={<SmartToyOutlinedIcon fontSize="small" />} expanded={resultSections["autopilot-automation"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-automation": expanded }))}>
        <CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
        <Button variant="contained" startIcon={deviceWorkBusy ? <CircularProgress size={16} color="inherit" /> : <PlayArrowRoundedIcon />}
          disabled={runSafeSmokeOnly ? executionUnavailable || !discoveryVerifiedForExecution(discovery) : !casesRunnable}
          onClick={() => runSafeSmokeOnly ? void runSmoke() : void runSuite()}>
          {deviceWorkBusy ? "Running…" : runSafeSmokeOnly ? "Run smoke check" : "Run all eligible cases"}
        </Button>
        {suiteProgress?.jobId === analysis.job_id && <Alert severity="info" sx={{ mt: 1 }}>
          {suiteProgress.activity === "discovery" ? "Exploring the target. Execution starts automatically when discovery finishes."
            : `Execution is running. ${suiteProgress.completed_cases} cases completed${suiteProgress.remaining_cases > 0 ? ` · ${suiteProgress.remaining_cases} still queued` : ""}.`}
        </Alert>}
        <Box sx={{ mt: 2, p: 1.5, border: "1px solid", borderColor: "divider", borderRadius: 2 }}>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between">
            <Typography variant="subtitle2" fontWeight={800}>Run inputs</Typography>
            <Button size="small" variant="outlined" onClick={() => openSetup()} disabled={resumeBusy}>{pendingCheckpointRequests.length ? "Review required inputs" : activeSetup.provided_fields.length ? "Review inputs" : "Open checkpoint"}</Button>
          </Stack>
          {activeSetup.checkpoint_message && <Alert severity={pendingCheckpointRequests.length ? "warning" : "info"} sx={{ mt: 1.25 }}>{activeSetup.checkpoint_message}</Alert>}
          <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" sx={{ mt: 1 }}>
            <Chip size="small" label={(activeSetup.provided_fields.length || 0) + " setup items provided"} color={activeSetup.provided_fields.length ? "success" : "default"} variant="outlined" />
            {pendingCheckpointRequests.length > 0 && <Chip size="small" label={`${pendingCheckpointRequests.length} input${pendingCheckpointRequests.length === 1 ? "" : "s"} still required`} color="warning" variant="outlined" />}
          </Stack>
          {!deviceWorkBusy && pendingCheckpointRequests.map((request) => <Box key={request.key} sx={{ mt: 1 }}>
            <Typography variant="body2" fontWeight={700}>{request.field_label || request.label}</Typography>
            <Typography variant="caption" color="text.secondary">{request.question || request.reason}</Typography>
          </Box>)}
          {runtimeInputRequests.length > 0 && <Box sx={{ mt: 1.25, p: 1.25, borderRadius: 1.5, bgcolor: runtimePendingCount > 0 ? "warning.lighter" : "info.lighter", border: "1px solid", borderColor: runtimePendingCount > 0 ? "warning.light" : "info.light" }}><Stack direction={{ xs: "column", sm: "row" }} spacing={1} justifyContent="space-between" alignItems={{ sm: "center" }}><Box><Typography variant="body2" fontWeight={700}>Runtime fields mapped</Typography><Typography variant="caption" color="text.secondary">{runtimeInputRequests.length} field{runtimeInputRequests.length === 1 ? "" : "s"} were found on the live screen map. {runtimePendingCount > 0 ? `The ${runtimePendingCount} credential or sensitive field${runtimePendingCount === 1 ? " is" : "s are"} waiting for you in the checkpoint above.` : `${runtimeSyntheticCount || "These"} non-sensitive field${runtimeInputRequests.length === 1 ? " is" : "s are"} ready for bounded synthetic data on the first pass.`}</Typography></Box><Button size="small" variant="outlined" onClick={() => openSetup()}>Review probes</Button></Stack></Box>}
          {resumeBusy && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1 }}>Validating saved references and resuming the checkpoint…</Typography>}
        </Box>
        {automation && <><Grid container spacing={1.5} sx={{ mt: 1 }}>{[["Executable", automation.executable_count], ["Promoted by discovery", automation.promoted_count], ["Needs discovery/data", automation.discovery_required_count], ["Approval required", automation.approval_required_count]].map(([label, value]) => <Grid item xs={6} md={3} key={String(label)}><Button fullWidth onClick={() => scrollToSection("autopilot-automation-cases")} title={`Open ${String(label).toLowerCase()} cases`} sx={{ p: 1.25, minHeight: 62, bgcolor: "action.hover", borderRadius: 2, display: "flex", flexDirection: "column", alignItems: "flex-start", textTransform: "none", color: "text.primary", "&:hover .autopilot-metric-value": { textDecoration: "underline" } }}><Typography variant="caption" color="text.secondary">{label}</Typography><Typography className="autopilot-metric-value" variant="h6" fontWeight={800}>{value}</Typography></Button></Grid>)}</Grid><Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1 }}>IR {automation.schema_version} · runtime discovery {automation.discovery_used ? "consumed" : "not yet available"} · all evidence-scoped cases shown</Typography><TableContainer id="autopilot-automation-cases" sx={{ mt: 1.5, maxHeight: 360, scrollMarginTop: 16 }}><Table stickyHeader size="small"><TableHead><TableRow><TableCell>Test</TableCell><TableCell>Bucket</TableCell><TableCell>Readiness</TableCell><TableCell>Dependency / reason</TableCell></TableRow></TableHead><TableBody>{automation.tests.map((test) => { const bucket = normalizedBucket(test); const setupRequest = test.readiness !== "executable" ? requestForTest(test) : null; return <TableRow key={test.test_id} hover><TableCell><Typography variant="body2" fontWeight={700}>{test.title}</Typography><Typography variant="caption" color="text.secondary">{[test.journey, test.page_label, test.test_id].filter(Boolean).join(" · ")}</Typography></TableCell><TableCell><Chip size="small" label={testBucketLabel[bucket]} variant="outlined" /></TableCell><TableCell><Chip size="small" label={test.readiness.replaceAll("_", " ")} color={readinessColor[test.readiness]} variant="outlined" /></TableCell><TableCell sx={{ maxWidth: 430 }}><Typography variant="caption" color="text.secondary">{test.readiness_reason || test.dependency || "—"}</Typography>{test.readiness !== "executable" && <Button size="small" sx={{ ml: 1 }} onClick={() => openSetup(setupRequest?.key)}>{setupRequest ? "Resolve input" : "Review setup"}</Button>}</TableCell></TableRow>; })}</TableBody></Table></TableContainer></>}
      {suite && <><Alert id="autopilot-suite-results" sx={{ mt: 2, scrollMarginTop: 16 }} severity={suite.status === "passed" ? "success" : suite.status === "blocked" ? "warning" : suite.status === "partial" ? "info" : "error"}>{suite.execution_mode === "functional" ? "Functional run ·" : suite.execution_mode === "full_uat" ? "Full UAT run ·" : "Limited run ·"} <b>{suite.status.toUpperCase()}</b> · {suite.duration_seconds}s{suite.error ? ` · ${suite.error}` : ""}</Alert><Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .75 }}>{suite.execution_mode === "functional" ? "Autopilot selected the planned cases. Cases that need inputs or supported automation remain listed with their dependencies." : "This run covered the selected subset of cases."} Functional and UAT cases request a short, size-capped video when the device provider supports it; recordings with sensitive inputs are suppressed and only a bounded number of videos is retained per run.</Typography>{suiteDefects.length > 0 && <Alert severity="info" sx={{ mt: 1.5 }}>Defects were logged from this suite. <Button size="small" onClick={() => scrollToSection("autopilot-suite-results")}>Review failed cases</Button></Alert>}{suite.tests.length > 0 && <TableContainer sx={{ mt: 1.5, maxHeight: 360 }}><Table stickyHeader size="small"><TableHead><TableRow><TableCell>Test</TableCell><TableCell>Bucket</TableCell><TableCell>Status</TableCell><TableCell>Dependency / evidence</TableCell><TableCell align="right">Action</TableCell></TableRow></TableHead><TableBody>{suite.tests.map((test) => { const assets = suiteEvidenceAssets(test); const videoStatus = typeof test.evidence?.video_status === "string" ? test.evidence.video_status.replaceAll("_", " ") : ""; const logged = suiteDefects.some((defect) => defect.autopilot_test_id === test.test_id); return <TableRow key={test.test_id}><TableCell><Typography variant="body2" fontWeight={700}>{test.title}</Typography><Typography variant="caption" color="text.secondary">{[test.journey, test.page_label, test.test_id].filter(Boolean).join(" · ")}</Typography></TableCell><TableCell>{test.bucket ? testBucketLabel[test.bucket] : "—"}</TableCell><TableCell><Chip size="small" label={test.status.toUpperCase()} color={test.status === "passed" ? "success" : test.status === "failed" ? "error" : "warning"} variant="outlined" /></TableCell><TableCell><Typography variant="caption" color={test.error ? "error" : "text.secondary"}>{test.error || test.dependency || videoStatus || (assets.length ? "Evidence captured" : "No evidence")}</Typography>{assets.length > 0 && <Stack direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .5 }}>{assets.map((asset) => <Button key={asset.asset_id} size="small" variant="text" startIcon={<DownloadOutlinedIcon />} onClick={() => { void downloadSuiteEvidence(asset); }}>{evidenceAssetLabel(asset.kind)}</Button>)}</Stack>}</TableCell><TableCell align="right">{test.status === "failed" && <Button size="small" color="error" variant="outlined" startIcon={<BugReportOutlinedIcon />} onClick={() => { setDefectError(""); setDefectTarget(test); }} disabled={logged}>{logged ? "Logged" : "Log defect"}</Button>}</TableCell></TableRow>; })}</TableBody></Table></TableContainer>}</>}
      </CardContent></ResultSection>

      {(runSafeSmokeOnly || execution || executionHistory.length > 0) && <ResultSection id="autopilot-smoke" title="Smoke runs" description="Review smoke results and evidence." icon={<PlayArrowRoundedIcon fontSize="small" />} expanded={resultSections["autopilot-smoke"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-smoke": expanded }))}><CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
      {execution && <Alert sx={{ mt: 2 }} severity={execution.status === "passed" ? "success" : execution.status === "blocked" ? "warning" : "error"}>Smoke: <b>{execution.status.toUpperCase()}</b> · {execution.provider} · {execution.duration_seconds}s{execution.current_package ? ` · ${execution.current_package}` : ""}{execution.error ? ` · ${execution.error}` : ""}</Alert>}
      {execution && (execution.screenshot_asset_id || execution.page_source_asset_id) && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1 }}>Evidence is retained with this run and is available in Test Reports.</Typography>}
      {executionHistory.length > 0 && <Box sx={{ mt: 2 }}><Typography variant="subtitle2" fontWeight={800}>Previous smoke runs</Typography><Stack spacing={1} sx={{ mt: 1 }}>{executionHistory.map((item) => <Paper key={item.execution_id} variant="outlined" sx={{ p: 1.25 }}><Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between"><Box><Typography variant="body2" fontWeight={700}>{item.status.toUpperCase()} · {item.request.provider} · {item.request.device_name}</Typography><Typography variant="caption" color="text.secondary">{new Date(item.created_at).toLocaleString()} · {item.duration_seconds}s</Typography></Box><Button size="small" variant="outlined" disabled={!runSafeSmokeOnly || smokeBusy} onClick={() => rerunSmoke(item.execution_id)}>Rerun</Button></Stack></Paper>)}</Stack></Box>}
       </CardContent></ResultSection>}

       {effectiveApplicationMap && <ResultSection id="autopilot-application-map" title="Application map" description="Observed navigation, sign-in boundary and confidence." icon={<AccountTreeOutlinedIcon fontSize="small" />} action={<Chip size="small" label={`v${effectiveApplicationMap.version}`} variant="outlined" />} expanded={resultSections["autopilot-application-map"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-application-map": expanded }))}><CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
         <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between">
           <Box>
             <Stack direction="row" spacing={1} alignItems="center"><AccountTreeOutlinedIcon color="primary" /><Typography variant="h6" fontWeight={800}>Application map</Typography><Chip size="small" label={`v${effectiveApplicationMap.version}`} variant="outlined" /></Stack>
             <Typography variant="body2" color="text.secondary" sx={{ mt: .35 }}>Observed pages, journeys and controls are the grounding layer for generated cases.</Typography>
           </Box>
           <Tooltip title="Only controls and transitions observed during Runtime Discovery are eligible to ground executable cases."><InfoOutlinedIcon color="action" /></Tooltip>
         </Stack>
         <Stack direction="row" spacing={.6} useFlexGap flexWrap="wrap" sx={{ mt: 1 }}>
           
           
           
           
           
         </Stack>
         {(effectiveApplicationMap.coverage_notes.length > 0 || effectiveApplicationMap.validation_behaviors.length > 0) && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .9 }}>
           {effectiveApplicationMap.coverage_notes.slice(0, 2).join(" · ") || effectiveApplicationMap.validation_behaviors.slice(0, 2).join(" · ")}
         </Typography>}
         {effectiveApplicationMap.screens.length > 0 && <Stack direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .9 }}>
           {effectiveApplicationMap.screens.slice(0, 12).map((screen) => <Chip key={screen.screen_id} size="small" label={screen.page_label || screen.title || screen.journey || screen.screen_id} variant="outlined" />)}
           {effectiveApplicationMap.screens.length > 12 && <Chip size="small" label={`+${effectiveApplicationMap.screens.length - 12} more`} variant="outlined" />}
         </Stack>}
       </CardContent></ResultSection>}

       {analysis.release_risks.length > 0 && <Alert severity="info"><b>Initial release risks:</b> {analysis.release_risks.join(" • ")}</Alert>}
    </>}

    <DefectLogDialog
      open={Boolean(defectTarget)}
      testKey={defectTarget?.test_id || ""}
      testTitle={defectTarget?.title || ""}
      sourceLabel="Autopilot case result"
      failure={defectTarget?.error || ""}
      defaultDescription={defectTarget && suite ? suiteDefectDescription(defectTarget, suite, activeTargetKind, suite.provider) : ""}
      evidenceLabels={defectTarget ? suiteDefectEvidenceLabels(defectTarget) : []}
      busy={defectBusy}
      error={defectError}
      onClose={() => { if (!defectBusy) { setDefectTarget(null); setDefectError(""); } }}
      onSubmit={(payload) => { void submitSuiteDefect(payload); }}
    />

    <Dialog open={planEditOpen} onClose={() => !workflowBusy && setPlanEditOpen(false)} fullWidth maxWidth="md">
      <DialogTitle>Review generation plan</DialogTitle>
      <DialogContent>
        <Alert severity="info" sx={{ mb: 2 }}>
          Adjust the coverage focus before exploration. The plan stays linked to its sources; changing it creates a new version and never rewrites an approved run.
        </Alert>
        {planDraft && <>
          <TextField fullWidth multiline minRows={2} label="What should Autopilot cover?" value={planDraft.summary} onChange={(event) => setPlanDraft((current) => current ? { ...current, summary: event.target.value } : current)} inputProps={{ maxLength: 4000 }} />
          <Stack spacing={1} sx={{ mt: 2 }}>
            {planDraft.items.map((item, index) => <Paper key={item.id} variant="outlined" sx={{ p: 1.25 }}>
              <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between">
                <Box sx={{ minWidth: 0 }}>
                  <Typography variant="body2" fontWeight={800}>{index + 1}. {item.title}</Typography>
                  <Typography variant="caption" color="text.secondary">{item.description}</Typography>
                </Box>
                <FormControlLabel
                  control={<Switch size="small" checked={item.status !== "skipped"} onChange={(event) => setPlanDraft((current) => current ? { ...current, items: current.items.map((candidate) => candidate.id === item.id ? { ...candidate, status: event.target.checked ? "planned" : "skipped" } : candidate) } : current)} />}
                  label={<Typography variant="caption">Include</Typography>}
                />
              </Stack>
            </Paper>)}
          </Stack>
        </>}
      </DialogContent>
      <DialogActions>
        <Button onClick={() => setPlanEditOpen(false)} disabled={workflowBusy}>Cancel</Button>
        <Button variant="contained" onClick={() => { void savePlanRevision(); }} disabled={workflowBusy || !planDraft} startIcon={workflowBusy ? <CircularProgress size={16} color="inherit" /> : <FactCheckOutlinedIcon />}>{workflowBusy ? "Saving…" : "Save plan revision"}</Button>
      </DialogActions>
    </Dialog>

    <Dialog open={Boolean(duplicatePrompt)} onClose={() => !busy && setDuplicatePrompt(null)} fullWidth maxWidth="sm">
      <DialogTitle>Existing Test &amp; Audit Report tab</DialogTitle>
      <DialogContent>
        <Alert severity="info" sx={{ mb: 2 }}>{duplicatePrompt?.message}</Alert>
        {duplicatePrompt?.createdAt && <Typography variant="body2" color="text.secondary">Previous result: {new Date(duplicatePrompt.createdAt).toLocaleString()}</Typography>}
        <Typography variant="body2" sx={{ mt: 1 }}>Keep the existing evidence and create a new report tab, or override the existing tab and make this run current.</Typography>
      </DialogContent>
      <DialogActions>
        <Button onClick={() => setDuplicatePrompt(null)} disabled={busy}>Cancel</Button>
        <Button variant="outlined" onClick={() => { setDuplicatePrompt(null); void analyze("new"); }} disabled={busy}>Create new report tab</Button>
        <Button variant="contained" color="warning" onClick={() => { setDuplicatePrompt(null); void analyze("override"); }} disabled={busy}>Override existing tab</Button>
      </DialogActions>
    </Dialog>

    <Dialog open={deleteReportOpen} onClose={() => !deleteReportBusy && setDeleteReportOpen(false)} fullWidth maxWidth="sm">
      <DialogTitle>Delete this Test &amp; Audit Report?</DialogTitle>
      <DialogContent>
        <Alert severity="warning" sx={{ mb: 2 }}>
          This permanently removes the selected report tab’s analysis, setup/checkpoint data, runtime discovery, safe-smoke history and generated report state.
        </Alert>
        <Typography variant="body2" color="text.secondary">
          The original APK/IPA, uploaded documents and captured evidence assets remain in the project repository and can be reused for a new report. This action cannot be undone for the report data.
        </Typography>
      </DialogContent>
      <DialogActions>
        <Button onClick={() => setDeleteReportOpen(false)} disabled={deleteReportBusy}>Cancel</Button>
        <Button variant="contained" color="error" onClick={() => void deleteReport()} disabled={deleteReportBusy} startIcon={deleteReportBusy ? <CircularProgress size={16} color="inherit" /> : <CloseRoundedIcon />}>
          {deleteReportBusy ? "Deleting…" : "Delete report"}
        </Button>
      </DialogActions>
    </Dialog>

    <Dialog open={setupOpen} onClose={() => !setupBusy && !resumeBusy && setSetupOpen(false)} fullWidth maxWidth="md">
      <DialogTitle>
        <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between">
          <Box><Typography variant="h6" fontWeight={800}>{activeCheckpointRequest?.category === "credential" ? "Sign in to continue" : "Autopilot checkpoint"}</Typography><Typography variant="caption" color="text.secondary">Autopilot explores safe coverage first; only an observed gate needs your input.</Typography></Box>
          {checkpointRequests.length > 0 && <Chip size="small" color="primary" variant="outlined" label={checkpointRequests.length === 1 && activeCheckpointRequest?.category === "credential" ? "Live sign-in gate" : `Input ${activeCheckpointIndex + 1} of ${checkpointRequests.length}`} />}
        </Stack>
      </DialogTitle>
      <DialogContent>
        <Alert severity={pendingCheckpointRequests.length > 0 ? "warning" : pendingInputRequests.length > 0 ? "info" : "success"} sx={{ mb: 2 }}>
          {pendingCheckpointRequests.length > 0
            ? `${pendingCheckpointRequests.length} live authentication or sensitive input${pendingCheckpointRequests.length === 1 ? "" : "s"} still need a decision.`
            : pendingInputRequests.length > 0
              ? `${pendingInputRequests.length} optional data/reference item${pendingInputRequests.length === 1 ? "" : "s"} can be reviewed after the first pass.`
              : "All live checkpoint inputs have a decision. Save to continue."}
          {" "}Use only non-production data. Values are encrypted in the Autopilot checkpoint store, never returned, added to context, or written to logs. Choose Skip when a later case is not in scope.
        </Alert>
        {activeCheckpointRequest && activeCheckpointDraft && <>
          <Stack direction="row" spacing={.75} alignItems="center" sx={{ mb: 1 }}>
            <Chip size="small" label={inputCategoryLabel(activeCheckpointRequest.category)} color="primary" variant="outlined" />
            {activeCheckpointRequest.source === "runtime" && <Chip size="small" label="Found on live screen" color="info" variant="outlined" />}
            {activeCheckpointRequest.status !== "pending" && <Chip size="small" label={activeCheckpointRequest.status} color={activeCheckpointRequest.status === "skipped" ? "warning" : "success"} variant="outlined" />}
          </Stack>
          <Box sx={{ p: 2, border: "1px solid", borderColor: activeCheckpointDraft.decision === "skip" ? "divider" : "info.light", bgcolor: activeCheckpointDraft.decision === "skip" ? "action.hover" : "info.lighter", borderRadius: 2 }}>
            <Typography variant="subtitle1" fontWeight={800}>{activeCheckpointRequest.label}</Typography>
            {(activeCheckpointRequest.journey || activeCheckpointRequest.page_label) && <Stack direction="row" spacing={.75} useFlexGap flexWrap="wrap" sx={{ mt: .75 }}>
              {activeCheckpointRequest.journey && <Chip size="small" label={`Journey: ${activeCheckpointRequest.journey}`} color="primary" variant="outlined" />}
              {activeCheckpointRequest.page_label && <Chip size="small" label={`Page: ${activeCheckpointRequest.page_label}`} variant="outlined" />}
              {activeCheckpointRequest.page_url && <Button size="small" variant="text" onClick={() => window.open(activeCheckpointRequest.page_url || "", "_blank", "noopener,noreferrer")}>Open observed page</Button>}
            </Stack>}
            <Typography variant="body2" sx={{ mt: .5 }}>{activeCheckpointRequest.question || "What should Autopilot use for this setup item?"}</Typography>
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .75 }}>{checkpointFormatHint(activeCheckpointRequest)}</Typography>
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .5 }}>Needed for: {requestDependentTitles(activeCheckpointRequest, analysis?.tests || []).join(" · ") || "this checkpoint"}</Typography>
            {activeCheckpointRequest.screen_id && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .5 }}>Screen: {activeCheckpointRequest.screen_id}{activeCheckpointRequest.locator ? ` · Control: ${activeCheckpointRequest.locator}` : ""}</Typography>}
            <CheckpointEvidencePreview request={activeCheckpointRequest} />
            {checkpointProbeGuidance(activeCheckpointRequest).length > 0 && <Box sx={{ mt: 1.25, p: 1, borderRadius: 1.5, bgcolor: "background.paper", border: "1px solid", borderColor: "divider" }}>
              <Typography variant="caption" fontWeight={800} color="text.secondary">What will be checked</Typography>
              {checkpointProbeGuidance(activeCheckpointRequest).map((probe) => <Typography key={probe.kind} variant="caption" display="block" sx={{ mt: .35 }}><b>{probe.label}:</b> {probe.guidance}</Typography>)}
            </Box>}
            {activeCheckpointRequest.category === "approval" ? <Alert severity="info" sx={{ mt: 1.5 }}>
              <Typography variant="body2" fontWeight={700}>Authentication permission</Typography>
              {(setupDraft.saved_inputs || []).some((item) => item.key === "credential_reference" && item.has_value) && <Typography variant="body2" sx={{ mt: .25 }}>Your User ID and password are already saved encrypted for this run. You do not need to enter them again.</Typography>}
              <Typography variant="body2" sx={{ mt: .25 }}>Allow Autopilot to sign in to the approved non-production environment. Payments, OTP submission and destructive actions remain blocked.</Typography>
              <FormControlLabel
                control={<Switch checked={setupDraft.safe_authentication_approved && activeCheckpointDraft.decision !== "skip"} onChange={(event) => {
                  const approved = event.target.checked;
                  updateSetup("safe_authentication_approved", approved);
                  updateInputDraft(activeCheckpointRequest.key, { decision: approved ? "provide" : "skip", value: "" });
                }} />}
                label="Allow Autopilot to sign in for this run"
              />
            </Alert> : <>
              <FormControl size="small" fullWidth sx={{ mt: 1.5 }}>
                <InputLabel>What should Autopilot do?</InputLabel>
                <Select label="What should Autopilot do?" value={activeCheckpointDraft.decision} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { decision: event.target.value as InputDraft["decision"], value: event.target.value === "provide" ? activeCheckpointDraft.value : "", username: event.target.value === "provide" ? activeCheckpointDraft.username : "", password: event.target.value === "provide" ? activeCheckpointDraft.password : "" })}>
                  {activeCheckpointRequest.status === "provided" && <MenuItem value="keep">Use the provided value</MenuItem>}
                  <MenuItem value="provide">Enter this value</MenuItem>
                  <MenuItem value="skip">Skip this case input</MenuItem>
                  {activeCheckpointRequest.status !== "provided" && activeCheckpointSaved?.has_value && activeCheckpointSaved.save_for_reuse && activeCheckpointRequest.input_hint !== "otp" && <MenuItem value="reuse">Reuse saved encrypted value</MenuItem>}
                  {activeCheckpointRequest.category === "test_data" && !activeCheckpointRequest.sensitive && <MenuItem value="random">Generate safe random data</MenuItem>}
                </Select>
              </FormControl>
              {activeCheckpointDraft.decision === "provide" && activeCheckpointRequest.credential_bundle ? <>
                <Alert severity="info" sx={{ mt: 1.25 }}>Authentication details: enter the non-production User ID/email and password for the account described above. These values are encrypted immediately and are never added to the context or logs.</Alert>
                <Grid container spacing={1.25} sx={{ mt: .5 }}>
                  <Grid item xs={12} md={6}><TextField fullWidth size="small" label="User ID / email" placeholder="qa.investor@example.test" value={activeCheckpointDraft.username} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { username: event.target.value })} autoComplete="off" helperText="Use the non-production account ID or email." /></Grid>
                  <Grid item xs={12} md={6}><TextField fullWidth size="small" type="password" label="Password" placeholder="Password for this UAT account" value={activeCheckpointDraft.password} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { password: event.target.value })} autoComplete="new-password" helperText="Encrypted immediately; never echoed or sent to the model." /></Grid>
                  <Grid item xs={12}><FormControlLabel control={<Switch size="small" checked={activeCheckpointDraft.save_for_reuse} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { save_for_reuse: event.target.checked })} />} label="Save this sign-in securely for this target" /><FormControlLabel sx={{ ml: { sm: 2 } }} control={<Switch size="small" checked={setupDraft.safe_authentication_approved} onChange={(event) => updateSetup("safe_authentication_approved", event.target.checked)} />} label="Allow Autopilot to sign in" /></Grid>
                </Grid>
              </> : activeCheckpointDraft.decision === "provide" && <Stack direction={{ xs: "column", md: "row" }} spacing={1} sx={{ mt: 1 }}><TextField fullWidth size="small" type={activeCheckpointRequest.input_hint === "password" || activeCheckpointRequest.input_hint === "otp" ? "password" : "text"} label={activeCheckpointRequest.input_hint === "password" ? "Password" : activeCheckpointRequest.input_hint === "otp" ? "One-time code" : activeCheckpointRequest.input_hint === "username" ? "User ID / email" : "Value or reference"} placeholder={activeCheckpointRequest.placeholder || undefined} value={activeCheckpointDraft.value} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { value: event.target.value })} autoComplete="off" helperText={checkpointFormatHint(activeCheckpointRequest)} /><FormControlLabel control={<Switch size="small" checked={activeCheckpointDraft.save_for_reuse} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { save_for_reuse: event.target.checked })} />} label="Save encrypted" /></Stack>}
            </>}
            {activeCheckpointDraft.decision === "random" && <Grid container spacing={1} sx={{ mt: .25 }}><Grid item xs={12} sm={4}><FormControl fullWidth size="small"><InputLabel>Generator</InputLabel><Select label="Generator" value={activeCheckpointDraft.random_spec.kind} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { random_spec: { ...activeCheckpointDraft.random_spec, kind: event.target.value as RandomSpec["kind"] } })}>{["text", "digits", "number", "amount", "email", "phone", "date"].map((kind) => <MenuItem key={kind} value={kind}>{kind}</MenuItem>)}</Select></FormControl></Grid><Grid item xs={6} sm={2}><TextField fullWidth size="small" type="number" label="Length" value={activeCheckpointDraft.random_spec.length} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { random_spec: { ...activeCheckpointDraft.random_spec, length: Math.max(1, Number(event.target.value) || 1) } })} /></Grid><Grid item xs={6} sm={3}><TextField fullWidth size="small" type="number" label="Minimum" value={activeCheckpointDraft.random_spec.minimum ?? ""} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { random_spec: { ...activeCheckpointDraft.random_spec, minimum: event.target.value === "" ? undefined : Number(event.target.value) } })} /></Grid><Grid item xs={6} sm={3}><TextField fullWidth size="small" type="number" label="Maximum" value={activeCheckpointDraft.random_spec.maximum ?? ""} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { random_spec: { ...activeCheckpointDraft.random_spec, maximum: event.target.value === "" ? undefined : Number(event.target.value) } })} /></Grid><Grid item xs={12}><FormControlLabel control={<Switch size="small" checked={activeCheckpointDraft.save_for_reuse} onChange={(event) => updateInputDraft(activeCheckpointRequest.key, { save_for_reuse: event.target.checked })} />} label="Save generated value encrypted" /><Typography variant="caption" color="text.secondary" sx={{ ml: 1 }}>Generated data is bounded synthetic input; it never uses production data.</Typography></Grid></Grid>}
            {activeCheckpointRequest.category !== "approval" && activeCheckpointDraft.decision !== "skip" && activeCheckpointDraft.decision !== "reuse" && <Button size="small" sx={{ mt: .75 }} onClick={() => updateInputDraft(activeCheckpointRequest.key, { decision: "skip", value: "", username: "", password: "", save_for_reuse: false })}>Skip this input</Button>}
            {activeCheckpointRequest.category !== "approval" && activeCheckpointDraft.decision === "skip" && <Button size="small" sx={{ mt: .75 }} onClick={() => updateInputDraft(activeCheckpointRequest.key, { decision: activeCheckpointRequest.status === "provided" ? "keep" : "provide" })}>Undo skip</Button>}
          </Box>
          <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 1.25 }}>
            <Button size="small" variant="outlined" disabled={activeCheckpointIndex === 0} onClick={() => setCheckpointStep((current) => Math.max(0, current - 1))}>Previous input</Button>
            <Button size="small" variant="outlined" disabled={activeCheckpointIndex >= checkpointRequests.length - 1} onClick={() => setCheckpointStep((current) => Math.min(checkpointRequests.length - 1, current + 1))}>Next input</Button>
            <Typography variant="caption" color="text.secondary">You can revisit any input before saving.</Typography>
          </Stack>
        </>}
        <Divider sx={{ mt: 2, mb: 1.25 }} />
        <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between">
          <Box>
            <Typography variant="overline" color="text.secondary" fontWeight={800}>Advanced setup (optional)</Typography>
            <Typography variant="caption" color="text.secondary" display="block">Vaults, fixtures, reset hooks and UAT/SIT references are requested only when a discovered journey needs them.</Typography>
          </Box>
          <Button size="small" variant="outlined" onClick={() => { setFocusedCheckpointKey(null); setShowAdvancedSetup((value) => !value); }}>{showAdvancedSetup ? "Hide advanced setup" : "Show advanced setup"}</Button>
        </Stack>
        {showAdvancedSetup && <Grid container spacing={2} sx={{ mt: .25 }}>
          <Grid item xs={12} md={6}><TextField fullWidth label="Saved credential reference (optional)" value={setupDraft.credential_reference} onChange={(event) => updateSetup("credential_reference", event.target.value)} helperText="Use a vault reference, never paste a password here." /></Grid>
          <Grid item xs={12} md={6}><TextField fullWidth label="Test account role (optional)" value={setupDraft.account_role} onChange={(event) => updateSetup("account_role", event.target.value)} placeholder="Retail investor / UAT customer" /></Grid>
          <Grid item xs={12} md={6}><TextField fullWidth label="Environment name (optional)" value={setupDraft.environment_name} onChange={(event) => updateSetup("environment_name", event.target.value)} placeholder="UAT" /></Grid>
          {activeTargetKind === "web" && <Grid item xs={12} md={6}><TextField fullWidth label="Environment URL / identifier (optional)" value={setupDraft.environment_url} onChange={(event) => updateSetup("environment_url", event.target.value)} helperText="Only needed when the observed web target uses a separate environment." /></Grid>}
          <Grid item xs={12} md={6}><TextField fullWidth label="Synthetic test-data reference (optional)" value={setupDraft.test_data_reference} onChange={(event) => updateSetup("test_data_reference", event.target.value)} /></Grid>
          <Grid item xs={12} md={6}><TextField fullWidth label="Reset / cleanup reference (optional)" value={setupDraft.reset_hook_reference} onChange={(event) => updateSetup("reset_hook_reference", event.target.value)} /></Grid>
          <Grid item xs={12} md={6}><TextField fullWidth label="Acceptance-criteria reference (optional)" value={setupDraft.acceptance_criteria_reference} onChange={(event) => updateSetup("acceptance_criteria_reference", event.target.value)} /></Grid>
          <Grid item xs={12} md={6}><TextField fullWidth label="API / oracle reference (optional)" value={setupDraft.api_oracle_reference} onChange={(event) => updateSetup("api_oracle_reference", event.target.value)} /></Grid>
          <Grid item xs={12}><TextField fullWidth multiline minRows={2} label="Navigation notes (optional)" value={setupDraft.navigation_notes} onChange={(event) => updateSetup("navigation_notes", event.target.value)} helperText="Describe permitted paths and reset behavior. Never include secret values." /></Grid>
          <Grid item xs={12}><FormControlLabel control={<Switch checked={setupDraft.safe_authentication_approved} onChange={(event) => updateSetup("safe_authentication_approved", event.target.checked)} />} label="Allow Autopilot to sign in to this UAT app" /></Grid>
        </Grid>}
      </DialogContent>
      <DialogActions><Button onClick={() => setSetupOpen(false)} disabled={setupBusy || resumeBusy}>Cancel</Button><Button variant="contained" onClick={saveSetup} disabled={setupBusy || resumeBusy || discoveryBusy || suiteBusy}>{setupBusy ? "Saving…" : resumeBusy ? "Continuing…" : "Save and continue"}</Button></DialogActions>
    </Dialog>
  </Stack>;
}

