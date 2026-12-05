from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class OverviewPreference(Base):
    __tablename__ = "analytics_overview_preference"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), primary_key=True)
    priority: Mapped[str] = mapped_column(String(24))


class OverviewSettings(Base):
    __tablename__ = "analytics_overview_settings"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    warning_days: Mapped[int] = mapped_column(BigInteger)


class SettlementRevision(Base):
    __tablename__ = "analytics_settlement_revision"
    __table_args__ = (UniqueConstraint("workspace_id", "record_key", "version"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    record_key: Mapped[str] = mapped_column(String(64))
    version: Mapped[int]
    due_date: Mapped[date | None]
    trigger_date: Mapped[date | None]
    payment_node: Mapped[str | None] = mapped_column(String(240))
    confirmed_amount_text: Mapped[str | None] = mapped_column(String(80))
    explanation: Mapped[str] = mapped_column(Text)
    attachment_ids: Mapped[list[int]] = mapped_column(JSON)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    username: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    @property
    def confirmed_amount(self) -> Decimal | None:
        return (
            Decimal(self.confirmed_amount_text) if self.confirmed_amount_text is not None else None
        )


class SettlementAttachment(Base):
    __tablename__ = "analytics_settlement_attachment"

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    record_key: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(240))
    object_key: Mapped[str] = mapped_column(String(120))
