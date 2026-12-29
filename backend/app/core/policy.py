from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from functools import cache
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import Select, String, and_, bindparam, cast, false, literal, or_, select, true
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import BindParameter, ColumnElement, SQLCoreOperations

from app.core.security import TOKEN_PREFIX, SessionTokens, WebSession, hash_mcp_token
from app.infra.db import Database
from app.modules.im.models import ImConfig, ImEmployee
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
    im_binding: tuple[int, int] | None = field(default=None, repr=False, compare=False)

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
    path_workspace = request.path_params.get("workspace_id")
    if path_workspace is not None:
        values.append(str(path_workspace))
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
    current = web_session_not_revoked(context.web_session_id)
    if context.im_binding is not None:
        return and_(current, _im_binding_query(context.user_id, context.im_binding).exists())
    return current


def _im_binding_query(user_id: int | None, binding: tuple[int, int]) -> Select[tuple[ImEmployee]]:
    employee_id, revision = binding
    account = aliased(User)
    return (
        select(ImEmployee)
        .join(ImConfig, ImConfig.id == ImEmployee.config_id)
        .join(account, account.id == ImEmployee.user_id)
        .where(
            account.id == user_id, ~account.is_fde_admin, account.is_active,
            account.deleted_at.is_(None), ~account.must_change_password,
            account.workspace_id == ImConfig.workspace_id, account.dept_id == ImEmployee.dept_id,
            ImConfig.enabled, ImEmployee.directory_revision == ImConfig.directory_revision,
            ImEmployee.id == employee_id, ImEmployee.revision == revision,
            ImEmployee.available, ImEmployee.status == "active",
        )
    )


def _im_session_binding(
    db: Session, user_id: int, binding: tuple[int, int], *, lock: bool = False,
) -> ImEmployee:
    query = _im_binding_query(user_id, binding).execution_options(populate_existing=True)
    if lock:
        # 同步和卡片回调都先锁配置、再锁成员。等锁后用新语句复核目录世代及绑定。
        config_id = select(ImEmployee.config_id).where(ImEmployee.id == binding[0]).scalar_subquery()
        if db.scalar(select(ImConfig.id).where(ImConfig.id == config_id).with_for_update(read=True)) is None:
            raise _unauthorized()
        query = query.with_for_update(of=ImEmployee, read=True)
    employee = db.scalar(query)
    if employee is None or not employee.role_ids:
        raise _unauthorized()
    return employee


def web_session_not_revoked(identifier: str | SQLCoreOperations[str]) -> ColumnElement[bool]:
    return ~select(WebSessionRevocation.identifier).where(
        WebSessionRevocation.identifier == identifier,
    ).exists()


_ACTIVE_OPERATION_USER = active_user_condition()


def has_operation(context: PermissionContext, permission: str) -> bool:
    return context.allows(permission) and (
        context.credential_type == "mcp" or context.web_auth_version is not None
    )


def operation_condition(
    workspace_id: int | SQLCoreOperations[int | None],
    user_id: int | SQLCoreOperations[int],
    *,
    is_fde_admin: bool,
    version: int | SQLCoreOperations[int] | None,
    role_ids: tuple[int, ...] | BindParameter[tuple[int, ...]],
    permission: str | SQLCoreOperations[str],
) -> ColumnElement[bool]:
    user = select(User.id).where(User.id == user_id, _ACTIVE_OPERATION_USER)
    if version is not None:
        user = user.where(User.auth_version == version)
    if is_fde_admin:
        return user.where(User.is_fde_admin).exists()
    user = user.where(User.workspace_id == workspace_id, ~User.is_fde_admin)
    granted = (
        select(RolePermission.role_id)
        .join(Role, Role.id == RolePermission.role_id)
        .join(UserRole, UserRole.role_id == Role.id)
        .where(
            Role.workspace_id == workspace_id,
            Role.is_active,
            Role.deleted_at.is_(None),
            Role.id.in_(role_ids),
            RolePermission.permission_code == permission,
            UserRole.user_id == user_id,
        )
    )
    return and_(user.exists(), granted.exists())


