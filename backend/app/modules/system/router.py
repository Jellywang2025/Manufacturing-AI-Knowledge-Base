import csv
import io
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import AwareDatetime, JsonValue
from sqlalchemy import Select, select

from app.core.audit_actions import AuditActionRegistry
from app.core.crypto import CredentialCipher
from app.core.policy import (
    Context,
    PermissionContext,
    WebContext,
    active_user,
    active_user_condition,
    bearer,
    descendants,
    get_permission_context,
    get_web_context,
    get_web_user,
    require_fde_admin,
    require_fresh_web_authority,
    require_web_permission,
    workspace_target,
)
from app.core.security import LoginGuard, SessionTokens, hash_password, verify_password
from app.infra.db import Database
from app.infra.model_gateway import ModelConfig, ModelGateway, validate_visual_url
from app.modules.system import service
from app.modules.system.models import (
    AuditLog,
    DataScope,
    Department,
    McpToken,
    Permission,
    Role,
    RolePermission,
    User,
    UserRole,
    Workspace,
    as_utc,
    utc_now,
)
from app.modules.system.schemas import (
    AuditView,
    ConnectionView,
    DepartmentInput,
    DepartmentView,
    Id,
    IssuedTokenView,
    LoginInput,
    LoginView,
    McpTokenInput,
    ModelKind,
    ModelSettingsInput,
    ModelSettingsView,
    PasswordInput,
    PasswordReset,
    PermissionView,
    ProfileView,
    RoleInput,
    RoleView,
    TokenView,
    UserInput,
    UserUpdate,
    UserView,
    WorkspaceInput,
    WorkspaceView,
)

router = APIRouter()
auth = APIRouter(prefix="/auth", tags=["身份认证"])
organization = APIRouter(prefix="/system", tags=["系统管理"])
Admin = Annotated[PermissionContext, Depends(require_fde_admin)]
ReadDepartment = Annotated[PermissionContext, Depends(require_web_permission("system:dept:read"))]
CreateDepartment = Annotated[
    PermissionContext, Depends(require_web_permission("system:dept:create"))
]
ReadRole = Annotated[PermissionContext, Depends(require_web_permission("system:role:read"))]
ReadUser = Annotated[PermissionContext, Depends(require_web_permission("system:user:read"))]
ReadAudit = Annotated[PermissionContext, Depends(require_web_permission("system:audit:read"))]
WebUser = Annotated[User, Depends(get_web_user)]
PageLimit = Annotated[int, Query(ge=1, le=500)]
PageOffset = Annotated[int, Query(ge=0, le=2_147_483_647)]
SearchTerm = Annotated[str, Query(min_length=1, max_length=120)]
RecordStatus = Literal["active", "disabled", "deleted", "all"]


def organization_write(
    db: Database, context: PermissionContext, permission: str | None = None
) -> int:
    workspace = context.selected_workspace()
    service.lock_organization(db, workspace)
    require_fresh_web_authority(db, context, permission)
    return workspace


def filter_lifecycle[T: (Department, Role, User)](
    query: Select[tuple[T]], model: type[T], status: RecordStatus | None
) -> Select[tuple[T]]:
    if status == "all":
        return query
    if status == "deleted":
        return query.where(model.deleted_at.is_not(None))
    query = query.where(model.deleted_at.is_(None))
    if status is not None:
        query = query.where(model.is_active.is_(status == "active"))
    return query


@auth.post("/register", status_code=403)
def register() -> None:
    raise HTTPException(403, "系统关闭公开注册，请联系管理员开通账号")


@dataclass(slots=True)
class LoginAttempt:
    form: LoginInput
    succeeded: bool | None = None


async def admit_login(form: LoginInput, request: Request) -> AsyncIterator[LoginAttempt]:
    guard: LoginGuard = request.app.state.login_guard
    peer = request.client.host if request.client else ""
    keys = (
        ("ip", guard.client_ip(peer, request.headers.getlist("X-Forwarded-For"))),
        ("account", form.username),
    )
    retry = guard.begin(keys)
    if retry:
        raise HTTPException(
            429, "登录尝试过于频繁，请稍后重试", headers={"Retry-After": str(retry)}
        )
    attempt = LoginAttempt(form)
    try:
        yield attempt
    finally:
        guard.finish(keys, attempt.succeeded)


