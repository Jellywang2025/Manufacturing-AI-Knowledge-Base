from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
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


class ItemStatus(StrEnum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"


class ChecklistItem(Base):
    __tablename__ = "fde_checklist_item"
    __table_args__ = (UniqueConstraint("workspace_id", "id"), {"sqlite_autoincrement": True})

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    stage_code: Mapped[str] = mapped_column(String(24))
    title: Mapped[str] = mapped_column(String(240))
    guide: Mapped[str] = mapped_column(Text)
    tool_path: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(16), default=ItemStatus.PENDING.value)
    completed_by: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sort_order: Mapped[int] = mapped_column(default=0)
    deletion_pending: Mapped[bool] = mapped_column(Boolean, default=False)


class ArchiveNote(Base):
    __tablename__ = "fde_archive_note"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "item_id"],
            ["fde_checklist_item.workspace_id", "fde_checklist_item.id"],
            ondelete="CASCADE",
        ),
        Index("ix_fde_archive_note_workspace_item", "workspace_id", "item_id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    item_id: Mapped[int]
    content: Mapped[str] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ArchiveAttachment(Base):
    __tablename__ = "fde_archive_attachment"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "item_id"],
            ["fde_checklist_item.workspace_id", "fde_checklist_item.id"],
            ondelete="CASCADE",
        ),
        Index("ix_fde_archive_attachment_workspace_item", "workspace_id", "item_id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    item_id: Mapped[int]
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(127))
    size_bytes: Mapped[int]
    object_id: Mapped[str] = mapped_column(String(32), unique=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    deletion_pending: Mapped[bool] = mapped_column(Boolean, default=False)