def current_operation_condition(context: PermissionContext, permission: str) -> ColumnElement[bool]:
    """复查当前操作权限。请求建立后提交的岗位降权应在最终数据查询时生效。"""
    if context.user_id is None or context.workspace_id is None or not has_operation(context, permission):
        return false()
    return operation_condition(
        context.workspace_id,
        context.user_id,
        is_fde_admin=context.is_fde_admin,
        version=context.web_auth_version if context.credential_type != "mcp" else None,
        role_ids=context.role_ids,
        permission=permission,
    )


def current_web_operation_condition(
    context: PermissionContext, permission: str, *, all_company: bool = False,
) -> ColumnElement[bool]:
    conditions = [current_web_credential_condition(context), current_operation_condition(context, permission)]
    if all_company and not context.is_fde_admin:
        conditions.append(
            select(Role.id)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(
                UserRole.user_id == context.user_id,
                Role.workspace_id == context.workspace_id,
                Role.id.in_(context.role_ids),
                Role.data_scope == DataScope.ALL,
                Role.is_active,
                Role.deleted_at.is_(None),
            )
            .exists()
        )
    return and_(*conditions)


def _ancestor_ids(path: str) -> set[int]:
    return {int(item) for item in path.split(",") if item != "0"}


# 预先组装查询结构。本次会话、租户和角色参数仍在每次鉴权时绑定并现查。
_WEB_DEPARTMENT = aliased(Department, name="web_credential_department")
_WEB_SESSION_REVOKED = select(WebSessionRevocation.identifier).where(
    WebSessionRevocation.identifier == bindparam("web_identifier")
).exists()
_WEB_USER_QUERY = (
    select(User, _WEB_DEPARTMENT.ancestors)
    .outerjoin(_WEB_DEPARTMENT, and_(
        _WEB_DEPARTMENT.id == User.dept_id,
        _WEB_DEPARTMENT.workspace_id == User.workspace_id,
        _WEB_DEPARTMENT.is_active,
        _WEB_DEPARTMENT.deleted_at.is_(None),
    ))
    .where(
        User.id == bindparam("web_user_id"),
        User.auth_version == bindparam("web_auth_version"),
        User.is_active,
        User.deleted_at.is_(None),
        or_(User.dept_id.is_(None), _WEB_DEPARTMENT.id.is_not(None)),
        ~_WEB_SESSION_REVOKED,
    )
    .execution_options(populate_existing=True)
)
_ACTIVE_ANCESTORS = select(Department.id).where(
    Department.workspace_id == bindparam("department_workspace"),
    Department.id.in_(bindparam("ancestor_ids", expanding=True)),
    Department.is_active,
    Department.deleted_at.is_(None),
)
_WEB_ACTIVE_ANCESTORS = _ACTIVE_ANCESTORS.where(~_WEB_SESSION_REVOKED)
_ACTIVE_ROLE_PERMISSIONS = (
    select(Role.id, Role.name, Role.data_scope, RolePermission.permission_code)
    .outerjoin(RolePermission, RolePermission.role_id == Role.id)
    .where(Role.workspace_id == bindparam("role_workspace"), Role.is_active, Role.deleted_at.is_(None))
    .order_by(Role.id)
)
_BOUND_ROLE_PERMISSIONS = _ACTIVE_ROLE_PERMISSIONS.where(Role.id == bindparam("bound_role"))
_MEMBER_ROLE_PERMISSIONS = _ACTIVE_ROLE_PERMISSIONS.join(UserRole, UserRole.role_id == Role.id).where(
    UserRole.user_id == bindparam("role_user")
)


def _active_ancestors(
    db: Session, workspace_id: int, ids: set[int], *, web_identifier: str | None = None,
) -> set[int]:
    if not ids:
        return set()
    params = {"department_workspace": workspace_id, "ancestor_ids": tuple(ids)}
    if web_identifier is not None:
        return set(db.scalars(_WEB_ACTIVE_ANCESTORS, {**params, "web_identifier": web_identifier}))
    return set(db.scalars(_ACTIVE_ANCESTORS, params))


def _web_user(db: Session, request: Request, token: str) -> tuple[User, WebSession]:
    session_tokens: SessionTokens = request.app.state.session_tokens
    try:
        session = session_tokens.session(token)
    except ValueError:
        raise _unauthorized() from None
    row = db.execute(_WEB_USER_QUERY, {
        "web_user_id": session.user_id,
        "web_auth_version": session.version,
        "web_identifier": session.identifier,
    }).one_or_none()
    if row is None:
        raise _unauthorized()
    user, path = row
    if path is not None:
        ancestors = _ancestor_ids(path)
        if user.workspace_id is None or _active_ancestors(
            db, user.workspace_id, ancestors, web_identifier=session.identifier,
        ) != ancestors:
            raise _unauthorized()
    if session.im_binding is not None:
        _im_session_binding(db, user.id, session.im_binding)
    return user, session


