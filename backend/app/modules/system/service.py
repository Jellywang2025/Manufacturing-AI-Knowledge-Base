import json
from collections.abc import Callable, Sequence
from typing import Literal

from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import bindparam, delete, or_, select, text, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.crypto import CredentialCipher, mask_secret
from app.core.policy import active_department, active_user, descendants
from app.core.security import WebSession, hash_password, issue_mcp_token, verify_password
from app.infra.model_gateway import (
    ModelConfig,
    ModelGateway,
    contains_model_key,
    validate_model_url,
    validate_visual_url,
)
from app.modules.system.audit import audit as audit  # noqa: PLC0414 - 保留存量调用入口
from app.modules.system.models import (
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
    WebSessionRevocation,
    Workspace,
    as_utc,
    utc_now,
)
from app.modules.system.schemas import (
    DepartmentInput,
    DepartmentView,
    McpTokenInput,
    ModelKind,
    ModelSettingsInput,
    RoleInput,
    RoleView,
    UserInput,
    UserUpdate,
    UserView,
)

type WorkspaceCreatedHook = Callable[[Session, Workspace], None]
type LifecycleAction = Literal["enable", "disable", "delete"]
MODEL_CONFIG_KEY = "llm.model"
MODEL_CONFIG_KEYS: dict[ModelKind, str] = {
    "chat": MODEL_CONFIG_KEY,
    "vision": "llm.vision",
    "embedding": "llm.embedding",
}
_WORKSPACE_MODEL_SLOTS = select(SystemConfig.key, SystemConfig.encrypted_value).where(
    SystemConfig.workspace_id == bindparam("model_workspace"),
)
_EFFECTIVE_MODEL_SLOTS = _WORKSPACE_MODEL_SLOTS.where(
    SystemConfig.key.in_((MODEL_CONFIG_KEYS["chat"], MODEL_CONFIG_KEYS["embedding"])),
)
_STORED_MODEL_SLOT = _WORKSPACE_MODEL_SLOTS.with_only_columns(SystemConfig.encrypted_value).where(
    SystemConfig.key == bindparam("model_slot")
)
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


def change_password(db: Session, user: User, old: str, new: str) -> None:
    if not verify_password(old, user.password_hash):
        raise HTTPException(403, "原密码不正确")
    if old == new:
        raise HTTPException(400, "新密码必须不同于原密码")
    password_hash = hash_password(new)
    current = lock_session_owner(db, user)
    before = {
        "auth_version": current.auth_version,
        "must_change_password": current.must_change_password,
    }
    current.password_hash = password_hash
    current.must_change_password = False
    current.auth_version += 1
    audit(
        db,
        current.id,
        current.workspace_id,
        "auth.change_password",
        before=before,
        after={"auth_version": current.auth_version, "must_change_password": False},
    )
    db.commit()


def lock_organization(db: Session, workspace_id: int | None) -> None:
    if workspace_id is not None and db.get_bind().dialect.name == "postgresql":
        # 组织写入与发证共用空间事务锁。发布和落仓使用各自的锁命名空间。
        db.execute(
            text("SELECT pg_advisory_xact_lock(73572100, :workspace)"), {"workspace": workspace_id}
        )


