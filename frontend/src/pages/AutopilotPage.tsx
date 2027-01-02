import { ChangeEvent, Fragment, type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Accordion, AccordionDetails, AccordionSummary, Alert, Box, Button, Card, CardContent, Checkbox, Chip, CircularProgress, Dialog, DialogActions,
  DialogContent, DialogTitle, Divider, FormControl, FormControlLabel, Grid, InputAdornment, InputLabel,
  IconButton, MenuItem, Paper, Radio, RadioGroup, Select, Stack, Switch, Table, TableBody, TableCell, TableContainer,
  TableHead, TableRow, Tab, Tabs, TextField, Tooltip, Typography,
} from "@mui/material";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import CloudUploadOutlinedIcon from "@mui/icons-material/CloudUploadOutlined";
import DownloadOutlinedIcon from "@mui/icons-material/DownloadOutlined";
import PlayArrowRoundedIcon from "@mui/icons-material/PlayArrowRounded";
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
import { autopilotActivityApi, autopilotDefectsApi, defectsApi, documentIntelligenceApi, uploadsApi } from "@/services/api";
import { startAutopilotAnalysis } from "@/services/autopilotStart";
import {
  AutopilotRequestUnconfirmed, isTemporaryAutopilotError, readAutopilotWithRetry, START_READ_DELAYS, startAutopilotOperation,
} from "@/services/autopilotConnection";
import type { UploadProgress } from "@/services/uploadRequest";
import { AutopilotActivity, DocumentContext } from "@/types/domain";
import { useSelectedProject } from "@/hooks/useSelectedProject";
import { caseOutcome, runOutcome, type CaseOutcome } from "@/utils/runs";
import RepositoryDocumentsPicker from "@/components/RepositoryDocumentsPicker";
import AutopilotTestDataPicker, { EMPTY_TEST_DATA_SELECTION, type TestDataSelection } from "@/components/AutopilotTestDataPicker";
import RepositoryAssetPicker from "@/components/RepositoryAssetPicker";
import LaptopConnection from "@/components/LaptopConnection";
import { useLaptops } from "@/hooks/useLaptops";
import { repositoryAssetExtension, useRepositoryAssets } from "@/components/repositoryAssets";
import DefectIssue from "@/components/DefectIssue";
import { isDefectOpen } from "@/utils/defects";
import DefectLogDialog, { type DefectSubmission } from "@/components/DefectLogDialog";
import AutopilotFixtureDialog from "@/components/AutopilotFixtureDialog";
import { FieldHint } from "@/components/FieldHint";
import { RunEvidencePreview, type VisualEvidence } from "@/components/RunEvidencePreview";
import type { Defect } from "@/types/domain";
import { autopilotDraftTarget, useAutopilotRunDraft, type AutopilotRunDraft } from "@/hooks/useAutopilotRunDraft";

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
  custom_appium_available: boolean;
  playwright_available?: boolean;
  custom_appium_reason?: string | null;
  custom_appium_url?: string | null;
  recommended_provider: Provider;
};
type AnalysisJob = {
  job_id: string; filename: string; status: "uploaded" | "analyzing" | "waiting_for_input" | "analyzed" | "failed" | "superseded" | "stopped";
  target_kind?: TargetKind; target_url?: string | null; profile_id?: string; report_tab_key?: string; surface_key?: string; surface_identity?: string; surface_version?: number; repository_asset_id?: string | null; stage: string; progress: number; context?: string; document_asset_ids?: string[]; document_analysis_run_id?: string | null; artifact_available?: boolean; error?: string; analysis?: Analysis | null;
  checkpoint_stage?: string; checkpoint_message?: string | null; input_requests?: AutopilotInputRequest[];
  phase?: WorkflowPhase; phase_updated_at?: string | null; generation_plan?: GenerationPlan | null;
  application_map?: ApplicationMap | null; case_reviews?: Record<string, string>;
  saved_run_instructions?: string | null; profile_context?: string;
  test_data_selection?: TestDataSelection | null;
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

const GENERIC_COVERAGE_LABELS = new Set([
  "view", "imageview", "textview", "scrollview", "webview", "recyclerview", "edittext", "button",
  "framelayout", "linearlayout", "relativelayout", "container", "mainactivity", "unknown", "untitled",
]);

function observedModuleName(screen: DiscoveredScreen) {
  return [screen.journey?.trim(), screen.page_label?.trim()].find((label) => {
    if (!label) return false;
    const name = label.toLowerCase().replace(/^android\.(?:widget|view)\./, "").replace(/[\s#-]+/g, "");
    return !GENERIC_COVERAGE_LABELS.has(name) && !/^(?:(?:observed)?(?:screen|page|journey)\d*|\d+)$/.test(name);
  });
}

type RuntimePrompt = {
  prompt_id: string; kind: string; title?: string | null; message?: string | null; observation_ref?: string | null;
  choices: Array<{
    key: string; label: string; decision: "allow" | "deny" | "other";
    outcome_status: "observed" | "planned" | "unavailable"; resulting_screen_id?: string | null;
    locators?: Locator[];
  }>;
};
type Discovery = {
  job_id: string; status: "completed" | "partial" | "blocked" | "failed";
  request_id?: string | null;
  started_at?: string; finished_at?: string;
  target_kind?: TargetKind; target_url?: string | null; provider: Provider; duration_seconds: number; device_name: string;
  local_runner_id?: string | null;
  observe_only: boolean; screen_count: number; control_count: number; safe_control_count: number;
  transaction_journey_mapping_requested?: boolean;
  skip_sign_in?: boolean;
  authenticated_surface_observed?: boolean | null;
  blocked_control_count: number; actions_attempted: number; stop_reason: string;
  target_ready?: boolean | null; interactive_surface_ready?: boolean | null; checkpoint_message?: string | null;
  target_identity?: string | null; target_activity?: string | null; target_identity_reason?: string | null;
  exploration_cursor?: string | null; can_continue?: boolean; unvisited_edge_count?: number;
  last_attempt_status?: "completed" | "partial" | "blocked" | "failed" | null; last_attempt_reason?: string | null; last_attempt_at?: string | null;
  last_attempt_screens?: DiscoveredScreen[];
  screens: DiscoveredScreen[]; transitions?: unknown[]; runtime_prompts?: RuntimePrompt[]; input_requests?: AutopilotInputRequest[]; warnings: string[]; error?: string | null;
};
// Exploring stops here. "Continue discovery" goes on from the saved map.
const EXPLORE_LIMIT_MINUTES = 60;
const QUICK_CHECK_MINUTES = 10;
const minutesLeft = (seconds: number) => Math.max(1, Math.round(seconds / 60));
const exploreTimeLeft = (map: Discovery | null) => {
  // Each pass says how long its actions took and how many links are left. New pages can add links.
  if (!map?.can_continue || !map.actions_attempted || !map.unvisited_edge_count) return null;
  return minutesLeft(Math.min(EXPLORE_LIMIT_MINUTES * 60, map.duration_seconds / map.actions_attempted * map.unvisited_edge_count));
};
const discoveryAdvanced = (previous: Discovery, next: Discovery) =>
  next.screen_count > previous.screen_count
  || next.control_count > previous.control_count
  || (next.transitions?.length ?? 0) > (previous.transitions?.length ?? 0)
  || (next.unvisited_edge_count ?? 0) < (previous.unvisited_edge_count ?? 0);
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
  coverage_level?: "reached" | "validated" | "submitted" | "confirmed" | null;
  journey?: string | null; page_label?: string | null; page_url?: string | null;
};
type SuiteRunStatus = {
  run_id: string; status: "queued" | "running" | "completed" | "failed" | "stopped" | "waiting_for_input";
  stop_requested?: boolean;
  request_id?: string | null;
  activity?: "discovery" | "execution";
  updated_at: string; completed_cases: number; remaining_cases: number; cases_checked?: number; total_cases?: number; waiting_cases?: number; resting?: boolean; seconds_left?: number | null; seconds_left_is_limit?: boolean; error?: string | null;
};
type SuiteResult = {
  job_id: string; status: "passed" | "failed" | "partial" | "blocked";
  run_id?: string | null;
  execution_mode?: SuiteMode;
  target_kind?: TargetKind; target_url?: string | null; provider: Provider; duration_seconds: number; selected_count: number;
  executed_count: number; deferred_count?: number; passed_count: number; failed_count: number; skipped_count: number;
  promoted_count: number; bucket_counts?: Record<string, number>; error?: string | null; tests: SuiteTestResult[];
  execution_counts?: Record<string, number>;
  time_limit_minutes?: number | null; left_for_full_run?: number;
};
type TestSystemStatus = {
  target_kind: TargetKind; identity: string | null; confirmed: boolean; set_by_server: boolean; confirmed_at: string | null;
};
type SuiteSelection = {
  test_ids: string[]; buckets: TestBucket[]; coverage_modules: string[]; max_tests: number;
  prompt_only: boolean; include_deferred: boolean; execution_mode: SuiteMode; run_all_eligible: boolean;
  include_transaction_submissions?: boolean | null; time_limit_minutes?: number | null;
};
type SuiteIteration = {
  run_id: string; job_id: string; iteration: number; status: SuiteRunStatus["status"];
  outcome?: SuiteResult["status"] | null; started_at: string; error?: string | null;
  selected_count: number; executed_count: number; passed_count: number; failed_count: number;
  selection?: SuiteSelection | null; case_result?: SuiteTestResult | null;
};
type SuiteHistory = { iterations: SuiteIteration[]; total: number };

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
  case_count?: number | null;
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
const LEGACY_RUN_INSTRUCTIONS = [
  "Modules: All",
  "Execution scope: Full functional regression",
  "Cover positive, negative and boundary cases within the selected modules. Follow both choices on prompts.",
  "Sign-in: Test the available methods, valid and invalid inputs, and session handling where applicable.",
  "Applications and transactions: Complete available UAT journeys end to end and verify their outcomes.",
  "Use supplied or saved Test Data first. Generate other test values when appropriate. Record blockers and continue the remaining journeys.",
].join("\n");
const SIGN_IN_LINES = "User ID:\nPassword:";
const KEEP_APP_DATA_KEY = "qtxpert-keep-app-data";
const GUEST_INSTRUCTIONS = /\b(?:as (?:a )?guest|guest only|without (?:signing|logging|sign|log)[ -]?in|(?:do not|don't) (?:sign|log) in|no (?:sign|log)[ -]?in)\b/i;
const DEFAULT_RUN_INSTRUCTIONS = [
  "Modules: All",
  "Execution scope: Full functional regression",
  SIGN_IN_LINES,
  "Transactions: Complete UAT journeys",
].join("\n");

function instructionsForEditor(saved?: string | null) {
  if (saved == null || saved === LEGACY_RUN_INSTRUCTIONS) return DEFAULT_RUN_INSTRUCTIONS;
  // Saved briefs contain planning text only. Restore the editable blank fields.
  if (GUEST_INSTRUCTIONS.test(saved)) return saved;
  const brief = saved ? `${SIGN_IN_LINES}\n${saved}` : SIGN_IN_LINES;
  return brief.length <= 8000 ? brief : saved;
}
type RunCoverage = "quick" | "functional" | "regression";
type RunScope = "complete" | "modules" | "repeat";
type ReconnectingStage = "restore" | "analysis" | "discovery" | "execution";
const EXECUTION_NOT_CONFIRMED = "Execution start could not be confirmed. Autopilot will show the run as soon as its saved status is available.";
const DISCOVERY_NOT_CONFIRMED = "Discovery start could not be confirmed. Check the run status before starting discovery again.";

function coverageFromInstructions(instructions: string) {
  const scope = instructions.match(/^\s*(?:execution scope|run type|coverage)\s*:\s*([^\r\n]+)/im)?.[1] || "";
  const coverage: RunCoverage = /\b(quick|smoke)\b/i.test(scope) ? "quick"
    : /\bregression\b/i.test(scope) ? "regression" : "functional";
  const includeTransactions = /^\s*(?:transactions|transaction processing|applications and transactions)\s*:\s*(?:yes|include|full|complete)\b/im.test(instructions);
  const includeSit = /\bSIT\b/i.test(scope) || /^\s*SIT\s*:\s*(?:yes|include)\b/im.test(instructions);
  const includeUat = includeTransactions || /\bUAT\b/i.test(scope) || /^\s*UAT\s*:\s*(?:yes|include)\b/im.test(instructions);
  return { coverage, includeUat, includeSit };
}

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
  if (test.requires_auth || test.requires_test_data) return "Needs input";
  if (test.dependency) return "Needs discovery";
  return "Planned";
}

function testJourney(test: TestCase) {
  if (test.journey) return test.journey;
  if (["QT-AUTO-SMOKE-001", "QT-AUTO-SMOKE-002", "QT-AUTO-FUNC-001", "QT-AUTO-FUNC-002"].includes(test.id)) return "App startup";
  return test.suite.split(" · ")[0] || "General coverage";
}

const analysisMilestones: Record<string, string> = {
  queued: "Starting analysis",
  reading_documents: "Reading selected project documents",
  fetching_website: "Inspecting the website",
  reading_mobile_artifact: "Inspecting the app build",
  reviewing_scope: "Reviewing run instructions and project documents",
  designing_tests: "Designing test cases by journey",
  finalizing: "Saving the case plan",
  validating_inputs: "Applying the supplied Test Data",
};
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
  if (isTemporaryAutopilotError(error)) return `${fallback}. The connection was interrupted.`;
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
  const location = [...new Set([request.journey, request.page_label, request.field_label].filter(Boolean))].join(" · ");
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

function SavedAnalyses({ reportTabs, profiles, activeReportTabKey, loading, onSelect }: {
  reportTabs: ReportTab[];
  profiles: ProfileOption[];
  activeReportTabKey: string;
  loading: boolean;
  onSelect: (reportTab: ReportTab) => void;
}) {
  if (loading && !reportTabs.length) return <CircularProgress size={18} aria-label="Loading saved analyses" />;
  if (!reportTabs.length) return <Typography color="text.secondary">No analyses saved for this project.</Typography>;
  return <Stack spacing={.75}>
    {reportTabs.map((reportTab) => {
      const key = reportTabKey(reportTab);
      const active = key === activeReportTabKey;
      const profile = profiles.find((item) => item.id === reportTab.profile_id)?.name || reportTab.profile_id;
      return <Button key={key} variant="outlined" aria-current={active ? "true" : undefined}
        onClick={() => onSelect(reportTab)} sx={{ alignItems: "flex-start", flexDirection: "column", py: 1, textAlign: "left" }}>
        <Typography variant="body2" fontWeight={700} sx={{ overflowWrap: "anywhere" }}>{reportIdentityLabel(reportTab)}</Typography>
        <Typography variant="caption" color="text.secondary">
          {reportTargetLabel(reportTab.target_kind)} · {profile} · Analysis {reportTab.surface_version || reportTab.version_count || 1}
          {reportTab.case_count ? ` · ${reportTab.case_count} ${reportTab.case_count === 1 ? "case" : "cases"}` : ""}
          {active ? " · Open" : ""}
        </Typography>
      </Button>;
    })}
  </Stack>;
}

function RuntimeScreenPreview({ screen }: { screen: DiscoveredScreen }) {
  const [imageUrl, setImageUrl] = useState("");
  const [seen, setSeen] = useState(false);
  const frame = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    // A map can hold a hundred pictures. Load each one when it comes into view.
    if (seen || !frame.current) return undefined;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting && entry.boundingClientRect.height > 0)) setSeen(true);
    }, { rootMargin: "200px" });
    observer.observe(frame.current);
    return () => observer.disconnect();
  }, [seen]);
  useEffect(() => {
    let active = true;
    let objectUrl = "";
    if (!seen) return undefined;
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
  }, [screen.screenshot_asset_id, seen]);
  return <Card variant="outlined" sx={{ height: "100%" }}><CardContent>
    <Box ref={frame} sx={{ height: 220, display: "flex", alignItems: "center", justifyContent: "center", bgcolor: "action.hover", borderRadius: 2, overflow: "hidden" }}>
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

const coverageLevelLabel = {
  reached: "Screen reached",
  validated: "Field validated",
  submitted: "Submission attempted",
  confirmed: "Expected confirmation visible",
} as const;

function suiteVideoNote(value: unknown) {
  switch (value) {
    case "unsupported": return "Video is unavailable on this runner.";
    case "suppressed_sensitive_input": return "Video was withheld while entering sensitive data.";
    case "too_large":
    case "not_persisted_limit": return "Video exceeded the evidence storage limit.";
    case "not_recorded_small_server": return "No video was recorded, to leave this server's memory to the test.";
    case "captured":
    case undefined:
    case null: return "";
    default: return "Video evidence is unavailable.";
  }
}