@auth.post("/login", response_model=LoginView)
def login(
    attempt: Annotated[LoginAttempt, Depends(admit_login, scope="function")],
    request: Request,
    response: Response,
    db: Database,
) -> LoginView:
    form = attempt.form
    user = db.scalar(select(User).where(User.username == form.username))
    password_hash = user.password_hash if user else None
    version = user.auth_version if user else None
    verified = verify_password(form.password.get_secret_value(), password_hash)
    if user is None or not verified:
        attempt.succeeded = False
        raise HTTPException(401, "用户名或密码不正确")
    service.lock_organization(db, user.workspace_id)
    current = db.get(User, user.id, with_for_update={"read": True}, populate_existing=True)
    if (
        current is None
        or current.username != form.username
        or current.auth_version != version
        or current.password_hash != password_hash
        or not active_user(db, current)
    ):
        attempt.succeeded = False
        raise HTTPException(401, "用户名或密码不正确")
    tokens: SessionTokens = request.app.state.session_tokens
    result = LoginView(
        access_token=tokens.issue(current.id, current.auth_version),
        must_change_password=current.must_change_password,
    )
    service.audit(db, current.id, current.workspace_id, "auth.login")
    db.commit()
    attempt.succeeded = True
    response.headers["Cache-Control"] = "no-store"
    return result


@auth.post("/logout", status_code=204)
def logout(
    request: Request,
    db: Database,
    user: WebUser,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer)],
) -> None:
    workspace = workspace_target(request)
    if workspace is not None and (
        (not user.is_fde_admin and user.workspace_id != workspace)
        or (user.is_fde_admin and db.get(Workspace, workspace) is None)
    ):
        raise HTTPException(403, "无权访问所选工作空间")
    tokens: SessionTokens = request.app.state.session_tokens
    try:
        session = tokens.session(credentials.credentials)
    except ValueError:
        raise HTTPException(
            401, "登录凭证无效或已过期", headers={"WWW-Authenticate": "Bearer"}
        ) from None
    service.logout(db, user, workspace, session)


@auth.post("/change-password", status_code=204)
def change_password(
    form: PasswordInput, db: Database, user: Annotated[User, Depends(get_web_user)]
) -> None:
    service.change_password(
        db, user, form.old_password.get_secret_value(), form.new_password.get_secret_value()
    )


@auth.get("/me", response_model=ProfileView)
def profile(context: Context, db: Database) -> ProfileView:
    user = db.get(User, context.user_id) if context.user_id is not None else None
    return ProfileView(
        username=user.username if user else None,
        workspace_id=context.workspace_id,
        user_id=context.user_id,
        is_fde_admin=context.is_fde_admin,
        role_ids=context.role_ids,
        role_names=context.role_names,
        dept_id=context.dept_id,
        dept_descendants=context.dept_descendants,
        data_scope=context.data_scope,
        permissions=context.permissions,
    )


@router.get("/workspaces", response_model=list[WorkspaceView], tags=["企业工作空间"])
def list_workspaces(context: WebContext, db: Database) -> Sequence[Workspace]:
    query = select(Workspace).order_by(Workspace.id)
    if not context.is_fde_admin:
        query = query.where(Workspace.id == context.selected_workspace())
    return db.scalars(query).all()


@router.post("/workspaces", response_model=WorkspaceView, status_code=201, tags=["企业工作空间"])
def create_workspace(
    form: WorkspaceInput, request: Request, context: Admin, db: Database
) -> Workspace:
    require_fresh_web_authority(db, context)
    workspace = Workspace(code=form.code, name=form.name)
    db.add(workspace)
    db.flush()
    hooks: tuple[service.WorkspaceCreatedHook, ...] = request.app.state.workspace_created_hooks
    for hook in hooks:
        hook(db, workspace)
    service.audit(
        db,
        context.user_id,
        workspace.id,
        "workspace.create",
        workspace.id,
        after={"code": workspace.code, "name": workspace.name},
    )
    db.commit()
    return workspace


@organization.get("/depts", response_model=list[DepartmentView])
def list_departments(
    context: ReadDepartment,
    db: Database,
    q: SearchTerm | None = None,
    parent_id: Id | None = None,
    status: RecordStatus | None = None,
    limit: PageLimit | None = None,
    offset: PageOffset = 0,
) -> Sequence[Department]:
    query = filter_lifecycle(
        select(Department).where(Department.workspace_id == context.selected_workspace()),
        Department,
        status,
    )
    if q is not None:
        query = query.where(Department.name.icontains(q, autoescape=True))
    if parent_id is not None:
        query = query.where(Department.parent_id == parent_id)
    return db.scalars(query.order_by(Department.id).offset(offset).limit(limit)).all()


