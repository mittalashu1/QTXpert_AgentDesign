"""Durable metadata and analysis results for Autopilot runtime jobs."""
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, cast, false, func
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, column_property, defer, mapped_column, undefer

from app.database.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.database.session import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AutopilotSetupDraft(Base):
    __tablename__ = "autopilot_setup_drafts"

    project_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True,
    )
    target_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    setup: Mapped[dict] = mapped_column(JSON, nullable=False)


class AutopilotJob(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One website or mobile target and its durable Autopilot state.

    Mobile binaries belong to the shared Upload Repository. ``apk_path`` is
    retained as a backwards-compatible name for the disposable local
    materialization used by the mobile workers; website jobs use ``target_url``.
    """

    __tablename__ = "autopilot_jobs"
    __table_args__ = (
        Index("ix_autopilot_jobs_owner_created", "owner_id", "created_at"),
    )

    job_id: Mapped[str] = mapped_column(String(36), unique=True, index=True, nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )
    repository_asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("uploaded_assets.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    target_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="android", server_default="android")
    target_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    # Stable scope identity prevents results for different profiles, platforms,
    # URLs or binary builds from being treated as one report.
    profile_id: Mapped[str] = mapped_column(String(80), nullable=False, default="uae_fintech", server_default="uae_fintech")
    surface_key: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="", index=True)
    surface_identity: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    surface_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    context: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    document_asset_ids: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # Optional link to the reviewed documentation baseline used to scope this
    # Autopilot run.  The raw document bytes remain in the repository; this
    # reference keeps the evidence lineage without duplicating content.
    document_analysis_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("document_analysis_runs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    apk_path: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="uploaded")
    stage: Mapped[str] = mapped_column(String(80), nullable=False, default="queued")
    # Explicit workflow phase; status and stage remain for backwards
    # compatibility with existing clients and dashboards.
    phase: Mapped[str] = mapped_column(String(40), nullable=False, default="draft", server_default="draft")
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stop_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    analysis: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    discovery: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    suite_execution: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    suite_run: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    setup_profile: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    plan: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    application_map: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    activity_detail: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    case_reviews: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # When a user approves cases, the shared Test Design library generation
    # run is linked here. This keeps Autopilot orchestration separate from the
    # canonical TestCase rows while making the hand-off queryable and repeatable.
    shared_generation_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("generation_runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )


def saved_analysis_text(analysis, field: str):
    """SQL for one plain text field of a saved analysis.

    Reading the field as JSON makes Postgres check the whole document. One null
    character or half an emoji from a tested app then fails the query for every
    job in the list, so match the field in the stored text instead.
    """
    return func.substring(cast(analysis, Text), f'"{field}"\\s*:\\s*"([^"\\\\]*)"')


# The hash of the analysed file, readable without loading the whole analysis.
AutopilotJob.analysis_sha256 = column_property(
    saved_analysis_text(AutopilotJob.__table__.c.analysis, "sha256"), deferred=True,
)


def saved_analysis_sha(job: object) -> Optional[str]:
    """The analysed file's hash from a full job, a listed job or a local manifest."""
    if isinstance(job, AutopilotJob) and "analysis" not in vars(job):
        return vars(job).get("analysis_sha256")
    analysis = job.get("analysis") if isinstance(job, dict) else getattr(job, "analysis", None)
    return analysis.get("sha256") if isinstance(analysis, dict) else None


def job_list_options(*keep: str) -> list:
    """Read jobs for a list without their documents.

    One job can hold several megabytes of analysis, screens and results. A
    list that loads them for every past run exhausts a small server.
    """
    documents = (
        "analysis", "discovery", "suite_execution", "setup_profile", "plan", "application_map", "case_reviews",
    )
    return [
        *(defer(getattr(AutopilotJob, name), raiseload=True) for name in documents if name not in keep),
        undefer(AutopilotJob.analysis_sha256),
    ]


