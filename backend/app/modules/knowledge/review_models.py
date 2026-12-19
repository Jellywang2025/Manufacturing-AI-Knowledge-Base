from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class RecognitionJob(Base):
    __tablename__ = "kb_recognition_job"
    __table_args__ = (Index("ix_kb_recognition_queue", "status", "document_id"),)

    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"), primary_key=True)
    worker_task_id: Mapped[int | None]
    status: Mapped[str] = mapped_column(String(16), default="QUEUED")
    force_ocr: Mapped[bool] = mapped_column(default=False)
    pages: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(String(240))
    progress_attempt: Mapped[int] = mapped_column(default=0, server_default="0")
    current_page: Mapped[int] = mapped_column(default=0, server_default="0")
    total_pages: Mapped[int] = mapped_column(default=0, server_default="0")
    critical_pending: Mapped[int] = mapped_column(default=0, server_default="0")
    noncritical_released: Mapped[int] = mapped_column(default=0, server_default="0")


class ReviewFact(Base):
    __tablename__ = "kb_review_fact"
    __table_args__ = (UniqueConstraint("document_id", "field"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"))
    field: Mapped[str] = mapped_column(String(120))
    data: Mapped[dict[str, Any]] = mapped_column(JSON)
    revision: Mapped[int] = mapped_column(default=1)
    manual: Mapped[bool] = mapped_column(default=False)
    active: Mapped[bool] = mapped_column(default=True)
    current_evidence_id: Mapped[int | None] = mapped_column(ForeignKey("kb_formal_evidence.id"))


class FormalEvidence(Base):
    __tablename__ = "kb_formal_evidence"
    __table_args__ = (Index("ix_kb_formal_evidence_document_field", "document_id", "field"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"))
    field: Mapped[str] = mapped_column(String(120))
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class CalibrationLog(Base):
    __tablename__ = "kb_calibration_log"
    __table_args__ = (Index("ix_kb_calibration_log_document_id", "document_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"))
    operation_id: Mapped[str] = mapped_column(String(36))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    field: Mapped[str] = mapped_column(String(120))
    data: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