function SuiteExecutionResults({
  jobId, initialRunId, initialOutcome, suite, progress, visible, defects, onEvidence, onLogDefect, onDefectSent, onRetry, retryDisabled,
}: {
  jobId: string;
  initialRunId: string;
  initialOutcome: CaseOutcome | "all";
  suite: SuiteResult | null;
  progress: SuiteRunStatus | null;
  visible: boolean;
  defects: Defect[];
  onEvidence: (asset: SuiteEvidenceAsset) => void;
  onLogDefect: (test: SuiteTestResult) => void;
  onDefectSent: () => void;
  onRetry: (tests: SuiteTestResult[], selection?: SuiteSelection | null) => void;
  retryDisabled: boolean;
}) {
  const pageSize = 20;
  const [offset, setOffset] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(initialRunId || null);
  const [historyCase, setHistoryCase] = useState<SuiteTestResult | null>(null);
  const [caseOffset, setCaseOffset] = useState(0);
  const [outcome, setOutcome] = useState<CaseOutcome | "all">(initialOutcome);
  const [resultJourney, setResultJourney] = useState("");
  const [resultType, setResultType] = useState("");
  const history = useQuery({
    queryKey: ["autopilot-suite-history", jobId, offset, suite?.run_id, progress?.run_id, progress?.status],
    enabled: visible,
    queryFn: async () => (await apiClient.get<SuiteHistory>(`/autopilot/${jobId}/suite/history`, {
      params: { limit: pageSize, offset },
    })).data,
  });
  const iterations = history.data?.iterations || [];
  const selected = iterations.find((run) => run.run_id === selectedId) || iterations[0];
  const isCurrent = !selected || selected.run_id === suite?.run_id;
  const historical = useQuery({
    queryKey: ["autopilot-suite-iteration", jobId, selected?.run_id, selected?.status, selected?.executed_count],
    enabled: visible && Boolean(selected) && !isCurrent,
    queryFn: async () => (await apiClient.get<SuiteResult | null>(
      `/autopilot/${jobId}/suite/history/${selected?.run_id}`,
    )).data,
  });
  const caseHistory = useQuery({
    queryKey: ["autopilot-suite-case-history", jobId, historyCase?.test_id, caseOffset, suite?.run_id],
    enabled: visible && Boolean(historyCase),
    queryFn: async () => (await apiClient.get<SuiteHistory>(`/autopilot/${jobId}/suite/history`, {
      params: { limit: pageSize, offset: caseOffset, case_id: historyCase?.test_id },
    })).data,
  });
  const result = isCurrent ? suite : historical.data;
  const failed = result?.tests.filter((test) => test.status === "failed") || [];
  const blocked = result?.tests.filter((test) => test.status === "blocked") || [];
  const resultJourneys = [...new Set(result?.tests.flatMap((test) => test.journey ? [test.journey] : []) ?? [])].sort();
  const resultTypes = [...new Set(result?.tests.map(normalizedBucket) ?? [])];
  const notRun = Math.max(0, (result?.selected_count ?? 0) - (result?.passed_count ?? 0) - (result?.failed_count ?? 0) - blocked.length);
  // A link can open a run that is older than the first page of runs.
  const findRequestedRun = Boolean(initialRunId) && selectedId === initialRunId && Boolean(history.data)
    && !iterations.some((run) => run.run_id === initialRunId) && offset + pageSize < (history.data?.total || 0);
  useEffect(() => {
    if (findRequestedRun) setOffset((current) => current + pageSize);
  }, [findRequestedRun, offset]);
  const shownTests = result?.tests.filter((test) => (
    (outcome === "all" || test.status === outcome)
    && (!resultJourneys.includes(resultJourney) || test.journey === resultJourney)
    && (!resultTypes.some((type) => type === resultType) || normalizedBucket(test) === resultType)
  )) ?? [];
  const blockerGroups = blocked.reduce((groups, test) => {
    const reason = test.error || test.dependency || "More investigation required";
    groups.set(reason, (groups.get(reason) || 0) + 1);
    return groups;
  }, new Map<string, number>());
  const runLabel = (run: SuiteIteration) => runOutcome({
    status: run.status, total: run.selected_count, passed: run.passed_count, failed: run.failed_count,
  }).label;
  const changePage = (next: number) => {
    setSelectedId(null);
    setOffset(next);
    setOutcome("all");
    setResultJourney("");
    setResultType("");
  };

  if (!suite && !history.isLoading && !history.isError && iterations.length === 0 && offset === 0) return null;

  return <Stack id="autopilot-suite-results" spacing={1.25} sx={{ mt: 2, scrollMarginTop: 16 }}>
    {(iterations.length > 0 || offset > 0) && <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }}>
      {iterations.length > 0 && <TextField select size="small" label="Run iteration" value={selected?.run_id || ""}
        onChange={(event) => setSelectedId(event.target.value)} sx={{ minWidth: { sm: 300 } }}>
        {iterations.map((run) => <MenuItem key={run.run_id} value={run.run_id}>
          Iteration {run.iteration} · {runLabel(run)} · {new Date(run.started_at).toLocaleString()}
        </MenuItem>)}
      </TextField>}
      {(history.data?.total || 0) > pageSize && <>
        <Button size="small" onClick={() => changePage(offset - pageSize)} disabled={offset === 0}>Newer</Button>
        <Button size="small" onClick={() => changePage(offset + pageSize)}
          disabled={offset + pageSize >= (history.data?.total || 0)}>Older</Button>
      </>}
    </Stack>}
    {visible && (history.isLoading || (!isCurrent && historical.isLoading)) &&
      <Typography role="status" variant="body2" color="text.secondary">Loading results…</Typography>}
    {history.isError && <Alert severity="warning" action={<Button size="small" onClick={() => void history.refetch()}>Retry</Button>}>
      Run history could not be loaded.
    </Alert>}
    {!isCurrent && historical.isError && <Alert severity="warning"
      action={<Button size="small" onClick={() => void historical.refetch()}>Retry</Button>}>
      This iteration could not be loaded.
    </Alert>}
    {selected?.error && selected.error !== result?.error && <Alert severity="warning">{selected.error}</Alert>}
    {result ? <>
      <Stack direction="row" alignItems="center" spacing={.65} useFlexGap flexWrap="wrap">
        {([
          ["passed", result.passed_count, "success"],
          ["failed", result.failed_count, "error"],
          ["blocked", blocked.length, "warning"],
        ] as const).map(([status, count, color]) => (
          <Chip key={status} label={`${count} ${status}`} size="small" color={color}
            variant={outcome === status ? "filled" : "outlined"} aria-pressed={outcome === status}
            onClick={() => setOutcome((current) => current === status ? "all" : status)} />
        ))}
        <Typography variant="body2" color="text.secondary">{notRun} not run · {result.selected_count} cases in this run</Typography>
        <FieldHint label="Run totals">
          {Math.round(result.duration_seconds)} seconds
          {result.execution_counts && Object.keys(result.execution_counts).length > 0 && <>
            <br />{result.execution_counts.reused_sign_in_cases || 0} cases reused sign-in · {result.execution_counts.application_resets || 0} app resets
            {(result.execution_counts.phone_sessions || 0) > 0 && ` · ${result.execution_counts.phone_sessions} phone sessions`}
          </>}
        </FieldHint>
      </Stack>
      {result.error && <Alert severity="warning">{result.error}</Alert>}
      {(resultJourneys.length > 1 || resultTypes.length > 1) && <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap">
        {resultJourneys.length > 1 && <TextField select size="small" label="Journey" sx={{ minWidth: 150 }}
          value={resultJourneys.includes(resultJourney) ? resultJourney : ""} onChange={(event) => setResultJourney(event.target.value)}>
          <MenuItem value="">All journeys</MenuItem>
          {resultJourneys.map((journey) => <MenuItem key={journey} value={journey}>{journey}</MenuItem>)}
        </TextField>}
        {resultTypes.length > 1 && <TextField select size="small" label="Test type" sx={{ minWidth: 155 }}
          value={resultTypes.some((type) => type === resultType) ? resultType : ""} onChange={(event) => setResultType(event.target.value)}>
          <MenuItem value="">All types</MenuItem>
          {resultTypes.map((type) => <MenuItem key={type} value={type}>{testBucketLabel[type]}</MenuItem>)}
        </TextField>}
      </Stack>}
      {(failed.length > 0 || blocked.length > 0) && <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap">
        {failed.length > 0 && <Button size="small" variant="outlined" disabled={retryDisabled}
          onClick={() => onRetry(failed, selected?.selection)}>Retry failed ({failed.length})</Button>}
        {blocked.length > 0 && <Button size="small" variant="outlined" disabled={retryDisabled}
          onClick={() => onRetry(blocked, selected?.selection)}>Retry blocked ({blocked.length})</Button>}
      </Stack>}
      {blockerGroups.size > 0 && <Box component="details">
        <Typography component="summary" variant="body2" sx={{ cursor: "pointer" }}>Blockers by reason</Typography>
        <Stack spacing={.5} sx={{ mt: 1 }}>
          {[...blockerGroups.entries()].sort((left, right) => right[1] - left[1]).map(([reason, count]) =>
            <Typography key={reason} variant="body2">{count} {count === 1 ? "case" : "cases"} · {reason}</Typography>)}
        </Stack>
      </Box>}
      {result.tests.length > 0 && <TableContainer sx={{ maxHeight: 420 }}>
        <Table stickyHeader size="small" aria-label="Test results for the selected run">
          <TableHead><TableRow>
            <TableCell>Test</TableCell><TableCell>Status</TableCell><TableCell>Evidence or blocker</TableCell>
            <TableCell align="right">Actions</TableCell>
          </TableRow></TableHead>
          <TableBody>{shownTests.map((test) => {
            const assets = suiteEvidenceAssets(test);
            const videoNote = suiteVideoNote(test.evidence?.video_status);
            const issue = test.status === "passed" ? "" : test.error || test.dependency;
            const logged = defects.find((defect) => defect.autopilot_test_id === test.test_id && isDefectOpen(defect));
            return <TableRow key={test.test_id}>
              <TableCell>
                <Typography variant="body2" fontWeight={700}>{test.title}</Typography>
                {test.journey && <Typography variant="caption" color="text.secondary">{test.journey}</Typography>}
              </TableCell>
              <TableCell><Chip size="small" label={test.status} variant="outlined"
                color={test.status === "passed" ? "success" : test.status === "failed" ? "error" : "warning"} /></TableCell>
              <TableCell>
                {issue && <Typography variant="caption" color={test.error ? "error" : "text.secondary"}>{issue}</Typography>}
                {test.evidence?.setup_retry_reason === "android_home" && (
                  <Typography variant="caption" display="block" color="text.secondary">
                    Retried setup after Android Home
                  </Typography>
                )}
                {test.coverage_level && <Typography variant="caption" display="block" color="text.secondary">
                  {coverageLevelLabel[test.coverage_level]}
                </Typography>}
                {test.evidence?.sensitive_input_evidence_suppressed === true && !assets.some((asset) => asset.kind === "screenshot") &&
                  <Typography variant="caption" display="block" color="text.secondary">
                    No screenshot was kept, because the screen showed test data that was typed in.
                  </Typography>}
                {assets.length > 0 && <Stack direction="row" spacing={0.5} flexWrap="wrap" useFlexGap>
                  {assets.map((asset) => <Button key={asset.asset_id} size="small" variant="text"
                    onClick={() => onEvidence(asset)}>
                    {evidenceAssetLabel(asset.kind)}
                  </Button>)}
                </Stack>}
                {(videoNote || (test.status === "failed" && !assets.some((asset) => asset.kind === "screenshot"))) &&
                  <FieldHint label="Evidence availability">
                    {test.status === "failed" && !assets.some((asset) => asset.kind === "screenshot") && (
                      test.evidence?.screenshot_status === "suppressed_sensitive_input"
                        ? "Screenshot capture was withheld during sensitive input. "
                        : "A screenshot is unavailable for this failure. "
                    )}{videoNote}
                  </FieldHint>}
              </TableCell>
              <TableCell align="right">
                {iterations.length > 0 && <Button size="small" onClick={() => {
                  setCaseOffset(0);
                  setHistoryCase(test);
                }} aria-label={`History for ${test.title}`}>History</Button>}
                {isCurrent && logged && <DefectIssue defect={logged} onSent={onDefectSent} />}
                {isCurrent && !logged && test.status === "failed" && <Button size="small"
                  color="error" variant="outlined" startIcon={<BugReportOutlinedIcon />}
                  onClick={() => onLogDefect(test)}>Log defect</Button>}
              </TableCell>
            </TableRow>;
          })}
            {!shownTests.length && <TableRow><TableCell colSpan={4}>No cases match these filters.</TableCell></TableRow>}
          </TableBody>
        </Table>
      </TableContainer>}
    </> : selected && !historical.isLoading && !historical.isError &&
      <Typography variant="body2" color="text.secondary">No case results recorded for this iteration.</Typography>}
    <Dialog open={Boolean(historyCase)} onClose={() => setHistoryCase(null)} fullWidth maxWidth="md">
      <DialogTitle>{historyCase?.title}</DialogTitle>
      <DialogContent>
        {caseHistory.isLoading && <Typography role="status" variant="body2">Loading case history…</Typography>}
        {caseHistory.isError && <Alert severity="warning"
          action={<Button size="small" onClick={() => void caseHistory.refetch()}>Retry</Button>}>
          Case history could not be loaded.
        </Alert>}
        {!!caseHistory.data?.iterations.length && <TableContainer>
          <Table size="small" aria-label="Case history by iteration">
            <TableHead><TableRow>
              <TableCell>Run iteration</TableCell><TableCell>Outcome</TableCell><TableCell>Evidence or blocker</TableCell>
            </TableRow></TableHead>
            <TableBody>{caseHistory.data.iterations.map((run) => {
              const test = run.case_result;
              const label = test?.status || (run.status === "running" || run.status === "queued" ? "Pending" : "Not run");
              return <TableRow key={run.run_id}>
                <TableCell>Iteration {run.iteration}</TableCell>
                <TableCell>{label}</TableCell>
                <TableCell>
                  <Typography variant="body2">{test?.error || test?.dependency || run.error}</Typography>
                  {test && suiteEvidenceAssets(test).map((asset) => <Button key={asset.asset_id} size="small"
                    onClick={() => onEvidence(asset)}>
                    {evidenceAssetLabel(asset.kind)}
                  </Button>)}
                </TableCell>
              </TableRow>;
            })}</TableBody>
          </Table>
        </TableContainer>}
      </DialogContent>
      <DialogActions>
        {(caseHistory.data?.total || 0) > pageSize && <>
          <Button size="small" disabled={caseOffset === 0} onClick={() => setCaseOffset(caseOffset - pageSize)}>Newer</Button>
          <Button size="small" onClick={() => setCaseOffset(caseOffset + pageSize)}
            disabled={caseOffset + pageSize >= (caseHistory.data?.total || 0)}>Older</Button>
        </>}
        <Button onClick={() => setHistoryCase(null)}>Close</Button>
      </DialogActions>
    </Dialog>
  </Stack>;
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
  return <Accordion id={id} data-autopilot-section={id} variant="outlined" expanded={expanded} onChange={(_, nextExpanded) => onExpandedChange(nextExpanded)} sx={{ borderRadius: "12px !important", overflow: "hidden", "&::before": { display: "none" }, "&.Mui-expanded": { my: 0 }, scrollMarginTop: 16 }}>
    <AccordionSummary expandIcon={<ExpandMoreRoundedIcon />} aria-controls={`${id}-content`} id={`${id}-header`} sx={{ px: { xs: 1.25, md: 1.75 }, minHeight: 52, "&.Mui-expanded": { minHeight: 52 }, "& .MuiAccordionSummary-content, & .MuiAccordionSummary-content.Mui-expanded": { my: .6, minWidth: 0 } }}>
      <Stack direction="row" spacing={.9} alignItems="center" sx={{ minWidth: 0, flex: 1 }}>
        <Box sx={{ width: 30, height: 30, flexShrink: 0, display: "grid", placeItems: "center", color: "text.secondary" }}>{icon}</Box>
        <Box sx={{ minWidth: 0, flex: 1 }}><Typography variant="subtitle2" fontWeight={800} noWrap>{title}</Typography>{description && <Typography variant="caption" color="text.secondary" noWrap title={description} sx={{ display: "block" }}>{description}</Typography>}</Box>
        {action && <Box sx={{ flexShrink: 0, mr: .5 }}>{action}</Box>}
      </Stack>
    </AccordionSummary>
    <AccordionDetails sx={{ px: { xs: 1.25, md: 1.75 }, pt: 0, pb: 1.5 }}>{children}</AccordionDetails>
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
  const [searchParams, setSearchParams] = useSearchParams();
  const requestedJobId = searchParams.get("job") || "";
  const requestedRunId = searchParams.get("run") || "";
  const requestedOutcome = caseOutcome(searchParams.get("outcome"));
  const planRequested = searchParams.get("view") === "plan";
  const jobAlreadyShown = useRef("");
  const queryClient = useQueryClient();
  const { selectedProjectId, selectedProject } = useSelectedProject();
  const { data: workspaceActivity } = useQuery({
    queryKey: ["autopilot-activity", selectedProjectId],
    queryFn: async () => (await autopilotActivityApi.current(selectedProjectId)).data,
    enabled: false,
  });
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
  const [contextSuggestion, setContextSuggestion] = useState<ContextResponse | null>(null);
  const [analysis, setAnalysis] = useState<Analysis | null>(null);
  const [resultSections, setResultSections] = useState<Record<string, boolean>>({});
  const [caseView, setCaseView] = useState<"plan" | "results" | null>(null);
  useEffect(() => { setResultSections({}); setCaseView(null); }, [analysis?.job_id]);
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
  const [visualEvidence, setVisualEvidence] = useState<VisualEvidence | null>(null);
  const [suiteDefects, setSuiteDefects] = useState<Defect[]>([]);
  const [defectTarget, setDefectTarget] = useState<SuiteTestResult | null>(null);
  const [defectError, setDefectError] = useState("");
  const [defectBusy, setDefectBusy] = useState(false);
  const [setup, setSetup] = useState<SetupProfile | null>(null);
  const [setupDraft, setSetupDraft] = useState<SetupProfile>(emptySetup());
  const [runInstructions, setRunInstructions] = useState(DEFAULT_RUN_INSTRUCTIONS);
  const [uploadProgress, setUploadProgress] = useState<UploadProgress | null>(null);
  const instructionsJobId = useRef<string | null>(null);
  // The text the person typed. Loading a report with other instructions clears it.
  const typedInstructions = useRef<string | null>(null);
  const activeProjectId = useRef(selectedProjectId);
  const [saveInitialInputsForReuse, setSaveInitialInputsForReuse] = useState(true);
  const [reuseExistingTestData, setReuseExistingTestData] = useState(true);
  const [testDataSelection, setTestDataSelection] = useState<TestDataSelection>(EMPTY_TEST_DATA_SELECTION);
  const [repositoryDialog, setRepositoryDialog] = useState<"data" | "documents" | null>(null);
  const runSetupDraft = useAutopilotRunDraft(selectedProjectId, autopilotDraftTarget(targetKind, selectedUploadId, file, targetUrl), (draft) => {
    const instructions = instructionsForEditor(draft.run_instructions);
    setRunInstructions(instructions);
    setCoverageReview(coverageFromInstructions(instructions));
    setSelectedDocumentAssetIds(draft.document_asset_ids);
    setTestDataSelection(draft.test_data_selection);
    setReuseExistingTestData(draft.reuse_existing_test_data);
  });
  const saveRunSetup = (changes: Partial<AutopilotRunDraft>, debounce = false) => runSetupDraft.save({
    run_instructions: runInstructions,
    document_asset_ids: selectedDocumentAssetIds,
    test_data_selection: testDataSelection,
    reuse_existing_test_data: reuseExistingTestData,
    ...changes,
  }, debounce);
  const selectDocuments = (ids: string[]) => {
    setSelectedDocumentAssetIds(ids);
    setDocumentAnalysisRunId("");
    saveRunSetup({ document_asset_ids: ids });
  };
  const [inputDrafts, setInputDrafts] = useState<Record<string, InputDraft>>({});
  const [fixtureDialogOpen, setFixtureDialogOpen] = useState(false);
  const [coverageReview, setCoverageReview] = useState(() => coverageFromInstructions(DEFAULT_RUN_INSTRUCTIONS));
  const [runScope, setRunScope] = useState<RunScope>("complete");
  const [reviewModules, setReviewModules] = useState<string[]>([]);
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
  const analysisJobId = analysis?.job_id;
  const testSystem = useQuery({
    queryKey: ["autopilot-test-system", analysisJobId],
    queryFn: () => apiClient.get<TestSystemStatus>(`/autopilot/${analysisJobId}/test-system`).then((response) => response.data),
    enabled: Boolean(analysisJobId),
  });
  const [reportTabs, setReportTabs] = useState<ReportTab[]>([]);
  const [reportTabsLoading, setReportTabsLoading] = useState(false);
  const [savedAnalysesOpen, setSavedAnalysesOpen] = useState(searchParams.get("view") === "analyses");
  const [activeReportTabKey, setActiveReportTabKey] = useState("");
  const [duplicatePrompt, setDuplicatePrompt] = useState<{ message: string; existingJobId: string; createdAt: string } | null>(null);
  const [deleteReportOpen, setDeleteReportOpen] = useState(false);
  const [testSystemDialog, setTestSystemDialog] = useState<"confirm" | "withdraw" | null>(null);
  const [testSystemBusy, setTestSystemBusy] = useState(false);
  const [testSystemError, setTestSystemError] = useState("");
  const [transactionsSkippedJobId, setTransactionsSkippedJobId] = useState<string | null>(null);
  const [deleteReportBusy, setDeleteReportBusy] = useState(false);
  const [androidProvider, setAndroidProvider] = useState<AndroidProvider | "">("");
  const [pairedDeviceValue, setPairedDeviceValue] = useState("");
  const [keepAppData, setKeepAppData] = useState(() => localStorage.getItem(KEEP_APP_DATA_KEY) === "yes");
  const [cloudDevices, setCloudDevices] = useState(DEFAULT_CLOUD_DEVICES);
  const { query: localRunners, laptops, online: onlineRunners, ready: readyRunners, devices: pairedDevices } = useLaptops(pairedDeviceValue);
  const [busy, setBusy] = useState(false);
  const [analysisJobInProgress, setAnalysisJobInProgress] = useState<string | null>(null);
  const [stopBusy, setStopBusy] = useState(false);
  const discoveryStopped = useRef(false);
  const [stopReceipt, setStopReceipt] = useState<{ jobId: string; runId: string | null } | null>(null);
  const [analysisProgress, setAnalysisProgress] = useState(0);
  const [analysisStage, setAnalysisStage] = useState("");
  const [artifactAvailable, setArtifactAvailable] = useState(true);
  const [smokeBusy, setSmokeBusy] = useState(false);
  const [discoveryBusy, setDiscoveryBusy] = useState(false);
  const [discoveryError, setDiscoveryError] = useState("");
  const [suiteSubmitting, setSuiteBusy] = useState(false);
  const [suiteRequest, setSuiteRequest] = useState<{ jobId: string; runId: string } | null>(null);
  const [suiteProgress, setSuiteProgress] = useState<(SuiteRunStatus & { jobId: string }) | null>(null);
  // The job whose run is on screen as active, until its results replace it.
  const watchedSuiteJobId = useRef<string | null>(null);
  const loadedSuiteRunId = useRef<string | null>(null);
  const resumedDiscovery = useRef<{ jobId: string; requestId?: string } | null>(null);
  const suiteBusy = suiteSubmitting || Boolean(suiteProgress && suiteProgress.jobId === analysis?.job_id);
  const [runSafeSmokeOnly, setRunSafeSmokeOnly] = useState(false);
  const runMode: RunMode = runSafeSmokeOnly ? "safe_smoke" : "functional";
  const [error, setError] = useState("");
  const [reconnectingStage, setReconnectingStage] = useState<ReconnectingStage | null>(null);
  const clearReconnecting = useCallback((stage: ReconnectingStage) => {
    setReconnectingStage((current) => current === stage ? null : current);
  }, []);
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
    setSuiteRequest(null);
    setSuiteProgress(null);
    setAnalysisJobInProgress(null);
    setStopReceipt(null);
    loadedSuiteRunId.current = null;
    resumedDiscovery.current = null;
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
    setReconnectingStage(null);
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
  const buildExtension = targetKind === "ios" ? "ipa" : "apk";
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
    catch (err) { if (!isTemporaryAutopilotError(err)) setAutomation(null); }
  }, []);

  const refreshReport = useCallback(async (jobId: string) => {
    if (!jobId) { setReport(null); return; }
    try {
      setReport((await apiClient.get<AuditReport>(`/autopilot/${jobId}/report`, { timeout: 20000 })).data);
    } catch (err) {
      if (!isTemporaryAutopilotError(err)) setReport(null);
    }
  }, []);

  const refreshSuiteDefects = useCallback(async (jobId: string) => {
    if (!jobId) { setSuiteDefects([]); return; }
    try {
      setSuiteDefects((await autopilotDefectsApi.list(jobId)).data);
    } catch (err) {
      if (!isTemporaryAutopilotError(err)) setSuiteDefects([]);
    }
  }, []);

  const refreshExecutionHistory = useCallback(async (jobId: string) => {
    if (!jobId) { setExecutionHistory([]); return; }
    try {
      const response = await apiClient.get<ExecutionRecord[]>(`/autopilot/${jobId}/executions`, { timeout: 15000 });
      setExecutionHistory(response.data);
      if (response.data.length > 0) setExecution(response.data[0]);
    } catch (err) {
      if (!isTemporaryAutopilotError(err)) setExecutionHistory([]);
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
    typedInstructions.current = null;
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
    setTestDataSelection(EMPTY_TEST_DATA_SELECTION);
    setRepositoryDialog(null);
    setContextSuggestion(null);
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
    if (job.status === "uploaded" || job.status === "analyzing") setAnalysisJobInProgress(job.job_id);
    else setAnalysisJobInProgress((current) => current === job.job_id ? null : current);
    setAnalysisProgress(job.progress); setAnalysisStage(job.stage);
    if (instructionsJobId.current !== job.job_id) {
      instructionsJobId.current = job.job_id;
      // The job exposes only planning text; the submitted values stay in Test Data.
      const instructions = instructionsForEditor(job.saved_run_instructions);
      if (typedInstructions.current?.trim() !== instructions.trim()) typedInstructions.current = null;
      setRunInstructions(instructions);
      setCoverageReview(coverageFromInstructions(instructions));
      setTestDataSelection(job.test_data_selection || EMPTY_TEST_DATA_SELECTION);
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
    if (job.status === "stopped") {
      setContextNotice("Analysis stopped.");
      return;
    }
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
        clearReconnecting("analysis");
        applyJob(job);
        if (job.status === "stopped") return job;
        if (job.status === "failed") throw new TerminalAutopilotJobError(job.error || "Autopilot analysis failed");
        if (["analyzed", "waiting_for_input", "superseded"].includes(job.status) && job.analysis) return job;
      } catch (err) {
        if (err instanceof TerminalAutopilotJobError) throw err;
        if (!isTemporaryAutopilotError(err)) throw err;
        transientFailures += 1;
        // Render instance replacement, cold starts and short network blips
        // must not discard a job that is persisted in the database.
        setReconnectingStage("analysis");
        await new Promise((resolve) => window.setTimeout(resolve, Math.min(10000, 2000 + transientFailures * 1000)));
      }
    }
    throw new Error("Analysis is still running after 20 minutes. The job is saved; retry status shortly.");
  }, [applyJob, clearReconnecting]);

  // A reload opens the job in the address, so point it at the analysis that
  // just started. The page already shows that job and must not restore it.
  const showJobInAddress = (jobId: string) => {
    if (jobId === requestedJobId) return;
    jobAlreadyShown.current = jobId;
    setSearchParams({ job: jobId }, { replace: true });
  };

  useEffect(() => {
    const alreadyShown = requestedJobId !== "" && jobAlreadyShown.current === requestedJobId;
    jobAlreadyShown.current = "";
    if (alreadyShown) return undefined;
    let active = true;
    let retryTimer: number | undefined;
    const reconnecting = () => { if (active) setReconnectingStage("restore"); };
    const restore = async () => {
      if (!active || !selectedProjectId) return;
      retryTimer = undefined;
      try {
        void refreshReportTabs(selectedProjectId);
        let jobId = requestedJobId;
        if (!jobId) {
          const activity = await queryClient.fetchQuery({
            queryKey: ["autopilot-activity", selectedProjectId],
            queryFn: async () => (await autopilotActivityApi.current(selectedProjectId)).data,
            retry: false,
          }).catch(() => null);
          if (activity && activity.state !== "completed" && activity.state !== "failed") jobId = activity.job_id;
        }
        const savedJob = jobId ? await readAutopilotWithRetry(() => apiClient.get<AnalysisJob>(`/autopilot/jobs/${encodeURIComponent(jobId)}`, {
          params: { project_id: selectedProjectId },
          timeout: 15000,
        }), reconnecting).then((response) => response.data).catch((err) => {
          if ((err as { response?: { status?: number } })?.response?.status === 404) return null;
          throw err;
        }) : null;
        const job = savedJob ?? (await readAutopilotWithRetry(
          () => apiClient.get<AnalysisJob | null>("/autopilot/jobs/latest", { timeout: 15000 }), reconnecting,
        )).data;
        if (!active) return;
        clearReconnecting("restore");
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
        if (!active) return;
        setBusy(false);
        if (isTemporaryAutopilotError(err)) {
          reconnecting();
          retryTimer = window.setTimeout(restore, 10000);
        } else {
          clearReconnecting("restore");
          clearReconnecting("analysis");
          setError(readableError(err, "Unable to restore the latest Autopilot analysis"));
        }
      }
    };
    const resumeRestore = () => {
      if (retryTimer === undefined) return;
      window.clearTimeout(retryTimer);
      void restore();
    };
    // Clear data only when starting a new restoration. Preserve confirmed
    // results across retries while restoring the same project and job.
    clearRunState({ clearSurface: true });
    window.addEventListener("online", resumeRestore);
    void restore();
    return () => {
      active = false;
      window.clearTimeout(retryTimer);
      window.removeEventListener("online", resumeRestore);
    };
  }, [selectedProjectId, requestedJobId, applyJob, clearReconnecting, clearRunState, pollAnalysis, queryClient, refreshReportTabs]);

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
      if (discoveryResult.status === "fulfilled") setDiscovery(savedDiscovery);
      if (savedDiscovery?.provider === "local_runner" && savedDiscovery.local_runner_id) {
        setAndroidProvider("local_runner");
        setPairedDeviceValue(`${savedDiscovery.local_runner_id}/${savedDiscovery.device_name}`);
      } else if (savedDiscovery?.provider === "browserstack" && savedDiscovery.target_kind !== "ios") {
        setAndroidProvider("browserstack");
      }
      if (automationResult.status === "fulfilled") setAutomation(automationResult.value.data);
      if (suiteResult.status === "fulfilled") setSuite(suiteResult.value.data);
      if (reportResult.status === "fulfilled") setReport(reportResult.value.data);
      void refreshSuiteDefects(analysis.job_id);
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
      if (setupResult.status === "rejected") {
        // The job still identifies any missing inputs. Preserve a loaded
        // setup and values the user has already typed during a failed refresh.
        setSetup((current) => current?.job_id === analysis.job_id ? current : resolvedWithFallback);
        setSetupDraft((current) => current.job_id === analysis.job_id ? current : resolvedWithFallback);
        return;
      }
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
    const savedModules = analysis?.scope_modules || [];
    setRunScope(savedModules.length ? "modules" : "complete");
    setReviewModules(savedModules);
  }, [analysis?.job_id]);

  const workspaceRunId = workspaceActivity?.job_id === analysis?.job_id ? workspaceActivity?.run_id : null;
  useEffect(() => {
    const jobId = analysis?.job_id;
    if (!jobId) return;
    let watching = true;
    let timer: number | undefined;
    const requestedRunId = suiteRequest?.jobId === jobId ? suiteRequest.runId : workspaceRunId;
    let observedActive = watchedSuiteJobId.current === jobId
      || Boolean(requestedRunId && requestedRunId !== loadedSuiteRunId.current);
    let lastCompleted = 0;
    let connectionFailures = 0;
    let checking = false;
    const check = async () => {
      if (checking || !watching) return;
      checking = true;
      window.clearTimeout(timer);
      try {
        const { data: run } = await apiClient.get<SuiteRunStatus | null>(`/autopilot/${jobId}/suite/run`, { timeout: 15000 });
        if (!watching) return;
        if (run?.status === "queued" || run?.status === "running") {
          observedActive = true;
          watchedSuiteJobId.current = jobId;
          setSuiteProgress({ ...run, jobId });
          setContextNotice((notice) => notice === EXECUTION_NOT_CONFIRMED ? "" : notice);
          if (run.completed_cases > lastCompleted) {
            const { data } = await apiClient.get<SuiteResult | null>(`/autopilot/${jobId}/suite`, { timeout: 15000 });
            if (!watching) return;
            setSuite(data);
            lastCompleted = run.completed_cases;
          }
          clearReconnecting("execution");
          timer = window.setTimeout(check, 8000);
        } else if (observedActive) {
          const [result, job] = await Promise.allSettled([
            apiClient.get<SuiteResult | null>(`/autopilot/${jobId}/suite`, { timeout: 15000 }),
            apiClient.get<AnalysisJob>(`/autopilot/jobs/${jobId}`, { timeout: 15000 }),
          ]);
          if (!watching) return;
          if (result.status !== "fulfilled") throw result.reason;
          setSuite(result.value.data);
          if (job.status === "rejected" && isTemporaryAutopilotError(job.reason)) throw job.reason;
          loadedSuiteRunId.current = run?.run_id || requestedRunId || null;
          clearReconnecting("execution");
          watchedSuiteJobId.current = null;
          setSuiteProgress(null);
          setSuiteRequest((current) => current?.jobId === jobId ? null : current);
          if (job.status === "fulfilled") applyJob(job.value.data);
          if (run?.status === "stopped") setContextNotice("Run stopped. Completed cases and evidence are saved.");
          else if (run?.status === "waiting_for_input") setContextNotice(run.error || "Sign-in is required to continue.");
          else if (run?.error) setError(run.error);
          await Promise.all([refreshSuiteDefects(jobId), refreshReport(jobId), refreshWorkflow(jobId)]);
        }
        if (run && !["queued", "running"].includes(run.status)) {
          // The workspace status can still name the run that just ended. Clearing it
          // starts this effect again, so do it only after the results are shown.
          queryClient.setQueryData<typeof workspaceActivity>(["autopilot-activity", selectedProjectId], (activity) =>
            activity?.run_id === run.run_id && ["queued", "running", "stopping", "discovering"].includes(activity.state) ? null : activity);
        }
        connectionFailures = 0;
      } catch (error) {
        if (watching) {
          if (isTemporaryAutopilotError(error)) {
            if (observedActive) setReconnectingStage("execution");
            connectionFailures += 1;
            timer = window.setTimeout(check, Math.min(30000, 3000 * connectionFailures));
          } else {
            clearReconnecting("execution");
            setError(readableError(error, "Could not read execution status"));
          }
        }
      } finally {
        checking = false;
      }
    };
    const resumePolling = () => {
      if (!document.hidden) void check();
    };
    window.addEventListener("focus", resumePolling);
    window.addEventListener("online", resumePolling);
    document.addEventListener("visibilitychange", resumePolling);
    void check();
    return () => {
      watching = false;
      window.clearTimeout(timer);
      window.removeEventListener("focus", resumePolling);
      window.removeEventListener("online", resumePolling);
      document.removeEventListener("visibilitychange", resumePolling);
    };
  }, [analysis?.job_id, workspaceRunId, suiteRequest, queryClient, selectedProjectId, applyJob, clearReconnecting, refreshSuiteDefects, refreshReport, refreshWorkflow]);

  const restoredDiscoveryActive = Boolean(
    analysis && workspaceActivity?.job_id === analysis.job_id
    && !workspaceActivity.run_id && ["discovering", "stopping"].includes(workspaceActivity.state),
  );
  useEffect(() => {
    const jobId = analysis?.job_id;
    if (!jobId || busy || discoveryBusy || resumeBusy) return;
    if (restoredDiscoveryActive) {
      if (resumedDiscovery.current?.jobId !== jobId) resumedDiscovery.current = { jobId };
      return;
    }
    const recovery = resumedDiscovery.current;
    if (recovery?.jobId !== jobId) return;
    let current = true;
    let retryTimer: number | undefined;
    const refresh = async () => {
      if (!current) return;
      retryTimer = undefined;
      try {
        const [job, observed, setupResponse] = await Promise.all([
          apiClient.get<AnalysisJob>(`/autopilot/jobs/${jobId}`, {
            params: { project_id: selectedProjectId }, timeout: 15000,
          }),
          apiClient.get<Discovery | null>(`/autopilot/${jobId}/discovery`, { timeout: 15000 }),
          apiClient.get<SetupProfile>(`/autopilot/${jobId}/setup`, { timeout: 15000 }),
        ]);
        if (!current) return;
        if (job.data.phase === "exploring") {
          retryTimer = window.setTimeout(refresh, 5000);
          return;
        }
        resumedDiscovery.current = null;
        clearReconnecting("discovery");
        if (job.data.phase === "failed" && job.data.error) setDiscoveryError(job.data.error);
        if (recovery.requestId && observed.data?.request_id !== recovery.requestId) return;
        setContextNotice((notice) => notice === DISCOVERY_NOT_CONFIRMED ? "" : notice);
        applyJob(job.data);
        setDiscovery(observed.data);
        setSetup(setupResponse.data);
        void refreshWorkflow(jobId);
      } catch (err) {
        if (!current) return;
        if (isTemporaryAutopilotError(err)) {
          setReconnectingStage("discovery");
          retryTimer = window.setTimeout(refresh, 10000);
        } else {
          resumedDiscovery.current = null;
          clearReconnecting("discovery");
          setDiscoveryError(readableError(err, "Could not refresh discovery results"));
        }
      }
    };
    const resumeRefresh = () => {
      if (retryTimer === undefined) return;
      window.clearTimeout(retryTimer);
      void refresh();
    };
    window.addEventListener("online", resumeRefresh);
    void refresh();
    return () => {
      current = false;
      window.clearTimeout(retryTimer);
      window.removeEventListener("online", resumeRefresh);
    };
  }, [analysis?.job_id, applyJob, busy, clearReconnecting, discoveryBusy, refreshWorkflow, restoredDiscoveryActive, resumeBusy, selectedProjectId]);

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
    () => Array.from(new Set(visibleTests.map(testJourney))).sort((left, right) => left.localeCompare(right)),
    [visibleTests],
  );
  const journeyGroups = useMemo(() => {
    const groups = new Map<string, TestCase[]>();
    for (const test of visibleTests) {
      const journey = testJourney(test);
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
    typedInstructions.current = null;
    setRunInstructions(DEFAULT_RUN_INSTRUCTIONS);
  };
  // A new target drops instructions that came from a saved report, but keeps
  // the ones the person typed here.
  const releaseSavedInstructions = () => {
    if (!instructionsJobId.current) return;
    if (typedInstructions.current) instructionsJobId.current = null;
    else resetRunInstructions();
  };
  const onFile = (event: ChangeEvent<HTMLInputElement>) => {
    const selected = event.target.files?.[0] ?? null;
    if (!selected) return;
    runSetupDraft.flush();
    event.target.value = "";
    if (!selected.name.toLowerCase().endsWith(`.${buildExtension}`)) {
      setError(`Choose a .${buildExtension} build for ${targetKind === "ios" ? "iOS" : "Android"}.`);
      return;
    }
    releaseSavedInstructions();
    setFile(selected);
    setSelectedUploadId("");
    setTargetUrl("");
    setContext(contextForTarget(selectedProfile, targetKind, selected.name.replace(/\.(apk|ipa)$/i, "")));
    setContextSource("default");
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
    saveRunSetup({ run_instructions: DEFAULT_RUN_INSTRUCTIONS });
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
        current_context: runInstructions.trim() || context,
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
        use_internet: false,
        document_asset_ids: selectedDocumentAssetIds,
        document_analysis_run_id: documentAnalysisRunId || undefined,
      }, { timeout: 90000 });
      if (response.data.source !== "ai") {
        setContextNotice("AI context is temporarily unavailable. You can analyze with your current instructions.");
        return;
      }
      setContextSuggestion(response.data);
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
    runSetupDraft.flush();
    // Do not carry the previous completed progress into a new run. The old
    // value made a fresh analysis render as “complete · 100%” while the
    // background job was still being queued/read.
    setAnalysisProgress(3); setAnalysisStage(selectedDocumentAssetIds.length ? "reading_documents" : "queued");
    setBusy(true); setError(""); setContextNotice(""); setSetupOpen(false); setExecution(null); setExecutionHistory([]); setDiscovery(null); setAutomation(null); setSuite(null); setReport(null);
    const stopKeepalive = startAutopilotKeepalive();
    const startOptions = {
      projectId: selectedProjectId,
      onUploadProgress: setUploadProgress,
      onRecovery: () => {
        setUploadProgress(null);
        setAnalysisStage("reconnecting");
      },
    };
    try {
      let job: AnalysisJob;
      if (selectedUploadId && !isWebsite) {
        job = await startAutopilotAnalysis<AnalysisJob>("/autopilot/analyze-existing", {
          upload_id: selectedUploadId, target_kind: targetKind, context, profile_id: profileId, surface_action: surfaceAction,
          document_asset_ids: selectedDocumentAssetIds, document_analysis_run_id: documentAnalysisRunId || undefined,
          run_instructions: instructions, save_initial_inputs_for_reuse: saveInitialInputsForReuse,
          reuse_existing_test_data: reuseExistingTestData,
          test_data_selection: testDataSelection,
          execution_mode: runMode,
        }, startOptions);
      } else {
        const form = new FormData();
        if (isWebsite) form.append("target_url", targetUrl.trim());
        else form.append("file", file as File);
        form.append("target_kind", targetKind);
        form.append("context", context); form.append("profile_id", profileId);
        form.append("surface_action", surfaceAction);
        form.append("document_asset_ids", JSON.stringify(selectedDocumentAssetIds));
        form.append("run_instructions", instructions || "\n");
        form.append("save_initial_inputs_for_reuse", String(saveInitialInputsForReuse));
        form.append("reuse_existing_test_data", String(reuseExistingTestData));
        form.append("test_data_selection", JSON.stringify(testDataSelection));
        form.append("execution_mode", runMode);
        if (documentAnalysisRunId) form.append("document_analysis_run_id", documentAnalysisRunId);
        job = await startAutopilotAnalysis<AnalysisJob>("/autopilot/analyze", form, startOptions);
        if (!isWebsite) {
          // Repository refresh is convenience metadata; a successful analysis
          // must remain usable if the list endpoint has a transient failure.
          void mobileAssets.refetch();
        }
      }
      setUploadProgress(null);
      applyJob(job);
      showJobInAddress(job.job_id);
      void queryClient.invalidateQueries({ queryKey: ["autopilot-activity", selectedProjectId] });
      const completed = await pollAnalysis(job.job_id);
      await Promise.all([
        continueFirstPass(completed, selectedTarget),
        refreshReportTabs(selectedProjectId),
        refreshAutomation(job.job_id),
        refreshReport(job.job_id),
        refreshWorkflow(job.job_id),
      ]);
    } catch (err) {
      const duplicate = duplicateReportTabDetails(err);
      if (duplicate && surfaceAction === "ask") {
        setDuplicatePrompt(duplicate);
      } else {
        setError(readableError(err, "Autopilot analysis failed"));
      }
    }
    finally { stopKeepalive(); setUploadProgress(null); setBusy(false); }
  };

  const selectReportTab = (reportTab: ReportTab) => {
    if (busy || !selectedProjectId || reportTab.latest_job_id === analysis?.job_id) return;
    resetRunInstructions();
    setFile(null);
    setError("");
    setSearchParams({ job: reportTab.latest_job_id }, { replace: true });
  };

  const executionPayload = (
    kind = analysis?.target_kind || targetKind,
    url: string | null = analysis?.target_url || targetUrl.trim(),
  ): ExecutionTarget | null => {
    const common = {
      target_kind: kind,
      target_url: kind === "web" ? url : null,
      no_reset: kind === "android" && androidProvider === "local_runner" && keepAppData,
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
    if (!target) return "Choose an execution provider in setup.";
    if (target.provider === "local_runner") {
      if (localRunners.isPending) return "Checking paired Android devices…";
      if (localRunners.isError) return "Could not load paired devices. Refresh the device list.";
      if (!laptops.length) return "Press Connect local phone at the top of this page.";
      if (!onlineRunners.length) return "Your laptop is offline. Turn it on and sign in to Windows.";
      if (!readyRunners.length) return "Your laptop is still being set up. If this does not change, connect it again at the top of this page.";
      if (!pairedDevices.length) return "Connect and unlock the Android phone. If prompted, allow USB debugging.";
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
    const signingIn = setupDraft.safe_authentication_approved || checkpointRequests.some((request) => {
      const draft = inputDrafts[request.key];
      return request.category === "credential" && request.key !== "account_role" && draft
        && (draft.decision === "reuse" || (draft.decision === "provide" && (
          request.credential_bundle ? Boolean(draft.username.trim() && draft.password) : Boolean(draft.value.trim())
        )));
    });
    if (approvalCheckpointPending && !signingIn) {
      setError("Your sign-in is saved securely. Turn on ‘Allow Autopilot to sign in’ to continue, or close this checkpoint to leave authenticated cases pending.");
      const step = [...checkpointRequestMap.keys()].indexOf("safe_authentication_approved");
      if (step >= 0) setCheckpointStep(step);
      setSetupOpen(true);
      return;
    }
    const authenticationApprovalSubmitted = approvalCheckpointPending && signingIn;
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
        safe_authentication_approved: signingIn,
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
            ? (signingIn ? "provide" : "skip")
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
      setSetupOpen(false);
      await refreshAutomation(analysis.job_id);
      if (!discovery || priorAuthCheckpoint || submittedCredential || authenticationApprovalSubmitted) {
        setResumeBusy(true);
        try {
          await runDiscovery(analysis.job_id, undefined, executionPayload(), false, false);
        } finally {
          setResumeBusy(false);
        }
      } else {
        setContextNotice("Inputs saved. Review the updated case plan.");
        await refreshReport(analysis.job_id);
      }
    } catch (err) { setError(readableError(err, "Test setup could not be saved")); }
    finally { stopKeepalive(); setSetupBusy(false); }
  };
  const updateSetup = (field: keyof SetupProfile, value: string | boolean) => setSetupDraft((current) => ({ ...current, [field]: value }));
  const updateInputDraft = (key: string, patch: Partial<InputDraft>) => setInputDrafts((current) => ({
    ...current,
    [key]: { ...(current[key] || { decision: "provide", value: "", username: "", password: "", save_for_reuse: false, random_spec: { ...DEFAULT_RANDOM_SPEC } }), ...patch },
  }));

  const runtimeTestData = (useCurrentInstructions: boolean) => ({
    run_instructions: useCurrentInstructions ? runInstructions.trim() : undefined,
    test_data_selection: useCurrentInstructions ? testDataSelection : undefined,
    reuse_existing_test_data: reuseExistingTestData,
    save_initial_inputs_for_reuse: saveInitialInputsForReuse,
  });

  const refreshSavedRunInstructions = async (jobId: string) => {
    try {
      const { data: job } = await apiClient.get<AnalysisJob>(`/autopilot/jobs/${jobId}`);
      if (instructionsJobId.current === jobId && typeof job.saved_run_instructions === "string") {
        setRunInstructions(instructionsForEditor(job.saved_run_instructions));
      }
    } catch { /* A queued run does not depend on refreshing the editor. */ }
  };

  const runDiscovery = async (
    requestedJobId?: unknown,
    continuationToken?: string,
    selectedTarget = executionPayload(),
    useCurrentInstructions = true,
    skipSignIn = discovery?.skip_sign_in ?? false,
  ) => {
    const jobId = typeof requestedJobId === "string" ? requestedJobId : analysis?.job_id;
    if (!jobId) return;
    const targetIssue = executionTargetIssue(selectedTarget);
    if (!selectedTarget || targetIssue) {
      setContextNotice(targetIssue || "Choose an execution provider.");
      return;
    }
    if (suiteBusy || discoveryBusy) return;
    setScopeExpanded(false);
    setStopReceipt(null);
    setDiscoveryBusy(true);
    discoveryStopped.current = false;
    setDiscoveryError("");
    setError("");
    setContextNotice("");
    const stopKeepalive = startAutopilotKeepalive();
    const discoveringProjectId = selectedProjectId;
    try {
      const discoveryPath = `/autopilot/${jobId}/discovery`;
      const jobPath = `/autopilot/jobs/${jobId}`;
      const reconnecting = () => {
        if (activeProjectId.current === discoveringProjectId) setReconnectingStage("discovery");
      };
      const discover = (cursor?: string) => startAutopilotOperation<Discovery>(`/autopilot/${jobId}/discover`, {
        ...selectedTarget,
        ...(!cursor ? runtimeTestData(useCurrentInstructions) : {}),
        continuation_token: cursor,
        include_transaction_journeys: selectedTarget.target_kind !== "web",
        skip_sign_in: skipSignIn,
        max_screens: 8,
        max_actions: 20,
        // The server explores the rest when this page is closed.
        finish_without_page: true,
      }, {
        timeout: 660000,
        onReconnect: reconnecting,
        unconfirmedMessage: DISCOVERY_NOT_CONFIRMED,
        stopWaiting: () => activeProjectId.current !== discoveringProjectId,
        lookup: async (requestId) => {
          const { data: saved } = await apiClient.get<Discovery | null>(discoveryPath, { timeout: 8000 });
          if (saved?.request_id === requestId) return { value: saved };
          const { data: current } = await apiClient.get<AnalysisJob>(jobPath, {
            params: { project_id: discoveringProjectId }, timeout: 8000,
          });
          return { active: current.phase === "exploring" };
        },
      });
      // Crawl in short passes, so that progress shows and Stop acts quickly,
      // until the app is mapped, input is needed, or a pass finds nothing new.
      const exploreUntil = Date.now() + EXPLORE_LIMIT_MINUTES * 60_000;
      let discovered = await discover(continuationToken);
      if (activeProjectId.current !== discoveringProjectId) return;
      setDiscovery(discovered);
      const cursors = new Set(continuationToken ? [continuationToken] : []);
      while (!discoveryStopped.current && Date.now() < exploreUntil && discovered.can_continue && discovered.exploration_cursor
        && !cursors.has(discovered.exploration_cursor)
        // A website's guest pages come first. The sign-in is asked for once they are mapped.
        && (selectedTarget.target_kind === "web" || discovered.authenticated_surface_observed
          || !(discovered.input_requests || []).some(isBlockingCheckpoint))) {
        cursors.add(discovered.exploration_cursor);
        const previous = discovered;
        discovered = await discover(previous.exploration_cursor || undefined);
        if (activeProjectId.current !== discoveringProjectId) return;
        setDiscovery(discovered);
        if (!discoveryAdvanced(previous, discovered)) break;
      }
      const [latestJob, nextSetup] = await Promise.all([
        readAutopilotWithRetry(() => apiClient.get<AnalysisJob>(jobPath, {
          params: { project_id: discoveringProjectId }, timeout: 15000,
        }), reconnecting),
        readAutopilotWithRetry(() => apiClient.get<SetupProfile>(`/autopilot/${jobId}/setup`, { timeout: 15000 }), reconnecting),
      ]);
      if (activeProjectId.current !== discoveringProjectId) return;
      clearReconnecting("discovery");
      applyJob(latestJob.data);
      if (useCurrentInstructions && !continuationToken && typeof latestJob.data.saved_run_instructions === "string") {
        setRunInstructions(latestJob.data.saved_run_instructions);
      }
      setSetup(nextSetup.data);
      setSetupDraft(nextSetup.data);
      setInputDrafts(buildInputDrafts(nextSetup.data));
      const pending = editableCheckpointRequests([
        ...(nextSetup.data.input_requests || []), ...(nextSetup.data.runtime_input_requests || []),
      ]).filter(isBlockingCheckpoint);
      if (!skipSignIn && pending.length > 0) {
        setShowAdvancedSetup(false);
        setFocusedCheckpointKey(null);
        setCheckpointStep(0);
        setSetupOpen(true);
      }
      await Promise.all([refreshAutomation(jobId), refreshReport(jobId), refreshWorkflow(jobId)]);
      if (Date.now() >= exploreUntil && discovered.can_continue) {
        setContextNotice(`Exploring stopped after ${EXPLORE_LIMIT_MINUTES} minutes. The map is saved, and Continue discovery goes on from there.`);
      }
      if (!discoveryVerifiedForExecution(discovered) && !discoverySupportsPromptReplay(discovered, latestJob.data.analysis?.tests)) {
        setContextNotice(discovered.checkpoint_message || discovered.last_attempt_reason
          || discovered.target_identity_reason || discovered.error || discovered.stop_reason);
      }
    } catch (err) {
      if (activeProjectId.current !== discoveringProjectId) return;
      if (
        err instanceof AutopilotRequestUnconfirmed || isTemporaryAutopilotError(err)
        // An earlier attempt did reach the server. Follow that one.
        || readableError(err, "").includes("while Runtime Discovery is active for this target")
      ) {
        resumedDiscovery.current = { jobId, requestId: err instanceof AutopilotRequestUnconfirmed ? err.requestId : undefined };
        if (err instanceof AutopilotRequestUnconfirmed) setContextNotice(err.message);
      } else {
        setDiscoveryError(readableError(err, "Runtime discovery failed"));
      }
    } finally {
      stopKeepalive();
      clearReconnecting("discovery");
      void queryClient.invalidateQueries({ queryKey: ["autopilot-activity", discoveringProjectId] });
      setDiscoveryBusy(false);
    }
  };
  const continueWithoutSignIn = () => {
    setInputDrafts(buildInputDrafts(setup));
    setSetupOpen(false);
    void runDiscovery(analysis?.job_id, undefined, executionPayload(), false, true);
  };
  const approveDiscoveryPlan = async (jobId: string) => {
    const path = `/autopilot/${jobId}/plan`;
    try {
      return (await apiClient.post<GenerationPlan>(`${path}/approve`, {}, { timeout: 20000 })).data;
    } catch (err) {
      if (!isTemporaryAutopilotError(err)) throw err;
      setReconnectingStage("discovery");
      const { data } = await readAutopilotWithRetry(() => apiClient.get<GenerationPlan>(path, { timeout: 15000 }));
      if (data.status === "approved") return data;
      throw new AutopilotRequestUnconfirmed("The analysis is saved. Open Run discovery to continue from its plan.");
    } finally {
      clearReconnecting("discovery");
    }
  };
  const continueFirstPass = async (job: AnalysisJob, selectedTarget: ExecutionTarget) => {
    const analysis = job.analysis;
    if (!analysis || job.status === "superseded" || job.status === "stopped") return;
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
      try {
        setGenerationPlan(await approveDiscoveryPlan(job.job_id));
      } catch (err) {
        if (!(err instanceof AutopilotRequestUnconfirmed) && !isTemporaryAutopilotError(err)) throw err;
        setContextNotice("The analysis is saved. Retry discovery when the connection returns.");
        return;
      }
    }
    await runDiscovery(job.job_id, undefined, selectedTarget, false);
  };
  const approvePlanAndDiscover = async (requestedJobId?: unknown) => {
    const jobId = typeof requestedJobId === "string" ? requestedJobId : analysis?.job_id;
    if (!jobId) return;
    setWorkflowBusy(true); setError("");
    try {
      setGenerationPlan(await approveDiscoveryPlan(jobId));
      setContextNotice("Plan approved. Runtime Discovery is mapping the target and will keep the evidence linked to this plan.");
      await runDiscovery(jobId);
    } catch (err) {
      if (err instanceof AutopilotRequestUnconfirmed || isTemporaryAutopilotError(err)) {
        setContextNotice("The analysis is saved. Retry discovery when the connection returns.");
      } else {
        setError(readableError(err, "The generation plan could not be approved"));
      }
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
    options: {
      target?: ExecutionTarget; bucket?: TestBucket; scopedSmoke?: boolean; review?: boolean;
      scope?: RunScope; testIds?: string[]; repeat?: SuiteSelection; retrySelection?: SuiteSelection | null;
    } = {},
  ) => {
    const jobId = typeof requestedJobId === "string" ? requestedJobId : analysis?.job_id;
    if (!jobId) return;
    const selectedTarget = options.target || executionPayload();
    const targetIssue = executionTargetIssue(selectedTarget);
    if (!selectedTarget || targetIssue) {
      setContextNotice(targetIssue || "Choose an execution provider.");
      return;
    }
    if (suiteBusy || suiteProgress?.jobId === jobId) {
      setContextNotice("An execution batch is already using this target. Wait for it to finish before starting another batch.");
      return;
    }
    const requestedTransactions = options.repeat?.include_transaction_submissions
      ?? (options.testIds ? options.retrySelection?.include_transaction_submissions : completeTransactions);
    const includeTransactions = Boolean(!options.scopedSmoke && !options.bucket && options.review
      && requestedTransactions && testSystem.data?.confirmed
      && (options.repeat || options.testIds || coverageReview.coverage !== "quick")
      && (!discovery?.skip_sign_in || discovery.target_kind === "web"));
    const executionMode: SuiteMode = options.repeat?.execution_mode
      || (options.scopedSmoke ? "safe_navigation" : "functional");
    setStopReceipt(null);
    setSuiteBusy(true); setError("");
    const stopKeepalive = startAutopilotKeepalive();
    const executingProjectId = selectedProjectId;
    const reconnecting = () => {
      if (activeProjectId.current === executingProjectId) setReconnectingStage("execution");
    };
    try {
      const [jobResponse, discoveryResponse] = await Promise.all([
        readAutopilotWithRetry(() => apiClient.get<AnalysisJob>(`/autopilot/jobs/${jobId}`, {
          params: { project_id: executingProjectId }, timeout: 15000,
        }), reconnecting, START_READ_DELAYS),
        readAutopilotWithRetry(() => apiClient.get<Discovery | null>(`/autopilot/${jobId}/discovery`, { timeout: 15000 }), reconnecting, START_READ_DELAYS),
      ]);
      if (activeProjectId.current !== executingProjectId) return;
      clearReconnecting("execution");
      const latestJob = jobResponse.data;
      const latestDiscovery = discoveryResponse.data;
      if (analysis?.job_id === jobId) applyJob(latestJob);
      const latestDiscoveryReady = discoveryVerifiedForExecution(latestDiscovery);
      const phase = latestJob.phase || latestJob.analysis?.phase || "context_ready";
      const previousSuite = phase === "blocked" && selectedTarget.provider === "local_runner" && latestDiscoveryReady
        ? (await readAutopilotWithRetry(
          () => apiClient.get<SuiteResult | null>(`/autopilot/${jobId}/suite`, { timeout: 15000 }), reconnecting, START_READ_DELAYS,
        )).data
        : null;
      if (activeProjectId.current !== executingProjectId) return;
      clearReconnecting("execution");
      const retryingLocalSuite = previousSuite?.provider === "local_runner"
        && previousSuite.status === "blocked"
        && (Boolean(options.testIds?.length) || previousSuite.executed_count === 0);
      const promptOnly = options.repeat?.prompt_only ?? (options.bucket === "permissions"
        && discoverySupportsPromptReplay(latestDiscovery, latestJob.analysis?.tests));
      const quick = Boolean(options.review && !options.scopedSmoke && !options.repeat && !options.testIds && coverageReview.coverage === "quick");
      const selectedBuckets = options.review && !options.repeat && !options.testIds ? TEST_BUCKETS.filter((bucket) =>
        (bucket !== "uat" || coverageReview.includeUat || includeTransactions)
        && (!["sit", "integration"].includes(bucket) || coverageReview.includeSit)
        && (coverageReview.coverage === "regression"
          || !["performance", "security", "compatibility"].includes(bucket)),
      ) : [];
      const modules = options.repeat?.coverage_modules
        ?? (options.scope === "modules" ? reviewModules : []);
      const completeApp = options.scope === "complete" && !options.scopedSmoke;
      const expandCoverage = !quick && (completeApp || (modules.length > 0 && !options.repeat && !options.scopedSmoke));
      if (!latestDiscoveryReady && !promptOnly) {
        const reason = latestDiscovery?.last_attempt_reason
          || latestDiscovery?.target_identity_reason
          || latestDiscovery?.error
          || latestJob.checkpoint_message
          || "The uploaded app was not verified in the foreground.";
        setContextNotice(`Case execution is waiting for Runtime Discovery to verify the selected target. ${reason}`);
        return;
      }
      const runnablePhases: WorkflowPhase[] = ["cases_approved", "execution_ready", "completed", "partial", "failed"];
      if (phase === "cases_pending_review" && !expandCoverage) {
        if (!(await approveCases(jobId))) return;
      } else if (phase === "running") {
        setContextNotice("An execution batch is already running for this app. I did not start a duplicate batch.");
        return;
      } else if (!runnablePhases.includes(phase) && !retryingLocalSuite && !expandCoverage) {
        setContextNotice(`Execution is waiting for Autopilot to reach case review. Current phase: ${workflowPhaseLabel(phase)}.`);
        return;
      }
      // Approval failures stop here; they never fall through to suite submission.

      const run = await startAutopilotOperation<SuiteRunStatus>(`/autopilot/${jobId}/suite/start`, {
        ...selectedTarget,
        ...(!options.target ? runtimeTestData(!options.repeat && !options.testIds) : {}),
        ...(options.repeat ? { max_tests: options.repeat.max_tests } : options.scopedSmoke ? { max_tests: 1 } : {}),
        time_limit_minutes: options.repeat ? options.repeat.time_limit_minutes ?? null : quick ? QUICK_CHECK_MINUTES : null,
        test_ids: options.repeat?.test_ids ?? options.testIds ?? [],
        buckets: options.repeat?.buckets ?? (options.bucket && !promptOnly ? [options.bucket] : selectedBuckets),
        coverage_modules: modules,
        skip_sign_in: latestDiscovery?.skip_sign_in ?? false,
        include_transaction_submissions: includeTransactions,
        confirm_isolated_uat: includeTransactions,
        include_deferred: options.repeat?.include_deferred ?? !quick,
        prompt_only: promptOnly,
        execution_mode: executionMode,
        run_all_eligible: options.repeat?.run_all_eligible ?? (!options.scopedSmoke && !promptOnly),
        discover_first: expandCoverage,
        full_application: completeApp && !quick,
      }, {
        timeout: 20000,
        onReconnect: reconnecting,
        unconfirmedMessage: EXECUTION_NOT_CONFIRMED,
        stopWaiting: () => activeProjectId.current !== executingProjectId,
        lookup: async (requestId) => {
          const { data: current } = await apiClient.get<SuiteRunStatus | null>(`/autopilot/${jobId}/suite/run`, { timeout: 8000 });
          return { value: current?.request_id === requestId ? current : null };
        },
      });
      if (activeProjectId.current !== executingProjectId) return;
      setSuiteProgress(run.status === "queued" || run.status === "running" ? { ...run, jobId } : null);
      setSuiteRequest({ jobId, runId: run.run_id });
      setCaseView("results");
      void queryClient.invalidateQueries({ queryKey: ["autopilot-activity", selectedProjectId] });
      if (!options.target && !options.review) void refreshSavedRunInstructions(jobId);
    } catch (err) {
      if (activeProjectId.current !== executingProjectId) return;
      if (err instanceof AutopilotRequestUnconfirmed) {
        setContextNotice(err.message);
        void queryClient.invalidateQueries({ queryKey: ["autopilot-activity", selectedProjectId] });
      } else if (isTemporaryAutopilotError(err)) {
        setContextNotice("Connection interrupted before execution could start. Try again when connected.");
      } else {
        setError(readableError(err, "Autopilot suite execution could not start"));
      }
    } finally {
      stopKeepalive();
      clearReconnecting("execution");
      setSuiteBusy(false);
    }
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
  const openSuiteEvidence = (asset: SuiteEvidenceAsset) => {
    if (asset.kind === "screenshot" || asset.kind === "video") {
      setVisualEvidence({ asset_id: asset.asset_id, kind: asset.kind, filename: asset.filename });
    } else {
      void downloadSuiteEvidence(asset);
    }
  };
  const submitSuiteDefect = async (payload: DefectSubmission) => {
    if (!analysis || !defectTarget) return;
    setDefectBusy(true); setDefectError("");
    try {
      const { data: defect } = await autopilotDefectsApi.create(analysis.job_id, {
        test_id: defectTarget.test_id,
        title: payload.title,
        description: payload.description,
        severity: payload.severity,
        integration_provider: payload.integration_provider,
      });
      await refreshSuiteDefects(analysis.job_id);
      if (payload.integration_provider === "jira") await defectsApi.sendToJira(defect.id);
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
    runSetupDraft.flush();
    setAnalysisProgress(3); setAnalysisStage(selectedDocumentAssetIds.length ? "reading_documents" : "queued");
    setBusy(true); setError(""); setSetupOpen(false); setExecution(null); setExecutionHistory([]); setReport(null);
    const stopKeepalive = startAutopilotKeepalive();
    try {
      const job = await startAutopilotAnalysis<AnalysisJob>(
        `/autopilot/${analysis.job_id}/rerun-analysis`,
        {
          upload_id: selectedUploadId || undefined, profile_id: profileId, surface_action: "new",
          target_kind: targetKind,
          setup_action: setupAction, reuse_existing_test_data: setupAction === "reuse",
          save_initial_inputs_for_reuse: saveInitialInputsForReuse,
          run_instructions: runInstructions.trim(), context,
          test_data_selection: testDataSelection,
          execution_mode: runMode, target_url: targetKind === "web" ? targetUrl.trim() || undefined : undefined,
          document_asset_ids: selectedDocumentAssetIds, document_analysis_run_id: documentAnalysisRunId || undefined,
        },
        { projectId: selectedProjectId, onRecovery: () => setAnalysisStage("reconnecting") },
      );
      // Keep the last completed analysis visible while the replacement job
      // is being persisted/polled. The new result replaces it atomically.
      setDiscovery(null); setAutomation(null); setSuite(null);
      applyJob(job);
      showJobInAddress(job.job_id);
      void queryClient.invalidateQueries({ queryKey: ["autopilot-activity", selectedProjectId] });
      const completed = await pollAnalysis(job.job_id);
      await Promise.all([
        continueFirstPass(completed, selectedTarget),
        refreshReportTabs(selectedProjectId),
        refreshAutomation(job.job_id),
        refreshReport(job.job_id),
        refreshWorkflow(job.job_id),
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

  const selectedPairedDevice = pairedDevices.find((device) => device.value === pairedDeviceValue)
    ?? (pairedDevices.length === 1 ? pairedDevices[0] : undefined);
  const activeTargetKind = analysis?.target_kind || targetKind;
  const currentExecutionTarget = executionPayload();
  const startExecutionTarget = executionPayload(targetKind, targetUrl.trim());
  const startTargetIssue = executionTargetIssue(startExecutionTarget);
  const startAnalysisIssue = analysisTargetIssue(startExecutionTarget);
  const runtimeTargetIssue = executionTargetIssue(currentExecutionTarget);
  const suiteActive = Boolean(suiteProgress && suiteProgress.jobId === analysis?.job_id);
  const currentJobId = analysisJobInProgress || analysis?.job_id || requestedJobId;
  const currentActivity = workspaceActivity && (!currentJobId || currentJobId === workspaceActivity.job_id) ? workspaceActivity : null;
  const activeActivity = currentActivity && ["queued", "analyzing", "discovering", "running", "stopping"].includes(currentActivity.state)
    ? currentActivity : null;
  const liveDiscovery = activeActivity?.discovery;
  const exploreMinutes = discoveryBusy ? exploreTimeLeft(discovery) : null;
  const exploreTime = suiteActive && suiteProgress?.activity === "discovery" && suiteProgress.seconds_left != null
    ? `${suiteProgress.seconds_left_is_limit ? "At most" : "About"} ${minutesLeft(suiteProgress.seconds_left)} min left to explore`
    : exploreMinutes ? `About ${exploreMinutes} min left to explore`
      : discoveryBusy ? `At most ${EXPLORE_LIMIT_MINUTES} min to explore` : "";
  const analysisMilestone = analysisMilestones[activeActivity?.stage || analysisStage] || "Analyzing the target";
  const stopTarget = suiteProgress && suiteActive
    ? { jobId: suiteProgress.jobId, runId: suiteProgress.run_id }
    : activeActivity ? { jobId: activeActivity.job_id, runId: activeActivity.run_id } : null;
  const stopping = Boolean(stopTarget && (activeActivity?.state === "stopping"
    || (suiteActive && suiteProgress?.stop_requested)
    || (stopReceipt?.jobId === stopTarget.jobId && stopReceipt.runId === stopTarget.runId)));
  const deviceWorkBusy = busy || resumeBusy || discoveryBusy || restoredDiscoveryActive || suiteBusy || suiteActive || smokeBusy || Boolean(activeActivity);
  const stopRun = async () => {
    if (!stopTarget || stopBusy || stopping) return;
    setStopBusy(true);
    try {
      // The server clears a stop when the next pass starts, so remember it here.
      discoveryStopped.current = true;
      const { data } = await apiClient.post<AutopilotActivity>(`/autopilot/${stopTarget.jobId}/stop`, null, {
        params: { run_id: stopTarget.runId || undefined }, timeout: 15000,
      });
      if (data.state === "stopping") setStopReceipt(stopTarget);
      else setContextNotice("Run stopped. Completed results are saved.");
    } catch (err) {
      if (isTemporaryAutopilotError(err)) {
        setContextNotice("The stop request could not be confirmed. Checking the saved run status.");
      } else {
        setContextNotice(readableError(err, "Could not stop this run"));
      }
    } finally {
      setStopBusy(false);
      void queryClient.invalidateQueries({ queryKey: ["autopilot-activity", selectedProjectId] });
    }
  };
  const executionUnavailable = deviceWorkBusy || Boolean(runtimeTargetIssue) || !artifactAvailable;
  const canContinueDiscovery = Boolean(discovery?.can_continue && discovery.exploration_cursor
    && discovery.provider === currentExecutionTarget?.provider && discovery.device_name === currentExecutionTarget.device_name
    && (discovery.local_runner_id ?? null) === currentExecutionTarget.local_runner_id
    && (discovery.target_kind === "web" || Boolean(discovery.transaction_journey_mapping_requested) === !runSafeSmokeOnly));
  const releaseDecision = deviceWorkBusy || currentActivity?.state === "waiting_for_input" || currentActivity?.state === "stopped"
    ? "PENDING" : report?.recommendation ?? "PENDING";
  const reportPending = releaseDecision === "PENDING";
  const releaseRationale = deviceWorkBusy ? "The release decision is pending until this run concludes."
    : report?.recommendation === releaseDecision ? report.rationale
    : "The release decision is pending until the run can be completed.";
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
  const scopedFixtureCases = runScope === "modules" && reviewModules.length > 0 ? new Set(
    (analysis?.tests || []).filter((test) => reviewModules.some((module) =>
      test.journey === module || test.page_label === module)).map((test) => test.id),
  ) : null;
  const fixtureRequests = [...new Map(pendingInputRequests.filter((request) =>
    !request.reference_present && !request.sensitive && !request.credential_bundle
      && !["username", "password", "otp"].includes(request.input_hint || "")
      && (["test_data", "acceptance", "integration", "environment"].includes(request.category) || request.key === "account_role")
      && (!scopedFixtureCases || !request.required_for.length || request.required_for.some((id) => scopedFixtureCases.has(id))),
  ).map((request) => [request.key, request])).values()];
  const requiredFixtureRequests = fixtureRequests.filter((request) =>
    request.source === "runtime" && Boolean(request.field_label || request.control_id),
  );
  const applySavedFixtures = (profile: SetupProfile) => {
    setSetup(profile);
    setSetupDraft(profile);
    setInputDrafts(buildInputDrafts(profile));
    setContextNotice("Test Data saved. Rerun the affected cases when you’re ready.");
  };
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
  const simpleSignIn = Boolean(activeCheckpointRequest?.credential_bundle && activeCheckpointDraft);
  const checkpointWaiting = Boolean(analysis && pendingCheckpointRequests.length > 0);
  const openRequiredTestData = () => {
    const input = pendingCheckpointRequests[0];
    if (input) openSetup(input.key);
    else if (requiredFixtureRequests.length) setFixtureDialogOpen(true);
  };
  const requestForTest = (test: Pick<TestCase, "id" | "journey" | "page_label" | "page_url"> | AutomationTest) => {
    const testId = "id" in test ? test.id : test.test_id;
    if (testId === "QT-AUTO-FUNC-001") return null;
    const requests = pendingInputRequests.filter((item) => item.source === "runtime" || item.credential_bundle);
    return requests.find((item) => item.required_for.includes(testId))
      || requests.find((item) => item.journey && item.journey === test.journey && item.page_label && item.page_label === test.page_label)
      || null;
  };
  const analysisButtonLabel = checkpointWaiting
    ? "Required Test Data"
    : busy
      ? "Inspecting target…"
      : resumeBusy
        ? "Resuming Autopilot…"
        : "Analyze";

  const targetIsSelected = targetKind === "web" ? Boolean(targetUrl.trim()) : Boolean(file || selectedUploadId);
  const targetName = targetKind === "web"
    ? analysis?.target_url || targetUrl || "Add a website URL"
    : selectedApplicationName || analysis?.filename || `Choose an ${targetKind === "ios" ? "iOS IPA" : "Android APK"}`;
  const observedModules = Array.from(new Set(
    (discovery?.screens || []).map(observedModuleName).filter((value): value is string => Boolean(value)),
  )).sort((left, right) => left.localeCompare(right));
  const analysisOutcomes = report?.metrics;
  const outcomeSummary = analysisOutcomes ? [
    `${analysisOutcomes.passed_count} passed`,
    `${analysisOutcomes.failed_count} failed`,
    `${analysisOutcomes.blocked_count} blocked`,
    `${analysisOutcomes.skipped_count} skipped`,
    `${Math.max(0, analysisOutcomes.designed_test_cases - analysisOutcomes.passed_count
      - analysisOutcomes.failed_count - analysisOutcomes.blocked_count - analysisOutcomes.skipped_count)} not run`,
  ].join(" · ") : null;
  const moduleOptions = [...new Set([...observedModules, ...(analysis?.scope_modules || [])])];
  const previousRuns = useQuery({
    queryKey: ["autopilot-repeat-selection", analysis?.job_id, suite?.run_id],
    enabled: Boolean(analysis && suite && !suiteActive),
    queryFn: async () => (await apiClient.get<SuiteHistory>(`/autopilot/${analysis?.job_id}/suite/history`, {
      params: { limit: 10 },
    })).data,
  });
  const previousRun = previousRuns.data?.iterations.find((iteration) => iteration.run_id === suite?.run_id);
  const availableCaseIds = new Set(analysis?.tests.map((test) => test.id));
  const repeatCaseIds = suite?.tests.filter((test) => availableCaseIds.has(test.test_id)).map((test) => test.test_id) || [];
  const repeatSelection = previousRun?.selection ?? (repeatCaseIds.length ? {
    test_ids: repeatCaseIds, buckets: [], coverage_modules: [], max_tests: repeatCaseIds.length,
    prompt_only: false, include_deferred: true, execution_mode: suite?.execution_mode ?? "functional",
    run_all_eligible: true, include_transaction_submissions: false,
  } satisfies SuiteSelection : null);
  const observedCheckpoint = checkpointWaiting && !discovery?.skip_sign_in;
  const hasResults = Boolean(suite || execution || requestedRunId || workflowPhase === "failed" || workflowPhase === "partial");
  const showResultCases = hasResults || suiteActive || executionHistory.length > 0;
  const visibleCaseView = showResultCases ? caseView ?? "results" : "plan";
  const casesExpanded = resultSections["autopilot-cases"] ?? showResultCases;
  const planReady = Boolean(analysis && (discoveryVerifiedForExecution(discovery) || discoverySupportsPromptReplay(discovery, analysis.tests)));
  const completeTransactions = Boolean(testSystem.data?.confirmed) && transactionsSkippedJobId !== analysis?.job_id;
  const transactionsUnavailable = runSafeSmokeOnly || Boolean(discovery?.skip_sign_in && discovery.target_kind !== "web")
    || (runScope !== "repeat" && coverageReview.coverage === "quick");
  const saveTestSystem = async () => {
    const jobId = analysis?.job_id;
    const identity = testSystem.data?.identity;
    if (!jobId || !identity || !testSystemDialog) return;
    const confirmed = testSystemDialog === "confirm";
    setTestSystemBusy(true); setTestSystemError("");
    try {
      await apiClient.put(`/autopilot/${jobId}/test-system`, { identity, confirmed }, { timeout: 15000 });
      await testSystem.refetch();
      setTransactionsSkippedJobId(null);
      setTestSystemDialog(null);
    } catch (err) {
      setTestSystemError(readableError(err, "The confirmation could not be saved"));
    } finally { setTestSystemBusy(false); }
  };
  const activeSafeSmoke = runSafeSmokeOnly && runScope !== "repeat";
  const startReviewLabel = activeSafeSmoke ? "Run smoke check"
    : runScope === "repeat" ? "Repeat last run"
      : coverageReview.coverage === "quick" ? "Run quick check"
        : runScope === "modules" ? "Run selected modules" : "Run complete app";
  const scrollToSection = (sectionId: string) => {
    if (sectionId === "autopilot-test-coverage") setCaseView("plan");
    if (sectionId === "autopilot-results" || sectionId === "autopilot-smoke") setCaseView("results");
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
  // "Open run" on a finished run goes to its cases, also while another run is active.
  const shownRunId = useRef("");
  useEffect(() => {
    if (!analysis || !requestedRunId || shownRunId.current === requestedRunId || workspaceActivity === undefined) return;
    shownRunId.current = requestedRunId;
    if (requestedRunId === suiteProgress?.run_id || requestedRunId === workspaceActivity?.run_id) return;
    setCaseView("results");
    setResultSections((current) => ({ ...current, "autopilot-cases": true }));
    window.setTimeout(() => document.getElementById("autopilot-cases")?.scrollIntoView({ behavior: "smooth", block: "start" }), 300);
  }, [analysis, requestedRunId, suiteProgress?.run_id, workspaceActivity]);
  const shownPlanJob = useRef("");
  useEffect(() => {
    if (!planRequested || !analysis || shownPlanJob.current === analysis.job_id || (requestedJobId && requestedJobId !== analysis.job_id)) return;
    shownPlanJob.current = analysis.job_id;
    setCaseView("plan");
    setResultSections((current) => ({ ...current, "autopilot-cases": true }));
    window.setTimeout(() => document.getElementById("autopilot-cases")?.scrollIntoView({ behavior: "smooth", block: "start" }), 300);
  }, [analysis, planRequested, requestedJobId]);
  const openCoverageGroup = (filter: Exclude<TestBucketFilter, "all" | TestBucket>) => {
    setTestBucketFilter(filter);
    setJourneyFilter("all");
    setSuiteOutcomeFilter("all");
    scrollToSection("autopilot-test-coverage");
  };
  const openScopeSetup = () => {
    setScopeExpanded(true);
    scrollToSection("autopilot-scope");
  };

  const keepAppDataChoice = <Box>
    <FormControlLabel control={<Checkbox size="small" checked={keepAppData} disabled={deviceWorkBusy}
      onChange={(event) => {
        setKeepAppData(event.target.checked);
        localStorage.setItem(KEEP_APP_DATA_KEY, event.target.checked ? "yes" : "no");
      }} />} label="Keep app data on the phone" />
    <Typography variant="body2" color={keepAppData ? "text.secondary" : "warning.main"}>
      {keepAppData
        ? "The app opens as you left it, signed in or not. Cases that need its data cleared are not run."
        : "A new crawl clears this app's data on the phone, including its sign-in. Permission cases clear it too."}
    </Typography>
  </Box>;
  const continueDiscoveryButton = discovery?.exploration_cursor && canContinueDiscovery && (
    <Button variant={planReady ? "text" : "contained"} disabled={executionUnavailable || planAwaitingApproval}
      onClick={() => void runDiscovery(discovery.job_id, discovery.exploration_cursor || undefined)}>
      Continue discovery
    </Button>
  );

  const startDiscoveryForCase = () => {
    if (planAwaitingApproval) void approvePlanAndDiscover();
    else void runDiscovery(undefined, discovery?.exploration_cursor || undefined);
  };
  const openCaseRequirement = (request: AutopilotInputRequest | null, needsDiscovery: boolean) => {
    if (request) return <Button size="small" disabled={deviceWorkBusy} onClick={() => openSetup(request.key)}>
      {request.credential_bundle ? "Enter sign-in details" : `Provide ${request.field_label || request.label}`}
    </Button>;
    return needsDiscovery && <Button size="small" disabled={deviceWorkBusy || executionUnavailable} onClick={startDiscoveryForCase}>Run discovery</Button>;
  };

  return <Stack spacing={1.2} className="qtxpert-autopilot" sx={{
    pb: 2.5,
    "& .autopilot-compact .MuiCardContent-root": { p: { xs: 1.2, md: 1.5 }, "&:last-child": { pb: { xs: 1.2, md: 1.5 } } },
    "@media (prefers-reduced-motion: reduce)": { "& *": { scrollBehavior: "auto !important", transition: "none !important" } },
  }}>
    <Stack component="header" direction={{ xs: "column", sm: "row" }} spacing={1.2}
      justifyContent="space-between" alignItems={{ sm: "center" }} sx={{ py: 1 }}>
      <Box>
        <Typography id="autopilot-page-title" component="h1" variant="h4" fontWeight={800}>Autopilot</Typography>
      </Box>
      <Button variant="outlined" startIcon={<FolderOutlinedIcon />} disabled={deviceWorkBusy}
        onClick={() => setSavedAnalysesOpen(true)}>Saved analyses</Button>
    </Stack>

    <LaptopConnection />

    <Accordion id="autopilot-scope" variant="outlined" expanded={scopeExpanded} onChange={(_, expanded) => setScopeExpanded(expanded)} sx={{ borderRadius: "12px !important", overflow: "hidden", "&::before": { display: "none" }, "&.Mui-expanded": { my: 0 }, scrollMarginTop: 16 }}>
      <AccordionSummary expandIcon={<ExpandMoreRoundedIcon />} aria-controls="autopilot-scope-content" id="autopilot-scope-header" sx={{ px: { xs: 1.25, md: 1.75 }, minHeight: 58, "& .MuiAccordionSummary-content": { my: .8, minWidth: 0 } }}>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ minWidth: 0, flex: 1 }}>
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Typography variant="subtitle2" fontWeight={800}>Run setup</Typography>
            {!scopeExpanded && <Typography variant="caption" color="text.secondary" noWrap display="block" title={targetName}>{targetName}</Typography>}
          </Box>
        </Stack>
      </AccordionSummary>
      <AccordionDetails sx={{ px: { xs: 1.25, md: 1.75 }, pt: 0, pb: 1.5 }}>
      <Grid container spacing={1} sx={{ mb: 1 }}>
        <Grid item xs={12} sm={6} md={3}>
          <FormControl fullWidth size="small" disabled={deviceWorkBusy || contextBusy}>
            <InputLabel id="autopilot-target-label">Target type</InputLabel>
            <Select labelId="autopilot-target-label" label="Target type" value={targetKind} onChange={(event) => {
               const next = event.target.value as TargetKind;
               setTargetKind(next);
               runSetupDraft.flush();
               setFile(null); setSelectedUploadId(""); resetResult();
               releaseSavedInstructions();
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
        {targetKind === "web" && <Grid item xs={12} md={9}><TextField fullWidth size="small" label="Website URL" placeholder="https://qa.example.com" value={targetUrl} disabled={deviceWorkBusy} onChange={(event) => {
          const nextUrl = event.target.value;
          setTargetUrl(nextUrl);
          if (contextSource === "default" || instructionsJobId.current) {
            setContext(contextForTarget(selectedProfile, "web", null, nextUrl));
            setContextSource("default");
          }
          releaseSavedInstructions();
          resetResult();
        }} /></Grid>}
        {targetKind !== "web" && <Grid item xs={12} sm={6} md={5}><Stack spacing={.65}>
          <RepositoryAssetPicker
            projectId={selectedProjectId}
            value={selectedUploadId}
            assets={storedApks.filter((asset) => repositoryAssetExtension(asset) === buildExtension)}
            assetsLoading={repositoryLoading}
            assetsError={mobileAssets.isError}
            extensions={[buildExtension]}
            cacheKey="autopilot-mobile-assets"
            label="App build"
            emptyLabel="Upload a new build"
            noAssetsMessage={`Upload a .${buildExtension} build to get started.`}
            helperText=""
            showSelectedDetails={false}
            onChange={(value, selected) => {
               runSetupDraft.flush();
               setSelectedUploadId(value);
               if (selected) {
                 setFile(null);
                 setContext(contextForTarget(selectedProfile, targetKind, selected.filename.replace(/\.(apk|ipa)$/i, "")));
                 setContextSource("default");
               }
              if (!analysis) resetResult(); else setError("");
            }}
            disabled={deviceWorkBusy || contextBusy}
          />
          <Button component="label" size="small" variant="outlined"
            startIcon={<CloudUploadOutlinedIcon />} disabled={deviceWorkBusy}>
            {file ? file.name : "Upload app build"}
            <input hidden type="file" accept={`.${buildExtension}`} onChange={onFile} />
          </Button>
        </Stack></Grid>}
        {targetKind === "android" && <Grid item xs={12} sm={6} md={4}>
          <TextField select fullWidth size="small" id="autopilot-execution-provider" label="Run on"
            value={androidProvider} disabled={deviceWorkBusy} SelectProps={{ displayEmpty: true }} InputLabelProps={{ shrink: true }}
            onChange={(event) => {
              setAndroidProvider(event.target.value as AndroidProvider);
              setError("");
            }}>
            <MenuItem value="" disabled>Choose a provider</MenuItem>
            <MenuItem value="local_runner">Local phone</MenuItem>
            <MenuItem value="browserstack">BrowserStack</MenuItem>
          </TextField>
        </Grid>}
        {targetKind === "ios" && <Grid item xs={12} sm={6} md={8}>
          <TextField fullWidth size="small" label="Run on" value="BrowserStack" InputProps={{ readOnly: true }} />
        </Grid>}
        {startExecutionTarget?.provider === "local_runner" && <Grid item xs={12}>
          <Stack spacing={.65}>
            <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }}>
              <TextField select fullWidth size="small" id="autopilot-local-device" label="Android device"
                value={selectedPairedDevice?.value ?? ""} disabled={deviceWorkBusy || !pairedDevices.length}
                onChange={(event) => { setPairedDeviceValue(event.target.value); setError(""); }}
                sx={{ maxWidth: { sm: 450 } }} SelectProps={{ displayEmpty: true }} InputLabelProps={{ shrink: true }}>
                <MenuItem value="" disabled>{pairedDevices.length ? "Choose a device" : "No device available"}</MenuItem>
                {pairedDevices.map((device) => <MenuItem key={device.value} value={device.value}>{device.label}</MenuItem>)}
              </TextField>
              <Button size="small" disabled={deviceWorkBusy || localRunners.isFetching}
                onClick={() => void localRunners.refetch()}>Refresh devices</Button>
            </Stack>
            {startTargetIssue && <Typography variant="body2" color="text.secondary" role="status">{startTargetIssue}</Typography>}
            {keepAppDataChoice}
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
      <Grid container spacing={1.25}>
        <Grid item xs={12} md={8}>
          <TextField fullWidth size="small" multiline minRows={3} maxRows={6} inputProps={{ maxLength: 8000, spellCheck: false }}
            label="Run instructions (optional)" autoComplete="off" disabled={deviceWorkBusy}
            placeholder={DEFAULT_RUN_INSTRUCTIONS}
            value={runInstructions} onBlur={runSetupDraft.flush} onChange={(event) => {
              typedInstructions.current = event.target.value;
              setRunInstructions(event.target.value);
              saveRunSetup({ run_instructions: event.target.value }, true);
            }}
            InputProps={{ endAdornment: <InputAdornment position="end" sx={{ alignSelf: "flex-start", mt: 1 }}>
              <FieldHint label="Help with run instructions">
                Enter a UAT User ID and Password when needed. Use <code>Test data: Field = Value</code> for other inputs.
                Autopilot saves sign-in details to Test Data when you start analysis.
              </FieldHint>
            </InputAdornment> }} />
          <Stack direction="row" spacing={.75} useFlexGap alignItems="center" flexWrap="wrap" sx={{ mt: .5 }}>
            <FormControlLabel control={<Checkbox size="small" checked={reuseExistingTestData} disabled={deviceWorkBusy} onChange={(event) => {
              setReuseExistingTestData(event.target.checked);
              saveRunSetup({ reuse_existing_test_data: event.target.checked });
            }} />} label="Use saved Test Data" />
            <Button size="small" disabled={deviceWorkBusy || !selectedProjectId} onClick={() => setRepositoryDialog("data")}>
              Open Test Data{testDataSelection.record_ids.length + testDataSelection.file_ids.length > 0 ? ` (${testDataSelection.record_ids.length + testDataSelection.file_ids.length})` : ""}
            </Button>
            <Button size="small" disabled={deviceWorkBusy || !selectedProjectId} onClick={() => setRepositoryDialog("documents")}>
              Open repository{selectedDocumentAssetIds.length > 0 ? ` (${selectedDocumentAssetIds.length})` : ""}
            </Button>
            <Button size="small" onClick={() => void generateContext("improve")} disabled={deviceWorkBusy || contextBusy || !targetIsSelected}
              startIcon={contextBusy ? <CircularProgress size={14} /> : <AutoAwesomeIcon />}>{contextBusy ? "Writing context…" : "Improve context with AI"}</Button>
          </Stack>
          {runSetupDraft.failed && <Typography variant="caption" color="error">Run setup could not be saved. Edit it again to retry.</Typography>}
        </Grid>
      </Grid>
      {startAnalysisIssue && startExecutionTarget?.provider === "browserstack" && <Alert severity="info" sx={{ mt: 1 }}
        action={executionProviders.isError && <Button size="small" onClick={() => void executionProviders.refetch()}>Retry</Button>}>
        {startAnalysisIssue}
      </Alert>}
      <Stack direction={{ xs: "column", sm: "row" }} spacing={1} useFlexGap flexWrap="wrap" sx={{ mt: 1.5 }}>
        <Button disabled={!targetIsSelected || deviceWorkBusy || !selectedProjectId || (!checkpointWaiting && Boolean(startAnalysisIssue))}
          onClick={checkpointWaiting ? openRequiredTestData : () => void analyze()} variant={analysis ? "outlined" : "contained"}
          startIcon={busy || resumeBusy ? <CircularProgress size={16} color="inherit" /> : <AutoAwesomeIcon />}>{analysisButtonLabel}</Button>
      </Stack>
      <Box component="details" sx={{ mt: 1.5 }}>
        <Typography component="summary" variant="body2" sx={{ cursor: "pointer" }}>Setup options</Typography>
        <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" alignItems="center" sx={{ mt: .75 }}>
          <FormControlLabel control={<Checkbox size="small" checked={saveInitialInputsForReuse} disabled={deviceWorkBusy}
            onChange={(event) => setSaveInitialInputsForReuse(event.target.checked)} />} label="Save other inputs to Test Data" />
          <Button size="small" onClick={resetToDefaultBrief} disabled={deviceWorkBusy || contextBusy}>Reset brief</Button>
          {analysis && <Button size="small" disabled={deviceWorkBusy || !selectedProjectId || Boolean(startAnalysisIssue)}
            onClick={startRerun}>{activeTargetKind === "web" ? "Reanalyze and explore website" : "Reanalyze and explore app on device"}</Button>}
        </Stack>
        {contextScope && <Typography variant="body2" color="text.secondary" sx={{ mt: .75 }}>{contextScope.summary}</Typography>}
        <TextField select fullWidth size="small" label="Domain profile" value={selectedProfile.id}
          onChange={(event) => selectProfile(event.target.value)} disabled={deviceWorkBusy} sx={{ my: 1.25 }}>
          {profiles.map((profile) => <MenuItem key={profile.id} value={profile.id}>{profile.name}</MenuItem>)}
        </TextField>
      </Box>
      </AccordionDetails>
    </Accordion>

    {(busy || deviceWorkBusy) && <Paper variant="outlined" role="status" aria-live="polite" sx={{ p: 2 }}>
      <Stack direction="row" spacing={1.25} alignItems="center">
        <CircularProgress size={19} />
        <Box sx={{ flex: 1 }}>
          <Typography fontWeight={750}>
            {stopping ? "Stopping the run"
              : uploadProgress?.phase === "uploading" ? "Uploading app build"
              : uploadProgress?.phase === "saving" ? "Saving app build"
              : busy && analysisStage === "reconnecting" ? "Checking for the saved analysis"
              : suiteActive && suiteProgress?.status === "queued" ? "Run queued"
              : suiteActive && suiteProgress?.activity === "execution"
                ? suiteProgress.cases_checked || suiteProgress.total_cases ? "Testing the app" : "Preparing cases and connecting to the target"
              : suiteActive && suiteProgress?.activity === "discovery" ? "Discovering screens and journeys"
              : discoveryBusy || restoredDiscoveryActive || resumeBusy || activeActivity?.state === "discovering" ? "Discovering screens and journeys"
              : suiteBusy ? "Starting execution"
              : activeActivity?.state === "running" ? "Testing the app" : analysisMilestone}
          </Typography>
          <Typography variant="body2" color="text.secondary">
            {stopping ? "The current step can finish before the run stops."
              : uploadProgress?.phase === "uploading" && uploadProgress.percent != null
              ? `${uploadProgress.percent}% uploaded`
              : uploadProgress || (busy && analysisStage === "reconnecting") ? targetName
              : suiteActive && suiteProgress?.activity === "execution" && (suiteProgress.cases_checked || suiteProgress.total_cases)
              ? `${(suiteProgress.cases_checked ?? 0) + (suiteProgress.waiting_cases ?? 0)} ${suiteProgress.total_cases ? `of ${suiteProgress.total_cases + (suiteProgress.waiting_cases ?? 0)} ` : ""}${!suiteProgress.total_cases && (suiteProgress.cases_checked ?? 0) + (suiteProgress.waiting_cases ?? 0) === 1 ? "case" : "cases"} checked${suiteProgress.waiting_cases ? ` · ${suiteProgress.waiting_cases} of them need setup` : ""}${suiteProgress.seconds_left ? ` · About ${Math.max(1, Math.round(suiteProgress.seconds_left / 60))} min left` : ""} · ${suiteProgress.resting ? "Waiting for the server to free memory, then the run continues by itself" : "Results are saved during the run"}`
              : liveDiscovery ? `${liveDiscovery.screen_count} ${liveDiscovery.screen_count === 1 ? "screen" : "screens"} observed${exploreTime ? ` · ${exploreTime}` : ""}`
              : suiteActive || activeActivity?.state === "discovering" || discoveryBusy
              ? [targetName, exploreTime].filter(Boolean).join(" · ")
              : busy && !suiteProgress ? `${Math.min(99, activeActivity?.percent ?? analysisProgress)}% · ${targetName}`
              : targetName}
          </Typography>
        </Box>
        {stopTarget && <Button color="error" size="small" variant="outlined" disabled={stopBusy || stopping}
          onClick={() => void stopRun()} sx={{ flexShrink: 0 }}>Stop run</Button>}
      </Stack>
      {Boolean(liveDiscovery?.recent_screens.length) && <Stack component="ul" spacing={.25} sx={{ mb: 0, pl: 4 }}>
        {liveDiscovery?.recent_screens.map(({ screen, module }, index) => <Typography key={`${screen}-${index}`} component="li" variant="body2" color="text.secondary">
          {module && module !== screen ? `${module} · ${screen}` : screen}
        </Typography>)}
      </Stack>}
    </Paper>}
    {analysis && !deviceWorkBusy && !busy && <Paper component="section" aria-labelledby="autopilot-review-title"
      variant="outlined" sx={{ p: { xs: 1.5, md: 2 }, borderRadius: 3 }}>
      <Stack spacing={1.5}>
        <Stack direction={{ xs: "column", sm: "row" }} spacing={1} justifyContent="space-between">
          <Box>
            <Typography id="autopilot-review-title" variant="h6" fontWeight={800}>
              {observedCheckpoint ? "Continue discovery" : planReady ? "Review test run" : canContinueDiscovery ? "Exploring is not finished" : "Discover application"}
            </Typography>
            {activeTargetKind !== "web" && (analysis.version_name || analysis.version_code) && <Typography variant="body2" color="text.secondary">
              {[analysis.version_name && `Version ${analysis.version_name}`, analysis.version_code && `build ${analysis.version_code}`].filter(Boolean).join(" · ")}
            </Typography>}
            {discovery && <Typography variant="body2" color="text.secondary">
              {discovery.screen_count} {discovery.screen_count === 1 ? "screen" : "screens"} observed
              {observedModules.length ? ` · ${observedModules.length} ${observedModules.length === 1 ? "module" : "modules"}` : ""}
              {discovery.authenticated_surface_observed ? " · Signed in" : discovery.skip_sign_in ? " · Continued without sign-in" : ""}
            </Typography>}
          </Box>
        </Stack>
        {observedCheckpoint ? <Stack spacing={1}>
          <Typography variant="body2">{pendingCheckpointRequests[0]?.question || pendingCheckpointRequests[0]?.reason || "Sign-in is needed to reach the next screen."}</Typography>
          <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap">
            <Button variant="contained" onClick={openRequiredTestData}>Required Test Data</Button>
            {pendingCheckpointRequests[0]?.category === "credential" && <Button onClick={continueWithoutSignIn}>Continue without sign-in</Button>}
          </Stack>
        </Stack> : planReady ? <>
          <FormControl>
            <Typography id="autopilot-run-scope-label" variant="subtitle2">Test scope</Typography>
            <RadioGroup row aria-labelledby="autopilot-run-scope-label" value={runScope}
              onChange={(event) => setRunScope(event.target.value as RunScope)}>
              <FormControlLabel value="complete" control={<Radio size="small" />} label="Complete app" />
              <FormControlLabel value="modules" control={<Radio size="small" />} label="Select modules" disabled={!moduleOptions.length} />
              {repeatSelection && <FormControlLabel value="repeat" control={<Radio size="small" />} label="Repeat last run" />}
            </RadioGroup>
          </FormControl>
          {runScope === "repeat" && repeatSelection && <Typography variant="body2" color="text.secondary">
            {previousRun ? `Iteration ${previousRun.iteration} · ` : ""}
            {previousRun?.selection ? repeatSelection.coverage_modules.join(", ") || "Same case selection"
              : `${repeatSelection.test_ids.length} recorded ${repeatSelection.test_ids.length === 1 ? "case" : "cases"}`}
            {repeatSelection.include_transaction_submissions && testSystem.data?.confirmed ? " · Completes transactions" : ""}
          </Typography>}
          {runScope !== "repeat" && !runSafeSmokeOnly && <FormControl>
            <Typography id="autopilot-run-length-label" variant="subtitle2">Time</Typography>
            <RadioGroup row aria-labelledby="autopilot-run-length-label" value={coverageReview.coverage === "quick" ? "quick" : "full"}
              onChange={(event) => {
                const quick = event.target.value === "quick";
                setCoverageReview((current) => ({ ...current, coverage: quick ? "quick" : current.coverage === "quick" ? "regression" : current.coverage }));
              }}>
              <FormControlLabel value="quick" control={<Radio size="small" />} label={`Quick check (about ${QUICK_CHECK_MINUTES} minutes)`} />
              <FormControlLabel value="full" control={<Radio size="small" />} label="Full run" />
            </RadioGroup>
            <Typography variant="body2" color="text.secondary">
              {coverageReview.coverage === "quick"
                ? "Runs the app's main jobs and most important checks first, on the saved map."
                : "Explores the app again, then runs every case. The time left shows once it is known."}
            </Typography>
          </FormControl>}
          {runScope === "modules" && <FormControl fullWidth size="small">
            <InputLabel id="autopilot-module-label" shrink>Modules</InputLabel>
            <Select<string[]> multiple displayEmpty labelId="autopilot-module-label" label="Modules" value={reviewModules}
              renderValue={(values) => values.length ? values.join(", ") : "Choose one or more modules"}
              onChange={(event) => setReviewModules(typeof event.target.value === "string" ? [] : event.target.value)}>
              {moduleOptions.map((module) => <MenuItem key={module} value={module}>
                <Checkbox size="small" checked={reviewModules.includes(module)} />{module}
              </MenuItem>)}
            </Select>
          </FormControl>}
          {runScope !== "repeat" && testSystem.data?.identity && (testSystem.data.confirmed
            ? <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" alignItems="center">
              <FormControlLabel sx={{ mr: 0 }} control={<Checkbox size="small"
                checked={completeTransactions && !transactionsUnavailable} disabled={transactionsUnavailable}
                onChange={(event) => setTransactionsSkippedJobId(event.target.checked ? null : analysis.job_id)} />}
                label="Complete transactions, such as orders, payments and forms" />
              {!testSystem.data.set_by_server && <Button size="small" onClick={() => { setTestSystemError(""); setTestSystemDialog("withdraw"); }}>
                Stop allowing transactions</Button>}
            </Stack>
            : <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }}>
              <Typography variant="body2" color="text.secondary">
                Orders, payments and form submissions are skipped until you confirm that this is a test system.
              </Typography>
              <Button size="small" variant="outlined" sx={{ flexShrink: 0, alignSelf: "flex-start" }}
                onClick={() => { setTestSystemError(""); setTestSystemDialog("confirm"); }}>Allow transactions</Button>
            </Stack>)}
          {runScope !== "repeat" && <Box component="details">
          <Typography component="summary" variant="body2" sx={{ cursor: "pointer" }}>Run options</Typography>
          <TextField select size="small" fullWidth label="Coverage" sx={{ mt: 1, maxWidth: 280 }}
            value={coverageReview.coverage}
            disabled={runSafeSmokeOnly || coverageReview.coverage === "quick"}
            onChange={(event) => setCoverageReview((current) => ({ ...current, coverage: event.target.value as RunCoverage }))}>
            {coverageReview.coverage === "quick" && <MenuItem value="quick">Quick check</MenuItem>}
            <MenuItem value="functional">Full functional</MenuItem>
            <MenuItem value="regression">Regression</MenuItem>
          </TextField>
          <Stack direction="row" sx={{ flexWrap: "wrap" }}>
            {analysis.tests.some((test) => test.bucket === "uat") && <FormControlLabel
              control={<Checkbox size="small" checked={coverageReview.includeUat}
                disabled={runSafeSmokeOnly}
                onChange={(event) => setCoverageReview((current) => ({ ...current, includeUat: event.target.checked }))} />}
              label="Include UAT cases" />}
            {analysis.tests.some((test) => test.bucket === "sit" || test.bucket === "integration") && <FormControlLabel
              control={<Checkbox size="small" checked={coverageReview.includeSit} disabled={runSafeSmokeOnly}
                onChange={(event) => setCoverageReview((current) => ({ ...current, includeSit: event.target.checked }))} />}
              label="Include SIT cases" />}
            <FormControlLabel control={<Checkbox size="small" checked={runSafeSmokeOnly}
              onChange={(event) => setRunSafeSmokeOnly(event.target.checked)} />} label="Run safe smoke only" />
          </Stack></Box>}
          {currentExecutionTarget?.provider === "local_runner" && !scopeExpanded && keepAppDataChoice}
          {discovery?.skip_sign_in && <Typography variant="body2" color="text.secondary">Sign-in-dependent cases may need another discovery pass.</Typography>}
          <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap">
            <Button variant="contained" startIcon={<PlayArrowRoundedIcon />}
              disabled={executionUnavailable || (runScope === "modules" && !reviewModules.length) || (runScope === "repeat" && !repeatSelection)}
              onClick={() => {
                if (runScope === "repeat" && repeatSelection) void runSuite(undefined, { repeat: repeatSelection, review: true });
                else if (activeSafeSmoke && runScope === "modules") void runSuite(undefined, { scopedSmoke: true, review: true, scope: runScope });
                else if (activeSafeSmoke) void runSmoke();
                else if (discoveryVerifiedForExecution(discovery)) void runSuite(undefined, { review: true, scope: runScope });
                else void runSuite(undefined, { bucket: "permissions" });
              }}>{discoveryVerifiedForExecution(discovery) || activeSafeSmoke || runScope === "repeat" ? startReviewLabel : "Test observed prompts"}</Button>
            {(checkpointWaiting || requiredFixtureRequests.length > 0) && <Button onClick={openRequiredTestData}>Required Test Data</Button>}
            {continueDiscoveryButton}
          </Stack>
        </> : <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" alignItems="center">
          {currentExecutionTarget?.provider === "local_runner" && !scopeExpanded && <Box sx={{ width: "100%" }}>{keepAppDataChoice}</Box>}
          {continueDiscoveryButton}
          <Button variant={continueDiscoveryButton ? "text" : "contained"} disabled={executionUnavailable} startIcon={<TravelExploreOutlinedIcon />}
            onClick={() => planAwaitingApproval ? void approvePlanAndDiscover() : void runDiscovery()}>
            {continueDiscoveryButton ? "Start over" : "Run discovery"}</Button>
        </Stack>}
        {(!artifactAvailable || runtimeTargetIssue && (!scopeExpanded || runtimeTargetIssue !== startTargetIssue)) && <Alert severity="info"
          action={!scopeExpanded && <Button size="small" color="inherit" onClick={openScopeSetup}>Open setup</Button>}>
          {!artifactAvailable ? "Choose an available app build in Run setup." : runtimeTargetIssue}
        </Alert>}
      </Stack>
    </Paper>}

    {reconnectingStage && <Alert severity="info" role="status">Connection interrupted. Reconnecting and keeping the last saved progress visible.</Alert>}
    {error && <Alert severity="error">{error}</Alert>}
    {discoveryError && <Alert severity="error" onClose={() => setDiscoveryError("")}>{discoveryError}</Alert>}
    {contextNotice && <Alert severity="info">{contextNotice}</Alert>}

    {analysis && stats && <>
      <ResultSection id="autopilot-cases" title="Cases" icon={<BugReportOutlinedIcon fontSize="small" />}
        expanded={casesExpanded}
        onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-cases": expanded }))}>
        {showResultCases && <Tabs value={visibleCaseView} onChange={(_, view: "results" | "plan") => setCaseView(view)}
          aria-label="Case view" sx={{ minHeight: 40 }}>
          <Tab value="results" label="Results" sx={{ minHeight: 40 }} />
          <Tab value="plan" label="Test plan" sx={{ minHeight: 40 }} />
        </Tabs>}
        {showResultCases && <Box id="autopilot-results" hidden={visibleCaseView !== "results"} sx={{ scrollMarginTop: 16 }}>
          {Boolean(suite?.left_for_full_run) && !suiteActive && <Alert severity="info" sx={{ my: 1 }}>
            The quick check ended after its {suite?.time_limit_minutes} minutes, with the most important cases first.
            {` ${suite?.left_for_full_run} more ${suite?.left_for_full_run === 1 ? "case is" : "cases are"} part of a full run.`}
          </Alert>}
          <SuiteExecutionResults key={`${analysis.job_id}:${requestedRunId}:${requestedOutcome}`} jobId={analysis.job_id} initialRunId={requestedRunId} initialOutcome={requestedOutcome} suite={suite} progress={suiteProgress}
            visible={casesExpanded && visibleCaseView === "results"} defects={suiteDefects}
            onEvidence={openSuiteEvidence}
            onLogDefect={(test) => { setDefectError(""); setDefectTarget(test); }}
            onDefectSent={() => { void refreshSuiteDefects(analysis.job_id); }}
            retryDisabled={executionUnavailable || activeSafeSmoke}
            onRetry={(tests, retrySelection) => {
              const currentIds = new Set(analysis.tests.map((test) => test.id));
              const testIds = tests.filter((test) => currentIds.has(test.test_id)).map((test) => test.test_id);
              if (testIds.length) void runSuite(analysis.job_id, { testIds, review: true, retrySelection });
              else setContextNotice("These cases belong to an earlier build. Open that analysis to rerun them.");
            }} />
          {(execution || executionHistory.length > 0) && <ResultSection id="autopilot-smoke" title="Smoke runs" icon={<PlayArrowRoundedIcon fontSize="small" />} expanded={resultSections["autopilot-smoke"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-smoke": expanded }))}><CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
          {execution && <Alert sx={{ mt: 2 }} severity={execution.status === "passed" ? "success" : execution.status === "blocked" ? "warning" : "error"}>Smoke: <b>{execution.status.toUpperCase()}</b> · {execution.provider} · {execution.duration_seconds}s{execution.current_package ? ` · ${execution.current_package}` : ""}{execution.error ? ` · ${execution.error}` : ""}</Alert>}
      {execution?.screenshot_asset_id && <Button size="small" onClick={() => openSuiteEvidence({
        asset_id: execution.screenshot_asset_id!, kind: "screenshot",
      })}>Screenshot</Button>}
          {executionHistory.length > 0 && <Box sx={{ mt: 2 }}><Typography variant="subtitle2" fontWeight={800}>Previous smoke runs</Typography><Stack spacing={1} sx={{ mt: 1 }}>{executionHistory.map((item) => <Paper key={item.execution_id} variant="outlined" sx={{ p: 1.25 }}><Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between"><Box><Typography variant="body2" fontWeight={700}>{item.status.toUpperCase()} · {item.request.provider} · {item.request.device_name}</Typography><Typography variant="caption" color="text.secondary">{new Date(item.created_at).toLocaleString()} · {item.duration_seconds}s</Typography></Box><Button size="small" variant="outlined" disabled={!runSafeSmokeOnly || smokeBusy} onClick={() => rerunSmoke(item.execution_id)}>Rerun</Button></Stack></Paper>)}</Stack></Box>}
           </CardContent></ResultSection>}
        </Box>}
        <Box id="autopilot-test-coverage" hidden={visibleCaseView !== "plan"} sx={{ scrollMarginTop: 16 }}>
          <CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
        <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" sx={{ mt: 1.5 }}>
          <TextField select size="small" label="Test type" value={testBucketFilter} sx={{ minWidth: 160 }}
            onChange={(event) => setTestBucketFilter(event.target.value as TestBucketFilter)}>
            <MenuItem value="all">All types</MenuItem>
            {Object.entries(COVERAGE_GROUP_LABELS).map(([key, label]) => <MenuItem key={key} value={key}>{label}</MenuItem>)}
            {TEST_BUCKETS.filter((bucket) => bucketCounts[bucket]).map((bucket) => (
              <MenuItem key={bucket} value={bucket}>{testBucketLabel[bucket]}</MenuItem>
            ))}
          </TextField>
          {hasResults && <TextField select size="small" label="Outcome" value={suiteOutcomeFilter} sx={{ minWidth: 140 }}
            onChange={(event) => setSuiteOutcomeFilter(event.target.value as typeof suiteOutcomeFilter)}>
            <MenuItem value="all">All outcomes</MenuItem>
            <MenuItem value="passed">Passed</MenuItem>
            <MenuItem value="failed">Failed</MenuItem>
            <MenuItem value="incomplete">Incomplete</MenuItem>
          </TextField>}
          {journeyOptions.length > 0 && <FormControl size="small" sx={{ minWidth: 190 }}>
            <InputLabel id="autopilot-journey-filter-label">Journey</InputLabel>
            <Select labelId="autopilot-journey-filter-label" label="Journey" value={journeyOptions.includes(journeyFilter) ? journeyFilter : "all"} onChange={(event) => setJourneyFilter(event.target.value)}>
              <MenuItem value="all">All journeys</MenuItem>
              {journeyOptions.map((journey) => <MenuItem key={journey} value={journey}>{journey}</MenuItem>)}
            </Select>
          </FormControl>}
        </Stack>
        <Box component="details" sx={{ mt: 1.25, px: 1, py: .75, border: "1px solid", borderColor: "divider", borderRadius: 2 }}>
          <Typography component="summary" variant="body2" sx={{ cursor: "pointer" }}>Generation plan</Typography>
           {effectivePlan && <Box sx={{ mt: 1.25, p: 1.25, border: "1px solid", borderColor: planAwaitingApproval ? "warning.light" : "divider", borderRadius: 1.5, bgcolor: "background.paper" }}>
             <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }} justifyContent="space-between">
               <Box sx={{ minWidth: 0 }}>
                 <Stack direction="row" spacing={.75} alignItems="center" useFlexGap flexWrap="wrap">
                   <Typography variant="body2" fontWeight={800}>Generation plan v{effectivePlan.version}</Typography>
                   <Chip size="small" label={workflowPhaseLabel(workflowPhase)} color={planAwaitingApproval ? "warning" : "success"} variant="outlined" />
                 </Stack>
               </Box>
               <Stack direction="row" spacing={.75} flexShrink={0}>
                 {effectivePlan.editable && <Button size="small" variant="text" onClick={openPlanEditor} disabled={workflowBusy || discoveryBusy}>Edit plan</Button>}
                 {planAwaitingApproval && <Button size="small" variant="contained" onClick={() => { void approvePlanAndDiscover(); }} disabled={workflowBusy || discoveryBusy || executionUnavailable} startIcon={workflowBusy ? <CircularProgress size={14} color="inherit" /> : <TravelExploreOutlinedIcon />}>{workflowBusy ? "Approving…" : "Approve & discover"}</Button>}
               </Stack>
             </Stack>
             <Stack direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .9 }}>
               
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
            {(checkpointWaiting || requiredFixtureRequests.length > 0) && <Button size="small" onClick={openRequiredTestData}>Required Test Data</Button>}
            {deferredInputRequests.length > requiredFixtureRequests.length && <Button size="small" onClick={() => openSetup(deferredInputRequests.find((item) => item.source !== "runtime")?.key)}>Additional data references</Button>}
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
                      <Tooltip title="Observed cases are grouped by journey. Starting cases are grouped by test area.">
                        <InfoOutlinedIcon sx={{ fontSize: 16, color: "text.secondary" }} />
                      </Tooltip>
                    </Stack>
                  </TableCell>
                </TableRow>
                {tests.map((test) => {
                  const bucket = normalizedBucket(test);
                  const compiled = automation?.tests.find((item) => item.test_id === test.id);
                  const probes = test.data_probes || [];
                  const runResult = suiteOutcomeByTestId.get(test.id);
                  const completedCase = runResult?.status === "passed" || runResult?.status === "failed";
                  const setupRequest = completedCase || compiled?.readiness === "executable" ? null : requestForTest(test);
                  const needsDiscovery = !completedCase && !setupRequest && !test.destructive && (
                    compiled?.readiness === "discovery_required" || (!compiled && Boolean(test.dependency) && !test.autonomous_candidate)
                  );
                  const runStatusLabel = suite
                    ? runResult ? runResult.status : "Not run"
                    : setupRequest ? "Needs input" : needsDiscovery ? "Needs discovery" : compiled?.readiness === "executable" ? "Ready" : testModeLabel(test);
                  const runStatusColor = !suite ? (test.destructive ? "warning" : setupRequest || needsDiscovery ? "info" : "default")
                    : runResult?.status === "passed" ? "success"
                      : runResult?.status === "failed" ? "error"
                        : runResult ? "warning" : "default";
                  return <TableRow key={test.id} hover>
                    <TableCell sx={{ minWidth: 320 }}>
                      <Stack direction="row" spacing={.5} alignItems="flex-start">
                        <Box sx={{ minWidth: 0 }}>
                          <Typography fontWeight={700} variant="body2">{test.title === "Safe entry and navigation baseline" ? "Open the app and check the first usable screen" : test.title}</Typography>
                          <Typography variant="caption" color="text.secondary" display="block">{test.page_label ? `${test.page_label} · ` : ""}{test.id}</Typography>
                          <Box component="details" sx={{ mt: .35 }}>
                            <Typography component="summary" variant="caption" sx={{ cursor: "pointer" }}>Steps and expected results</Typography>
                            <Typography variant="body2" color="text.secondary">{test.objective}</Typography>
                            <Box component="ol" sx={{ my: .5, pl: 2.25 }}>{test.steps.map((step, index) => <Typography component="li" variant="body2" key={index}>{step}</Typography>)}</Box>
                            {test.expected.length > 0 && <Typography variant="caption" display="block">Expected · {test.expected.join(". ")}</Typography>}
                          </Box>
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
                       {openCaseRequirement(setupRequest, needsDiscovery)}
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
       </CardContent>
        </Box>
      </ResultSection>

      <ResultSection id="autopilot-run-details" title="More details" icon={<InfoOutlinedIcon fontSize="small" />}
        expanded={resultSections["autopilot-run-details"] || false}
        onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-run-details": expanded }))}>
        <Stack spacing={.75}>
          {report && <ResultSection
            id="autopilot-report"
            title="Test & audit report"
            icon={<FactCheckOutlinedIcon fontSize="small" />}
            action={<Chip size="small" label={`Release ${releaseDecision.replaceAll("_", "-")}`}
              color={releaseDecision === "NO_GO" ? "error" : reportPending ? "info" : releaseDecision === "GO" ? "success" : "warning"}
              sx={{ fontWeight: 800 }} />}
            expanded={resultSections["autopilot-report"] || false}
            onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-report": expanded }))}
          >
            <CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
              <Stack direction="row" justifyContent="space-between" alignItems="center" spacing={1}>
                <Typography variant="caption" color="text.secondary">
                  {report.last_run_at ? `Updated ${new Date(report.last_run_at).toLocaleString()}` : ""}
                </Typography>
                <Tooltip title="Delete this report"><IconButton size="small" color="error" aria-label="Delete this Test and Audit Report" onClick={() => setDeleteReportOpen(true)} disabled={busy || deleteReportBusy}><CloseRoundedIcon /></IconButton></Tooltip>
              </Stack>
              <Alert severity={releaseDecision === "NO_GO" ? "error" : reportPending ? "info" : releaseDecision === "GO" ? "success" : "warning"} sx={{ mt: 2 }}>
                {releaseRationale}
              </Alert>
              <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                Saved outcomes across iterations · {outcomeSummary}
              </Typography>
              <Button sx={{ mt: .5 }} onClick={() => scrollToSection("autopilot-test-coverage")}>View cases and outcomes</Button>
              {(report.evidence_assets || []).length > 0 && <Box component="details" id="autopilot-report-evidence" data-autopilot-section="autopilot-report-evidence" sx={{ mt: 1.5, p: 1.25, border: "1px solid", borderColor: "divider", borderRadius: 2, bgcolor: "action.hover", scrollMarginTop: 16, "& > summary::-webkit-details-marker": { display: "none" } }}>
                <Stack component="summary" direction="row" spacing={.75} alignItems="center" sx={{ cursor: "pointer", listStyle: "none" }}><Typography variant="subtitle2" fontWeight={800} sx={{ flex: 1 }}>Evidence</Typography><Chip size="small" label={`${(report.evidence_assets || []).length} assets`} variant="outlined" /><ExpandMoreRoundedIcon fontSize="small" color="action" /></Stack>
                <Stack id="autopilot-report-evidence-list" direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .9, scrollMarginTop: 16 }}>
                  {(report.evidence_assets || []).map((asset) => <Button key={`${asset.asset_id}-${asset.test_id || ""}`} size="small" variant="outlined" onClick={() => openSuiteEvidence(asset)} title={asset.title || asset.filename}>{evidenceAssetLabel(asset.kind)}{asset.bucket ? ` · ${testBucketLabel[asset.bucket]}` : ""}</Button>)}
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

          <ResultDisclosure id="autopilot-analysis-notes" title="Analysis outcome">
            <Stack spacing={.65}>
              <Typography variant="body2"><strong>Scope</strong> · {analysis.scope_modules?.join(", ") || "Entire app"}</Typography>
              <Typography variant="body2"><strong>Observed coverage</strong> · {discovery
                ? `${discovery.screen_count} screens${observedModules.length ? ` across ${observedModules.join(", ")}` : ""}`
                : "Runtime discovery pending"}</Typography>
              <Typography variant="body2"><strong>Cases</strong> · {analysis.tests.length} designed{outcomeSummary ? ` · ${outcomeSummary}` : " · Execution pending"}</Typography>
              {effectiveApplicationMap?.login_observed && !discovery?.authenticated_surface_observed &&
                <Typography variant="body2"><strong>Open item</strong> · Sign-in verification is pending for cases that require it.</Typography>}
              {!!discovery?.unvisited_edge_count &&
                <Typography variant="body2"><strong>Open item</strong> · {discovery.unvisited_edge_count} observed controls still need exploration.</Typography>}
              {checkpointWaiting && pendingCheckpointRequests.some((item) => item.category !== "credential") &&
                <Typography variant="body2"><strong>Open item</strong> · Review the required Test Data to continue the blocked journeys.</Typography>}
              {discovery?.target_ready === false &&
                <Typography variant="body2"><strong>Open item</strong> · The test device did not reach the app. See Discovery evidence.</Typography>}
            </Stack>
          </ResultDisclosure>
          <ResultSection
            id="autopilot-app-intelligence"
            title="Application details"
            icon={<AccountTreeOutlinedIcon fontSize="small" />}
            expanded={resultSections["autopilot-app-intelligence"] || false}
            onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-app-intelligence": expanded }))}
          >
            <Stack spacing={1.5}>
              {analysis.app_summary && <Typography variant="body2">{analysis.app_summary}</Typography>}
              <Grid container spacing={1.5}>
                {[
                  ["Application", analysis.app_name],
                  ["Domain", analysis.inferred_domain],
                  ["Version", analysis.version_name],
                  ["Package", analysis.package_name],
                  ["Main activity", analysis.main_activity],
                ].filter(([, value]) => Boolean(value)).map(([label, value]) => (
                  <Grid item xs={12} sm={6} lg={4} key={label}>
                    <Typography variant="caption" color="text.secondary">{label}</Typography>
                    <Typography variant="body2" sx={{ overflowWrap: "anywhere" }}>{value}</Typography>
                  </Grid>
                ))}
              </Grid>
            </Stack>
          </ResultSection>
          {analysis.scope && (analysis.scope.summary || analysis.scope.sources.length > 0 || analysis.scope.scope_sections.length > 0) && <ResultSection id="autopilot-scope-summary" title="Scope & sources" icon={<FactCheckOutlinedIcon fontSize="small" />} action={<Chip size="small" label={`${analysis.scope.sources.length} sources`} variant="outlined" />} expanded={resultSections["autopilot-scope-summary"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-scope-summary": expanded }))}><CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
            <Stack direction={{ xs: "column", sm: "row" }} spacing={1} justifyContent="space-between" alignItems={{ sm: "center" }}>
              <Box>
                <Typography variant="h6" fontWeight={800}>What Autopilot will check</Typography>
                <Typography variant="body2" color="text.secondary">{analysis.scope.summary}</Typography>
              </Box>
              <Stack direction="row" spacing={.75} alignItems="center">
                <Chip size="small" label={analysis.scope.login_observed ? "Sign-in observed" : analysis.scope.runtime_observed ? "Public surface" : "Awaiting runtime"} color={analysis.scope.login_observed ? "warning" : analysis.scope.runtime_observed ? "success" : "default"} variant="outlined" />
                <Tooltip title={analysis.scope.authentication_gate} placement="left"><InfoOutlinedIcon fontSize="small" color="action" /></Tooltip>
              </Stack>
            </Stack>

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
          </CardContent></ResultSection>}

           <ResultSection id="autopilot-runtime-discovery" title="Discovery evidence" icon={<TravelExploreOutlinedIcon fontSize="small" />} action={discovery && <Chip size="small" label={discovery.status.toUpperCase()} color={discovery.status === "completed" ? "success" : discovery.status === "failed" || discovery.status === "blocked" ? "warning" : "default"} variant="outlined" />} expanded={resultSections["autopilot-runtime-discovery"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, ["autopilot-runtime-discovery"]: expanded }))}><CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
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
            {!artifactAvailable && <Alert severity="warning" sx={{ mt: 2 }}>
              The saved build is unavailable. Select a build from the repository and rerun the analysis.
            </Alert>}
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
                `${prompt.title || prompt.kind}${prompt.message ? ` “${prompt.message}”` : ""}: ${prompt.choices.map((choice) => `${choice.label} (${choice.outcome_status})`).join(", ") || "no deterministic choices captured"}`
              ).join(" · ")} Separate allow/deny cases are added to the test plan; only outcomes actually traversed are marked observed.
            </Alert>}{(discovery.screens.length > 0 || (discovery.last_attempt_screens || []).length > 0) && <ResultDisclosure id="autopilot-runtime-screens" title="Screenshots" meta="View captured screens">
                {discovery.screens.length > 0 && <Grid container spacing={1.5} sx={{ mt: .25 }}>{discovery.screens.map((screen) => <Grid item xs={12} sm={6} lg={4} key={screen.screen_id}><RuntimeScreenPreview screen={screen} /></Grid>)}</Grid>}
                {(discovery.last_attempt_screens || []).length > 0 && <><Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1.25 }}>Latest attempt</Typography><Grid container spacing={1.5} sx={{ mt: .25 }}>{discovery.last_attempt_screens!.map((screen) => <Grid item xs={12} sm={6} lg={4} key={`latest-${screen.screen_id}`}><RuntimeScreenPreview screen={screen} /></Grid>)}</Grid></>}
              </ResultDisclosure>}{discoveredRows.length > 0 && <TableContainer id="autopilot-runtime-controls" sx={{ mt: 2, maxHeight: 400, scrollMarginTop: 16 }}><Table stickyHeader size="small"><TableHead><TableRow><TableCell>Journey / page</TableCell><TableCell>Control</TableCell><TableCell>Risk</TableCell><TableCell>Best locator</TableCell><TableCell>Confidence</TableCell></TableRow></TableHead><TableBody>{discoveredRows.map(({ screen, control }) => { const locator = control.locators[0]; return <TableRow key={`${screen.screen_id}-${control.control_id}`} hover><TableCell><Typography variant="body2" fontWeight={700}>{screen.page_label || screen.title || screen.journey || "Observed page"}</Typography><Typography variant="caption" color="text.secondary">{screen.journey || "Observed journey"} · {screen.screen_id}</Typography></TableCell><TableCell><Typography variant="body2" fontWeight={700}>{control.semantic_label}</Typography><Typography variant="caption" color="text.secondary">{control.class_name.split(".").pop() || control.class_name}</Typography></TableCell><TableCell><Chip size="small" label={control.risk} color={riskColor[control.risk]} variant="outlined" /></TableCell><TableCell sx={{ maxWidth: 320 }}><Typography variant="caption" sx={{ wordBreak: "break-all" }}>{locator ? `${locator.strategy}: ${locator.value}` : "No deterministic locator"}</Typography></TableCell><TableCell>{locator ? `${Math.round(locator.confidence * 100)}%` : "—"}</TableCell></TableRow>; })}</TableBody></Table></TableContainer>}</>}
            {discovery && (discovery.warnings || []).length > 0 && <Box component="details" sx={{ mt: 1 }}><Typography component="summary" variant="caption" sx={{ cursor: "pointer" }}>Discovery details</Typography>{discovery.warnings.map((warning, index) => <Typography key={index} variant="caption" display="block" sx={{ mt: .5 }}>{warning}</Typography>)}</Box>}
          </CardContent></ResultSection>

          <ResultSection id="autopilot-automation" title="Case readiness" icon={<SmartToyOutlinedIcon fontSize="small" />} expanded={resultSections["autopilot-automation"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-automation": expanded }))}>
            <CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
            {automation && <><Grid container spacing={1.5} sx={{ mt: 1 }}>{[["Executable", automation.executable_count], ["Promoted by discovery", automation.promoted_count], ["Needs discovery/data", automation.discovery_required_count], ["Approval required", automation.approval_required_count]].map(([label, value]) => <Grid item xs={6} md={3} key={String(label)}><Button fullWidth onClick={() => scrollToSection("autopilot-automation-cases")} title={`Open ${String(label).toLowerCase()} cases`} sx={{ p: 1.25, minHeight: 62, bgcolor: "action.hover", borderRadius: 2, display: "flex", flexDirection: "column", alignItems: "flex-start", textTransform: "none", color: "text.primary", "&:hover .autopilot-metric-value": { textDecoration: "underline" } }}><Typography variant="caption" color="text.secondary">{label}</Typography><Typography className="autopilot-metric-value" variant="h6" fontWeight={800}>{value}</Typography></Button></Grid>)}</Grid><Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1 }}>IR {automation.schema_version} · runtime discovery {automation.discovery_used ? "consumed" : "not yet available"} · all evidence-scoped cases shown</Typography><TableContainer id="autopilot-automation-cases" sx={{ mt: 1.5, maxHeight: 360, scrollMarginTop: 16 }}><Table stickyHeader size="small"><TableHead><TableRow><TableCell>Test</TableCell><TableCell>Bucket</TableCell><TableCell>Readiness</TableCell><TableCell>Dependency / reason</TableCell></TableRow></TableHead><TableBody>{automation.tests.map((test) => { const bucket = normalizedBucket(test); const setupRequest = test.readiness !== "executable" ? requestForTest(test) : null; return <TableRow key={test.test_id} hover><TableCell><Typography variant="body2" fontWeight={700}>{test.title}</Typography><Typography variant="caption" color="text.secondary">{[test.journey, test.page_label, test.test_id].filter(Boolean).join(" · ")}</Typography></TableCell><TableCell><Chip size="small" label={testBucketLabel[bucket]} variant="outlined" /></TableCell><TableCell><Chip size="small" label={test.readiness.replaceAll("_", " ")} color={readinessColor[test.readiness]} variant="outlined" /></TableCell><TableCell sx={{ maxWidth: 430 }}><Typography variant="caption" color="text.secondary">{test.readiness_reason || test.dependency || "—"}</Typography>{openCaseRequirement(setupRequest, test.readiness === "discovery_required")}</TableCell></TableRow>; })}</TableBody></Table></TableContainer></>}
          </CardContent></ResultSection>

           {effectiveApplicationMap && <ResultSection id="autopilot-application-map" title="Application map" icon={<AccountTreeOutlinedIcon fontSize="small" />} action={<Chip size="small" label={`v${effectiveApplicationMap.version}`} variant="outlined" />} expanded={resultSections["autopilot-application-map"] || false} onExpandedChange={(expanded) => setResultSections((current) => ({ ...current, "autopilot-application-map": expanded }))}><CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
             <Stack direction="row" spacing={.5} alignItems="center">
               <Typography variant="body2">{effectiveApplicationMap.screens.length} observed screens</Typography>
               <FieldHint label="Help with the application map">Discovered screens and controls provide the steps for executable cases.</FieldHint>
             </Stack>
             {(effectiveApplicationMap.coverage_notes.length > 0 || effectiveApplicationMap.validation_behaviors.length > 0) && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .9 }}>
               {effectiveApplicationMap.coverage_notes.slice(0, 2).join(" · ") || effectiveApplicationMap.validation_behaviors.slice(0, 2).join(" · ")}
             </Typography>}
             {effectiveApplicationMap.screens.length > 0 && <Stack direction="row" spacing={.5} useFlexGap flexWrap="wrap" sx={{ mt: .9 }}>
               {effectiveApplicationMap.screens.slice(0, 12).map((screen) => <Chip key={screen.screen_id} size="small" label={screen.page_label || screen.title || screen.journey || screen.screen_id} variant="outlined" />)}
               {effectiveApplicationMap.screens.length > 12 && <Chip size="small" label={`+${effectiveApplicationMap.screens.length - 12} more`} variant="outlined" />}
             </Stack>}
           </CardContent></ResultSection>}
        </Stack>
      </ResultSection>
    </>}

    {visualEvidence && <RunEvidencePreview key={visualEvidence.asset_id} asset={visualEvidence} onClose={() => setVisualEvidence(null)} />}
    <Dialog open={savedAnalysesOpen} onClose={() => setSavedAnalysesOpen(false)} fullWidth maxWidth="sm" aria-labelledby="autopilot-saved-analyses-title">
      <DialogTitle id="autopilot-saved-analyses-title">Saved analyses</DialogTitle>
      <DialogContent dividers>
        <SavedAnalyses reportTabs={reportTabs} profiles={profiles} activeReportTabKey={activeReportTabKey} loading={reportTabsLoading}
          onSelect={(item) => { setSavedAnalysesOpen(false); void selectReportTab(item); }} />
      </DialogContent>
      <DialogActions><Button onClick={() => setSavedAnalysesOpen(false)}>Close</Button></DialogActions>
    </Dialog>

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

    <Dialog open={Boolean(testSystemDialog)} onClose={() => !testSystemBusy && setTestSystemDialog(null)} fullWidth maxWidth="sm">
      <DialogTitle>{testSystemDialog === "withdraw" ? "Stop transactions here?" : "Is this a test system?"}</DialogTitle>
      <DialogContent><Stack spacing={1.5}>
        <Typography variant="body1" fontWeight={700} sx={{ overflowWrap: "anywhere" }}>{testSystem.data?.identity}</Typography>
        <Typography variant="body2">{testSystemDialog === "withdraw"
          ? "QTXpert will skip orders, payments and form submissions here until someone confirms it again."
          : "QTXpert will place orders, make payments and submit forms here with sample data. Confirm only if no real customers, money or stock are involved. You confirm once for this project."}</Typography>
        {testSystemError && <Alert severity="error">{testSystemError}</Alert>}
      </Stack></DialogContent>
      <DialogActions>
        <Button disabled={testSystemBusy} onClick={() => setTestSystemDialog(null)}>Cancel</Button>
        <Button variant="contained" disabled={testSystemBusy} onClick={() => void saveTestSystem()}>
          {testSystemDialog === "withdraw" ? "Stop transactions" : "Yes, it is a test system"}</Button>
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

    {selectedProjectId && repositoryDialog === "data" && <AutopilotTestDataPicker
      projectId={selectedProjectId} selection={testDataSelection} onClose={() => setRepositoryDialog(null)}
      onApply={(selection) => {
        setTestDataSelection(selection);
        saveRunSetup({ test_data_selection: selection });
        setRepositoryDialog(null);
      }} />}
    {selectedProjectId && repositoryDialog === "documents" && <Dialog open onClose={() => setRepositoryDialog(null)} fullWidth maxWidth="md">
      <DialogTitle>Select project documents</DialogTitle>
      <DialogContent dividers><RepositoryDocumentsPicker projectId={selectedProjectId}
        selectedIds={selectedDocumentAssetIds} onSelectionChange={selectDocuments} sourceModule="autopilot"
        title="Project documents" description="Select the documents to include in this run." allowDelete compact />
      </DialogContent>
      <DialogActions><Button variant="contained" onClick={() => setRepositoryDialog(null)}>Done</Button></DialogActions>
    </Dialog>}
    {contextSuggestion && <Dialog open onClose={() => setContextSuggestion(null)} fullWidth maxWidth="md">
      <DialogTitle>Review improved context</DialogTitle>
      <DialogContent dividers><Typography variant="body2" sx={{ whiteSpace: "pre-wrap" }}>{contextSuggestion.context}</Typography></DialogContent>
      <DialogActions><Button onClick={() => setContextSuggestion(null)}>Cancel</Button>
        <Button variant="contained" onClick={() => {
          setContext(contextSuggestion.context);
          setContextScope(contextSuggestion.scope || null);
          setContextSource("ai");
          setContextSuggestion(null);
          setContextNotice("Improved context will be included in the next analysis.");
        }}>Apply context</Button></DialogActions>
    </Dialog>}
    {fixtureDialogOpen && analysis && <AutopilotFixtureDialog key={analysis.job_id}
      requests={requiredFixtureRequests} errorMessage={readableError}
      onClose={() => setFixtureDialogOpen(false)}
      onDownload={async () => {
        const params = new URLSearchParams();
        requiredFixtureRequests.forEach((request) => params.append("request_key", request.key));
        const response = await apiClient.get<Blob>(`/autopilot/${analysis.job_id}/setup/test-data-workbook`, { responseType: "blob", params });
        const url = URL.createObjectURL(response.data);
        const link = document.createElement("a");
        link.href = url;
        link.download = "autopilot-test-data.xlsx";
        link.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      }}
      onImport={async (file) => {
        const body = new FormData();
        body.append("workbook", file);
        const response = await apiClient.post<SetupProfile>(`/autopilot/${analysis.job_id}/setup/test-data-workbook`, body);
        applySavedFixtures(response.data);
      }}
      onSave={async (entries) => {
        const response = await apiClient.put<SetupProfile>(`/autopilot/${analysis.job_id}/setup/test-data`, { entries });
        applySavedFixtures(response.data);
      }} />}
    <Dialog open={setupOpen} onClose={() => !setupBusy && !resumeBusy && setSetupOpen(false)} fullWidth maxWidth="md">
      {simpleSignIn && activeCheckpointRequest && activeCheckpointDraft ? <>
        <DialogTitle>Sign in to continue discovery</DialogTitle>
        <DialogContent dividers>
          <Stack spacing={1.5}>
            <Typography variant="body2" color="text.secondary">{activeCheckpointRequest.question || activeCheckpointRequest.reason || "Enter the sign-in details for the test app."}</Typography>
            {activeCheckpointSaved?.has_value && <FormControlLabel
              label="Use saved sign-in" control={<Checkbox checked={activeCheckpointDraft.decision === "reuse"}
                onChange={(event) => updateInputDraft(activeCheckpointRequest.key, {
                  decision: event.target.checked ? "reuse" : "provide",
                })} />} />}
            {activeCheckpointDraft.decision !== "reuse" && <>
              <TextField autoFocus fullWidth size="small" label="User ID or email" autoComplete="off"
                value={activeCheckpointDraft.username}
                onChange={(event) => updateInputDraft(activeCheckpointRequest.key, {
                  username: event.target.value, decision: "provide",
                })} />
              <TextField fullWidth size="small" label="Password" type="password" autoComplete="new-password"
                value={activeCheckpointDraft.password}
                onChange={(event) => updateInputDraft(activeCheckpointRequest.key, {
                  password: event.target.value, decision: "provide",
                })} />
              <FormControlLabel label="Save for future runs" control={<Checkbox
                checked={activeCheckpointDraft.save_for_reuse} onChange={(event) => updateInputDraft(
                  activeCheckpointRequest.key, { save_for_reuse: event.target.checked },
                )} />} />
            </>}
          </Stack>
        </DialogContent>
      </> : <>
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
              {activeCheckpointRequest.page_label && activeCheckpointRequest.page_label !== activeCheckpointRequest.journey && <Chip size="small" label={`Page: ${activeCheckpointRequest.page_label}`} variant="outlined" />}
              {activeCheckpointRequest.page_url && <Button size="small" variant="text" onClick={() => window.open(activeCheckpointRequest.page_url || "", "_blank", "noopener,noreferrer")}>Open observed page</Button>}
            </Stack>}
            <Typography variant="body2" sx={{ mt: .5 }}>{activeCheckpointRequest.question || "What should Autopilot use for this setup item?"}</Typography>
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .75 }}>{checkpointFormatHint(activeCheckpointRequest)}</Typography>
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: .5 }}>Needed for: {requestDependentTitles(activeCheckpointRequest, analysis?.tests || []).join(" · ") || "this checkpoint"}</Typography>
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
      </>}
      <DialogActions>{observedCheckpoint && <Button onClick={continueWithoutSignIn} disabled={setupBusy || resumeBusy}>Continue without sign-in</Button>}<Button variant="contained" onClick={saveSetup} disabled={setupBusy || resumeBusy || discoveryBusy || suiteBusy}>{setupBusy ? "Saving…" : resumeBusy ? "Continuing…" : "Save and continue"}</Button></DialogActions>
    </Dialog>
  </Stack>;
}

