from datetime import datetime

from pydantic import JsonValue
from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.ingestion.quality_schemas import GapStatus, GapType
from app.modules.system.models import utc_now


class QualityRun(Base):
    __tablename__ = "ingestion_quality_run"
    __table_args__ = (UniqueConstraint("workspace_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    overall_score: Mapped[float]
    alignment_rate: Mapped[float]
    dimensions: Mapped[list[dict[str, str | int | float]]] = mapped_column(JSON)
    raw_batches: Mapped[dict[str, list[int]] | None] = mapped_column(JSON)
    allocation_batches: Mapped[dict[str, list[int]] | None] = mapped_column(JSON)
    custom_batch_snapshot: Mapped[list[dict[str, JsonValue]] | None] = mapped_column(JSON)
    gap_snapshot: Mapped[list[dict[str, JsonValue]] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class QualityIssue(Base):
    __tablename__ = "ingestion_quality_issue"
    __table_args__ = (
        UniqueConstraint("workspace_id", "run_id", "id"),
        ForeignKeyConstraint(
            ["workspace_id", "run_id"],
            ["ingestion_quality_run.workspace_id", "ingestion_quality_run.id"],
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    run_id: Mapped[int] = mapped_column(index=True)
    dimension: Mapped[str] = mapped_column(String(20))
    table_name: Mapped[str] = mapped_column(String(128))
    raw_doc_no: Mapped[str] = mapped_column(Text)
    field_name: Mapped[str] = mapped_column(String(128))
    issue_type: Mapped[str] = mapped_column(String(40))
    plain_summary: Mapped[str] = mapped_column(Text)


class ReconciliationItem(Base):
    __tablename__ = "ingestion_reconciliation_item"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "run_id", "issue_id"],
            [
                "ingestion_quality_issue.workspace_id",
                "ingestion_quality_issue.run_id",
                "ingestion_quality_issue.id",
            ],
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    run_id: Mapped[int] = mapped_column(index=True)
    issue_id: Mapped[int]
    question: Mapped[str] = mapped_column(Text)
    options: Mapped[list[str]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="PENDING")
    selected_option: Mapped[str | None] = mapped_column(Text)
    business_note: Mapped[str | None] = mapped_column(Text)
    confirmed_by: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DataGap(Base):
    __tablename__ = "ingestion_data_gap"
    __table_args__ = (UniqueConstraint("workspace_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    title: Mapped[str] = mapped_column(String(160))
    gap_type: Mapped[GapType] = mapped_column(String(40))
    affected_scope: Mapped[str] = mapped_column(Text)
    degradation_strategy: Mapped[str] = mapped_column(Text)
    owner_name: Mapped[str] = mapped_column(String(120))
    target_table: Mapped[str | None] = mapped_column(String(128))
    target_field: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[GapStatus] = mapped_column(String(20), default="OPEN")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DataGapSupplement(Base):
    __tablename__ = "ingestion_gap_supplement"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "gap_id"],
            ["ingestion_data_gap.workspace_id", "ingestion_data_gap.id"],
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    gap_id: Mapped[int]
    filename: Mapped[str] = mapped_column(String(255))
    storage_key: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20), default="processing")
    row_count: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
