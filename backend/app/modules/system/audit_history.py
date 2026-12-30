from typing import Literal

from fastapi import HTTPException
from sqlalchemy import Select, select

from app.core.policy import (
    PermissionContext,
    active_user_condition,
    current_web_credential_condition,
)
from app.modules.system.models import AuditLog, Role, RolePermission, User, UserRole

AUDIT_ORDER = (AuditLog.created_at.desc(), AuditLog.id.desc())
type HistoryTimeSort = Literal["created_at:asc", "created_at:desc"]


def visible_audit(
    context: PermissionContext, scope: Literal["workspace", "platform"] = "workspace",
) -> Select[tuple[AuditLog]]:
    if scope == "platform":
        if not context.is_fde_admin:
            raise HTTPException(403, "平台审计仅向 FDE 超管开放")
        query = select(AuditLog).where(AuditLog.workspace_id.is_(None))
    else:
        query = select(AuditLog).where(AuditLog.workspace_id == context.selected_workspace())
    current = select(User.id).where(
        User.id == context.user_id,
        User.auth_version == context.web_auth_version,
        User.is_fde_admin.is_(context.is_fde_admin),
        active_user_condition(),
    )
    if not context.is_fde_admin:
        granted = (
            select(UserRole.user_id)
            .join(Role, Role.id == UserRole.role_id)
            .join(RolePermission, RolePermission.role_id == Role.id)
            .where(
                UserRole.user_id == User.id,
                Role.id.in_(context.role_ids),
                Role.workspace_id == context.workspace_id,
                Role.is_active,
                Role.deleted_at.is_(None),
                RolePermission.permission_code == "system:audit:read",
            )
            .exists()
        )
        current = current.where(User.workspace_id == context.workspace_id, granted)
        query = query.where(
            ~AuditLog.action.startswith("mcp.fde."),
            ~AuditLog.action.startswith("fde."),
            AuditLog.fde_mcp_token_id.is_(None),
        )
    return query.where(current.exists(), current_web_credential_condition(context))
