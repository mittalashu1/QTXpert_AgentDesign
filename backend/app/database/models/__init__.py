"""Aggregates all ORM models so Alembic autogenerate can discover them."""
from app.database.models.user import User, UserRole  # noqa: F401
from app.database.models.project import Project  # noqa: F401
from app.database.models.requirement import (  # noqa: F401
    Requirement,
    RequirementSource,
    RequirementStatus,
)
from app.database.models.generation_run import GenerationRun, RunStatus  # noqa: F401
from app.database.models.test_case import (  # noqa: F401
    TestCase,
    TestCaseType,
    Priority,
    Severity,
    RiskLevel,
)
from app.database.models.config_and_audit import ApiConfiguration, AuditLog  # noqa: F401
from app.database.models.execution import (  # noqa: F401
    Defect, DefectStatus, ExecutionResult, ExecutionRun, ExecutionStatus, ResultStatus,
)
from app.database.models.execution_plan import ExecutionPlan, ExecutionPlanCase  # noqa: F401
from app.database.models.llm_usage import LLMUsageEvent  # noqa: F401
from app.database.models.cost_center import CostCenterSnapshot  # noqa: F401
from app.database.models.uploaded_asset import UploadedAsset, UploadedAssetChunk  # noqa: F401
from app.database.models.autopilot_job import AutopilotJob  # noqa: F401
from app.database.models.autopilot_execution import AutopilotExecution  # noqa: F401
from app.database.models.autopilot_suite_iteration import AutopilotSuiteIteration  # noqa: F401
from app.database.models.autopilot_input import AutopilotInputRecord  # noqa: F401
from app.database.models.confirmed_test_target import ConfirmedTestTarget  # noqa: F401
from app.database.models.autopilot_plan import AutopilotPlan  # noqa: F401
from app.database.models.autopilot_application_map import AutopilotApplicationMap  # noqa: F401
from app.database.models.autopilot_context_source import AutopilotContextSource  # noqa: F401
from app.database.models.document_intelligence import (  # noqa: F401
    DocumentAnalysisRun,
    DocumentFinding,
)
from app.database.models.integration import (  # noqa: F401
    IntegrationConnection,
    IntegrationUserPreference,
)
from app.database.models.local_runner import LocalAutopilotSession, LocalDeviceRunner, LocalRunnerJob  # noqa: F401

__all__ = [
    "User", "UserRole", "Project", "Requirement", "RequirementSource", "RequirementStatus",
    "GenerationRun", "RunStatus", "TestCase", "TestCaseType", "Priority", "Severity", "RiskLevel",
    "ApiConfiguration", "AuditLog", "ExecutionRun", "ExecutionResult", "ExecutionStatus", "ResultStatus",
    "ExecutionPlan", "ExecutionPlanCase",
    "Defect", "DefectStatus", "LLMUsageEvent", "CostCenterSnapshot", "UploadedAsset", "UploadedAssetChunk", "AutopilotJob", "AutopilotExecution", "AutopilotInputRecord", "ConfirmedTestTarget", "AutopilotPlan", "AutopilotApplicationMap", "AutopilotContextSource",
    "AutopilotSuiteIteration", "DocumentAnalysisRun", "DocumentFinding",
    "IntegrationConnection", "IntegrationUserPreference", "LocalDeviceRunner", "LocalRunnerJob",
]



