from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from app.infra.db import Base
from app.modules.system.models import utc_now


class Vector(UserDefinedType[str]):
    cache_ok = True

    def get_col_spec(self, **_kwargs: Any) -> str:
        return "vector"


class Embedding(Base):
    __tablename__ = "kb_qa_embedding"

    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    dimensions: Mapped[int]
    vector: Mapped[str] = mapped_column(Vector().with_variant(Text(), "sqlite"))


class Question(Base):
    __tablename__ = "kb_qa_question"
    __table_args__ = (Index("ix_kb_qa_history", "space_id", "asked_by", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    space_id: Mapped[int] = mapped_column(ForeignKey("kb_space.id"))
    asked_by: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Citation(Base):
    __tablename__ = "kb_qa_citation"
    __table_args__ = (Index("ix_kb_qa_citation_question", "question_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    question_id: Mapped[int] = mapped_column(ForeignKey("kb_qa_question.id"))
    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"))
    evidence_id: Mapped[int | None] = mapped_column(ForeignKey("kb_formal_evidence.id"))
    page_no: Mapped[int]
    bbox: Mapped[list[float]] = mapped_column(JSON)
    excerpt: Mapped[str] = mapped_column(Text)


class ContractLink(Base):
    __tablename__ = "kb_contract_link"

    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"), primary_key=True)
    record_id: Mapped[str] = mapped_column(String(720))


class AttachmentTransfer(Base):
    __tablename__ = "kb_attachment_transfer"

    # 保留内部转存回执。过程附件删除后，独立的企业原件继续受自身授权管理。
    attachment_id: Mapped[int] = mapped_column(primary_key=True)
    space_id: Mapped[int] = mapped_column(ForeignKey("kb_space.id"), primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"), unique=True)
    settings_digest: Mapped[str] = mapped_column(String(64))
