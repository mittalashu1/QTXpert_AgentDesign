export type UserRole =
  | "admin"
  | "qa_lead"
  | "qa_engineer"
  | "business_analyst"
  | "automation_engineer"
  | "viewer";

export interface User {
  id: string;
  email: string;
  full_name: string;
  role: UserRole;
  is_active: boolean;
}

export type IntegrationProvider =
  | "jira"
  | "confluence"
  | "github"
  | "gitlab"
  | "azure_devops"
  | "test_case_repository"
  | "rest_api"
  | "database"
  | "object_storage"
  | "slack";

export type IntegrationScope = "organization" | "project";
export type IntegrationStatus =
  | "not_configured"
  | "configured"
  | "ready_for_test"
  | "needs_reauth"
  | "error"
  | "disabled";

export interface IntegrationCatalogItem {
  key: IntegrationProvider;
  label: string;
  category: string;
  description: string;
  capabilities: string[];
  auth_methods: string[];
  recommended_scope: IntegrationScope;
  docs_url?: string | null;
}

export interface IntegrationConnection {
  id: string;
  project_id: string | null;
  provider: IntegrationProvider;
  name: string;
  scope: IntegrationScope;
  status: IntegrationStatus;
  enabled: boolean;
  base_url: string | null;
  external_org: string | null;
  external_project: string | null;
  scopes: string[];
  metadata: Record<string, unknown>;
  secret_configured: boolean;
  last_tested_at: string | null;
  last_error: string | null;
  created_at: string;
  updated_at: string;
}

export interface IntegrationConnectionTestResult {
  id: string;
  provider: IntegrationProvider;
  status: IntegrationStatus;
  healthy: boolean;
  external_call_made: boolean;
  checked_at: string;
  message: string;
}

export type IntegrationNotificationMode = "all" | "important" | "none";

export interface IntegrationUserPreferences {
  id: string;
  user_id: string;
  default_provider: IntegrationProvider | null;
  default_connection_id: string | null;
  notifications_enabled: boolean;
  notification_mode: IntegrationNotificationMode;
  timezone: string;
  created_at: string;
  updated_at: string;
}

export interface IntegrationOverview {
  workspace_label: string;
  role: string;
  can_manage_connections: boolean;
  connection_count: number;
  configured_connection_count: number;
  catalog: IntegrationCatalogItem[];
  preferences: IntegrationUserPreferences | null;
}

export interface Project {
  id: string;
  name: string;
  description: string | null;
  created_at: string;
}

export interface UploadedAsset {
  id: string;
  project_id: string | null;
  filename: string;
  extension: string;
  content_type: string | null;
  category: "apk" | "ipa" | "document" | "test_data" | "media" | "other" | string;
  source_module: string;
  used_by_autopilot?: boolean;
  storage_backend: string;
  size_bytes: number;
  sha256: string;
  status: string;
  created_at: string;
  updated_at: string;
}

/**
 * File types that can be attached as project documentation context.
 *
 * Spreadsheet and markup files are included because the document processor
 * can extract text from them. Their stored category may still be `test_data`
 * for assets created before the repository split, so attachment eligibility
 * must use the filename and source boundary as well as the category.
 */
export const REUSABLE_DOCUMENT_EXTENSIONS = new Set([
  "pdf", "docx", "pptx", "txt", "md", "json", "csv", "xlsx", "xls", "xml", "yaml", "yml", "html", "htm",
]);

const NON_DOCUMENT_ASSET_CATEGORIES = new Set(["apk", "ipa", "media", "autopilot_evidence", "execution_evidence"]);
const NON_DOCUMENT_ASSET_SOURCES = new Set(["test_data", "autopilot_evidence", "execution_report"]);

/** Return whether an uploaded asset can be attached to a document-aware run. */
export function isReusableProjectDocument(asset: UploadedAsset): boolean {
  const extension = String(asset.extension || "").toLowerCase().replace(/^\./, "");
  const category = String(asset.category || "").toLowerCase();
  const source = String(asset.source_module || "").toLowerCase();
  if (asset.status !== "ready" || NON_DOCUMENT_ASSET_SOURCES.has(source) || NON_DOCUMENT_ASSET_CATEGORIES.has(category)) return false;
  return category === "document" || REUSABLE_DOCUMENT_EXTENSIONS.has(extension);
}

