from datetime import datetime
from uuid import UUID
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.authored_execution import AuthoredAutomation, FixtureBinding


ExecutionSuiteType = Literal["smoke", "feature", "regression", "deep_regression"]
ExecutionMode = Literal["automated", "manual"]
ExecutionTargetKind = Literal["web", "android", "ios"]
ExecutionProvider = Literal["playwright", "browserstack", "appium", "local_runner"]

class ExecutionCreate(BaseModel):
    project_id: UUID
    name: str = Field(min_length=1, max_length=255)
    # Keep target URLs as strings at the request boundary.  The execution
    # routes perform the same HTTP(S), DNS and private-network checks for all
    # execution entry points, so doing URL parsing here can turn a target into
    # FastAPI's opaque 422 response before that useful validation can run.
    base_url: str | None = Field(default=None, max_length=2048)
    browser: str = Field(default="chromium", pattern="^chromium$")
    # A generated plan can legitimately contain hundreds (or thousands) of
    # evidence-backed cases.  Execution providers still process work in safe
    # batches, so the request boundary must not truncate a complete selection
    # at the former 100-case product limit.
    test_case_ids: list[UUID] = Field(min_length=1)
    target_kind: ExecutionTargetKind = "web"
    provider: ExecutionProvider = "playwright"
    app_asset_id: UUID | None = None
    device_name: str | None = Field(default=None, max_length=120)
    local_runner_id: UUID | None = None
    platform_version: str | None = Field(default=None, max_length=40)
    appium_url: str | None = Field(default=None, max_length=2048)
    appium_app: str | None = Field(default=None, max_length=2048)
    no_reset: bool = False
    auto_grant_permissions: bool = True


class ExecutionPlanImport(BaseModel):
    """Create a reproducible execution plan from one completed Design run."""

    project_id: UUID
    generation_run_id: UUID
    name: str | None = Field(default=None, max_length=255)
    suite_type: ExecutionSuiteType = "regression"


class ExecutionPlanCaseSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    selected: bool
    execution_mode: ExecutionMode = "automated"
    # Imported cases are snapshots. These optional fields let a user convert
    # generated prose into the small, executable DSL without going back to
    # Test Design.
    steps: list[str] | None = Field(default=None, min_length=1, max_length=100)
    expected_result: str | None = Field(default=None, min_length=1, max_length=10000)
    test_data: dict[str, Any] | None = Field(default=None)
    automation: AuthoredAutomation | None = None


class ExecutionPlanCasesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Keep the complete generated plan addressable.  The execution service
    # batches provider work independently, so importing or editing a large
    # evidence-backed plan must not fail at an arbitrary list length.
    cases: list[ExecutionPlanCaseSelection] = Field(min_length=1)


class ExecutionInputRequirementOut(BaseModel):
    """A safe, human-readable setup question surfaced by preflight."""

    key: str
    label: str
    category: str
    description: str
    case_ids: list[UUID] = Field(default_factory=list)
    case_keys: list[str] = Field(default_factory=list)
    required: bool = True
    provided: bool = False


class ExecutionPlanInputsUpdate(BaseModel):
    """Store references to setup data, never the underlying secret."""

    model_config = ConfigDict(extra="forbid")

    inputs: dict[str, str] = Field(default_factory=dict)


class ExecutionPlanPreflight(BaseModel):
    target_kind: ExecutionTargetKind = "web"
    provider: ExecutionProvider = "playwright"
    base_url: str | None = Field(default=None, max_length=2048)
    app_asset_id: UUID | None = None
    device_name: str | None = Field(default=None, max_length=120)
    local_runner_id: UUID | None = None
    platform_version: str | None = Field(default=None, max_length=40)
    appium_url: str | None = Field(default=None, max_length=2048)
    appium_app: str | None = Field(default=None, max_length=2048)
    no_reset: bool = False
    auto_grant_permissions: bool = True


class ExecutionSuggestedTarget(BaseModel):
    """What to fill in on Test execution, so that a person only has to confirm it."""

    source: Literal["last_run", "autopilot", "none"]
    target_kind: ExecutionTargetKind | None = None
    provider: ExecutionProvider | None = None
    app_asset_id: UUID | None = None
    base_url: str | None = None
    device_name: str | None = None
    platform_version: str | None = None
    local_runner_id: str | None = None
    # Whether Autopilot has seen the app, so that steps can be prepared.
    explored: bool = True


