from collections.abc import Sequence
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select

from app.core.audit_actions import AuditActionRegistry
from app.core.crypto import CredentialCipher
from app.core.policy import (
    Context,
    PermissionContext,
    WebContext,
    descendants,
    get_web_user,
    require_fde_admin,
    require_web_permission,
)
from app.core.security import SessionTokens, verify_password
from app.infra.db import Database
from app.infra.model_gateway import ModelGateway
from app.modules.system import service
from app.modules.system.models import (
    AuditLog,
    Department,
    McpToken,
    Permission,
    Role,
    User,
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
    ModelSettingsInput,
    ModelSettingsView,
    PasswordInput,
    PermissionView,
    ProfileView,
    RoleInput,
    RoleView,
    TokenView,
    UserInput,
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


@auth.post("/register", status_code=403)
def register() -> None:
    raise HTTPException(403, "系统关闭公开注册，请联系管理员开通账号")


@auth.post("/login", response_model=LoginView)
def login(form: LoginInput, request: Request, response: Response, db: Database) -> LoginView:
    user = db.scalar(select(User).where(User.username == form.username))
    verified = verify_password(
        form.password.get_secret_value(), user.password_hash if user else None
    )
    if user is None or not verified:
        raise HTTPException(401, "用户名或密码不正确")
    service.audit(db, user.id, user.workspace_id, "auth.login")
    db.commit()
    tokens: SessionTokens = request.app.state.session_tokens
    response.headers["Cache-Control"] = "no-store"
    return LoginView(
        access_token=tokens.issue(user.id, user.auth_version),
        must_change_password=user.must_change_password,
    )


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
    workspace = Workspace(code=form.code, name=form.name)
    db.add(workspace)
    db.flush()
    hooks: tuple[service.WorkspaceCreatedHook, ...] = request.app.state.workspace_created_hooks
    for hook in hooks:
        hook(db, workspace)
    service.audit(db, context.user_id, workspace.id, "workspace.create", workspace.id)
    db.commit()
    return workspace


@organization.get("/depts", response_model=list[DepartmentView])
def list_departments(context: ReadDepartment, db: Database) -> Sequence[Department]:
    return db.scalars(
        select(Department)
        .where(Department.workspace_id == context.selected_workspace())
        .order_by(Department.id)
    ).all()


@organization.post("/depts", response_model=DepartmentView, status_code=201)
def create_department(form: DepartmentInput, context: CreateDepartment, db: Database) -> Department:
    workspace_id = context.selected_workspace()
    ancestors = "0"
    if form.parent_id is not None:
        parent = service.find_in_workspace(db, Department, workspace_id, form.parent_id)
        ancestors = f"{parent.ancestors},{parent.id}"
    department = Department(
        workspace_id=workspace_id, name=form.name, parent_id=form.parent_id, ancestors=ancestors
    )
    db.add(department)
    db.flush()
    service.audit(db, context.user_id, workspace_id, "department.create", department.id)
    db.commit()
    return department


@organization.get("/depts/{dept_id}/descendants", response_model=list[DepartmentView])
def list_descendants(dept_id: Id, context: ReadDepartment, db: Database) -> Sequence[Department]:
    workspace_id = context.selected_workspace()
    service.find_in_workspace(db, Department, workspace_id, dept_id)
    return descendants(db, workspace_id, dept_id)


@organization.get("/permissions", response_model=list[PermissionView])
def list_permissions(_context: Admin, db: Database) -> Sequence[Permission]:
    return db.scalars(select(Permission).order_by(Permission.code)).all()


@organization.get("/roles", response_model=list[RoleView])
def list_roles(
    context: Annotated[PermissionContext, Depends(require_web_permission("system:role:read"))],
    db: Database,
) -> list[RoleView]:
    roles = db.scalars(
        select(Role).where(Role.workspace_id == context.selected_workspace()).order_by(Role.id)
    ).all()
    return service.role_views(db, roles)


@organization.post("/roles", response_model=RoleView, status_code=201)
def create_role(form: RoleInput, context: Admin, db: Database) -> RoleView:
    workspace_id = context.selected_workspace()
    role = service.save_role(db, workspace_id, form)
    service.audit(db, context.user_id, workspace_id, "role.create", role.id)
    db.commit()
    return service.role_views(db, [role])[0]


@organization.put("/roles/{role_id}", response_model=RoleView)
def update_role(role_id: Id, form: RoleInput, context: Admin, db: Database) -> RoleView:
    workspace_id = context.selected_workspace()
    role = db.scalar(
        select(Role).where(Role.id == role_id, Role.workspace_id == workspace_id).with_for_update()
    )
    if role is None:
        raise HTTPException(404, "当前工作空间中找不到该角色")
    service.save_role(db, workspace_id, form, role)
    service.audit(db, context.user_id, workspace_id, "role.update", role.id)
    view = service.role_views(db, [role])[0]
    db.commit()
    return view


@organization.get("/users", response_model=list[UserView])
def list_users(
    context: Annotated[PermissionContext, Depends(require_web_permission("system:user:read"))],
    db: Database,
) -> list[UserView]:
    users = db.scalars(
        select(User).where(User.workspace_id == context.selected_workspace()).order_by(User.id)
    ).all()
    return service.user_views(db, users)


@organization.post("/users", response_model=UserView, status_code=201)
def create_user(form: UserInput, context: Admin, db: Database) -> UserView:
    workspace_id = context.selected_workspace()
    user = service.create_user(db, workspace_id, form)
    service.audit(db, context.user_id, workspace_id, "user.create", user.id)
    db.commit()
    return service.user_views(db, [user])[0]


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
    workspace_id = context.selected_workspace()
    token, plain = service.create_mcp_token(db, workspace_id, form)
    service.audit(db, context.user_id, workspace_id, "mcp.issue", token.id)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return IssuedTokenView(**token_view(token).model_dump(), plain_token=plain)


@organization.post("/mcp-tokens/{token_id}/revoke", status_code=204)
def revoke_token(token_id: Id, context: Admin, db: Database) -> None:
    workspace_id = context.selected_workspace()
    token = db.scalar(
        select(McpToken)
        .where(McpToken.id == token_id, McpToken.workspace_id == workspace_id)
        .with_for_update()
    )
    if token is None:
        raise HTTPException(404, "当前工作空间中找不到该令牌")
    if token.revoked_at is None:
        token.revoked_at = utc_now()
        service.audit(db, context.user_id, workspace_id, "mcp.revoke", token.id)
        db.commit()


@organization.get("/audit-logs", response_model=list[AuditView])
def list_audit_logs(
    request: Request,
    context: Annotated[PermissionContext, Depends(require_web_permission("system:audit:read"))],
    db: Database,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    category: Literal["enterprise_mcp_calls"] | None = None,
) -> list[AuditView]:
    query = select(AuditLog).where(AuditLog.workspace_id == context.selected_workspace())
    if category == "enterprise_mcp_calls":
        registry: AuditActionRegistry = request.app.state.audit_actions
        query = query.where(AuditLog.action.in_(registry.enterprise_mcp_calls))
    if not context.is_fde_admin:
        query = query.where(
            ~AuditLog.action.startswith("mcp.fde."), ~AuditLog.action.startswith("fde.")
        )
    rows = db.scalars(query.order_by(AuditLog.id.desc()).limit(limit)).all()
    return [
        AuditView.model_validate(row).model_copy(
            update={
                "created_at": as_utc(row.created_at),
                "mcp_token_id": row.fde_mcp_token_id or row.mcp_token_id,
            }
        )
        for row in rows
    ]


@organization.get("/settings/model", response_model=ModelSettingsView)
def get_model_settings(request: Request, context: Admin, db: Database) -> ModelSettingsView:
    cipher: CredentialCipher = request.app.state.credential_cipher
    gateway: ModelGateway = request.app.state.model_gateway
    config, source = service.effective_model(db, context.selected_workspace(), cipher, gateway)
    return ModelSettingsView(**config.public_view(source))


@organization.put("/settings/model", status_code=204)
def update_model_settings(
    form: ModelSettingsInput, request: Request, context: Admin, db: Database
) -> None:
    workspace_id = context.selected_workspace()
    cipher: CredentialCipher = request.app.state.credential_cipher
    gateway: ModelGateway = request.app.state.model_gateway
    service.save_model(db, workspace_id, form, cipher, gateway)
    service.audit(db, context.user_id, workspace_id, "model.update")
    db.commit()


@organization.post("/settings/model/test", response_model=ConnectionView)
def test_model_connection(request: Request, context: Admin, db: Database) -> ConnectionView:
    workspace_id = context.selected_workspace()
    cipher: CredentialCipher = request.app.state.credential_cipher
    gateway: ModelGateway = request.app.state.model_gateway
    config, _ = service.effective_model(db, workspace_id, cipher, gateway)
    db.rollback()
    success = gateway.test_connection(config)
    service.audit(
        db, context.user_id, workspace_id, "model.test.success" if success else "model.test.failure"
    )
    db.commit()
    return ConnectionView(success=success)


router.include_router(auth)
router.include_router(organization)
