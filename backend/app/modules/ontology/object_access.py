from collections.abc import Callable

from fastapi import HTTPException
from sqlalchemy import ColumnElement, and_, false, or_
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    current_web_operation_condition,
    require_fresh_web_authority,
)
from app.modules.ontology.locks import lock_workspace
from app.modules.ontology.object_models import BusinessObject
from app.modules.system.models import DataScope
from app.modules.system.service import lock_organization

OBJECT_READ = "ontology:object:read"
FORM_SUBMIT = "ontology:form:submit"
OBJECT_PERMISSIONS = {
    OBJECT_READ: "查看业务对象、轻表单及补录历史",
    FORM_SUBMIT: "在业务对象数据范围内填写轻表单",
}


def object_scope(context: PermissionContext, permission: str = OBJECT_READ) -> ColumnElement[bool]:
    criteria = [
        BusinessObject.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, permission, all_company=context.data_scope == DataScope.ALL),
    ]
    if context.data_scope != DataScope.ALL:
        own = BusinessObject.owner_user_id == context.user_id if context.include_self else false()
        criteria.append(or_(own, BusinessObject.department_id.in_(context.allowed_dept_ids)))
    return and_(*criteria)


def fresh_write(
    db: Session, context: PermissionContext, permission: str, authorize: Callable[[], PermissionContext],
) -> PermissionContext:
    """按组织写入的锁顺序串行，重新取得角色和数据范围后方可读写对象。"""
    lock_workspace(db, context.selected_workspace())
    lock_organization(db, context.selected_workspace())
    require_fresh_web_authority(db, context, permission)
    return current_permission(authorize, permission)


def current_permission(authorize: Callable[[], PermissionContext], permission: str) -> PermissionContext:
    context = authorize()
    if not context.allows(permission):
        raise HTTPException(403, "当前账号缺少操作权限")
    return context