export type DocumentProfile = "general" | "banking" | "retail" | "saas" | "government";
export type DocumentFindingStatus = "open" | "accepted" | "rejected" | "resolved" | "needs_clarification";

export interface DocumentInventoryItem {
  asset_id: string;
  filename: string;
  document_type: string;
  classification_confidence: number;
  quality_score: number;
  testability_score: number;
  issue_count: number;
  status: "good" | "attention" | "critical" | string;
}

export interface DocumentFinding {
  id: string;
  run_id: string;
  asset_id: string | null;
  finding_key: string;
  category: string;
  severity: "critical" | "high" | "medium" | "low" | string;
  confidence: number;
  title: string;
  description: string;
  testing_impact: string | null;
  original_text: string | null;
  suggested_refinement: string | null;
  evidence: Array<{
    asset_id?: string | null;
    filename?: string;
    excerpt?: string;
    reason?: string;
  }> | null;
  status: DocumentFindingStatus | string;
  resolution_note: string | null;
  created_at: string;
  updated_at: string;
}

export interface DocumentAnalysisRun {
  id: string;
  project_id: string;
  requested_by_id: string;
  status: "queued" | "extracting" | "analyzing" | "completed" | "failed" | string;
  profile: DocumentProfile | string;
  asset_ids: string[];
  additional_context?: string | null;
  document_inventory: DocumentInventoryItem[] | null;
  knowledge_model: Record<string, string[]> | null;
  scores: Record<string, number> | null;
  missing_documents: Array<{ document_type: string; priority: string; reason: string }> | null;
  recommendations: string[] | null;
  readiness_score: number;
  readiness_status: string;
  summary: string | null;
  error_message: string | null;
  published_requirement_id: string | null;
  findings: DocumentFinding[];
  created_at: string;
  updated_at: string;
}

export interface DocumentContext {
  run_id: string;
  project_id: string;
  status: string;
  profile: string;
  context: string;
  asset_ids: string[];
  summary: string | null;
  published_requirement_id: string | null;
  open_finding_count: number;
  critical_finding_count: number;
  high_finding_count: number;
}

export interface DocumentTraceabilityGeneration {
  id: string;
  status: string;
  title: string | null;
  test_case_count: number;
  created_at: string;
}

export interface DocumentTraceability {
  run_id: string;
  project_id: string;
  status: string;
  published_requirement_id: string | null;
  finding_count: number;
  open_finding_count: number;
  critical_finding_count: number;
  high_finding_count: number;
  generated_test_case_count: number;
  generation_runs: DocumentTraceabilityGeneration[];
  execution_plan_count: number;
  execution_run_count: number;
  active_execution_count: number;
  executed_test_count: number;
  passed_count: number;
  failed_count: number;
  blocked_count: number;
  pending_test_count: number;
  skipped_test_count: number;
  next_actions: string[];
}

export type RequirementSource =
  | "brd_upload"
  | "jira_export"
  | "jira_live"
  | "confluence"
  | "direct_prompt";

export type RequirementStatus = "received" | "normalized" | "failed";

export interface Requirement {
  id: string;
  project_id: string;
  title: string;
  source: RequirementSource;
  status: RequirementStatus;
  extracted_metadata: Record<string, unknown> | null;
  created_at: string;
}

export type RunStatus =
  | "pending"
  | "normalizing"
  | "analyzing"
  | "generating_scenarios"
  | "generating_test_cases"
  | "risk_analysis"
  | "completed"
  | "failed";

export type Priority = "critical" | "high" | "medium" | "low";
export type Severity = "blocker" | "critical" | "major" | "minor" | "trivial";
export type RiskLevel = "high" | "medium" | "low";

