import { storedProjectId } from "@/services/selectedProject";
import { apiClient } from "@/services/apiClient";
import { postUpload } from "@/services/uploadRequest";
import {
  GenerationRun,
  GenerationRunSummary,
  Project,
  Requirement,
  User,
  UserRole,
  TestCase,
  AuthoredAutomation,
  ExecutionRun,
  ExecutionResult,
  ExecutionFixture,
  ExecutionFixtureBinding,
  ExecutionPlan,
  ExecutionSuggestedTarget,
  ExecutionSuiteType,
  DashboardSummary,
  AutopilotActivity,
  AICostSummary,
  UploadedAsset,
  DocumentAnalysisRun,
  DocumentContext,
  DocumentTraceability,
  DocumentFinding,
  DocumentFindingStatus,
  DocumentProfile,
  ExecutionProvider,
  ManualCaseResult,
  ExecutionTargetKind,
  Defect,
  DefectStatus,
  ProjectDefect,
  JiraConnection,
  IntegrationCatalogItem,
  IntegrationConnection,
  IntegrationConnectionTestResult,
  IntegrationOverview,
  IntegrationProvider,
  IntegrationScope,
  IntegrationUserPreferences,
  LocalDeviceRunner,
} from "@/types/domain";

const activeProjectId = () => storedProjectId() || undefined;

export const authApi = {
  login: (email: string, password: string) =>
    apiClient.post<{ access_token: string; refresh_token: string }>("/auth/login", {
      email,
      password,
    }),
  me: () => apiClient.get<User>("/auth/me"),
  logout: () => apiClient.post("/auth/logout"),
  changePassword: (current_password: string, new_password: string) =>
    apiClient.put("/auth/me/password", { current_password, new_password }),
};

export const autopilotActivityApi = {
  current: (projectId: string) =>
    apiClient.get<AutopilotActivity | null>("/autopilot/activity", { params: { project_id: projectId } }),
};

export const dashboardApi = {
  summary: async (projectId: string) => {
    const response = await apiClient.get<DashboardSummary>("/dashboard", { params: { project_id: projectId } });
    // The website and the server deploy separately, so the server can be one version behind.
    response.data.recent_activity ??= [];
    response.data.designed_cases ??= response.data.test_cases;
    return response;
  },
  aiCosts: (days = 30) =>
    apiClient.get<AICostSummary>("/admin/ai-costs", { params: { days } }),
};

export const executionsApi = {
  list: (projectId: string) =>
    apiClient.get<ExecutionRun[]>("/executions", { params: { project_id: projectId } }),
  create: (payload: {
    project_id: string;
    name: string;
    base_url?: string;
    browser: "chromium" | "firefox" | "webkit";
    test_case_ids: string[];
    target_kind?: ExecutionTargetKind;
    provider?: ExecutionProvider;
    app_asset_id?: string;
    device_name?: string;
    platform_version?: string;
    appium_url?: string;
    appium_app?: string;
    no_reset?: boolean;
    auto_grant_permissions?: boolean;
  }) => apiClient.post<ExecutionRun>("/executions", payload),
  get: (runId: string) => apiClient.get<ExecutionRun>(`/executions/${runId}`),
  importLedgerEvidence: (resultId: string, payload: Record<string, unknown>) =>
    apiClient.post<ExecutionResult>(`/execution-results/${resultId}/ledger-evidence`, payload),
  createDefect: (resultId: string, payload: { title: string; severity: string; description: string; integration_provider?: "local" | "jira" }) =>
    apiClient.post<Defect>(`/execution-results/${resultId}/defects`, payload),
};

export const autopilotDefectsApi = {
  list: (jobId: string) => apiClient.get<Defect[]>(`/autopilot/${jobId}/defects`),
  create: (jobId: string, payload: { test_id: string; title?: string; description?: string; severity: string; integration_provider?: "local" | "jira" }) =>
    apiClient.post<Defect>(`/autopilot/${jobId}/defects`, payload),
};

export const defectsApi = {
  list: (projectId: string) => apiClient.get<ProjectDefect[]>("/defects", { params: { project_id: projectId } }),
  setStatus: (defectId: string, status: DefectStatus) => apiClient.patch<Defect>(`/defects/${defectId}`, { status }),
  sendToJira: (defectId: string) => apiClient.post<Defect>(`/defects/${defectId}/jira`, undefined, { timeout: 120_000 }),
};

