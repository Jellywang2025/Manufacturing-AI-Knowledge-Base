from datetime import datetime

from pydantic import JsonValue
from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class Datasource(Base):
    __tablename__ = "ingestion_datasource"
    __table_args__ = (UniqueConstraint("workspace_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    source_system: Mapped[str] = mapped_column(String(120))
    db_type: Mapped[str] = mapped_column(String(20))
    connection_encrypted: Mapped[str] = mapped_column(Text)
    password_encrypted: Mapped[str | None] = mapped_column(Text)
    password_masked: Mapped[str] = mapped_column(String(8))
    connector_config: Mapped[dict[str, str] | None] = mapped_column(JSON)
    sync_cursor: Mapped[dict[str, JsonValue] | None] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(default=1)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DatasourceSchedule(Base):
    __tablename__ = "ingestion_datasource_schedule"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "datasource_id"],
            ["ingestion_datasource.workspace_id", "ingestion_datasource.id"],
        ),
        Index("ix_ingestion_schedule_due", "next_run_at"),
    )

    datasource_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    workspace_id: Mapped[int]
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    sync_encrypted: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool]
    interval_seconds: Mapped[int]
    version: Mapped[int]
    next_run_at: Mapped[int | None] = mapped_column(BigInteger)
    last_task_id: Mapped[int | None]


class IngestionBatch(Base):
    __tablename__ = "ingestion_batch"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "datasource_id"],
            ["ingestion_datasource.workspace_id", "ingestion_datasource.id"],
        ),
        Index("ix_ingestion_batch_fde_request", "workspace_id", "fde_request_key", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    datasource_id: Mapped[int | None]
    source_system: Mapped[str] = mapped_column(String(120))
    target_table: Mapped[str] = mapped_column(String(128))
    row_count: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(20))
    storage_key: Mapped[str | None] = mapped_column(String(255))
    filename: Mapped[str | None] = mapped_column(String(255))
    sheet_name: Mapped[str | None] = mapped_column(String(31))
    fde_request_key: Mapped[str | None] = mapped_column(String(64))
    sync_encrypted: Mapped[str | None] = mapped_column(Text)
    retry_of_batch_id: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class FdeArchiveAttempt(Base):
    __tablename__ = "ingestion_fde_archive_attempt"
    __table_args__ = (
        Index("ix_ingestion_fde_archive_retry", "workspace_id", "batch_id", "retry_after"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    batch_id: Mapped[int] = mapped_column(ForeignKey("ingestion_batch.id"))
    fde_request_key: Mapped[str] = mapped_column(String(64))
    relative_key: Mapped[str] = mapped_column(String(255))
    retry_after: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reclaim_token: Mapped[str | None] = mapped_column(String(32))
    writer_settled: Mapped[bool] = mapped_column(default=False)
