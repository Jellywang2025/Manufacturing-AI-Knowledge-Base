from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class AnalysisRun(Base):
    __tablename__ = "analytics_analysis_run"

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    scene: Mapped[str] = mapped_column(String(20))
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    data_scope: Mapped[dict[str, Any]] = mapped_column(JSON)


class AnalysisReport(Base):
    __tablename__ = "analytics_report"
    __table_args__ = (Index("ix_analytics_report_workspace_owner", "workspace_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    run_id: Mapped[int] = mapped_column(ForeignKey("analytics_analysis_run.id"))
    title: Mapped[str] = mapped_column(String(160))
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReportGrant(Base):
    __tablename__ = "analytics_report_grant"

    report_id: Mapped[int] = mapped_column(ForeignKey("analytics_report.id"), primary_key=True)
    target_type: Mapped[str] = mapped_column(String(10), primary_key=True)
    target_id: Mapped[int] = mapped_column(primary_key=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    acknowledged: Mapped[bool]
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RevokedReportRecipient(Base):
    __tablename__ = "analytics_report_revoked_recipient"

    report_id: Mapped[int] = mapped_column(ForeignKey("analytics_report.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), primary_key=True)
