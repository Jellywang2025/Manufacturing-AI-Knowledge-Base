from datetime import datetime

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.spec07_ports import JsonObject


class DraftSource(Base):
    __tablename__ = "exploration_stop"
    __table_args__ = (
        UniqueConstraint("workspace_id", "order_no", "action", "fact_version"),
        UniqueConstraint("workspace_id", "actor_id", "request_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    mapping_id: Mapped[int] = mapped_column(ForeignKey("ontology_mapping_version.id"))
    batch_id: Mapped[int] = mapped_column(ForeignKey("ingestion_batch.id"))
    source_position: Mapped[int] = mapped_column(BigInteger)
    source_proof: Mapped[str] = mapped_column(String(64))
    owner_id: Mapped[int | None]
    dept_id: Mapped[int | None]
    order_no: Mapped[str] = mapped_column(String(120))
    action: Mapped[str] = mapped_column(String(20))
    fact_version: Mapped[str] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(200))
    proposal_id: Mapped[int | None]
    proposal_version: Mapped[int | None]
    status: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExplorationAsset(Base):
    __tablename__ = "exploration_asset"
    __table_args__ = (
        Index("ix_exploration_asset_page", "workspace_id", "actor_id", "updated_at", "id"),
        Index("ix_exploration_asset_status", "workspace_id", "actor_id", "status", "updated_at", "id"),
        Index("ix_exploration_monitor_due", "kind", "status", "next_run_at", "id"),
        Index("ix_exploration_monitor_origin", "originating_session_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    guide_id: Mapped[int | None] = mapped_column(ForeignKey("rule_asset.id"))
    kind: Mapped[str] = mapped_column(String(12))
    title: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16))
    version: Mapped[int]
    path: Mapped[JsonObject] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_status: Mapped[str | None] = mapped_column(String(16))
    originating_session_id: Mapped[str | None] = mapped_column(String(64))
    save_key: Mapped[str | None] = mapped_column(String(64), unique=True)


class MonitorRevocation(Base):
    __tablename__ = "exploration_monitor_revocation"

    identifier: Mapped[str] = mapped_column(String(64), primary_key=True)


class AssetEvent(Base):
    __tablename__ = "exploration_asset_event"
    __table_args__ = (
        UniqueConstraint("asset_id", "version"),
        Index("ix_exploration_event_asset", "asset_id", "at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("exploration_asset.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    version: Mapped[int]
    title: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    before: Mapped[JsonObject | None] = mapped_column(JSON, nullable=True)
    after: Mapped[JsonObject] = mapped_column(JSON)


class MonitorObservation(Base):
    __tablename__ = "exploration_monitor_observation"
    __table_args__ = (Index("ix_exploration_observation_asset", "asset_id", "at", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("exploration_asset.id"))
    epoch: Mapped[int]
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16))
    summary: Mapped[JsonObject] = mapped_column(JSON)
