"""工作台权限、原会话重检与负责核平的财务岗位。"""

from logging import getLogger
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy import case, false, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    active_department_condition,
    active_user_condition,
    require_fde_admin,
    require_web_permission,
)
from app.decision_ports import fresh_actor
from app.modules.system.audit import audit
from app.modules.system.models import (
    DataScope,
    Department,
    Role,
    RoleDepartment,
    RolePermission,
    User,
    UserRole,
)
from app.web_authority import WebAuthority

READ = "external:read"
APPROVE = "external:approve"
BREAKER = "external:breaker"
SUBMIT = "external:submit"
RECONCILE = "external:reconcile"
logger = getLogger(__name__)

Admin = Annotated[PermissionContext, Depends(require_fde_admin)]
Reader = Annotated[PermissionContext, Depends(require_web_permission(READ))]
Submitter = Annotated[PermissionContext, Depends(require_web_permission(SUBMIT))]
Approver = Annotated[PermissionContext, Depends(require_web_permission(APPROVE))]
Breaker = Annotated[PermissionContext, Depends(require_web_permission(BREAKER))]
Reconciler = Annotated[PermissionContext, Depends(require_web_permission(RECONCILE))]


def actor(
    db: Session, context: PermissionContext, permission: str | None = None
) -> PermissionContext:
    if permission is not None:
        fresh_actor(db, context, permission, enterprise_only=True)
    current = WebAuthority.capture(context).recheck(db, lock_binding=True)
    if permission is None and not current.is_fde_admin:
        raise HTTPException(403, "连接器管理需要实施权限")
    if permission is not None and (current.is_fde_admin or not current.allows(permission)):
        raise HTTPException(403, "当前账号无权执行此操作")
    return current


def denied(
    request: Request, db: Session, context: PermissionContext, identifier: int | None = None
) -> None:
    db.rollback()
    try:
        with request.app.state.session_factory.begin() as ledger:
            audit(ledger, context.user_id, context.workspace_id, "external.denied", identifier)
    except SQLAlchemyError as error:
        logger.error("外部动作拒绝审计暂不可用 %s", type(error).__name__)


def compensation_owner(
    db: Session,
    workspace: int,
    department: int | None,
    owner: int | None,
) -> tuple[int, str] | None:
    # 岗位数据范围按同一用户取并集。只在当前可见原单的核平人员中选择。
    ancestors: list[int] = []
    if department is not None:
        source = db.scalar(
            select(Department).where(
                Department.id == department,
                active_department_condition(workspace, Department.id),
            )
        )
        if source is not None:
            ancestors = [int(value) for value in source.ancestors.split(",") if value.isdecimal()]
        else:
            department = None
    assignment = (
        select(RolePermission.role_id)
        .join(Role)
        .join(UserRole)
        .where(
            UserRole.user_id == User.id,
            Role.workspace_id == workspace,
            Role.is_active,
            Role.deleted_at.is_(None),
            RolePermission.permission_code == RECONCILE,
        )
        .correlate(User)
        .exists()
    )
    scope = [
        Role.data_scope == DataScope.ALL,
        (Role.data_scope == DataScope.SELF_ONLY) & (User.id == owner)
        if owner is not None
        else false(),
    ]
    if department is not None:
        custom = (
            select(RoleDepartment.role_id)
            .where(
                RoleDepartment.role_id == Role.id,
                RoleDepartment.dept_id == department,
            )
            .correlate(Role)
            .exists()
        )
        scope.extend(
            [
                (Role.data_scope == DataScope.DEPT_ONLY) & (User.dept_id == department),
                (Role.data_scope == DataScope.DEPT_AND_CHILD)
                & User.dept_id.in_([department, *ancestors]),
                (Role.data_scope == DataScope.CUSTOM_DEPT) & custom,
            ]
        )
    visible = (
        select(Role.id)
        .join(UserRole)
        .where(
            UserRole.user_id == User.id,
            Role.workspace_id == workspace,
            Role.is_active,
            Role.deleted_at.is_(None),
            or_(*scope),
        )
        .correlate(User)
        .exists()
    )
    return (
        db.execute(
            select(
                User.id, func.coalesce(User.display_name, User.username, type_=User.username.type)
            )
            .where(
                User.workspace_id == workspace,
                active_user_condition(),
                ~User.is_fde_admin,
                ~User.must_change_password,
                assignment,
                visible,
            )
            .order_by(case((User.id == owner, 0), else_=1), User.id)
            .limit(1)
        )
        .tuples()
        .first()
    )