export const executionPlansApi = {
  list: (projectId: string) =>
    apiClient.get<ExecutionPlan[]>("/execution-plans", { params: { project_id: projectId } }),
  get: (planId: string) => apiClient.get<ExecutionPlan>(`/execution-plans/${planId}`),
  import: (payload: {
    project_id: string;
    generation_run_id: string;
    name?: string;
    suite_type: ExecutionSuiteType;
  }) => apiClient.post<ExecutionPlan>("/execution-plans/import", payload),
  updateCases: (
    planId: string,
    cases: Array<{
      id: string;
      selected: boolean;
      execution_mode: "automated" | "manual";
      steps?: string[];
      expected_result?: string;
      test_data?: Record<string, unknown> | null;
      automation?: AuthoredAutomation | null;
    }>,
  ) => apiClient.patch<ExecutionPlan>(`/execution-plans/${planId}/cases`, { cases }),
  recordManualResults: (planId: string, results: ManualCaseResult[]) =>
    apiClient.post<ExecutionRun>(`/execution-plans/${planId}/manual-results`, { results }),
  updateInputs: (planId: string, inputs: Record<string, string>) =>
    apiClient.patch<ExecutionPlan>(`/execution-plans/${planId}/inputs`, { inputs }),
  fixtures: (planId: string, target: { target_kind: ExecutionTargetKind; app_asset_id?: string; base_url?: string }) =>
    apiClient.get<ExecutionFixture[]>(`/execution-plans/${planId}/fixtures`, { params: target }),
  bindFixtures: (planId: string, bindings: Record<string, ExecutionFixtureBinding>) =>
    apiClient.patch<ExecutionPlan>(`/execution-plans/${planId}/fixtures`, { bindings }),
  saveFixture: (planId: string, payload: {
    target_kind: ExecutionTargetKind; app_asset_id?: string; base_url?: string; input_key: string; value: string;
  }) => apiClient.post<ExecutionPlan>(`/execution-plans/${planId}/fixtures`, payload),
  suggestedTarget: (planId: string) =>
    apiClient.get<ExecutionSuggestedTarget>(`/execution-plans/${planId}/suggested-target`),
  prepareAutomation: (planId: string, target: { target_kind: ExecutionTargetKind; app_asset_id?: string; base_url?: string }) =>
    apiClient.post<ExecutionPlan>(`/execution-plans/${planId}/prepare-automation`, target),
  preflight: (planId: string, payload: {
    target_kind: ExecutionTargetKind;
    provider: ExecutionProvider;
    base_url?: string;
    app_asset_id?: string;
    device_name?: string;
    local_runner_id?: string;
    platform_version?: string;
    appium_url?: string;
    appium_app?: string;
    no_reset?: boolean;
    auto_grant_permissions?: boolean;
  }) =>
    apiClient.post<ExecutionPlan>(`/execution-plans/${planId}/preflight`, payload),
  execute: (planId: string, payload: {
    target_kind: ExecutionTargetKind;
    provider: ExecutionProvider;
    base_url?: string;
    app_asset_id?: string;
    device_name?: string;
    local_runner_id?: string;
    platform_version?: string;
    appium_url?: string;
    appium_app?: string;
    no_reset?: boolean;
    auto_grant_permissions?: boolean;
    name?: string;
    browser?: "chromium";
    ready_only?: boolean;
  }) =>
    apiClient.post<ExecutionRun>(`/execution-plans/${planId}/execute`, payload),
  rerun: (planId: string, sourceExecutionId: string, name?: string) =>
    apiClient.post<ExecutionRun>(`/execution-plans/${planId}/rerun`, {
      source_execution_id: sourceExecutionId,
      name,
    }),
};

export const localRunnersApi = {
  list: () => apiClient.get<LocalDeviceRunner[]>("/local-runners"),
  createEnrollment: () =>
    apiClient.post<{ runner_id: string; enrollment_token: string; expires_in_seconds: number }>("/local-runners/enrollment", {}),
  rename: (runnerId: string, name: string) => apiClient.patch(`/local-runners/${runnerId}`, { name }),
  revoke: (runnerId: string) => apiClient.delete(`/local-runners/${runnerId}`),
};

export const usersApi = {
  list: () => apiClient.get<User[]>("/auth/users"),
  create: (payload: { email: string; full_name: string; password: string; role: UserRole }) =>
    apiClient.post<User>("/auth/users", payload),
  update: (id: string, payload: Partial<Pick<User, "full_name" | "role" | "is_active">>) =>
    apiClient.patch<User>(`/auth/users/${id}`, payload),
  resetPassword: (id: string, new_password: string) =>
    apiClient.put(`/auth/users/${id}/password`, { new_password }),
};

