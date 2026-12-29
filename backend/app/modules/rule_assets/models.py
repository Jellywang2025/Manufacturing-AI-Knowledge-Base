from datetime import date, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.decision_ports import Risk
from app.infra.db import Base
from app.modules.rule_assets.schemas import Kind


class Asset(Base):
    __tablename__ = "rule_asset"
    __table_args__ = (
        Index("ix_rule_asset_page", "workspace_id", "kind", "updated_at", "id"),
        Index("ix_rule_asset_status", "workspace_id", "kind", "status", "updated_at", "id"),
        Index("ix_rule_asset_pending", "workspace_id", "status", "updated_at", "id"),
        Index("ix_rule_asset_evaluate", "workspace_id", "kind", "object_type", "source", "active_version"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    kind: Mapped[Kind]
    object_type: Mapped[Risk]
    source: Mapped[str]
    title: Mapped[str]
    summary: Mapped[str]
    status: Mapped[str]
    version: Mapped[int]
    active_version: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AssetVersion(Base):
    __tablename__ = "rule_asset_version"
    __table_args__ = (
        UniqueConstraint("asset_id", "version"),
        Index("ix_rule_version_asset_page", "asset_id", "created_at", "id"),
        Index("ix_rule_version_space_page", "workspace_id", "kind", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("rule_asset.id"))
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    kind: Mapped[Kind]
    version: Mapped[int]
    title: Mapped[str]
    summary: Mapped[str]
    content: Mapped[dict[str, Any]] = mapped_column(JSON)
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AssetEvent(Base):
    __tablename__ = "rule_asset_event"
    __table_args__ = (
        Index("ix_rule_event_asset_page", "asset_id", "created_at", "id"),
        Index("ix_rule_event_version", "asset_id", "action", "version"),
        Index("ix_rule_event_effective", "asset_id", "action", "created_at", "id"),
        Index("ix_rule_event_space_page", "workspace_id", "kind", "created_at", "id"),
        Index("ix_rule_event_space_status", "workspace_id", "status", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("rule_asset.id"))
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    kind: Mapped[Kind]
    version: Mapped[int]
    title: Mapped[str]
    action: Mapped[str]
    status: Mapped[str]
    reason: Mapped[str | None]
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OrderException(Base):
    __tablename__ = "rule_order_exception"
    __table_args__ = (
        UniqueConstraint("workspace_id", "proposal_id"),
        Index("ix_rule_exception_evaluate", "workspace_id", "risk", "object_id", "expires_on"),
        Index("ix_rule_exception_page", "workspace_id", "created_at", "id"),
        Index("ix_rule_exception_risk_page", "workspace_id", "risk", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    proposal_id: Mapped[int]
    risk: Mapped[Risk]
    object_id: Mapped[str]
    fact_version: Mapped[str]
    expires_on: Mapped[date]
    reason: Mapped[str | None]
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    proposed_asset_id: Mapped[int | None] = mapped_column(ForeignKey("rule_asset.id"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
