from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now


class Scope(StrEnum):
    UNSET = "UNSET"
    COMPANY = "COMPANY"
    DEPT = "DEPT"
    USER = "USER"
    COMBINED = "COMBINED"


class Access(StrEnum):
    DENY = "DENY"
    DISCOVER = "DISCOVER"
    READ = "READ"


class Status(StrEnum):
    ACTIVE = "ACTIVE"
    DRAFT = "DRAFT"
    DEPRECATED = "DEPRECATED"
    UNKNOWN = "UNKNOWN"


class UploadState(StrEnum):
    RESERVED = "reserved"
    WRITING = "writing"
    RECLAIMING = "reclaiming"


class Space(Base):
    __tablename__ = "kb_space"
    __table_args__ = (UniqueConstraint("workspace_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    name: Mapped[str] = mapped_column(String(120))


class SpaceMember(Base):
    __tablename__ = "kb_space_member"

    space_id: Mapped[int] = mapped_column(ForeignKey("kb_space.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), primary_key=True, index=True)


class Document(Base):
    __tablename__ = "kb_document"

    id: Mapped[int] = mapped_column(primary_key=True)
    space_id: Mapped[int] = mapped_column(ForeignKey("kb_space.id"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    object_key: Mapped[str] = mapped_column(String(80), unique=True)
    media_type: Mapped[str] = mapped_column(String(128))
    uploaded_by: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    version: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16))
    scope_type: Mapped[str] = mapped_column(String(16))
    allow_download: Mapped[bool]
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_from_status: Mapped[str | None] = mapped_column(String(16))
    superseded_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("kb_document.id", name="fk_kb_document_superseded_by_id")
    )


class UserGrant(Base):
    __tablename__ = "kb_document_acl"

    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), primary_key=True)
    access: Mapped[str] = mapped_column(String(16))


class DepartmentGrant(Base):
    __tablename__ = "kb_document_department"

    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"), primary_key=True)
    dept_id: Mapped[int] = mapped_column(ForeignKey("sys_dept.id"), primary_key=True)
    include_children: Mapped[bool]


class PendingUpload(Base):
    __tablename__ = "kb_pending_upload"
    __table_args__ = (Index("ix_kb_pending_upload_space_time", "space_id", "created_at"),)

    object_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    space_id: Mapped[int] = mapped_column(ForeignKey("kb_space.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    state: Mapped[str] = mapped_column(String(16), default=UploadState.RESERVED)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reclaim_token: Mapped[str | None] = mapped_column(String(32))
    writer_settled: Mapped[bool] = mapped_column(default=True)


class PermissionLog(Base):
    __tablename__ = "kb_permission_log"
    __table_args__ = (Index("ix_kb_permission_log_document_id_id", "document_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    subject_user_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    subject_dept_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_dept.id", name="fk_kb_permission_log_subject_dept_id")
    )
    field: Mapped[str] = mapped_column(String(32))
    old_access: Mapped[str | None] = mapped_column(String(16))
    new_access: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