export interface TestCase {
  id: string;
  test_case_key: string;
  requirement_traceability: string | null;
  test_type: string;
  scenario: string;
  objective: string;
  priority: Priority;
  severity: Severity;
  preconditions: string | null;
  test_data: Record<string, unknown> | null;
  steps: string[];
  automation?: AuthoredAutomation | null;
  expected_result: string;
  post_conditions: string | null;
  is_automation_candidate: boolean;
  automation_type: string | null;
  risk_level: RiskLevel;
}

export interface GenerationRun {
  id: string;
  project_id: string;
  source_document_analysis_id?: string | null;
  status: RunStatus;
  llm_provider: string;
  llm_model: string;
  generation_profile: "smoke" | "feature" | "regression" | "deep_regression";
  title?: string | null;
  requirement_summary: string | null;
  business_rules: string[] | null;
  functional_breakdown: Record<string, unknown>[] | null;
  test_scenarios: Record<string, unknown>[] | null;
  risk_analysis: Record<string, unknown> | null;
  processing_time_seconds: number | null;
  error_message: string | null;
  created_at: string;
  version?: number;
  is_superseded?: boolean;
  test_cases: TestCase[];
}

export interface GenerationRunSummary {
  id: string;
  project_id: string;
  source_document_analysis_id?: string | null;
  status: RunStatus;
  llm_provider: string;
  llm_model: string;
  generation_profile: "smoke" | "feature" | "regression" | "deep_regression" | string;
  title?: string | null;
  requirement_summary: string | null;
  first_scenario: string | null;
  test_case_count: number;
  created_at: string;
  version?: number;
  is_superseded?: boolean;
}

export type ExecutionStatus = "queued" | "running" | "completed" | "failed" | "cancelled";
export type ExecutionResultStatus = "pending" | "passed" | "failed" | "blocked" | "skipped";
export type ExecutionTargetKind = "web" | "android" | "ios";
export type ExecutionProvider = "playwright" | "browserstack" | "devicefarm" | "appium" | "local_runner" | "manual";

export interface ManualCaseResult {
  case_id: string;
  status: "passed" | "failed" | "blocked";
  note: string;
}

export interface LocalDeviceRunner {
  id: string;
  name: string;
  /** "active" is connected but offline. */
  status: "active" | "online";
  platforms: ExecutionTargetKind[];
  devices: string[];
  autopilot_android: boolean;
  last_seen_at: string | null;
  created_at: string;
}

export interface AutopilotActivity {
  job_id: string;
  run_id: string | null;
  state: "analyzing" | "discovering" | "queued" | "running" | "waiting_for_input" | "completed" | "failed" | "stopping" | "stopped";
  percent: number | null;
  cases_checked: number | null;
  total_cases: number | null;
  stage?: string | null;
  discovery?: { screen_count: number; recent_screens: { screen: string; module: string }[] } | null;
}

export interface Defect {
  id: string;
  defect_key: string;
  title: string;
  severity: string;
  status: string;
  execution_result_id?: string | null;
  autopilot_job_id?: string | null;
  autopilot_test_id?: string | null;
  source?: "execution_result" | "autopilot_suite" | string;
  test_title?: string | null;
  test_bucket?: string | null;
  target_kind?: string | null;
  provider?: string | null;
  evidence_assets?: Array<{ asset_id: string; filename?: string; kind?: string }> | null;
  execution_snapshot?: Record<string, unknown> | null;
  integration_provider?: "local" | "jira" | string;
  integration_status?: string;
  external_issue_key?: string | null;
  external_issue_url?: string | null;
  created_at?: string | null;
}

export type DefectStatus = "open" | "in_progress" | "resolved" | "closed";

export interface ProjectDefect extends Defect {
  /** The Test execution run, or the Autopilot analysis, where it was found. */
  execution_run_id?: string | null;
  job_id?: string | null;
}

export interface JiraConnection {
  /** The last check with Jira succeeded. */
  connected: boolean;
  saved: boolean;
  site?: string | null;
  email?: string | null;
  project_key?: string | null;
  project_name?: string | null;
  problem?: string | null;
  checked_at?: string | null;
}

export interface ExecutionResult {
  id: string;
  test_case_id: string;
  execution_plan_case_id: string | null;
  test_case_key: string;
  scenario: string;
  status: ExecutionResultStatus;
  duration_ms: number | null;
  error_message: string | null;
  evidence: Record<string, unknown> | null;
  traceability?: ExecutionTraceability;
  defects: Defect[];
}