def get_web_user(
    request: Request,
    db: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> User:
    if credentials is None or len(credentials.credentials) > 4096:
        raise _unauthorized()
    return _web_user(db, request, credentials.credentials)[0]


@cache
def _department_scope_query(
    has_department: bool, own: bool, descendants_allowed: bool, custom: bool,
) -> Select[tuple[int, str, bool, bool]]:
    child = false() if not has_department else or_(
        Department.ancestors.like(bindparam("ancestor_middle")),
        Department.ancestors.like(bindparam("ancestor_suffix")),
    )
    allowed: list[ColumnElement[bool]] = []
    if own:
        allowed.append(Department.id == bindparam("own_department"))
    if descendants_allowed:
        allowed.append(child)
    if custom:
        allowed.append(Department.id.in_(select(RoleDepartment.dept_id).where(
            RoleDepartment.role_id.in_(bindparam("custom_roles", expanding=True))
        )))
    in_scope = or_(false(), *allowed)
    return (
        select(Department.id, Department.ancestors, child.label("child"), in_scope.label("in_scope"))
        .where(
            Department.workspace_id == bindparam("scope_workspace"),
            Department.is_active,
            Department.deleted_at.is_(None),
            or_(child, in_scope),
        )
    )


def _department_scopes(
    db: Session, workspace_id: int | None, dept_id: int | None,
    scopes: set[DataScope], custom_role_ids: list[int],
) -> tuple[frozenset[int], frozenset[int]]:
    if workspace_id is None or (dept_id is None and not custom_role_ids):
        return frozenset(), frozenset()
    own = dept_id is not None and bool(scopes & {DataScope.DEPT_ONLY, DataScope.DEPT_AND_CHILD})
    rows = db.execute(
        _department_scope_query(
            dept_id is not None, own, DataScope.DEPT_AND_CHILD in scopes, bool(custom_role_ids)
        ),
        {
            "scope_workspace": workspace_id, "own_department": dept_id,
            "ancestor_middle": f"%,{dept_id},%", "ancestor_suffix": f"%,{dept_id}",
            "custom_roles": custom_role_ids,
        },
    )
    candidates = [(id_, _ancestor_ids(path), child, in_scope) for id_, path, child, in_scope in rows]
    # 祖先必须全部存在且启用，单查「没有已停用的祖先」无法排除缺失记录。
    active = _active_ancestors(db, workspace_id, {id_ for _, parents, _, _ in candidates for id_ in parents})
    children, allowed_ids = set(), set()
    for id_, parents, is_child, is_allowed in candidates:
        if parents <= active:
            if is_child:
                children.add(id_)
            if is_allowed:
                allowed_ids.add(id_)
    return frozenset(children), frozenset(allowed_ids)


def _build_context(
    db: Session,
    workspace_id: int | None,
    user: User | None,
    token: McpToken | None,
    *,
    web_auth_version: int | None = None,
    web_session_id: str | None = None,
    role_limit: tuple[int, ...] | None = None,
) -> PermissionContext:
    admin = bool(user and user.is_fde_admin and token is None)
    user_id = user.id if user else None
    dept_id = user.dept_id if user else None
    roles: dict[int, tuple[str, DataScope]] = {}
    permissions: set[str] = set()
    bound_role = token.bound_role_id if token else None
    if not admin and (bound_role is not None or user_id is not None):
        if bound_role is not None:
            rows = db.execute(_BOUND_ROLE_PERMISSIONS, {"role_workspace": workspace_id, "bound_role": bound_role})
        else:
            rows = db.execute(_MEMBER_ROLE_PERMISSIONS, {"role_workspace": workspace_id, "role_user": user_id})
        for id_, name, scope, permission in rows:
            if role_limit is not None and id_ not in role_limit:
                continue
            roles[id_] = name, DataScope(scope)
            if permission is not None:
                permissions.add(permission)
        if bound_role is not None and not roles:
            raise _unauthorized()
    scopes = {scope for _, scope in roles.values()} or {DataScope.SELF_ONLY}
    if admin:
        scopes = {DataScope.ALL}
    effective_scope = next(scope for scope in DataScope if scope in scopes)

    # 多角色按授权范围取并集，后续查数须使用 allowed_dept_ids 和 include_self。
    custom_role_ids = [id_ for id_, (_, scope) in roles.items() if scope == DataScope.CUSTOM_DEPT]
    child_ids, allowed_dept_ids = _department_scopes(db, workspace_id, dept_id, scopes, custom_role_ids)
    return PermissionContext(
        workspace_id,
        user_id,
        admin,
        tuple(roles),
        dept_id,
        child_ids,
        effective_scope,
        frozenset(permissions),
        allowed_dept_ids,
        user_id is not None and DataScope.SELF_ONLY in scopes,
        "mcp" if token else "web",
        role_names=tuple(name for name, _ in roles.values()),
        web_auth_version=web_auth_version,
        web_session_id=web_session_id,
    )


def _credential_target(
    request: Request, credentials: HTTPAuthorizationCredentials | None,
) -> tuple[str, int | None]:
    if credentials is None or len(credentials.credentials) > 4096:
        raise _unauthorized()
    return credentials.credentials, workspace_target(request)


def _validated_mcp_context(
    db: Session, credential: str, target: int | None,
) -> tuple[PermissionContext, McpToken]:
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
    return _build_context(db, token.workspace_id, user, token), token


def _web_permission_context(
    db: Session, request: Request, credential: str, target: int | None,
) -> PermissionContext:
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
    employee = (
        _im_session_binding(db, user.id, session.im_binding) if session.im_binding is not None else None
    )
    context = _build_context(
        db, user.workspace_id, user, None,
        web_auth_version=session.version, web_session_id=session.identifier,
        role_limit=tuple(employee.role_ids) if employee is not None else None,
    )
    if employee is None:
        return context
    if set(context.role_ids) != set(employee.role_ids) or context.data_scope != employee.data_scope:
        raise _unauthorized()
    return replace(context, im_binding=session.im_binding)


def get_permission_context(
    request: Request,
    db: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> PermissionContext:
    credential, target = _credential_target(request, credentials)
    if not credential.startswith(TOKEN_PREFIX):
        return _web_permission_context(db, request, credential, target)
    context, token = _validated_mcp_context(db, credential, target)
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


def fde_mcp_context(db: Session, workspace_id: int, user: User) -> PermissionContext:
    # 治理凭据的专用入口先复核绑定人的超管状态，再使用同一上下文构建规则。
    return replace(
        _build_context(db, workspace_id, user, None, web_auth_version=user.auth_version),
        credential_type="fde_mcp",
    )


def background_web_context(
    db: Session, workspace_id: int, user_id: int, *, auth_version: int | None = None,
    role_limit: tuple[int, ...] | None = None,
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
    return _build_context(
        db, workspace_id, user, None,
        web_auth_version=user.auth_version, role_limit=role_limit,
    )


def require_current_web_session(
    context: PermissionContext, user: User | None, *, lock_binding: bool = False,
) -> None:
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
        if db is not None and context.im_binding is not None:
            _im_session_binding(db, user.id, context.im_binding, lock=lock_binding)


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
    require_current_web_session(context, user, lock_binding=True)
    if user is None or user.must_change_password or not active_user(db, user):
        raise _unauthorized()
    if context.is_fde_admin and user.is_fde_admin:
        return user
    if (
        user.workspace_id != context.workspace_id
        or permission is None
        or not _build_context(
            db, context.workspace_id, user, None, role_limit=context.role_ids,
        ).allows(permission)
    ):
        raise HTTPException(403, "当前账号缺少操作权限")
    return user


Context = Annotated[PermissionContext, Depends(get_permission_context)]


def get_web_context(context: Context) -> PermissionContext:
    if context.credential_type != "web":
        raise HTTPException(403, "此操作需要使用工作台账号登录")
    return context


WebContext = Annotated[PermissionContext, Depends(get_web_context)]


def get_readonly_web_context(
    request: Request,
    db: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> PermissionContext:
    credential, target = _credential_target(request, credentials)
    if credential.startswith(TOKEN_PREFIX):
        context, _ = _validated_mcp_context(db, credential, target)
        return get_web_context(context)
    return _web_permission_context(db, request, credential, target)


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
