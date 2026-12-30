from typing import Annotated

from fastapi import Depends, HTTPException
from sqlalchemy import ColumnElement, false, or_, select
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    current_web_operation_condition,
    require_web_permission,
)
from app.decision_ports import Risk, fresh_actor
from app.modules.rule_assets.models import Asset, OrderException
from app.modules.system.models import DataScope, Role, RolePermission

READ = "rules:read"
ACTIVATE = "rules:activate"
DECIDE = "harness:decide"
PERMISSIONS = {READ: "查看规则、场景指导书和授权范围内的本单特批", ACTIVATE: "决定企业规则或指导书是否启用"}
SOURCE_PERMISSIONS: dict[Risk, str] = {
    "receivable": "analytics:metric:receivables",
    "commitment": "otc:commitment:read",
}

Read = Annotated[PermissionContext, Depends(require_web_permission(READ))]
Activate = Annotated[PermissionContext, Depends(require_web_permission(ACTIVATE))]


def can_decide(context: PermissionContext) -> bool:
    return not context.is_fde_admin and context.allows(ACTIVATE) and context.data_scope == DataScope.ALL


def can_review(context: PermissionContext) -> bool:
    return context.is_fde_admin or can_decide(context)


def require_decider(context: PermissionContext) -> None:
    if not can_decide(context):
        raise HTTPException(403, "此操作需要企业规则决策权限")


def require_author(context: PermissionContext) -> None:
    if not context.is_fde_admin:
        raise HTTPException(403, "此操作仅向 FDE 开放")


def asset_scope(context: PermissionContext, permission: str = READ) -> tuple[ColumnElement[bool], ...]:
    return (
        Asset.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, permission),
    )


def guide_scope(context: PermissionContext) -> tuple[ColumnElement[bool], ...]:
    if context.credential_type != "mcp" or context.user_id is not None:
        return asset_scope(context)
    # 角色凭据没有成员身份。只复核入口已限定的同空间角色及其现行读取权限。
    workspace = context.selected_workspace()
    current_role = (
        select(Role.id).join(RolePermission, RolePermission.role_id == Role.id)
        .where(
            Role.workspace_id == workspace, Role.id.in_(context.role_ids), Role.is_active,
            Role.deleted_at.is_(None), RolePermission.permission_code == READ,
        ).exists()
    )
    return (Asset.workspace_id == workspace, current_role if context.allows(READ) else false())


def draft_scope(context: PermissionContext) -> ColumnElement[bool]:
    return current_web_operation_condition(context, ACTIVATE, all_company=True)


def exception_scope(context: PermissionContext) -> tuple[ColumnElement[bool], ...]:
    # 特批台账含原单标识和处置理由。仅向拥有该实例的全公司原单权限者开放。
    workspace = context.selected_workspace()
    if context.data_scope != DataScope.ALL:
        return (false(),)
    return (
        OrderException.workspace_id == workspace,
        current_web_operation_condition(context, READ, all_company=True),
        or_(*[
            (OrderException.risk == risk) & current_web_operation_condition(context, permission, all_company=True)
            for risk, permission in SOURCE_PERMISSIONS.items()
        ]),
    )


def lock_asset(db: Session, context: PermissionContext, asset_id: int, permission: str) -> Asset:
    asset = db.scalar(
        select(Asset).where(Asset.workspace_id == context.selected_workspace(), Asset.id == asset_id)
        .with_for_update().execution_options(populate_existing=True),
    )
    if asset is None:
        raise HTTPException(404, "未找到规则或指导书")
    current = fresh_actor(db, context, permission, enterprise_only=permission == ACTIVATE)
    if permission == ACTIVATE:
        require_decider(current)
    else:
        require_author(current)
    return asset
