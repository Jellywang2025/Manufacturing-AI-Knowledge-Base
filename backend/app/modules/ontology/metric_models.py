from datetime import date, datetime

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    case,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class MetricDefinition(Base):
    __tablename__ = "ontology_metric_spec"
    __table_args__ = (UniqueConstraint("workspace_id", "code", "version"), UniqueConstraint("workspace_id", "id"))

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    code: Mapped[str] = mapped_column(String(64))
    version: Mapped[int]
    definition: Mapped[dict[str, object]] = mapped_column(JSON)
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class MetricCard(Base):
    __tablename__ = "ontology_metric_card"
    __table_args__ = (ForeignKeyConstraint(
        ("workspace_id", "spec_id"), ("ontology_metric_spec.workspace_id", "ontology_metric_spec.id"),
    ),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    spec_id: Mapped[int]
    name: Mapped[str] = mapped_column(String(120))
    active: Mapped[bool]
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    mapping_version_id: Mapped[int | None] = mapped_column(ForeignKey("ontology_mapping_version.id"))
    batch_id: Mapped[int | None] = mapped_column(ForeignKey("ingestion_batch.id"))
    positions: Mapped[list[dict[str, object]]] = mapped_column(JSON)
    created_by: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class MetricVersion(Base):
    __tablename__ = "ontology_metric_version"
    __table_args__ = (UniqueConstraint("card_id", "id"), UniqueConstraint("card_id", "version"))

    id: Mapped[int] = mapped_column(primary_key=True)
    card_id: Mapped[int] = mapped_column(ForeignKey("ontology_metric_card.id"))
    version: Mapped[int]
    candidate: Mapped[str] = mapped_column(String(64))
    previous_candidate: Mapped[str | None] = mapped_column(String(64))
    effective_on: Mapped[date]
    confirmed_by: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    confirmed_by_name: Mapped[str] = mapped_column(String(80))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class MetricSnapshot(Base):
    __tablename__ = "ontology_metric_snapshot"
    __table_args__ = (
        ForeignKeyConstraint(("card_id", "version_id"), ("ontology_metric_version.card_id", "ontology_metric_version.id")),
        UniqueConstraint("card_id", "business_date", "result_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    card_id: Mapped[int]
    version_id: Mapped[int]
    business_date: Mapped[date]
    result_key: Mapped[str] = mapped_column(String(40))
    result: Mapped[dict[str, object]] = mapped_column(JSON)
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


def snapshot_status():
    return case((MetricSnapshot.result_key == "published", "published"), else_="recalculated")