def lock_bound_tokens(
    db: Session, user_ids: set[int], role_ids: set[int] | None = None
) -> Sequence[McpToken]:
    if not user_ids and not role_ids:
        return ()
    return db.scalars(
        select(McpToken)
        .where(
            McpToken.revoked_at.is_(None),
            or_(McpToken.bound_user_id.in_(user_ids), McpToken.bound_role_id.in_(role_ids or ())),
        )
        .order_by(McpToken.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()


def revoke_tokens(tokens: Sequence[McpToken]) -> None:
    now = utc_now()
    for token in tokens:
        token.revoked_at = now


def invalidate_users(db: Session, user_ids: set[int]) -> None:
    if user_ids:
        db.scalars(
            select(User.id).where(User.id.in_(user_ids)).order_by(User.id).with_for_update()
        ).all()
        db.execute(
            update(User).where(User.id.in_(user_ids)).values(auth_version=User.auth_version + 1)
        )
        if notify := db.info.get("assignees_changed"):
            notify(db, user_ids)


def lock_session_owner(db: Session, user: User) -> User:
    user_id, version = user.id, user.auth_version
    lock_organization(db, user.workspace_id)
    # 企业协议先锁令牌再锁使用者。撤权遵循同一顺序。
    tokens = lock_bound_tokens(db, {user_id})
    current = db.get(User, user_id, with_for_update=True, populate_existing=True)
    if current is None or current.auth_version != version or not active_user(db, current):
        raise HTTPException(401, "登录凭证无效或已过期", headers={"WWW-Authenticate": "Bearer"})
    revoke_tokens(tokens)
    return current


def logout(
    db: Session, user: User, workspace_id: int | None, session: WebSession, *,
    revoke_delegations: Callable[[Session, str], None],
) -> None:
    lock_organization(db, user.workspace_id)
    current = db.get(User, user.id, with_for_update=True, populate_existing=True)
    if current is None or current.auth_version != session.version or not active_user(db, current):
        raise HTTPException(401, "登录凭证无效或已过期", headers={"WWW-Authenticate": "Bearer"})
    # 独立委托的撤回与本次退出原子提交，不能随过期登录凭据的清理而消失。
    revoke_delegations(db, session.identifier)
    db.execute(delete(WebSessionRevocation).where(WebSessionRevocation.expires_at <= utc_now()))
    if db.get(WebSessionRevocation, session.identifier) is None:
        db.add(WebSessionRevocation(identifier=session.identifier, expires_at=session.expires_at))
        audit(
            db, current.id, workspace_id if current.is_fde_admin else current.workspace_id,
            "auth.logout",
        )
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
    if record is None or (
        isinstance(record, (Department, Role, User)) and record.deleted_at is not None
    ):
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
            is_active=role.is_active,
            disabled_at=role.disabled_at,
            deleted_at=role.deleted_at,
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
                Department.deleted_at.is_(None),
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


def role_members(db: Session, role_id: int) -> set[int]:
    return set(db.scalars(select(UserRole.user_id).where(UserRole.role_id == role_id)))


def is_role_grant_changed(before: RoleView, form: RoleInput) -> bool:
    return (
        before.data_scope != form.data_scope
        or set(before.permissions) != set(form.permissions)
        or set(before.custom_dept_ids) != set(form.custom_dept_ids)
    )


def update_role(db: Session, workspace_id: int, role: Role, form: RoleInput) -> RoleView:
    before = role_views(db, [role])[0]
    if is_role_grant_changed(before, form):
        affected = role_members(db, role.id)
        tokens = lock_bound_tokens(db, affected)
        db.scalar(select(Role.id).where(Role.id == role.id).with_for_update())
        invalidate_users(db, affected)
        revoke_tokens(tokens)
    return role_views(db, [save_role(db, workspace_id, form, role)])[0]


def update_lifecycle(record: User | Department | Role, action: LifecycleAction) -> bool:
    enabled = action == "enable"
    if action != "delete" and record.is_active == enabled:
        return False
    now = utc_now()
    record.is_active = enabled
    record.disabled_at = None if enabled else (record.disabled_at or now)
    if action == "delete":
        record.deleted_at = now
    return True


def change_role_lifecycle(db: Session, role: Role, action: LifecycleAction) -> RoleView:
    affected = role_members(db, role.id)
    if action == "delete" and (
        affected
        or db.scalar(
            select(McpToken.id)
            .where(
                McpToken.bound_role_id == role.id,
                McpToken.revoked_at.is_(None),
                McpToken.expires_at > utc_now(),
            )
            .limit(1)
        )
        is not None
    ):
        raise HTTPException(409, "角色仍被员工或有效令牌使用")
    if action == "delete" or role.is_active != (action == "enable"):
        tokens = lock_bound_tokens(db, affected, {role.id})
        db.scalar(select(Role.id).where(Role.id == role.id).with_for_update())
        invalidate_users(db, affected)
        revoke_tokens(tokens)
        update_lifecycle(role, action)
    return role_views(db, [role])[0]


def department_path(department: Department) -> set[int]:
    return {int(part) for part in department.ancestors.split(",") if part != "0"}


def department_parent(db: Session, workspace_id: int, parent_id: int | None) -> str:
    if parent_id is None:
        return "0"
    parent = find_in_workspace(db, Department, workspace_id, parent_id)
    if not active_department(db, workspace_id, parent_id):
        raise HTTPException(409, "上级部门已停用")
    return f"{parent.ancestors},{parent_id}"


def invalidate_department_permissions(
    db: Session, workspace_id: int, dept_ids: set[int], parents: set[int]
) -> None:
    child_scope_roles = (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.workspace_id == workspace_id, Role.data_scope == DataScope.DEPT_AND_CHILD)
    )
    custom_scope_roles = set(
        db.scalars(
            select(Role.id)
            .join(RoleDepartment, RoleDepartment.role_id == Role.id)
            .where(Role.workspace_id == workspace_id, RoleDepartment.dept_id.in_(dept_ids))
        )
    )
    affected = set(
        db.scalars(
            select(User.id).where(
                User.workspace_id == workspace_id,
                or_(
                    User.dept_id.in_(dept_ids),
                    User.dept_id.in_(parents) & User.id.in_(child_scope_roles),
                    User.id.in_(
                        select(UserRole.user_id).where(UserRole.role_id.in_(custom_scope_roles))
                    ),
                ),
            )
        )
    )
    tokens = lock_bound_tokens(db, affected, custom_scope_roles)
    invalidate_users(db, affected)
    revoke_tokens(tokens)


def update_department(db: Session, department: Department, form: DepartmentInput) -> DepartmentView:
    workspace = department.workspace_id
    if department.parent_id != form.parent_id:
        nested = descendants(db, workspace, department.id)
        next_path = department_parent(db, workspace, form.parent_id)
        if str(department.id) in next_path.split(","):
            raise HTTPException(409, "不能把部门移动到自身或下级部门")
        previous_path = department.ancestors
        next_parents = {int(part) for part in next_path.split(",") if part != "0"}
        invalidate_department_permissions(
            db,
            workspace,
            {department.id, *(child.id for child in nested)},
            department_path(department) ^ next_parents,
        )
        department.parent_id = form.parent_id
        department.ancestors = next_path
        for child in nested:
            child.ancestors = next_path + child.ancestors[len(previous_path) :]
    department.name = form.name
    return DepartmentView.model_validate(department)


def change_department_lifecycle(
    db: Session, department: Department, action: LifecycleAction
) -> DepartmentView:
    workspace = department.workspace_id
    nested = descendants(db, workspace, department.id)
    if action == "enable":
        department_parent(db, workspace, department.parent_id)
    if action == "delete" and (
        any(child.deleted_at is None for child in nested)
        or db.scalar(
            select(User.id).where(User.dept_id == department.id, User.deleted_at.is_(None)).limit(1)
        )
        is not None
        or db.scalar(
            select(RoleDepartment.role_id)
            .join(Role, Role.id == RoleDepartment.role_id)
            .where(RoleDepartment.dept_id == department.id, Role.deleted_at.is_(None))
            .limit(1)
        )
        is not None
    ):
        raise HTTPException(409, "请先迁移部门下的组织成员和授权")
    if action == "delete" or department.is_active != (action == "enable"):
        invalidate_department_permissions(
            db,
            workspace,
            {department.id, *(child.id for child in nested)},
            department_path(department),
        )
        update_lifecycle(department, action)
    return DepartmentView.model_validate(department)


def user_views(db: Session, users: Sequence[User]) -> list[UserView]:
    roles: dict[int, list[Role]] = {user.id: [] for user in users}
    if roles:
        for user_id, role in db.execute(
            select(UserRole.user_id, Role)
            .join(Role, Role.id == UserRole.role_id)
            .where(UserRole.user_id.in_(roles))
            .order_by(UserRole.role_id)
        ):
            roles[user_id].append(role)
    return [
        UserView(
            id=user.id,
            username=user.username,
            display_name=user.display_name,
            workspace_id=user.workspace_id,
            dept_id=user.dept_id,
            role_ids=[role.id for role in roles[user.id]],
            role_names=[role.name for role in roles[user.id]],
            data_scopes=[
                scope
                for scope in DataScope
                if any(role.data_scope == scope and role.is_active for role in roles[user.id])
            ],
            is_active=user.is_active,
            disabled_at=user.disabled_at,
            deleted_at=user.deleted_at,
        )
        for user in users
    ]


def validate_membership(db: Session, workspace_id: int, dept_id: int, role_ids: set[int]) -> None:
    if not active_department(db, workspace_id, dept_id):
        raise HTTPException(404, "当前工作空间中找不到启用的部门")
    if role_ids != set(
        db.scalars(
            select(Role.id).where(
                Role.workspace_id == workspace_id,
                Role.id.in_(role_ids),
                Role.is_active,
                Role.deleted_at.is_(None),
            )
        )
    ):
        raise HTTPException(404, "当前工作空间中找不到启用的所选角色")


def create_user(db: Session, workspace_id: int, form: UserInput) -> User:
    role_ids = set(form.role_ids)
    validate_membership(db, workspace_id, form.dept_id, role_ids)
    user = User(
        workspace_id=workspace_id,
        dept_id=form.dept_id,
        username=form.username,
        display_name=form.display_name,
        password_hash=hash_password(form.password.get_secret_value()),
    )
    db.add(user)
    db.flush()
    db.add_all(UserRole(user_id=user.id, role_id=role_id) for role_id in role_ids)
    db.flush()
    return user


def update_user(db: Session, workspace_id: int, current: User, form: UserUpdate) -> UserView:
    before = user_views(db, [current])[0]
    dept_id = form.dept_id if form.dept_id is not None else current.dept_id
    role_ids = set(before.role_ids if form.role_ids is None else form.role_ids)
    changed_assignment = dept_id != current.dept_id or role_ids != set(before.role_ids)
    if changed_assignment:
        if dept_id is None:
            raise HTTPException(422, "请选择部门")
        validate_membership(db, workspace_id, dept_id, role_ids)
    changed_identity = form.username is not None and form.username != current.username
    if changed_assignment or changed_identity:
        tokens = lock_bound_tokens(db, {current.id})
        invalidate_users(db, {current.id})
        revoke_tokens(tokens)
    if changed_assignment:
        current.dept_id = dept_id
        unassign_user_roles(db, current.id)
        db.add_all(UserRole(user_id=current.id, role_id=role_id) for role_id in role_ids)
    if form.username is not None:
        current.username = form.username
    if "display_name" in form.model_fields_set:
        current.display_name = form.display_name
    db.flush()
    return user_views(db, [current])[0]


def unassign_user_roles(db: Session, user_id: int) -> None:
    db.execute(delete(UserRole).where(UserRole.user_id == user_id))


def create_mcp_token(db: Session, workspace_id: int, form: McpTokenInput) -> tuple[McpToken, str]:
    if (form.bound_user_id is None) == (form.bound_role_id is None):
        raise HTTPException(422, "请选择一名员工或一个企业角色")
    if form.expires_at <= utc_now():
        raise HTTPException(422, "令牌有效期必须晚于当前时间")
    if form.bound_user_id is not None:
        user = find_in_workspace(db, User, workspace_id, form.bound_user_id)
        if user.is_fde_admin or user.must_change_password or not active_user(db, user):
            raise HTTPException(403, "令牌须绑定企业员工或企业角色")
    if form.bound_role_id is not None:
        role = find_in_workspace(db, Role, workspace_id, form.bound_role_id)
        if not role.is_active:
            raise HTTPException(409, "令牌须绑定启用的企业角色")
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
    db: Session,
    workspace_id: int,
    cipher: CredentialCipher,
    gateway: ModelGateway,
    kind: ModelKind | None = None,
) -> tuple[ModelConfig, str]:
    if kind == "vision":
        return stored_model(db, workspace_id, cipher, kind) or (
            gateway.visual_default,
            "environment",
        )
    if kind == "chat":
        return stored_model(db, workspace_id, cipher, kind) or (gateway.default, "environment")
    chat_key, embedding_key = MODEL_CONFIG_KEYS["chat"], MODEL_CONFIG_KEYS["embedding"]
    slots = dict(db.execute(_EFFECTIVE_MODEL_SLOTS, {"model_workspace": workspace_id}).tuples().all())
    chat, chat_source = _decode_model(slots.get(chat_key), cipher) or (
        gateway.default,
        "environment",
    )
    embedding = _decode_model(slots.get(embedding_key), cipher)
    if kind == "embedding":
        return embedding or (
            chat.model_copy(update={"model_name": gateway.embedding_model(chat)}),
            chat_source,
        )
    if embedding is not None:
        chat = chat.model_copy(update={"embedding_override": embedding[0]})
    return chat, chat_source


