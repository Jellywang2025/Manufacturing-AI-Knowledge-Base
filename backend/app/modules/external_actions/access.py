"""工作台权限、原会话重检与负责核平的财务岗位。"""

from collections.abc import Callable, Iterator
from logging import getLogger
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from sqlalchemy import case, event, false, func, or_, select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.policy import (
    PermissionContext,
    active_department_condition,
    active_user_condition,
    get_permission_context,
    get_web_context,
    require_fde_admin,
    require_fresh_web_authority,
    require_web_permission,
)
from app.infra.db import Database, db_session
from app.infra.worker_queue import limit_lock_wait, lock_timed_out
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
from app.web_authority import Bearer, WebAuthority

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


def open_snapshot(db: Session) -> None:
    # 必须先于 WebContext，在同一个 get_db 连接上固定授权、原单、步骤和回执。
    if db.get_bind().dialect.name == "postgresql":
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})


def ledger_snapshot(db: Database) -> Iterator[Session]:
    open_snapshot(db)
    connection = db.connection()
    db.info["ledger_sql"] = 0

    def count(*_args: object) -> None:
        db.info["ledger_sql"] += 1

    event.listen(connection, "before_cursor_execute", count)
    try:
        yield db
    finally:
        event.remove(connection, "before_cursor_execute", count)
        db.info.pop("ledger_sql", None)


LedgerSnapshot = Annotated[Session, Depends(ledger_snapshot)]


def actor(
    db: Session, context: PermissionContext, permission: str | None = None
) -> PermissionContext:
    require_fresh_web_authority(db, context, permission)
    current = WebAuthority.capture(context).recheck(db, lock_binding=True)
    if permission is None and not current.is_fde_admin:
        raise HTTPException(403, "连接器管理需要实施权限")
    if permission is not None and (current.is_fde_admin or not current.allows(permission)):
        raise HTTPException(403, "当前账号无权执行此操作")
    return current


async def threaded_db[T](request: Request, work: Callable[[Session], T]) -> T:
    """每个本地阶段独占短会话，数据库操作离开 HTTP 事件循环。"""
    async with db_session(request) as db:
        return await run_in_threadpool(work, db)


def short_fence(app: FastAPI, check: Callable[[Session], None]) -> None:
    """HTTP 前的最后一次重检须能结束锁等待，不让授权线程拖过外部预算。"""
    try:
        with app.state.session_factory.begin() as db:
            limit_lock_wait(db)
            check(db)
    except OperationalError as error:
        if not lock_timed_out(error):
            raise
        raise HTTPException(409, "业务记录暂被占用，当前请求未向目标发出") from None


async def async_web(request: Request, credentials: Bearer) -> PermissionContext:
    return await threaded_db(
        request, lambda db: get_web_context(get_permission_context(request, db, credentials))
    )


AsyncWeb = Annotated[PermissionContext, Depends(async_web)]


def denied(
    request: Request, db: Session, context: PermissionContext, identifier: int | None = None,
    *, ledger_unavailable: bool = False,
) -> None:
    db.rollback()
    try:
        with request.app.state.session_factory.begin() as ledger:
            limit_lock_wait(ledger)
            action = "external.ledger.unavailable" if ledger_unavailable else "external.denied"
            audit(ledger, context.user_id, context.workspace_id, action, None if ledger_unavailable else identifier)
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
