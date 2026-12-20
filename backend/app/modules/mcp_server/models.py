from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infra.db import Base
from app.modules.system.models import AuditLog, utc_now


class Publication(Base):
    __tablename__ = "mcp_enterprise_publication"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    enabled: Mapped[bool]
    confirmed_warnings: Mapped[str | None] = mapped_column(String(64))


class EnterpriseCallReceipt(Base):
    __tablename__ = "mcp_enterprise_call_receipt"

    call_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    audit_id: Mapped[int] = mapped_column(
        ForeignKey("sys_audit_log.id", ondelete="CASCADE"), unique=True
    )
    audit: Mapped[AuditLog] = relationship()


class FdeToken(Base):
    __tablename__ = "mcp_fde_token"

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    auth_version: Mapped[int]
    name: Mapped[str] = mapped_column(String(120))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    token_mask: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GovernanceDraft(Base):
    __tablename__ = "mcp_fde_draft"
    __table_args__ = (Index("ix_mcp_fde_draft_workspace_status", "workspace_id", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    token_id: Mapped[int] = mapped_column(ForeignKey("mcp_fde_token.id"))
    kind: Mapped[str] = mapped_column(String(24))
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(12), default="PENDING")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