class ExecutionAttentionOut(BaseModel):
    """Cases that need a person, and the one thing to do about them."""

    action: Literal["prepare_steps", "test_data", "sign_in", "approval", "choose_target", "edit_case", "import_again"]
    title: str
    detail: str
    case_ids: list[UUID]
    cases: list[str]


class ExecutionPlanExecute(BaseModel):
    # Run the cases that are ready and leave the others for later.
    ready_only: bool = False
    target_kind: ExecutionTargetKind = "web"
    provider: ExecutionProvider = "playwright"
    base_url: str | None = Field(default=None, max_length=2048)
    app_asset_id: UUID | None = None
    device_name: str | None = Field(default=None, max_length=120)
    local_runner_id: UUID | None = None
    platform_version: str | None = Field(default=None, max_length=40)
    appium_url: str | None = Field(default=None, max_length=2048)
    appium_app: str | None = Field(default=None, max_length=2048)
    no_reset: bool = False
    auto_grant_permissions: bool = True
    name: str | None = Field(default=None, max_length=255)
    browser: Literal["chromium"] = "chromium"


class ExecutionPlanRerun(BaseModel):
    source_execution_id: UUID
    name: str | None = Field(default=None, max_length=255)


class ManualCaseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: UUID
    status: Literal["passed", "failed", "blocked"]
    note: str = Field(default="", max_length=4000)


