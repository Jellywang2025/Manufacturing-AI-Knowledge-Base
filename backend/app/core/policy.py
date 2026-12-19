from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import Select, String, and_, cast, literal, or_, select, true
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import ColumnElement, SQLCoreOperations

from app.core.security import TOKEN_PREFIX, SessionTokens, WebSession, hash_mcp_token
from app.infra.db import Database
from app.modules.system.models import (
    AuditLog,
    DataScope,
    Department,
    McpToken,
    Role,
    RoleDepartment,
    RolePermission,
    User,
    UserRole,
    WebSessionRevocation,
    Workspace,
    as_utc,
    utc_now,
)

bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class PermissionContext:
    workspace_id: int | None
    user_id: int | None
    is_fde_admin: bool
    role_ids: tuple[int, ...]
    dept_id: int | None
    dept_descendants: frozenset[int]
    data_scope: DataScope
    permissions: frozenset[str]
    allowed_dept_ids: frozenset[int]
    include_self: bool
    credential_type: Literal["web", "mcp", "fde_mcp"]
    role_names: tuple[str, ...] = ()
    web_auth_version: int | None = field(default=None, repr=False, compare=False)
    web_session_id: str | None = field(default=None, repr=False, compare=False)

    def allows(self, permission: str) -> bool:
        return self.is_fde_admin or permission in self.permissions

    def selected_workspace(self) -> int:
        if self.workspace_id is None:
            raise HTTPException(400, "请先选择企业工作空间")
        return self.workspace_id


def descendants(db: Session, workspace_id: int, dept_id: int) -> Sequence[Department]:
    return db.scalars(
        select(Department)
        .where(
            Department.workspace_id == workspace_id,
            (
                Department.ancestors.like(f"%,{dept_id},%")
                | Department.ancestors.like(f"%,{dept_id}")
            ),
        )
        .order_by(Department.id)
    ).all()


def active_department(db: Session, workspace_id: int, dept_id: int) -> bool:
    department = db.scalar(
        select(Department)
        .where(Department.id == dept_id, Department.workspace_id == workspace_id)
        .execution_options(populate_existing=True)
    )
    if not department or not department.is_active or department.deleted_at is not None:
        return False
    ancestors = [int(item) for item in department.ancestors.split(",") if item != "0"]
    if not ancestors:
        return True
    active = db.scalars(
        select(Department.id).where(
            Department.workspace_id == workspace_id,
            Department.id.in_(ancestors),
            Department.is_active,
            Department.deleted_at.is_(None),
        )
    ).all()
    return set(active) == set(ancestors)


def active_user(db: Session, user: User) -> bool:
    return (
        user.is_active
        and user.deleted_at is None
        and (
            user.dept_id is None
            or (
                user.workspace_id is not None
                and active_department(db, user.workspace_id, user.dept_id)
            )
        )
    )


def active_department_condition(
    workspace: int | None | SQLCoreOperations[int | None],
    department_id: int | None | SQLCoreOperations[int | None],
) -> ColumnElement[bool]:
    department = aliased(Department)
    ancestor = aliased(Department)
    inactive_ancestor = (
        select(ancestor.id)
        .where(
            ancestor.workspace_id == department.workspace_id,
            (literal(",") + department.ancestors + literal(",")).like(
                literal("%,") + cast(ancestor.id, String) + literal(",%")
            ),
            or_(~ancestor.is_active, ancestor.deleted_at.is_not(None)),
        )
        .correlate(department)
        .exists()
    )
    return (
        select(department.id)
        .where(
            department.workspace_id == workspace,
            department.id == department_id,
            department.is_active,
            department.deleted_at.is_(None),
            ~inactive_ancestor,
        )
        .correlate_except(department)
        .exists()
    )


def active_user_condition() -> ColumnElement[bool]:
    return and_(
        User.is_active,
        User.deleted_at.is_(None),
        ~User.must_change_password,
        or_(User.dept_id.is_(None), active_department_condition(User.workspace_id, User.dept_id)),
    )


def workspace_target(request: Request) -> int | None:
    values = [
        *request.headers.getlist("X-Workspace-Id"),
        *request.query_params.getlist("workspace_id"),
    ]
    if not values:
        return None
    if any(not item.isascii() or not item.isdecimal() or len(item) > 10 for item in values):
        raise HTTPException(403, "无权访问所选工作空间")
    selected = int(values[0])
    if not 0 < selected <= 2_147_483_647 or any(int(item) != selected for item in values):
        raise HTTPException(403, "无权访问所选工作空间")
    return selected


def _unauthorized() -> HTTPException:
    return HTTPException(401, "登录凭证无效或已过期", headers={"WWW-Authenticate": "Bearer"})


