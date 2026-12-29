from datetime import date, datetime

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
from app.modules.ontology.ruling_schemas import SnapshotMode
from app.modules.system.models import utc_now
from otc_domain_pack.delivery import Method


class RulingCard(Base):
    __tablename__ = "ontology_ruling_card"
    __table_args__ = (UniqueConstraint("workspace_id", "request_fingerprint"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    owner_name: Mapped[str] = mapped_column(String(80))
    mapping_version_id: Mapped[int] = mapped_column(ForeignKey("ontology_mapping_version.id"))
    batch_id: Mapped[int] = mapped_column(ForeignKey("ingestion_batch.id"))
    name: Mapped[str] = mapped_column(String(120))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    provenance: Mapped[dict[str, object]] = mapped_column(JSON)
    comparison: Mapped[list[dict[str, object]]] = mapped_column(JSON)


class RulingVersion(Base):
    __tablename__ = "ontology_ruling_version"
    __table_args__ = (
        UniqueConstraint("card_id", "id"),
        UniqueConstraint("card_id", "version"),
        UniqueConstraint("card_id", "effective_on"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    card_id: Mapped[int] = mapped_column(ForeignKey("ontology_ruling_card.id"))
    version: Mapped[int]
    method: Mapped[Method] = mapped_column(String(24))
    definition: Mapped[str] = mapped_column(String(120))
    # 与确认记录同写，历史调整后仍保留操作者当时看到的旧定义。
    old_definition: Mapped[str | None] = mapped_column(String(120))
    effective_on: Mapped[date]
    confirmed_by: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    confirmed_by_name: Mapped[str] = mapped_column(String(80))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RulingSnapshot(Base):
    __tablename__ = "ontology_ruling_snapshot"
    __table_args__ = (
        ForeignKeyConstraint(
            ("card_id", "version_id"),
            ("ontology_ruling_version.card_id", "ontology_ruling_version.id"),
        ),
        UniqueConstraint("card_id", "business_date", "result_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    card_id: Mapped[int]
    version_id: Mapped[int]
    business_date: Mapped[date]
    mode: Mapped[SnapshotMode] = mapped_column(String(16))
    result_key: Mapped[str] = mapped_column(String(32))
    method: Mapped[Method] = mapped_column(String(24))
    definition: Mapped[str] = mapped_column(String(120))
    value: Mapped[str] = mapped_column(Text)
