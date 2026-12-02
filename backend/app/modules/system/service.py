import json
from collections.abc import Callable, Sequence

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.crypto import CredentialCipher, mask_secret
from app.core.security import hash_password, issue_mcp_token, verify_password
from app.infra.model_gateway import (
    ModelConfig,
    ModelGateway,
    contains_model_key,
    model_origin,
    validate_model_url,
)
from app.modules.system.models import (
    AuditLog,
    DataScope,
    Department,
    McpToken,
    Permission,
    Role,
    RoleDepartment,
    RolePermission,
    SystemConfig,
    User,
    UserRole,
    Workspace,
    as_utc,
    utc_now,
)
from app.modules.system.schemas import (
    McpTokenInput,
    ModelSettingsInput,
    RoleInput,
    RoleView,
    UserInput,
    UserView,
)

type WorkspaceCreatedHook = Callable[[Session, Workspace], None]
MODEL_CONFIG_KEY = "llm.model"
SYSTEM_PERMISSIONS = {
    "system:dept:read": "查看部门及下级",
    "system:dept:create": "创建部门",
    "system:role:read": "查看角色",
    "system:user:read": "查看企业用户",
    "system:audit:read": "查看审计日志",
}


def initialize_system(db: Session, settings: Settings, permissions: dict[str, str]) -> None:
    # 多进程同时启动时，序列化初始化并保持首次引导只执行一次。
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        db.connection().exec_driver_sql("SELECT pg_advisory_xact_lock(73572002)")
    if db.scalar(select(User.id).where(User.is_fde_admin).limit(1)) is None:
        username = settings.bootstrap_fde_admin_username.strip()
        password = settings.bootstrap_fde_admin_password.get_secret_value()
        if not 1 <= len(username) <= 80 or not 8 <= len(password) <= 256:
            raise ValueError("首次启动必须配置 FDE 超管用户名及 8–256 位初始密码")
        db.add(
            User(
                username=username,
                password_hash=hash_password(password),
                is_fde_admin=True,
                must_change_password=True,
            )
        )

    for code, name in (SYSTEM_PERMISSIONS | permissions).items():
        if db.get(Permission, code) is None:
            db.add(Permission(code=code, name=name))
    db.commit()


def audit(
    db: Session,
    actor_id: int | None,
    workspace_id: int | None,
    action: str,
    resource_id: int | None = None,
) -> None:
    db.add(
        AuditLog(
            user_id=actor_id, workspace_id=workspace_id, action=action, resource_id=resource_id
        )
    )


def change_password(db: Session, user: User, old: str, new: str) -> None:
    if not verify_password(old, user.password_hash):
        raise HTTPException(403, "原密码不正确")
    if old == new:
        raise HTTPException(400, "新密码必须不同于原密码")
    version = user.auth_version
    changed = db.scalar(
        update(User)
        .where(User.id == user.id, User.auth_version == version)
        .values(
            password_hash=hash_password(new), must_change_password=False, auth_version=version + 1
        )
        .returning(User.id)
    )
    if changed is None:
        raise HTTPException(409, "密码已更新，请重新登录")
    audit(db, user.id, user.workspace_id, "auth.change_password")
    db.commit()


def find_in_workspace[T: (Department, Role, User, McpToken)](
    db: Session,
    model: type[T],
    workspace_id: int,
    resource_id: int,
) -> T:
    record = db.scalar(
        select(model).where(model.id == resource_id, model.workspace_id == workspace_id)
    )
    if record is None:
        raise HTTPException(404, "当前工作空间中找不到该记录")
    return record


def role_views(db: Session, roles: Sequence[Role]) -> list[RoleView]:
    ids = [role.id for role in roles]
    selected: dict[int, list[int]] = {role_id: [] for role_id in ids}
    permissions: dict[int, list[str]] = {role_id: [] for role_id in ids}
    if ids:
        for role_id, dept_id in db.execute(
            select(RoleDepartment.role_id, RoleDepartment.dept_id)
            .where(RoleDepartment.role_id.in_(ids))
            .order_by(RoleDepartment.dept_id)
        ):
            selected[role_id].append(dept_id)
        for role_id, code in db.execute(
            select(RolePermission.role_id, RolePermission.permission_code)
            .where(RolePermission.role_id.in_(ids))
            .order_by(RolePermission.permission_code)
        ):
            permissions[role_id].append(code)
    return [
        RoleView(
            id=role.id,
            code=role.code,
            name=role.name,
            data_scope=DataScope(role.data_scope),
            permissions=permissions[role.id],
            custom_dept_ids=selected[role.id],
        )
        for role in roles
    ]