export interface ExecutionTraceability {
  requirement_ref?: string | null;
  requirement_id?: string | null;
  document_analysis_id?: string | null;
  design_run_id?: string | null;
  design_case_id?: string | null;
  app_asset_id?: string | null;
  app_sha256?: string | null;
  device_name?: string | null;
  fixture_bindings?: Record<string, ExecutionFixtureBinding>;
}

export interface ExecutionFixtureBinding {
  record_id: string;
  part: "value" | "username" | "password";
}

export interface ExecutionFixture {
  id: string;
  label: string;
  category: string;
  parts: ExecutionFixtureBinding["part"][];
  updated_at: string;
}

export interface AuthoredAutomation {
  target_kind: ExecutionTargetKind;
  steps: Array<{
    action: "navigate" | "tap" | "fill" | "back" | "scroll" | "assert_text" | "assert_visible" | "capture_reference";
    strategy?: "css" | "accessibility_id" | "id" | "xpath" | null;
    locator?: string | null;
    value?: string | null;
    input_key?: string | null;
  }>;
  outcome?: {
    operation: "add_money" | "send_money";
    outcome: "posted" | "rejected";
    account_alias: string;
    seed_reference: string;
    cleanup_reference: string;
    amount_minor: number;
    currency: string;
  } | null;
}

export interface ExecutionRun {
  id: string;
  project_id: string;
  execution_plan_id: string | null;
  name: string;
  status: ExecutionStatus;
  browser: string;
  base_url: string | null;
  target_kind: ExecutionTargetKind;
  provider: ExecutionProvider;
  app_asset_id: string | null;
  device_name: string | null;
  platform_version: string | null;
  total_tests: number;
  passed_tests: number;
  failed_tests: number;
  blocked_tests: number;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  results: ExecutionResult[];
}

export type ExecutionSuiteType = "smoke" | "feature" | "regression" | "deep_regression";
export type ExecutionPlanStatus = "draft" | "ready" | "blocked" | "queued" | "running" | "completed" | "failed" | string;
export type ExecutionPlanReadiness = "pending" | "not_selected" | "manual_review" | "ready" | "blocked" | "approval_required" | string;

export interface ExecutionInputRequirement {
  key: string;
  label: string;
  category: string;
  description: string;
  case_ids: string[];
  case_keys: string[];
  required: boolean;
  provided: boolean;
}

export interface ExecutionPlanCase {
  id: string;
  source_test_case_id: string | null;
  selection_order: number;
  selected: boolean;
  execution_mode: "automated" | "manual";
  readiness: ExecutionPlanReadiness;
  blocker_reason: string | null;
  test_case_key: string;
  requirement_traceability: string | null;
  test_type: string;
  scenario: string;
  objective: string;
  priority: string;
  severity: string;
  preconditions: string | null;
  test_data: Record<string, unknown> | null;
  steps: string[];
  automation?: AuthoredAutomation | null;
  expected_result: string;
  post_conditions: string | null;
  is_automation_candidate: boolean;
  automation_type: string | null;
  risk_level: string;
}

export interface ExecutionPlan {
  id: string;
  project_id: string;
  source_generation_run_id: string | null;
  name: string;
  suite_type: ExecutionSuiteType;
  status: ExecutionPlanStatus;
  source_title: string | null;
  source_created_at: string | null;
  created_at: string;
  updated_at: string;
  total_cases: number;
  selected_cases: number;
  selected_automated_cases: number;
  ready_cases: number;
  blocked_cases: number;
  input_references: Record<string, string>;
  fixture_bindings?: Record<string, ExecutionFixtureBinding>;
  input_requirements: ExecutionInputRequirement[];
  attention?: ExecutionAttention[];
  cases: ExecutionPlanCase[];
}

/** Cases that need a person, and the one thing to do about them. */
export interface ExecutionAttention {
  action: "prepare_steps" | "test_data" | "sign_in" | "approval" | "choose_target" | "edit_case" | "import_again";
  title: string;
  detail: string;
  case_ids: string[];
  cases: string[];
}