@organization.post("/depts", response_model=DepartmentView, status_code=201)
def create_department(form: DepartmentInput, context: CreateDepartment, db: Database) -> Department:
    workspace_id = organization_write(db, context, "system:dept:create")
    ancestors = service.department_parent(db, workspace_id, form.parent_id)
    department = Department(
        workspace_id=workspace_id, name=form.name, parent_id=form.parent_id, ancestors=ancestors
    )
    db.add(department)
    db.flush()
    view = DepartmentView.model_validate(department)
    service.audit(
        db,
        context.user_id,
        workspace_id,
        "department.create",
        department.id,
        after=view.model_dump(mode="json"),
    )
    db.commit()
    return department


@organization.get("/depts/{dept_id}/descendants", response_model=list[DepartmentView])
def list_descendants(dept_id: Id, context: ReadDepartment, db: Database) -> Sequence[Department]:
    workspace_id = context.selected_workspace()
    service.find_in_workspace(db, Department, workspace_id, dept_id)
    return [child for child in descendants(db, workspace_id, dept_id) if child.deleted_at is None]


@organization.get("/depts/{dept_id}", response_model=DepartmentView)
def get_department(dept_id: Id, context: ReadDepartment, db: Database) -> Department:
    return service.find_in_workspace(db, Department, context.selected_workspace(), dept_id)