def save_role(db: Session, workspace_id: int, form: RoleInput, role: Role | None = None) -> Role:
    department_ids = set(form.custom_dept_ids)
    if (form.data_scope == DataScope.CUSTOM_DEPT) != bool(department_ids):
        raise HTTPException(422, "指定部门的数据范围需要选择部门")
    if department_ids != set(
        db.scalars(
            select(Department.id).where(
                Department.workspace_id == workspace_id,
                Department.id.in_(department_ids),
            )
        )
    ):
        raise HTTPException(404, "当前工作空间中找不到所选部门")
    permissions = set(form.permissions)
    if permissions != set(
        db.scalars(select(Permission.code).where(Permission.code.in_(permissions)))
    ):
        raise HTTPException(422, "存在未登记的操作权限")

    if role is None:
        role = Role(
            workspace_id=workspace_id,
            code=form.code,
            name=form.name,
            data_scope=form.data_scope.value,
        )
        db.add(role)
    else:
        role.code = form.code
        role.name = form.name
        role.data_scope = form.data_scope.value
    db.flush()
    db.execute(delete(RoleDepartment).where(RoleDepartment.role_id == role.id))
    db.execute(delete(RolePermission).where(RolePermission.role_id == role.id))
    db.add_all(RoleDepartment(role_id=role.id, dept_id=dept_id) for dept_id in department_ids)
    db.add_all(RolePermission(role_id=role.id, permission_code=code) for code in permissions)
    db.flush()
    return role


def user_views(db: Session, users: Sequence[User]) -> list[UserView]:
    role_ids: dict[int, list[int]] = {user.id: [] for user in users}
    if role_ids:
        for user_id, role_id in db.execute(
            select(UserRole.user_id, UserRole.role_id)
            .where(UserRole.user_id.in_(role_ids))
            .order_by(UserRole.role_id)
        ):
            role_ids[user_id].append(role_id)
    return [
        UserView(
            id=user.id,
            username=user.username,
            workspace_id=user.workspace_id,
            dept_id=user.dept_id,
            role_ids=role_ids[user.id],
        )
        for user in users
    ]


def create_user(db: Session, workspace_id: int, form: UserInput) -> User:
    find_in_workspace(db, Department, workspace_id, form.dept_id)
    role_ids = set(form.role_ids)
    if role_ids != set(
        db.scalars(select(Role.id).where(Role.workspace_id == workspace_id, Role.id.in_(role_ids)))
    ):
        raise HTTPException(404, "当前工作空间中找不到所选角色")
    user = User(
        workspace_id=workspace_id,
        dept_id=form.dept_id,
        username=form.username,
        password_hash=hash_password(form.password.get_secret_value()),
    )
    db.add(user)
    db.flush()
    db.add_all(UserRole(user_id=user.id, role_id=role_id) for role_id in role_ids)
    db.flush()
    return user


def create_mcp_token(db: Session, workspace_id: int, form: McpTokenInput) -> tuple[McpToken, str]:
    if (form.bound_user_id is None) == (form.bound_role_id is None):
        raise HTTPException(422, "请选择一名员工或一个企业角色")
    if form.expires_at <= utc_now():
        raise HTTPException(422, "令牌有效期必须晚于当前时间")
    if form.bound_user_id is not None:
        user = find_in_workspace(db, User, workspace_id, form.bound_user_id)
        if user.is_fde_admin:
            raise HTTPException(403, "令牌须绑定企业员工或企业角色")
    if form.bound_role_id is not None:
        find_in_workspace(db, Role, workspace_id, form.bound_role_id)
    plain, digest = issue_mcp_token()
    token = McpToken(
        workspace_id=workspace_id,
        name=form.name,
        bound_user_id=form.bound_user_id,
        bound_role_id=form.bound_role_id,
        token_hash=digest,
        token_mask=mask_secret(plain),
        expires_at=as_utc(form.expires_at),
    )
    db.add(token)
    db.flush()
    return token, plain


def effective_model(
    db: Session, workspace_id: int, cipher: CredentialCipher, gateway: ModelGateway
) -> tuple[ModelConfig, str]:
    stored = db.get(SystemConfig, (workspace_id, MODEL_CONFIG_KEY))
    if stored is None:
        return gateway.default, "environment"
    try:
        return ModelConfig.model_validate_json(cipher.decrypt(stored.encrypted_value)), "workspace"
    except ValueError:
        raise HTTPException(500, "无法读取模型配置，请联系管理员") from None


def save_model(
    db: Session,
    workspace_id: int,
    form: ModelSettingsInput,
    cipher: CredentialCipher,
    gateway: ModelGateway,
) -> None:
    try:
        validate_model_url(form.base_url)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    # PostgreSQL 中串行保存同一工作空间配置，避免同时首次覆盖时相互冲突。
    db.scalar(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    stored = db.get(SystemConfig, (workspace_id, MODEL_CONFIG_KEY))
    key = form.api_key
    if key is None:
        current, _ = effective_model(db, workspace_id, cipher, gateway)
        key = current.api_key
        if key.get_secret_value() and model_origin(current.base_url) != model_origin(form.base_url):
            raise HTTPException(422, "更换模型服务地址时，请重新录入 API Key 或清除凭据")
    secret = key.get_secret_value()
    if (
        "\r" in secret
        or "\n" in secret
        or any(contains_model_key(value, secret) for value in (form.base_url, form.model_name))
    ):
        raise HTTPException(422, "请在 API Key 输入框中单独填写有效凭据")
    encrypted = cipher.encrypt(
        json.dumps(
            {
                "base_url": form.base_url,
                "model_name": form.model_name,
                "api_key": secret,
            }
        )
    )
    if stored is None:
        db.add(
            SystemConfig(workspace_id=workspace_id, key=MODEL_CONFIG_KEY, encrypted_value=encrypted)
        )
    else:
        stored.encrypted_value = encrypted
