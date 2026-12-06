from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base


def utc_now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    # SQLite 返回无时区时间，写入端始终使用 UTC。
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class DataScope(StrEnum):
    ALL = "ALL"
    CUSTOM_DEPT = "CUSTOM_DEPT"
    DEPT_AND_CHILD = "DEPT_AND_CHILD"
    DEPT_ONLY = "DEPT_ONLY"
    SELF_ONLY = "SELF_ONLY"


class Workspace(Base):
    __tablename__ = "sys_workspace"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(80), unique=True)
    name: Mapped[str] = mapped_column(String(120))


class Department(Base):
    __tablename__ = "sys_dept"

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("sys_dept.id"))
    ancestors: Mapped[str] = mapped_column(Text)


class User(Base):
    __tablename__ = "sys_user"

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int | None] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    dept_id: Mapped[int | None] = mapped_column(ForeignKey("sys_dept.id"))
    username: Mapped[str] = mapped_column(String(80), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_fde_admin: Mapped[bool] = mapped_column(default=False)
    must_change_password: Mapped[bool] = mapped_column(default=False)
    auth_version: Mapped[int] = mapped_column(default=0)


class Role(Base):
    __tablename__ = "sys_role"
    __table_args__ = (UniqueConstraint("workspace_id", "code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    code: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(120))
    data_scope: Mapped[str] = mapped_column(String(24))


class RoleDepartment(Base):
    __tablename__ = "sys_role_dept"

    role_id: Mapped[int] = mapped_column(ForeignKey("sys_role.id"), primary_key=True)
    dept_id: Mapped[int] = mapped_column(ForeignKey("sys_dept.id"), primary_key=True)


class Permission(Base):
    __tablename__ = "sys_permission"

    code: Mapped[str] = mapped_column(String(120), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))


class RolePermission(Base):
    __tablename__ = "sys_role_permission"

    role_id: Mapped[int] = mapped_column(ForeignKey("sys_role.id"), primary_key=True)
    permission_code: Mapped[str] = mapped_column(
        ForeignKey("sys_permission.code"), primary_key=True
    )


class UserRole(Base):
    __tablename__ = "sys_user_role"

    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), primary_key=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("sys_role.id"), primary_key=True)


class DictType(Base):
    __tablename__ = "sys_dict_type"
    __table_args__ = (UniqueConstraint("workspace_id", "code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    code: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(120))


class DictData(Base):
    __tablename__ = "sys_dict_data"
    __table_args__ = (UniqueConstraint("dict_type_id", "value"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    dict_type_id: Mapped[int] = mapped_column(ForeignKey("sys_dict_type.id"))
    label: Mapped[str] = mapped_column(String(120))
    value: Mapped[str] = mapped_column(String(120))
    sort_order: Mapped[int] = mapped_column(default=0)


class SystemConfig(Base):
    __tablename__ = "sys_config"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    encrypted_value: Mapped[str] = mapped_column(Text)


class McpToken(Base):
    __tablename__ = "sys_mcp_token"

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    bound_user_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    bound_role_id: Mapped[int | None] = mapped_column(ForeignKey("sys_role.id"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    token_mask: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditLog(Base):
    __tablename__ = "sys_audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int | None] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("sys_user.id"))
    mcp_token_id: Mapped[int | None] = mapped_column(ForeignKey("sys_mcp_token.id"))
    fde_mcp_token_id: Mapped[int | None] = mapped_column(ForeignKey("mcp_fde_token.id"))
    action: Mapped[str] = mapped_column(String(80))
    resource_id: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