export const projectsApi = {
  list: () => apiClient.get<Project[]>("/projects"),
  create: (name: string, description?: string) =>
    apiClient.post<Project>("/projects", { name, description }),
  update: (id: string, name: string, description?: string | null) =>
    apiClient.patch<Project>(`/projects/${id}`, { name, description: description ?? null }),
};

export const uploadsApi = {
  list: (params?: { category?: string; extension?: string; project_id?: string; include_autopilot_usage?: boolean }) => {
    const projectId = params?.project_id || activeProjectId();
    return apiClient.get<UploadedAsset[]>("/uploads", {
      params: { ...params, ...(projectId ? { project_id: projectId } : {}) },
    });
  },
  upload: (file: File, options?: { projectId?: string; sourceModule?: string; category?: string }) => {
    const form = new FormData();
    const projectId = options?.projectId || activeProjectId();
    form.append("file", file);
    if (projectId) form.append("project_id", projectId);
    if (options?.sourceModule) form.append("source_module", options.sourceModule);
    if (options?.category) form.append("category", options.category);
    return postUpload<UploadedAsset>("/uploads", form);
  },
  download: (id: string) => apiClient.get(`/uploads/${id}/content`, { responseType: "blob" }),
  remove: (id: string) => apiClient.delete(`/uploads/${id}`),
};

export const documentIntelligenceApi = {
  latest: (projectId: string) =>
    apiClient.get<DocumentAnalysisRun | null>("/document-intelligence/runs/latest", {
      params: { project_id: projectId },
    }),
  getRun: (runId: string) =>
    apiClient.get<DocumentAnalysisRun>(`/document-intelligence/runs/${runId}`),
  context: (runId: string) =>
    apiClient.get<DocumentContext>(`/document-intelligence/runs/${runId}/context`),
  traceability: (runId: string) =>
    apiClient.get<DocumentTraceability>(`/document-intelligence/runs/${runId}/traceability`),
  analyze: (payload: {
    project_id: string;
    asset_ids: string[];
    profile: DocumentProfile;
    additional_context?: string;
  }) => apiClient.post<DocumentAnalysisRun>("/document-intelligence/analyze", payload),
  reviewFinding: (
    findingId: string,
    payload: {
      status: DocumentFindingStatus;
      resolution_note?: string | null;
      suggested_refinement?: string | null;
    }
  ) => apiClient.patch<DocumentFinding>(`/document-intelligence/findings/${findingId}`, payload),
  publish: (runId: string) =>
    apiClient.post<{ run_id: string; requirement_id: string; title: string; message: string }>(
      `/document-intelligence/runs/${runId}/publish`
    ),
  generateTests: (runId: string, payload?: {
    generation_profile?: "smoke" | "feature" | "regression" | "deep_regression";
    test_set_title?: string;
  }) => apiClient.post<{
    run_id: string;
    generation_run_id: string;
    requirement_id: string;
    status: string;
    title: string | null;
    message: string;
  }>(`/document-intelligence/runs/${runId}/generate-tests`, payload || {}),
};

export const requirementsApi = {
  listForProject: (projectId: string) =>
    apiClient.get<Requirement[]>("/requirements", { params: { project_id: projectId } }),
  upload: (projectId: string, file: File) => {
    const formData = new FormData();
    formData.append("file", file);
    return apiClient.post<Requirement>("/upload", formData, {
      params: { project_id: projectId },
      headers: { "Content-Type": "multipart/form-data" },
      // APK/IPA sources can be hundreds of megabytes and are streamed by the
      // backend. Allow enough time for the upload on a normal connection.
      timeout: 300_000,
    });
  },
  reuseUpload: (projectId: string, uploadId: string) =>
    apiClient.post<Requirement>("/requirements/from-upload", {
      project_id: projectId,
      upload_id: uploadId,
    }),
  readLink: (projectId: string, kind: "jira" | "confluence" | "website", url: string) =>
    apiClient.post<Requirement>("/requirements/from-link", { project_id: projectId, kind, url }, { timeout: 90_000 }),
  submitDirectPrompt: (projectId: string, title: string, content: string) =>
    apiClient.post<Requirement>("/requirements/direct-prompt", {
      project_id: projectId,
      title,
      content,
    }),
};

