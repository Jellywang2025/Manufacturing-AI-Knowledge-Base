from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, ForeignKeyConstraint, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class BusinessObject(Base):
    __tablename__ = "ontology_object"
    __table_args__ = (UniqueConstraint("workspace_id", "code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    code: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    owner_user_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    department_id: Mapped[int | None] = mapped_column(ForeignKey("sys_dept.id"))
    active: Mapped[bool]
    version: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ObjectVersion(Base):
    __tablename__ = "ontology_object_version"
    __table_args__ = (UniqueConstraint("object_id", "version"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    object_id: Mapped[int] = mapped_column(ForeignKey("ontology_object.id"))
    version: Mapped[int]
    definition: Mapped[dict[str, object]] = mapped_column(JSON)
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class FormEntry(Base):
    __tablename__ = "ontology_form_entry"
    __table_args__ = (ForeignKeyConstraint(
        ("object_id", "object_version"), ("ontology_object_version.object_id", "ontology_object_version.version"),
    ),)

    id: Mapped[int] = mapped_column(primary_key=True)
    object_id: Mapped[int]
    object_version: Mapped[int]
    values: Mapped[dict[str, str | None]] = mapped_column(JSON)
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
