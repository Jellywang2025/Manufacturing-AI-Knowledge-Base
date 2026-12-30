from datetime import datetime

from pydantic import JsonValue
from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class Transfer(Base):
    __tablename__ = "transfer_pack_record"
    __table_args__ = (
        Index("ix_transfer_pack_history", "workspace_id", "created_at", "id"),
        Index("ix_transfer_pack_status", "workspace_id", "status", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    kind: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(16))
    version: Mapped[int]
    package: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    section_codes: Mapped[list[str]] = mapped_column(JSON)
    baseline: Mapped[str | None] = mapped_column(String(64))
    changes: Mapped[list[dict[str, JsonValue]]] = mapped_column(JSON)
    conflicts: Mapped[list[dict[str, JsonValue]]] = mapped_column(JSON)
    diff: Mapped[list[dict[str, JsonValue]]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ConnectorTemplate(Base):
    __tablename__ = "transfer_connector_template"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    code: Mapped[str] = mapped_column(String(120), primary_key=True)
    definition: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    bound_code: Mapped[str | None] = mapped_column(String(120))


class PortableKey(Base):
    __tablename__ = "transfer_portable_key"
    __table_args__ = (UniqueConstraint("workspace_id", "kind", "code"),)

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    native_id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(80))


class PortableAlias(Base):
    __tablename__ = "transfer_portable_alias"
    __table_args__ = (UniqueConstraint("workspace_id", "kind", "code"),)

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    local_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    code: Mapped[str] = mapped_column(String(80))


class LocalReview(Base):
    __tablename__ = "transfer_local_review"
    __table_args__ = (UniqueConstraint("workspace_id", "section", "bound_id"),)

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    section: Mapped[str] = mapped_column(String(16), primary_key=True)
    code: Mapped[str] = mapped_column(String(80), primary_key=True)
    definition: Mapped[dict[str, JsonValue]] = mapped_column(JSON)
    bound_id: Mapped[int | None]
    bound_witness: Mapped[str | None] = mapped_column(String(64))
    binding: Mapped[dict[str, JsonValue] | None] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(default=1)