def stored_model(
    db: Session, workspace_id: int, cipher: CredentialCipher, kind: ModelKind
) -> tuple[ModelConfig, str] | None:
    encrypted = db.scalar(
        _STORED_MODEL_SLOT, {"model_workspace": workspace_id, "model_slot": MODEL_CONFIG_KEYS[kind]},
    )
    return _decode_model(encrypted, cipher)


def _decode_model(encrypted: str | None, cipher: CredentialCipher) -> tuple[ModelConfig, str] | None:
    if encrypted is None:
        return None
    try:
        return ModelConfig.model_validate_json(cipher.decrypt(encrypted)), "workspace"
    except ValueError:
        raise HTTPException(500, "无法读取模型配置，请联系管理员") from None


def candidate_model(
    db: Session,
    workspace_id: int,
    form: ModelSettingsInput,
    cipher: CredentialCipher,
    gateway: ModelGateway,
    kind: ModelKind,
) -> ModelConfig:
    try:
        validator = validate_visual_url if kind == "vision" else validate_model_url
        validator(form.base_url)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    key = form.api_key
    current, _ = effective_model(db, workspace_id, cipher, gateway, kind)
    if key is None:
        existing = stored_model(db, workspace_id, cipher, kind)
        key = SecretStr("") if kind == "embedding" and existing is None else current.api_key
        if key.get_secret_value() and current.base_url.rstrip("/") != form.base_url.rstrip("/"):
            raise HTTPException(422, "更换模型服务地址时，请重新录入 API Key 或清除凭据")
    secret = key.get_secret_value()
    previous_keys = [
        effective_model(db, workspace_id, cipher, gateway, slot)[0].api_key.get_secret_value()
        for slot in MODEL_CONFIG_KEYS
    ]
    if (
        "\r" in secret
        or "\n" in secret
        or any(
            contains_model_key(value, private)
            for value in (form.base_url, form.model_name)
            for private in [*previous_keys, secret]
        )
    ):
        raise HTTPException(422, "请在 API Key 输入框中单独填写有效凭据")
    return ModelConfig(base_url=form.base_url, model_name=form.model_name, api_key=key)


def save_model(
    db: Session, workspace_id: int, config: ModelConfig, cipher: CredentialCipher, kind: ModelKind
) -> None:
    key = MODEL_CONFIG_KEYS[kind]
    stored = db.get(SystemConfig, (workspace_id, key))
    encrypted = cipher.encrypt(
        json.dumps(
            {
                "base_url": config.base_url,
                "model_name": config.model_name,
                "api_key": config.api_key.get_secret_value(),
            }
        )
    )
    if stored is None:
        db.add(SystemConfig(workspace_id=workspace_id, key=key, encrypted_value=encrypted))
    else:
        stored.encrypted_value = encrypted
