import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Iterable, Optional
from sqlalchemy import DateTime, Enum, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database.session import Base
from app.database.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.database.models.execution_plan import ExecutionPlan, ExecutionPlanCase

class ExecutionStatus(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

class ResultStatus(str, enum.Enum):
    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"

class DefectStatus(str, enum.Enum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    CLOSED = "closed"

class ExecutionRun(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "execution_runs"
    project_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    requested_by_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    execution_plan_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("execution_plans.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[ExecutionStatus] = mapped_column(Enum(ExecutionStatus, name="execution_status", values_callable=lambda e: [x.value for x in e]), default=ExecutionStatus.QUEUED, nullable=False)
    browser: Mapped[str] = mapped_column(String(20), nullable=False)
    base_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    target_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="web", server_default="web")
    provider: Mapped[str] = mapped_column(String(30), nullable=False, default="playwright", server_default="playwright")
    app_asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("uploaded_assets.id", ondelete="SET NULL"), nullable=True, index=True
    )
    device_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    platform_version: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    appium_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    appium_app: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    target_metadata: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    total_tests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    passed_tests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_tests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    blocked_tests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    results: Mapped[list["ExecutionResult"]] = relationship(back_populates="run", cascade="all, delete-orphan", lazy="selectin")
    execution_plan: Mapped[Optional["ExecutionPlan"]] = relationship(back_populates="execution_runs")

def in_plan_order(results: Iterable["ExecutionResult"]) -> list["ExecutionResult"]:
    """Sort by case key, so every repeat runs the cases in the same sequence."""
    return sorted(
        results, key=lambda item: str(getattr(item.execution_plan_case or item.test_case, "test_case_key", "")),
    )


class ExecutionResult(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "execution_results"
    execution_run_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("execution_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    test_case_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("test_cases.id"), nullable=False)
    execution_plan_case_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("execution_plan_cases.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[ResultStatus] = mapped_column(Enum(ResultStatus, name="execution_result_status", values_callable=lambda e: [x.value for x in e]), default=ResultStatus.PENDING, nullable=False)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer)
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    evidence: Mapped[Optional[dict]] = mapped_column(JSON)
    execution_spec: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    run: Mapped["ExecutionRun"] = relationship(back_populates="results")
    test_case = relationship("TestCase", lazy="joined")
    execution_plan_case: Mapped[Optional["ExecutionPlanCase"]] = relationship(
        back_populates="execution_results", lazy="joined"
    )
    defects: Mapped[list["Defect"]] = relationship(back_populates="result", cascade="all, delete-orphan", lazy="selectin")

    @property
    def test_case_key(self) -> str:
        return self.execution_plan_case.test_case_key if self.execution_plan_case else self.test_case.test_case_key

    @property
    def scenario(self) -> str:
        return self.execution_plan_case.scenario if self.execution_plan_case else self.test_case.scenario

    @property
    def traceability(self) -> dict:
        return (self.execution_spec or {}).get("traceability", {})

class Defect(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "defects"
    # A defect can originate from the relational execution engine or from an
    # Autopilot safe-suite result.  Keeping one record shape gives reports and
    # future integrations a consistent lifecycle without duplicating defects.
    execution_result_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("execution_results.id", ondelete="CASCADE"), nullable=True, index=True
    )
    autopilot_job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("autopilot_jobs.id", ondelete="CASCADE"), nullable=True, index=True
    )
    autopilot_test_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(30), nullable=False, default="execution_result", server_default="execution_result")
    test_title: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    test_bucket: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    target_kind: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    provider: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    defect_key: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[DefectStatus] = mapped_column(Enum(DefectStatus, name="defect_status", values_callable=lambda e: [x.value for x in e]), default=DefectStatus.OPEN, nullable=False)
    logged_by_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    # Evidence is always a list of repository asset metadata (IDs, filenames,
    # and kinds), never raw screenshots, video bytes, credentials, or tokens.
    evidence_assets: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # Snapshot of the failed test/run context used to pre-populate an issue.
    # It is deliberately bounded and secret-free at the API boundary.
    execution_snapshot: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    integration_provider: Mapped[str] = mapped_column(String(30), nullable=False, default="local", server_default="local")
    integration_status: Mapped[str] = mapped_column(String(40), nullable=False, default="local", server_default="local")
    external_issue_key: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    external_issue_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    result: Mapped["ExecutionResult"] = relationship(back_populates="defects")


