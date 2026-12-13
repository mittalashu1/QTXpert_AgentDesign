"""Durable Autopilot suite iterations and their repository evidence references."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database.session import Base


class AutopilotSuiteIteration(Base):
    __tablename__ = "autopilot_suite_iterations"
    __table_args__ = (Index("ix_autopilot_suite_iterations_job_started", "job_id", "started_at"),)

    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("autopilot_jobs.job_id", ondelete="CASCADE"), nullable=False,
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