export interface ExecutionSuggestedTarget {
  source: "last_run" | "autopilot" | "none";
  target_kind: ExecutionTargetKind | null;
  provider: ExecutionProvider | null;
  app_asset_id: string | null;
  base_url: string | null;
  device_name: string | null;
  platform_version: string | null;
  local_runner_id: string | null;
  explored: boolean;
}

export interface DashboardSummary {
  requirements: number;
  test_cases: number;
  execution_runs: number;
  pass_rate: number;
  open_defects: number;
  automation_candidates: number;
  recent_runs: ExecutionRun[];
  total_execution_tests: number;
  executed_tests: number;
  passed_tests: number;
  failed_tests: number;
  blocked_tests: number;
  skipped_tests: number;
  pending_tests: number;
  /** Every designed case, in Test Design or Autopilot, counted once. */
  designed_cases: number;
  /** The newest run that has cases, from Test Execution or Autopilot. */
  latest_run: DashboardRun | null;
  recent_activity: DashboardRun[];
  autopilot?: AutopilotDashboardSummary;
}

/** One run. The four counts always add up to the total. */
export interface DashboardRun {
  source: "execution" | "autopilot";
  run_id: string;
  job_id: string | null;
  name: string;
  status: string;
  started_at: string;
  finished_at: string | null;
  provider: string | null;
  device_name: string | null;
  total: number;
  passed: number;
  failed: number;
  blocked: number;
  not_run: number;
}

export interface AutopilotDashboardSummary {
  report_tabs: number;
  active_jobs: number;
  waiting_for_input_jobs: number;
  generated_test_cases: number;
  suite_runs: number;
  smoke_runs: number;
  selected_tests: number;
  executed_tests: number;
  passed_tests: number;
  failed_tests: number;
  blocked_tests: number;
  deferred_tests: number;
  skipped_tests: number;
  last_run_at: string | null;
}

export interface AICostBreakdown {
  provider: string;
  model: string;
  tier: string;
  request_count: number;
  input_tokens: number;
  output_tokens: number;
  estimated_cost_usd: number;
  unpriced_requests: number;
}

export interface AzureActualCost {
  configured: boolean;
  connected: boolean;
  actual_cost: number | null;
  currency: string | null;
  last_synced_at: string | null;
  scope: string | null;
  resource_name: string | null;
  error: string | null;
}

export interface CostSurface {
  key: string;
  category: string;
  service: string;
  configured: boolean | null;
  coverage: "actual" | "estimated" | "manual" | "not_configured";
  actual_cost: number | null;
  estimated_cost_usd: number | null;
  currency: string | null;
  billing_source: string;
  note: string;
  action: string | null;
  portal_url: string | null;
  pricing_url: string | null;
  limits_url: string | null;
  limits: string[];
  account_plan: string | null;
  live_usage: Record<string, string | number | boolean | null> | null;
  last_verified_at: string | null;
  provider_error: string | null;
}

export interface CostCatalogInfo {
  status: "fresh" | "partial" | "due" | "unavailable";
  last_refreshed_at: string | null;
  next_refresh_at: string | null;
  error: string | null;
}

export interface AICostSummary {
  period_days: number;
  since: string;
  request_count: number;
  input_tokens: number;
  output_tokens: number;
  estimated_cost_usd: number;
  unpriced_requests: number;
  by_model: AICostBreakdown[];
  azure: AzureActualCost;
  variance_usd: number | null;
  cost_surfaces: CostSurface[];
  untracked_surface_count: number;
  catalog: CostCatalogInfo;
}

export const EXPORT_FORMATS = [
  { value: "json", label: "JSON" },
  { value: "csv", label: "CSV" },
  { value: "excel", label: "Excel (.xlsx)" },
  { value: "markdown", label: "Markdown" },
  { value: "testrail", label: "TestRail" },
  { value: "zephyr", label: "Zephyr" },
  { value: "xray", label: "Xray" },
  { value: "azure_devops", label: "Azure DevOps Test Plans" },
] as const;