@organization.put("/depts/{dept_id}", response_model=DepartmentView)
def update_department(
    dept_id: Id, form: DepartmentInput, context: Admin, db: Database
) -> DepartmentView:
    workspace = organization_write(db, context)
    department = service.find_in_workspace(db, Department, workspace, dept_id)
    before = DepartmentView.model_validate(department)
    after = service.update_department(db, department, form)
    service.audit(
        db,
        context.user_id,
        workspace,
        "department.update",
        dept_id,
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    db.commit()
    return after


def change_department(
    dept_id: Id, action: service.LifecycleAction, context: Admin, db: Database
) -> None:
    workspace = organization_write(db, context)
    department = service.find_in_workspace(db, Department, workspace, dept_id)
    before = DepartmentView.model_validate(department)
    after = service.change_department_lifecycle(db, department, action)
    service.audit(
        db,
        context.user_id,
        workspace,
        f"department.{action}",
        dept_id,
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    db.commit()


@organization.post("/depts/{dept_id}/disable", status_code=204)
def disable_department(dept_id: Id, context: Admin, db: Database) -> None:
    change_department(dept_id, "disable", context, db)


@organization.post("/depts/{dept_id}/enable", status_code=204)
def enable_department(dept_id: Id, context: Admin, db: Database) -> None:
    change_department(dept_id, "enable", context, db)


@organization.delete("/depts/{dept_id}", status_code=204)
def delete_department(dept_id: Id, context: Admin, db: Database) -> None:
    change_department(dept_id, "delete", context, db)


@organization.get("/permissions", response_model=list[PermissionView])
def list_permissions(_context: Admin, db: Database) -> Sequence[Permission]:
    return db.scalars(select(Permission).order_by(Permission.code)).all()


@organization.get("/roles", response_model=list[RoleView])
def list_roles(
    context: ReadRole,
    db: Database,
    q: SearchTerm | None = None,
    status: RecordStatus | None = None,
    data_scope: DataScope | None = None,
    limit: PageLimit | None = None,
    offset: PageOffset = 0,
) -> list[RoleView]:
    query = filter_lifecycle(
        select(Role).where(Role.workspace_id == context.selected_workspace()), Role, status
    )
    if q is not None:
        query = query.where(
            Role.name.icontains(q, autoescape=True) | Role.code.icontains(q, autoescape=True)
        )
    if data_scope is not None:
        query = query.where(Role.data_scope == data_scope)
    roles = db.scalars(query.order_by(Role.id).offset(offset).limit(limit)).all()
    return service.role_views(db, roles)


@organization.post("/roles", response_model=RoleView, status_code=201)
def create_role(form: RoleInput, context: Admin, db: Database) -> RoleView:
    workspace_id = organization_write(db, context)
    role = service.save_role(db, workspace_id, form)
    view = service.role_views(db, [role])[0]
    service.audit(
        db,
        context.user_id,
        workspace_id,
        "role.create",
        role.id,
        after=view.model_dump(mode="json"),
    )
    db.commit()
    return view


@organization.put("/roles/{role_id}", response_model=RoleView)
def update_role(role_id: Id, form: RoleInput, context: Admin, db: Database) -> RoleView:
    workspace_id = organization_write(db, context)
    role = service.find_in_workspace(db, Role, workspace_id, role_id)
    before = service.role_views(db, [role])[0]
    view = service.update_role(db, workspace_id, role, form)
    service.audit(
        db,
        context.user_id,
        workspace_id,
        "role.update",
        role.id,
        before=before.model_dump(mode="json"),
        after=view.model_dump(mode="json"),
    )
    db.commit()
    return view


@organization.get("/roles/{role_id}", response_model=RoleView)
def get_role(role_id: Id, context: ReadRole, db: Database) -> RoleView:
    return service.role_views(
        db, [service.find_in_workspace(db, Role, context.selected_workspace(), role_id)]
    )[0]


def change_role(role_id: Id, action: service.LifecycleAction, context: Admin, db: Database) -> None:
    workspace = organization_write(db, context)
    role = service.find_in_workspace(db, Role, workspace, role_id)
    before = service.role_views(db, [role])[0]
    after = service.change_role_lifecycle(db, role, action)
    service.audit(
        db,
        context.user_id,
        workspace,
        f"role.{action}",
        role_id,
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    db.commit()


@organization.post("/roles/{role_id}/enable", status_code=204)
def enable_role(role_id: Id, context: Admin, db: Database) -> None:
    change_role(role_id, "enable", context, db)


@organization.post("/roles/{role_id}/disable", status_code=204)
def disable_role(role_id: Id, context: Admin, db: Database) -> None:
    change_role(role_id, "disable", context, db)


@organization.delete("/roles/{role_id}", status_code=204)
def delete_role(role_id: Id, context: Admin, db: Database) -> None:
    change_role(role_id, "delete", context, db)


@organization.get("/users", response_model=list[UserView])
def list_users(
    context: ReadUser,
    db: Database,
    q: SearchTerm | None = None,
    status: RecordStatus | None = None,
    dept_id: Id | None = None,
    role_id: Id | None = None,
    limit: PageLimit | None = None,
    offset: PageOffset = 0,
) -> list[UserView]:
    query = filter_lifecycle(
        select(User).where(User.workspace_id == context.selected_workspace()), User, status
    )
    if q is not None:
        query = query.where(
            User.username.icontains(q, autoescape=True)
            | User.display_name.icontains(q, autoescape=True)
        )
    if dept_id is not None:
        query = query.where(User.dept_id == dept_id)
    if role_id is not None:
        query = query.where(
            select(UserRole.user_id)
            .where(UserRole.user_id == User.id, UserRole.role_id == role_id)
            .exists()
        )
    users = db.scalars(query.order_by(User.id).offset(offset).limit(limit)).all()
    return service.user_views(db, users)


@organization.post("/users", response_model=UserView, status_code=201)
def create_user(form: UserInput, context: Admin, db: Database) -> UserView:
    workspace_id = organization_write(db, context)
    user = service.create_user(db, workspace_id, form)
    view = service.user_views(db, [user])[0]
    service.audit(
        db,
        context.user_id,
        workspace_id,
        "user.create",
        user.id,
        after=view.model_dump(mode="json"),
    )
    db.commit()
    return view


@organization.get("/users/{user_id}", response_model=UserView)
def get_user(user_id: Id, context: ReadUser, db: Database) -> UserView:
    return service.user_views(
        db, [service.find_in_workspace(db, User, context.selected_workspace(), user_id)]
    )[0]


def employee(db: Database, workspace: int, actor: PermissionContext, user_id: int) -> User:
    user = service.find_in_workspace(db, User, workspace, user_id)
    if user.is_fde_admin or user_id == actor.user_id:
        raise HTTPException(403, "不能管理当前会话或治理账号")
    return user


@organization.put("/users/{user_id}", response_model=UserView)
def update_user(user_id: Id, form: UserUpdate, context: Admin, db: Database) -> UserView:
    workspace = organization_write(db, context)
    user = employee(db, workspace, context, user_id)
    before = service.user_views(db, [user])[0]
    after = service.update_user(db, workspace, user, form)
    service.audit(
        db,
        context.user_id,
        workspace,
        "user.update",
        user.id,
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    db.commit()
    return after


def employee_lifecycle(
    user_id: Id, action: service.LifecycleAction, context: Admin, db: Database
) -> None:
    workspace = organization_write(db, context)
    user = employee(db, workspace, context, user_id)
    before = service.user_views(db, [user])[0]
    if action == "delete" or user.is_active != (action == "enable"):
        tokens = service.lock_bound_tokens(db, {user.id})
        service.invalidate_users(db, {user.id})
        service.revoke_tokens(tokens)
        service.update_lifecycle(user, action)
        if action == "delete":
            service.unassign_user_roles(db, user.id)
    after = service.user_views(db, [user])[0]
    service.audit(
        db,
        context.user_id,
        workspace,
        f"user.{action}",
        user.id,
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    db.commit()


@organization.post("/users/{user_id}/disable", status_code=204)
def disable_user(user_id: Id, context: Admin, db: Database) -> None:
    employee_lifecycle(user_id, "disable", context, db)


@organization.post("/users/{user_id}/enable", status_code=204)
def enable_user(user_id: Id, context: Admin, db: Database) -> None:
    employee_lifecycle(user_id, "enable", context, db)


@organization.delete("/users/{user_id}", status_code=204)
def delete_user(user_id: Id, context: Admin, db: Database) -> None:
    employee_lifecycle(user_id, "delete", context, db)


def revoke_employee_sessions(
    user_id: Id, context: Admin, db: Database, password_hash: str | None = None
) -> None:
    workspace = organization_write(db, context)
    user = employee(db, workspace, context, user_id)
    before = {"auth_version": user.auth_version, "must_change_password": user.must_change_password}
    tokens = service.lock_bound_tokens(db, {user.id})
    service.invalidate_users(db, {user.id})
    service.revoke_tokens(tokens)
    if password_hash is not None:
        user.password_hash = password_hash
        user.must_change_password = True
    event = "user.reset_password" if password_hash is not None else "user.kick"
    service.audit(
        db,
        context.user_id,
        workspace,
        event,
        user.id,
        before=before,
        after={
            "auth_version": user.auth_version,
            "must_change_password": user.must_change_password,
        },
    )
    db.commit()


@organization.post("/users/{user_id}/reset-password", status_code=204)
def reset_password(user_id: Id, form: PasswordReset, context: Admin, db: Database) -> None:
    revoke_employee_sessions(
        user_id, context, db, hash_password(form.new_password.get_secret_value())
    )


@organization.post("/users/{user_id}/kick", status_code=204)
def kick_user(user_id: Id, context: Admin, db: Database) -> None:
    revoke_employee_sessions(user_id, context, db)


def token_view(token: McpToken) -> TokenView:
    return TokenView.model_validate(token).model_copy(
        update={
            "expires_at": as_utc(token.expires_at),
            "revoked_at": as_utc(token.revoked_at) if token.revoked_at is not None else None,
        }
    )


@organization.get("/mcp-tokens", response_model=list[TokenView])
def list_tokens(context: Admin, db: Database) -> list[TokenView]:
    tokens = db.scalars(
        select(McpToken)
        .where(McpToken.workspace_id == context.selected_workspace())
        .order_by(McpToken.id.desc())
    ).all()
    return [token_view(token) for token in tokens]


@organization.post("/mcp-tokens", response_model=IssuedTokenView, status_code=201)
def issue_token(
    form: McpTokenInput, response: Response, context: Admin, db: Database
) -> IssuedTokenView:
    workspace_id = organization_write(db, context)
    token, plain = service.create_mcp_token(db, workspace_id, form)
    service.audit(
        db,
        context.user_id,
        workspace_id,
        "mcp.issue",
        token.id,
        after={
            "bound_user_id": token.bound_user_id,
            "bound_role_id": token.bound_role_id,
            "expires_at": token.expires_at.isoformat(),
        },
    )
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return IssuedTokenView(**token_view(token).model_dump(), plain_token=plain)


@organization.post("/mcp-tokens/{token_id}/revoke", status_code=204)
def revoke_token(token_id: Id, context: Admin, db: Database) -> None:
    workspace_id = organization_write(db, context)
    token = db.scalar(
        select(McpToken)
        .where(McpToken.id == token_id, McpToken.workspace_id == workspace_id)
        .with_for_update()
    )
    if token is None:
        raise HTTPException(404, "当前工作空间中找不到该令牌")
    if token.revoked_at is None:
        revoked_at = utc_now()
        token.revoked_at = revoked_at
        service.audit(
            db,
            context.user_id,
            workspace_id,
            "mcp.revoke",
            token.id,
            before={"revoked_at": None},
            after={"revoked_at": revoked_at.isoformat()},
        )
        db.commit()


def audit_query(
    request: Request,
    context: ReadAudit,
    start_at: AwareDatetime | None = None,
    end_at: AwareDatetime | None = None,
    user_id: Id | None = None,
    action: Annotated[str, Query(min_length=1, max_length=80)] | None = None,
    category: Literal["enterprise_mcp_calls"] | None = None,
    scope: Literal["workspace", "platform"] = "workspace",
) -> Select[tuple[AuditLog]]:
    if start_at is not None and end_at is not None and start_at > end_at:
        raise HTTPException(422, "开始时间不得晚于结束时间")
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
    if category == "enterprise_mcp_calls":
        registry: AuditActionRegistry = request.app.state.audit_actions
        query = query.where(AuditLog.action.in_(registry.enterprise_mcp_calls))
    if not context.is_fde_admin:
        granted = (
            select(UserRole.user_id)
            .join(Role, Role.id == UserRole.role_id)
            .join(RolePermission, RolePermission.role_id == Role.id)
            .where(
                UserRole.user_id == User.id,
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
    if start_at is not None:
        query = query.where(AuditLog.created_at >= as_utc(start_at))
    if end_at is not None:
        query = query.where(AuditLog.created_at <= as_utc(end_at))
    if user_id is not None:
        query = query.where(AuditLog.user_id == user_id)
    if action is not None:
        query = query.where(AuditLog.action == action)
    # 流开始读取数据时由数据库在同一快照验证权限，避免沿用入口取得的旧权限。
    return query.where(current.exists())


AuditQuery = Annotated[Select[tuple[AuditLog]], Depends(audit_query)]
AUDIT_ORDER = (AuditLog.created_at.desc(), AuditLog.id.desc())


def audit_view(request: Request, row: AuditLog) -> AuditView:
    registry: AuditActionRegistry = request.app.state.audit_actions
    return AuditView(
        id=row.id,
        user_id=row.user_id,
        mcp_token_id=row.fde_mcp_token_id or row.mcp_token_id,
        fde_mcp_token_id=row.fde_mcp_token_id,
        action=row.action,
        resource_id=row.resource_id,
        created_at=as_utc(row.created_at),
        ip=row.ip,
        request_id=row.request_id,
        actor_name=row.actor_name,
        action_label=registry.label(row.action),
        diff=row.diff,
    )


@organization.get("/audit-logs", response_model=list[AuditView])
def list_audit_logs(
    request: Request,
    db: Database,
    query: AuditQuery,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: PageOffset = 0,
) -> list[AuditView]:
    return [
        audit_view(request, row)
        for row in db.scalars(query.order_by(*AUDIT_ORDER).offset(offset).limit(limit))
    ]


def csv_cell(value: object) -> object:
    if isinstance(value, str) and (
        value.startswith(("\t", "\r", "\n"))
        or value.lstrip().lstrip("\ufeff").lstrip().startswith(("=", "+", "-", "@"))
    ):
        return "'" + value
    return value


@organization.get("/audit-logs/export")
def export_audit_logs(request: Request, db: Database, query: AuditQuery) -> StreamingResponse:
    columns = tuple(AuditView.model_fields)

    def stream() -> Iterator[str]:
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(columns)
        yield "\ufeff" + buffer.getvalue()
        for row in db.scalars(query.order_by(*AUDIT_ORDER).execution_options(yield_per=500)):
            values = audit_view(request, row).model_dump(mode="json")
            values["diff"] = (
                json.dumps(values["diff"], ensure_ascii=False) if values["diff"] is not None else ""
            )
            buffer.seek(0)
            buffer.truncate()
            writer.writerow(csv_cell(values[column]) for column in columns)
            yield buffer.getvalue()

    return StreamingResponse(
        stream(),
        media_type="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="audit-logs.csv"',
            "Cache-Control": "no-store",
        },
    )


@organization.get("/audit-logs/{audit_id}", response_model=AuditView)
def audit_detail(audit_id: Id, request: Request, db: Database, query: AuditQuery) -> AuditView:
    row = db.scalar(query.where(AuditLog.id == audit_id))
    if row is None:
        raise HTTPException(404, "当前工作空间中找不到该审计记录")
    return audit_view(request, row)


@organization.get("/settings/model", response_model=ModelSettingsView)
def get_model_settings(
    request: Request, context: Admin, db: Database, kind: ModelKind = "chat"
) -> ModelSettingsView:
    cipher: CredentialCipher = request.app.state.credential_cipher
    gateway: ModelGateway = request.app.state.model_gateway
    config, source = service.effective_model(
        db, context.selected_workspace(), cipher, gateway, kind
    )
    return ModelSettingsView(**config.public_view(source))


@organization.put("/settings/model", status_code=204)
def update_model_settings(
    form: ModelSettingsInput,
    request: Request,
    context: Admin,
    db: Database,
    kind: ModelKind = "chat",
) -> None:
    workspace_id = context.selected_workspace()
    # 和发送前的配置复核使用同一行锁。配置写入仅需锁定当前 FDE 身份。
    db.scalar(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update(key_share=True))
    require_fresh_web_authority(db, context)
    cipher: CredentialCipher = request.app.state.credential_cipher
    gateway: ModelGateway = request.app.state.model_gateway
    previous, source = service.effective_model(db, workspace_id, cipher, gateway, kind)
    config = service.candidate_model(db, workspace_id, form, cipher, gateway, kind)
    after = model_audit_values(config, kind, "workspace")
    if config.base_url != previous.base_url:
        after["endpoint_changed"] = True
    if config.api_key != previous.api_key:
        after["credential_changed"] = True
    service.save_model(db, workspace_id, config, cipher, kind)
    service.audit(
        db,
        context.user_id,
        workspace_id,
        "model.update",
        before=model_audit_values(previous, kind, source),
        after=after,
    )
    db.commit()


def model_audit_values(config: ModelConfig, kind: ModelKind, source: str) -> dict[str, JsonValue]:
    return {
        "kind": kind,
        "source": source,
        "model_name": config.public_view(source)["model_name"],
        "configured": bool(config.base_url),
        "has_api_key": bool(config.api_key.get_secret_value()),
    }


def model_test_config(
    request: Request,
    db: Database,
    credentials: HTTPAuthorizationCredentials | None,
    kind: ModelKind,
    form: ModelSettingsInput | None,
) -> tuple[PermissionContext, ModelConfig]:
    context = require_fde_admin(get_web_context(get_permission_context(request, db, credentials)))
    workspace = context.selected_workspace()
    db.scalar(select(Workspace.id).where(Workspace.id == workspace).with_for_update(read=True))
    require_fresh_web_authority(db, context)
    cipher: CredentialCipher = request.app.state.credential_cipher
    gateway: ModelGateway = request.app.state.model_gateway
    config = (
        service.candidate_model(db, workspace, form, cipher, gateway, kind)
        if form is not None
        else service.effective_model(db, workspace, cipher, gateway, kind)[0]
    )
    return context, config


def record_model_test(db: Database, context: PermissionContext, success: bool) -> None:
    service.audit(
        db,
        context.user_id,
        context.selected_workspace(),
        "model.test.success" if success else "model.test.failure",
    )
    db.commit()


@organization.post("/settings/model/test", response_model=ConnectionView)
def test_model_connection(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    form: ModelSettingsInput | None = None,
    kind: ModelKind = "chat",
) -> ConnectionView:
    factory = request.app.state.session_factory
    with factory() as db:
        context, config = model_test_config(request, db, credentials, kind, form)
    gateway: ModelGateway = request.app.state.model_gateway

    @contextmanager
    def authorize() -> Iterator[None]:
        with factory() as db:
            _, current = model_test_config(request, db, credentials, kind, form)
            if current != config:
                raise HTTPException(409, "模型配置已变化，请重新测试")
        yield

    candidate = config
    if kind == "vision" and config.base_url:
        try:
            validate_visual_url(config.base_url)
        except ValueError:
            candidate = ModelConfig(base_url="", model_name="")
    success = gateway.test_connection(candidate, authorize=authorize)
    with factory() as db:
        _, current = model_test_config(request, db, credentials, kind, form)
        if current != config:
            raise HTTPException(409, "模型配置已变化，请重新测试")
        record_model_test(db, context, success)
    return ConnectionView(success=success)


router.include_router(auth)
router.include_router(organization)