export const testCasesApi = {
  generate: (
    projectId: string,
    requirementIds: string[] = [],
    llmProviderOverride?: string,
    generationProfile: "smoke" | "feature" | "regression" | "deep_regression" = "feature",
    testSetTitle?: string,
    sourceDocumentAnalysisId?: string,
  ) =>
    apiClient.post<GenerationRun>("/generate-testcases", {
      project_id: projectId,
      requirement_ids: requirementIds,
      llm_provider_override: llmProviderOverride,
      generation_profile: generationProfile,
      test_set_title: testSetTitle,
      source_document_analysis_id: sourceDocumentAnalysisId,
    }),
  history: (projectId: string) =>
    apiClient.get<GenerationRun[]>("/history", { params: { project_id: projectId } }),
  historySummaries: (projectId: string, limit = 200, offset = 0) =>
    apiClient.get<GenerationRunSummary[]>("/history-summaries", {
      params: { project_id: projectId, limit, offset },
    }),
  getRun: (runId: string) => apiClient.get<GenerationRun>(`/history/${runId}`),
  updateRunTitle: (runId: string, title: string) =>
    apiClient.patch<GenerationRun>(`/history/${runId}/title`, { title }),
  deleteRun: (runId: string) =>
    apiClient.delete<void>(`/history/${runId}`),
  updateRun: (runId: string, testCases: TestCase[]) =>
    apiClient.patch<GenerationRun>(`/history/${runId}`, {
      test_cases: testCases.map((testCase) => ({
        id: testCase.id,
        scenario: testCase.scenario,
        objective: testCase.objective,
        preconditions: testCase.preconditions,
        steps: testCase.steps,
        expected_result: testCase.expected_result,
      })),
    }),
  export: (generationRunId: string, format: string) =>
    apiClient.post(
      "/export",
      { generation_run_id: generationRunId, format },
      { responseType: "blob" }
    ),
};

export const settingsApi = {
  jira: () => apiClient.get<JiraConnection>("/settings/jira"),
  connectJira: (payload: { site: string; email: string; api_token: string; project_key: string }) =>
    apiClient.put<JiraConnection>("/settings/jira", payload, { timeout: 120_000 }),
  testJira: () => apiClient.post<JiraConnection>("/settings/jira/test", undefined, { timeout: 120_000 }),
  disconnectJira: () => apiClient.delete("/settings/jira"),
  activeProvider: () =>
    apiClient.get<{ provider: string; routes: Record<string, string[]> }>("/settings/ai-provider"),
  testProvider: (provider: string) =>
    apiClient.post<{ provider: string; healthy: boolean; detail: string }>(
      "/settings/test-provider",
      { provider }
    ),
  integrationCatalog: () =>
    apiClient.get<IntegrationCatalogItem[]>("/settings/integrations/catalog"),
  integrationOverview: () =>
    apiClient.get<IntegrationOverview>("/settings/overview"),
  listIntegrations: (projectId?: string) =>
    apiClient.get<IntegrationConnection[]>("/settings/integrations", {
      params: projectId ? { project_id: projectId } : undefined,
    }),
  createIntegration: (payload: {
    provider: IntegrationProvider;
    name: string;
    scope: IntegrationScope;
    project_id?: string | null;
    base_url?: string | null;
    external_org?: string | null;
    external_project?: string | null;
    secret_ref?: string | null;
    scopes?: string[];
    metadata?: Record<string, unknown> | null;
    enabled?: boolean;
  }) => apiClient.post<IntegrationConnection>("/settings/integrations", payload),
  updateIntegration: (
    id: string,
    payload: Partial<{
      name: string;
      project_id: string | null;
      base_url: string | null;
      external_org: string | null;
      external_project: string | null;
      secret_ref: string | null;
      scopes: string[];
      metadata: Record<string, unknown> | null;
      enabled: boolean;
    }>,
  ) => apiClient.patch<IntegrationConnection>(`/settings/integrations/${id}`, payload),
  deleteIntegration: (id: string) =>
    apiClient.delete<void>(`/settings/integrations/${id}`),
  testIntegration: (id: string) =>
    apiClient.post<IntegrationConnectionTestResult>(`/settings/integrations/${id}/test`),
  getIntegrationPreferences: () =>
    apiClient.get<IntegrationUserPreferences | null>("/settings/me/integration-preferences"),
  updateIntegrationPreferences: (payload: {
    default_provider?: IntegrationProvider | null;
    default_connection_id?: string | null;
    notifications_enabled: boolean;
    notification_mode: "all" | "important" | "none";
    timezone: string;
  }) =>
    apiClient.put<IntegrationUserPreferences>("/settings/me/integration-preferences", payload),
};

