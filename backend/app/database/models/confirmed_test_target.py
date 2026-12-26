"""Apps and websites that their owner confirmed as test systems."""
import uuid

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.database.session import Base


class ConfirmedTestTarget(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Allows Autopilot to complete transactions on one exact app or website."""

    __tablename__ = "confirmed_test_targets"
    __table_args__ = (UniqueConstraint("project_id", "target_key", name="uq_confirmed_test_targets_project_target"),)

    project_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    # The platform and exact identity, for example web:shop.example.com.
    target_key: Mapped[str] = mapped_column(String(300), nullable=False)
    confirmed_by_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
