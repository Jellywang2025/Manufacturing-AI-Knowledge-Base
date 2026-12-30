from datetime import date, datetime

from pydantic import JsonValue
from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, ForeignKeyConstraint, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now
from app.spec07_ports import Revenue


class Policy(Base):
    __tablename__ = "margin_policy"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    version: Mapped[int]
    basis: Mapped[Revenue] = mapped_column(String(16))
    include_expedite: Mapped[bool]
    redline: Mapped[str] = mapped_column(String(32))


class PolicyDraft(Base):
    __tablename__ = "margin_policy_draft"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    basis: Mapped[Revenue] = mapped_column(String(16))
    include_expedite: Mapped[bool]
    redline: Mapped[str] = mapped_column(String(32))


class RevenueSource(Base):
    __tablename__ = "margin_revenue_source"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    mapping_id: Mapped[int] = mapped_column(primary_key=True)
    basis: Mapped[Revenue] = mapped_column(String(16), primary_key=True)
    table_name: Mapped[str] = mapped_column(String(120), primary_key=True)
    amount_field: Mapped[str] = mapped_column(String(120))
    red_reference_field: Mapped[str | None] = mapped_column(String(120))
    revision: Mapped[int]
    reference: Mapped[str]
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))


class Cost(Base):
    __tablename__ = "margin_cost"
    __table_args__ = (Index("ix_margin_cost_region", "workspace_id", "region", "order_no"),)

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    order_no: Mapped[str] = mapped_column(String(120), primary_key=True)
    version: Mapped[int]
    source_batch: Mapped[int]
    source_position: Mapped[int]
    source_table: Mapped[str] = mapped_column(String(120))
    mapping_id: Mapped[int]
    source_witness: Mapped[str | None] = mapped_column(String(64))
    owner_id: Mapped[int | None]
    department_id: Mapped[int | None]
    region: Mapped[str | None] = mapped_column(String(120))
    cost: Mapped[int | None] = mapped_column(BigInteger)
    expedite: Mapped[int] = mapped_column(BigInteger)
    freight: Mapped[int] = mapped_column(BigInteger)
    discount: Mapped[int] = mapped_column(BigInteger)
    red_aligned: Mapped[bool]
    red_witness: Mapped[str | None] = mapped_column(String(64))
    evidence: Mapped[str]
    proposal_id: Mapped[int | None]
    assignee_id: Mapped[int | None]
    evaluated_fact: Mapped[str | None] = mapped_column(String(64))
    follow_up: Mapped[str | None] = mapped_column(String(24))


class Snapshot(Base):
    __tablename__ = "margin_snapshot"
    __table_args__ = (Index("ix_margin_snapshot_period", "workspace_id", "period", "region"),)

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    order_no: Mapped[str] = mapped_column(String(120), primary_key=True)
    period: Mapped[date] = mapped_column(primary_key=True)
    contract_key: Mapped[str] = mapped_column(String(120))
    signer_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    sealed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    witness: Mapped[str] = mapped_column(String(64))
    evidence_rows: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    scope_complete: Mapped[bool]
    scope_revision: Mapped[str | None] = mapped_column(String(64))
    region: Mapped[str | None] = mapped_column(String(120))
    contract: Mapped[int | None] = mapped_column(BigInteger)
    invoice: Mapped[int | None] = mapped_column(BigInteger)
    received: Mapped[int | None] = mapped_column(BigInteger)
    cost: Mapped[int | None] = mapped_column(BigInteger)
    expedite: Mapped[int] = mapped_column(BigInteger)
    freight: Mapped[int] = mapped_column(BigInteger)
    discount: Mapped[int] = mapped_column(BigInteger)
    red_aligned: Mapped[bool]
    evidence: Mapped[str]
    source_batch: Mapped[int]
    source_position: Mapped[int]


class SnapshotAccess(Base):
    __tablename__ = "margin_snapshot_access"
    __table_args__ = (ForeignKeyConstraint(
        ("workspace_id", "order_no", "period"),
        ("margin_snapshot.workspace_id", "margin_snapshot.order_no", "margin_snapshot.period"),
        ondelete="CASCADE",
    ),)

    workspace_id: Mapped[int] = mapped_column(primary_key=True)
    order_no: Mapped[str] = mapped_column(String(120), primary_key=True)
    period: Mapped[date] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    department: Mapped[str] = mapped_column(String(128), primary_key=True)


class History(Base):
    __tablename__ = "margin_history"
    __table_args__ = (
        Index("ix_margin_history_page", "workspace_id", "created_at", "id"),
        Index("ix_margin_history_order", "workspace_id", "order_no", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    order_no: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(24))
    snapshot_period: Mapped[date | None]
    contract_key: Mapped[str | None] = mapped_column(String(120))
    scope_revision: Mapped[str | None] = mapped_column(String(64))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    before: Mapped[dict[str, JsonValue] | None] = mapped_column(JSON)
    after: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class HistoryAccess(Base):
    __tablename__ = "margin_history_access"

    history_id: Mapped[int] = mapped_column(ForeignKey("margin_history.id", ondelete="CASCADE"), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    department: Mapped[str] = mapped_column(String(128), primary_key=True)
