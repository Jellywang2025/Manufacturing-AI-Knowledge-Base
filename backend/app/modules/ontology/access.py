from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, require_current_web_session, require_web_permission
from app.modules.ontology.identity import workspace_members
from app.modules.system.audit import audit
from app.modules.system.models import DataScope, User

MAPPING_READ = "ontology:mapping:read"
MAPPING_ACTIVATE = "ontology:mapping:activate"
MAPPING_PERMISSIONS = {
    MAPPING_READ: "查看对象与表映射及校验落仓数据",
    MAPPING_ACTIVATE: "保存并生效对象与表映射",
}


def require_mapping_workspace(context: PermissionContext) -> PermissionContext:
    # 配置包含全厂数据结构，校验会读取原始台账。原始层没有部门归属，限全公司数据权限。
    if context.data_scope != DataScope.ALL:
        raise HTTPException(403, "对象与表映射需要全公司数据权限")
    context.selected_workspace()
    return context



RULING_READ = "ontology:ruling:read"
RULING_CREATE = "ontology:ruling:create"
RULING_CONFIRM = "ontology:ruling:confirm"
RULING_PERMISSIONS = {
    RULING_READ: "查看指标口径裁决及历史结果",
    RULING_CREATE: "创建口径裁决卡及生成历史结果",
    RULING_CONFIRM: "确认指标计算方法和生效日期",
}

require_mapping_permission = require_web_permission(MAPPING_READ)
MappingReadPermission = Annotated[PermissionContext, Depends(require_mapping_permission)]


def require_mapping_read(context: MappingReadPermission) -> PermissionContext:
    return require_mapping_workspace(context)


MappingRead = Annotated[PermissionContext, Depends(require_mapping_read)]


def ensure_current_access(
    db: Session,
    context: PermissionContext,
    permission: str,
    *,
    lock_actor: bool = False,
    authorize: Callable[[], PermissionContext] | None = None,
) -> User:
    if lock_actor:
        actor = (
            db.get(User, context.user_id, populate_existing=True, with_for_update={"read": True})
            if context.user_id is not None else None
        )
        require_current_web_session(context, actor, lock_binding=True)
    if authorize is not None:
        context = authorize()
    # 锁等待结束后再用新语句读取权限与范围，避免沿用等待之前的语句快照。
    query = (
        select(User).where(User.is_fde_admin.is_(True))
        if context.is_fde_admin
        else workspace_members(context.selected_workspace(), *dict.fromkeys((RULING_READ, permission)))
    )
    query = query.where(
        User.id == context.user_id, User.must_change_password.is_(False)
    ).execution_options(populate_existing=True)
    user = db.scalar(query)
    if user is None:
        raise HTTPException(403, "当前账号缺少操作权限")
    require_current_web_session(context, user)
    return user


def refuse_closed_confirmation(
    db: Session, context: PermissionContext, action: str, card_id: int, version: int,
) -> None:
    audit(db, context.user_id, context.selected_workspace(), action, card_id,
          after={"reason": "already_confirmed", "version": version})
    db.commit()
    raise HTTPException(409, "该待办已有确认版本，请在正式台账查看")