def current_web_credential_condition(context: PermissionContext) -> ColumnElement[bool]:
    if context.credential_type != "web" or context.web_session_id is None:
        return true()
    return ~select(WebSessionRevocation.identifier).where(
        WebSessionRevocation.identifier == context.web_session_id,
    ).exists()


def _web_user(db: Session, request: Request, token: str) -> tuple[User, WebSession]:
    session_tokens: SessionTokens = request.app.state.session_tokens
    try:
        session = session_tokens.session(token)
    except ValueError:
        raise _unauthorized() from None
    user = db.get(User, session.user_id, populate_existing=True)
    if (
        user is None or user.auth_version != session.version or not active_user(db, user)
        or db.get(WebSessionRevocation, session.identifier) is not None
    ):
        raise _unauthorized()
    return user, session


def get_web_user(
    request: Request,
    db: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> User:
    if credentials is None or len(credentials.credentials) > 4096:
        raise _unauthorized()
    return _web_user(db, request, credentials.credentials)[0]


def _build_context(
    db: Session,
    workspace_id: int | None,
    user: User | None,
    token: McpToken | None,
    *,
    web_auth_version: int | None = None,
    web_session_id: str | None = None,
) -> PermissionContext:
    admin = bool(user and user.is_fde_admin and token is None)
    user_id = user.id if user else None
    dept_id = user.dept_id if user else None
    child_ids = (
        frozenset(
            dept.id
            for dept in descendants(db, workspace_id, dept_id)
            if active_department(db, workspace_id, dept.id)
        )
        if workspace_id is not None and dept_id is not None
        else frozenset()
    )

    roles: Sequence[Role] = ()
    if not admin:
        query = (
            select(Role)
            .where(Role.workspace_id == workspace_id, Role.is_active, Role.deleted_at.is_(None))
            .order_by(Role.id)
        )
        if token and token.bound_role_id is not None:
            roles = db.scalars(query.where(Role.id == token.bound_role_id)).all()
            if not roles:
                raise _unauthorized()
        elif user_id is not None:
            roles = db.scalars(
                query.join(UserRole, UserRole.role_id == Role.id).where(UserRole.user_id == user_id)
            ).all()
    role_ids = tuple(role.id for role in roles)
    permissions = (
        frozenset(
            db.scalars(
                select(RolePermission.permission_code).where(RolePermission.role_id.in_(role_ids))
            )
        )
        if roles
        else frozenset()
    )
    scopes = {DataScope(role.data_scope) for role in roles} or {DataScope.SELF_ONLY}
    if admin:
        scopes = {DataScope.ALL}
    effective_scope = next(scope for scope in DataScope if scope in scopes)

    # 多角色按授权范围取并集，后续查数须使用 allowed_dept_ids 和 include_self。
    allowed_dept_ids: set[int] = set()
    if DataScope.CUSTOM_DEPT in scopes:
        custom_role_ids = [role.id for role in roles if role.data_scope == DataScope.CUSTOM_DEPT]
        allowed_dept_ids.update(
            db.scalars(
                select(Department.id)
                .join(RoleDepartment, RoleDepartment.dept_id == Department.id)
                .where(
                    Department.workspace_id == workspace_id,
                    Department.is_active,
                    Department.deleted_at.is_(None),
                    RoleDepartment.role_id.in_(custom_role_ids),
                )
            )
        )
    if dept_id is not None and scopes & {DataScope.DEPT_ONLY, DataScope.DEPT_AND_CHILD}:
        allowed_dept_ids.add(dept_id)
    if DataScope.DEPT_AND_CHILD in scopes:
        allowed_dept_ids.update(child_ids)

    if workspace_id is not None:
        allowed_dept_ids = {
            dept for dept in allowed_dept_ids if active_department(db, workspace_id, dept)
        }
    return PermissionContext(
        workspace_id,
        user_id,
        admin,
        role_ids,
        dept_id,
        child_ids,
        effective_scope,
        permissions,
        frozenset(allowed_dept_ids),
        user_id is not None and DataScope.SELF_ONLY in scopes,
        "mcp" if token else "web",
        role_names=tuple(role.name for role in roles),
        web_auth_version=web_auth_version,
        web_session_id=web_session_id,
    )


def get_permission_context(
    request: Request,
    db: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> PermissionContext:
    if credentials is None or len(credentials.credentials) > 4096:
        raise _unauthorized()
    credential = credentials.credentials
    target = workspace_target(request)
    if credential.startswith(TOKEN_PREFIX):
        token = db.scalar(
            select(McpToken)
            .where(McpToken.token_hash == hash_mcp_token(credential))
            .execution_options(populate_existing=True)
        )
        if token is None or token.revoked_at is not None or as_utc(token.expires_at) <= utc_now():
            raise _unauthorized()
        if target is not None and target != token.workspace_id:
            raise HTTPException(403, "无权访问所选工作空间")
        user = (
            db.get(User, token.bound_user_id, populate_existing=True)
            if token.bound_user_id is not None
            else None
        )
        if token.bound_user_id is not None and (
            user is None
            or not active_user(db, user)
            or user.is_fde_admin
            or user.must_change_password
            or user.workspace_id != token.workspace_id
        ):
            raise _unauthorized()
        context = _build_context(db, token.workspace_id, user, token)
        db.add(
            AuditLog(
                workspace_id=token.workspace_id,
                user_id=context.user_id,
                mcp_token_id=token.id,
                action="mcp.authenticate",
            )
        )
        db.commit()
        return context

    user, session = _web_user(db, request, credential)
    if user.must_change_password:
        raise HTTPException(403, "请先修改初始密码")
    if user.is_fde_admin:
        if target is not None and db.get(Workspace, target) is None:
            raise HTTPException(404, "工作空间不存在")
        return _build_context(
            db, target, user, None, web_auth_version=session.version, web_session_id=session.identifier
        )
    if user.workspace_id is None or (target is not None and target != user.workspace_id):
        raise HTTPException(403, "无权访问所选工作空间")
    return _build_context(
        db, user.workspace_id, user, None,
        web_auth_version=session.version, web_session_id=session.identifier,
    )


def fde_mcp_context(db: Session, workspace_id: int, user: User) -> PermissionContext:
    # 治理凭据的专用入口先复核绑定人的超管状态，再使用同一上下文构建规则。
    return replace(
        _build_context(db, workspace_id, user, None, web_auth_version=user.auth_version),
        credential_type="fde_mcp",
    )


def background_web_context(
    db: Session, workspace_id: int, user_id: int, *, auth_version: int | None = None,
) -> PermissionContext:
    """从服务端登记的操作者重建当前权限，短期请求还必须匹配原会话版本。"""
    user = db.get(User, user_id, populate_existing=True)
    if (
        user is None or not active_user(db, user) or user.must_change_password
        or (auth_version is not None and user.auth_version != auth_version)
    ):
        raise _unauthorized()
    if (not user.is_fde_admin and user.workspace_id != workspace_id
            or db.get(Workspace, workspace_id) is None):
        raise HTTPException(403, "无权访问所选工作空间")
    return _build_context(db, workspace_id, user, None, web_auth_version=user.auth_version)


def require_current_web_session(context: PermissionContext, user: User | None) -> None:
    if context.credential_type == "web" and (
        user is None
        or not user.is_active
        or user.deleted_at is not None
        or context.web_auth_version is None
        or user.auth_version != context.web_auth_version
    ):
        raise _unauthorized()
    if context.credential_type == "web" and user is not None and context.web_session_id is not None:
        db = Session.object_session(user)
        if db is not None and db.get(WebSessionRevocation, context.web_session_id) is not None:
            raise _unauthorized()


def require_fresh_web_authority(
    db: Session,
    context: PermissionContext,
    permission: str | None = None,
    *,
    related_users: Select[tuple[int]] | None = None,
) -> User:
    if context.credential_type != "web":
        raise HTTPException(403, "此操作需要使用工作台账号登录")
    parties = User.id == context.user_id
    if related_users is not None:
        parties = or_(parties, User.id.in_(related_users))
    locked = db.scalars(
        select(User)
        .where(parties)
        .order_by(User.id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    ).all()
    user = next((account for account in locked if account.id == context.user_id), None)
    require_current_web_session(context, user)
    if user is None or user.must_change_password or not active_user(db, user):
        raise _unauthorized()
    if context.is_fde_admin and user.is_fde_admin:
        return user
    if (
        user.workspace_id != context.workspace_id
        or permission is None
        or not _build_context(db, context.workspace_id, user, None).allows(permission)
    ):
        raise HTTPException(403, "当前账号缺少操作权限")
    return user


Context = Annotated[PermissionContext, Depends(get_permission_context)]


def get_web_context(context: Context) -> PermissionContext:
    if context.credential_type != "web":
        raise HTTPException(403, "此操作需要使用工作台账号登录")
    return context


WebContext = Annotated[PermissionContext, Depends(get_web_context)]


def require_fde_admin(context: WebContext) -> PermissionContext:
    if not context.is_fde_admin:
        raise HTTPException(403, "此操作仅向 FDE 超管开放")
    return context


def require_permission(permission: str) -> Callable[..., PermissionContext]:
    def authorize(context: Context) -> PermissionContext:
        if not context.allows(permission):
            raise HTTPException(403, "当前账号缺少操作权限")
        return context

    return authorize


def require_web_permission(permission: str) -> Callable[..., PermissionContext]:
    def authorize(context: WebContext) -> PermissionContext:
        if not context.allows(permission):
            raise HTTPException(403, "当前账号缺少操作权限")
        return context

    return authorize