class ManualResultsCreate(BaseModel):
    """What a person found when they ran the manual cases of a plan themselves."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=255)
    results: list[ManualCaseResult] = Field(min_length=1, max_length=2000)


class DefectCreate(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    description: str = Field(min_length=1, max_length=10000)
    severity: str = Field(pattern="^(blocker|critical|major|minor|trivial)$")
    # ``jira`` creates a local, evidence-linked draft and marks it ready for
    # integration; it never sends an issue without an explicitly configured
    # Jira connector and authenticated write scope.
    integration_provider: Literal["local", "jira"] = "local"


class AutopilotDefectCreate(BaseModel):
    """Create a defect from one failed Autopilot safe-suite case.

    Title and description are optional because the API can derive a complete
    issue draft from the failed case, execution metadata, and durable evidence
    references.  Clients can still refine the wording before saving it.
    """

    test_id: str = Field(min_length=1, max_length=120)
    title: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=10000)
    severity: str = Field(default="major", pattern="^(blocker|critical|major|minor|trivial)$")
    integration_provider: Literal["local", "jira"] = "local"


class DefectJiraDraftOut(BaseModel):
    """Safe Jira issue preview; no Atlassian mutation is performed here."""

    defect_id: UUID
    provider: Literal["jira"] = "jira"
    configured: bool = False
    status: Literal["not_configured", "ready_for_auth", "ready"]
    message: str
    issue_payload: dict

class DefectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    defect_key: str
    title: str
    severity: str
    status: str
    execution_result_id: UUID | None = None
    autopilot_job_id: UUID | None = None
    autopilot_test_id: str | None = None
    source: str = "execution_result"
    test_title: str | None = None
    test_bucket: str | None = None
    target_kind: str | None = None
    provider: str | None = None
    evidence_assets: list[dict] | None = None
    execution_snapshot: dict | None = None
    integration_provider: str = "local"
    integration_status: str = "local"
    external_issue_key: str | None = None
    external_issue_url: str | None = None
    created_at: datetime | None = None

class ExecutionResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    test_case_id: UUID
    execution_plan_case_id: UUID | None = None
    test_case_key: str
    scenario: str
    status: str
    duration_ms: int | None
    error_message: str | None
    evidence: dict | None
    traceability: dict = Field(default_factory=dict)
    defects: list[DefectOut] = Field(default_factory=list)

class ExecutionRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    project_id: UUID
    execution_plan_id: UUID | None = None
    name: str
    status: str
    browser: str
    base_url: str | None
    target_kind: str = "web"
    provider: str = "playwright"
    app_asset_id: UUID | None = None
    device_name: str | None = None
    platform_version: str | None = None
    total_tests: int
    passed_tests: int
    failed_tests: int
    blocked_tests: int
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    results: list[ExecutionResultOut] = Field(default_factory=list)

    @field_validator("results")
    @classmethod
    def in_plan_order(cls, value: list[ExecutionResultOut]) -> list[ExecutionResultOut]:
        return sorted(value, key=lambda item: item.test_case_key)


class ExecutionPlanCaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    source_test_case_id: UUID | None
    selection_order: int
    selected: bool
    execution_mode: ExecutionMode
    readiness: str
    blocker_reason: str | None
    test_case_key: str
    requirement_traceability: str | None
    test_type: str
    scenario: str
    objective: str
    priority: str
    severity: str
    preconditions: str | None
    test_data: dict | None
    steps: list
    automation: AuthoredAutomation | None = None
    expected_result: str
    post_conditions: str | None
    is_automation_candidate: bool
    automation_type: str | None
    risk_level: str


class ExecutionPlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    project_id: UUID
    source_generation_run_id: UUID | None
    name: str
    suite_type: ExecutionSuiteType
    status: str
    source_title: str | None
    source_created_at: datetime | None
    created_at: datetime
    updated_at: datetime
    total_cases: int
    selected_cases: int
    selected_automated_cases: int
    ready_cases: int
    blocked_cases: int
    input_references: dict[str, str] = Field(default_factory=dict)
    fixture_bindings: dict[str, FixtureBinding] = Field(default_factory=dict)
    input_requirements: list[ExecutionInputRequirementOut] = Field(default_factory=list)
    attention: list[ExecutionAttentionOut] = Field(default_factory=list)
    cases: list[ExecutionPlanCaseOut] = Field(default_factory=list)


class AutopilotDashboardSummary(BaseModel):
    """Project-scoped Autopilot activity shown separately from Test Execution.

    Autopilot plans are intentionally not copied into the legacy ``test_cases``
    table: they have their own report-tab lineage and may contain deferred
    cases that are not yet executable.  These counters make that activity
    visible on the dashboard without double-counting it in Test Execution.
    """

    report_tabs: int = 0
    active_jobs: int = 0
    waiting_for_input_jobs: int = 0
    generated_test_cases: int = 0
    suite_runs: int = 0
    smoke_runs: int = 0
    selected_tests: int = 0
    executed_tests: int = 0
    passed_tests: int = 0
    failed_tests: int = 0
    blocked_tests: int = 0
    deferred_tests: int = 0
    skipped_tests: int = 0
    last_run_at: datetime | None = None


class DashboardRun(BaseModel):
    """One Test Execution or Autopilot run, counted the same way.

    ``total`` is always the sum of the four counts, so each page can show the
    same numbers for a run.
    """

    source: Literal["execution", "autopilot"]
    run_id: str
    job_id: str | None = None
    name: str
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    provider: str | None = None
    device_name: str | None = None
    total: int = 0
    passed: int = 0
    failed: int = 0
    blocked: int = 0
    not_run: int = 0


class DashboardSummary(BaseModel):
    requirements: int
    test_cases: int
    execution_runs: int
    pass_rate: float
    open_defects: int
    automation_candidates: int
    recent_runs: list[ExecutionRunOut]
    # Execution-result counts make the dashboard denominator explicit.  The
    # pass rate is calculated from all test results in the project, including
    # blocked/pending results, rather than only the runs that happened to pass.
    total_execution_tests: int = 0
    executed_tests: int = 0
    passed_tests: int = 0
    failed_tests: int = 0
    blocked_tests: int = 0
    skipped_tests: int = 0
    pending_tests: int = 0
    # Cases in Test Design plus Autopilot cases that were not copied there.
    designed_cases: int = 0
    # The newest run that has cases, from Test Execution or Autopilot.
    latest_run: DashboardRun | None = None
    recent_activity: list[DashboardRun] = Field(default_factory=list)
    autopilot: AutopilotDashboardSummary = Field(default_factory=AutopilotDashboardSummary)


