from typing import Annotated, Any

from fastapi import Depends, HTTPException
from sqlalchemy import CTE, ColumnElement, Select, and_, case, false, func, or_, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from app.core.policy import (
    PermissionContext,
    current_web_operation_condition,
    require_web_permission,
)
from app.decision_ports import Risk, fresh_actor
from app.exploration_asset import ExplorationAsset
from app.modules.rule_assets.models import Asset, OrderException
from app.modules.system.models import DataScope, Role, RolePermission, Workspace

READ = "rules:read"
ACTIVATE = "rules:activate"
DECIDE = "harness:decide"
PERMISSIONS = {READ: "查看规则、场景指导书和授权范围内的本单特批", ACTIVATE: "决定企业规则或指导书是否启用"}
SOURCE_PERMISSIONS: dict[Risk, str] = {
    "receivable": "analytics:metric:receivables",
    "commitment": "otc:commitment:read",
}

GUIDE_CATEGORIES: dict[str, str] = {
    "documents": "原文", "receivables": "回款", "delivery": "交付",
    "margin": "毛利", "rules": "规则", "inbox": "待办",
}

Read = Annotated[PermissionContext, Depends(require_web_permission(READ))]
Activate = Annotated[PermissionContext, Depends(require_web_permission(ACTIVATE))]


def deferred_guide() -> ColumnElement[bool]:
    """按同厂模板外键核实探索依据，保留原生指导书及授权历史。"""
    return (Asset.kind == "guide") & select(ExplorationAsset.id).where(
        ExplorationAsset.workspace_id == Asset.workspace_id,
        ExplorationAsset.guide_id == Asset.id, ExplorationAsset.deferred,
    ).correlate(Asset).exists()


def exploration_guide_titles(workspace: int, asset_id: int | None = None) -> CTE:
    # 同厂同模板取最早的真实指导书来源，关联不依赖个人题名，也不放大共享行数。
    source_ids = select(func.min(ExplorationAsset.id)).where(
        ExplorationAsset.workspace_id == workspace,
        ExplorationAsset.kind == "guide",
        ExplorationAsset.guide_id.is_not(None),
    )
    if asset_id is not None:
        source_ids = source_ids.where(ExplorationAsset.guide_id == asset_id)

    # 与新建指导书使用同一套工具类别，只从固定文案中取名。
    tool = ExplorationAsset.path[("route", "tools", 0)].as_string()
    another = ExplorationAsset.path[("route", "tools", 1)].as_string()
    category = case(
        GUIDE_CATEGORIES,
        value=tool,
        else_="经营",
    )
    title = case((another.is_not(None), "综合经营"), else_=category).concat("查证指导书")
    return select(
        ExplorationAsset.workspace_id, ExplorationAsset.guide_id, title.label("title"),
    ).where(ExplorationAsset.id.in_(source_ids.group_by(ExplorationAsset.guide_id))).cte()


def join_exploration_guide_titles[Row: tuple[Any, ...]](
    query: Select[Row], titles: CTE,
) -> Select[Row]:
    return query.outerjoin_from(Asset, titles, and_(
        Asset.kind == "guide", Asset.workspace_id == titles.c.workspace_id, Asset.id == titles.c.guide_id,
    ))


def shared_title(column: InstrumentedAttribute[str], titles: CTE) -> ColumnElement[str]:
    return func.coalesce(titles.c.title, column)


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
        return (*asset_scope(context), ~deferred_guide())
    # 角色凭据没有成员身份。只复核入口已限定的同空间角色及其现行读取权限。
    workspace = context.selected_workspace()
    current_role = (
        select(Role.id).join(RolePermission, RolePermission.role_id == Role.id)
        .where(
            Role.workspace_id == workspace, Role.id.in_(context.role_ids), Role.is_active,
            Role.deleted_at.is_(None), RolePermission.permission_code == READ,
        ).exists()
    )
    return (Asset.workspace_id == workspace, ~deferred_guide(), current_role if context.allows(READ) else false())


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


def lock_asset(
    db: Session, context: PermissionContext, asset_id: int, permission: str,
) -> tuple[Asset, str | None]:
    # 与查证用途变更按同一顺序串行，锁后再读路径和原件版本。
    db.scalar(select(Workspace.id).where(Workspace.id == context.selected_workspace()).with_for_update(key_share=True))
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
    if asset.kind != "guide":
        return asset, None
    titles = exploration_guide_titles(asset.workspace_id, asset.id)
    projection = select(deferred_guide(), titles.c.title).where(Asset.id == asset.id)
    deferred, title = db.execute(join_exploration_guide_titles(projection, titles)).one()
    if deferred:
        raise HTTPException(409, "此指导书仅供历史查阅")
    return asset, title
