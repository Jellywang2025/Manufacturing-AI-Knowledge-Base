import json
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from pydantic import Field, JsonValue, SecretStr, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    active_user,
    background_web_context,
    require_fde_admin,
    require_fresh_web_authority,
)
from app.decision_ports import Provider
from app.modules.im.adapters import provider
from app.modules.im.models import ImConfig, ImDepartment, ImEmployee, ImHistory
from app.modules.im.proofs import decode_key
from app.modules.im.provider import Credentials, Directory, PlatformError
from app.modules.system.audit import audit
from app.modules.system.models import DataScope, User, Workspace, utc_now
from app.modules.system.schemas import Id, Input, Label

Admin = Annotated[PermissionContext, Depends(require_fde_admin)]
Secret = Annotated[SecretStr, Field(min_length=1, max_length=256)]


class ProviderInput(Input):
    tenant_id: Label
    app_id: Label
    app_secret: Secret
    callback_token: Secret
    encoding_key: Secret | None = None
    redirect_uri: Annotated[str, StringConstraints(max_length=400)]
    card_template_id: Label | None = None


class ActivationInput(Input):
    user_id: Id
    role_ids: Annotated[list[Id], Field(min_length=1, max_length=200)]
    data_scope: DataScope


def denied() -> HTTPException:
    return HTTPException(403, "当前办公账号未获授权，请联系管理员")


def get_config(
    db: Session, workspace: int, kind: Provider, *, lock: bool = False
) -> ImConfig | None:
    query = select(ImConfig).where(ImConfig.workspace_id == workspace, ImConfig.provider == kind)
    if lock:
        query = query.with_for_update()
    return db.scalar(query.execution_options(populate_existing=True))


def history(
    db: Session,
    workspace: int,
    actor: int | None,
    kind: str,
    title: str,
    status: str,
    detail: dict[str, JsonValue],
    config: int | None = None,
) -> ImHistory:
    row = ImHistory(
        workspace_id=workspace,
        config_id=config,
        kind=kind,
        title=title,
        status=status,
        actor_id=actor,
        detail=detail,
    )
    db.add(row)
    return row


def config_view(row: ImConfig) -> dict[str, Any]:
    return {
        "id": row.id,
        "provider": row.provider,
        "tenant_id": row.tenant_id,
        "app_id": row.app_id,
        "redirect_uri": row.redirect_uri,
        "card_template_id": row.template_id,
        "enabled": row.enabled,
        "synced_at": row.synced_at,
    }


def employee_view(row: ImEmployee) -> dict[str, Any]:
    return {
        "id": row.id,
        "external_id": row.external_id,
        "name": row.name,
        "department_ids": row.department_ids,
        "available": row.available,
        "status": row.status,
        "user_id": row.user_id,
        "role_ids": row.role_ids,
        "data_scope": row.data_scope,
        "updated_at": row.updated_at,
    }


def validate_config(request: Request, kind: Provider, form: ProviderInput) -> str:
    key = form.encoding_key.get_secret_value() if form.encoding_key else ""
    try:
        parsed = urlsplit(form.redirect_uri)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        request_origin = f"{request.url.scheme}://{request.url.netloc}"
        origins = {*request.app.state.settings.cors_allowed_origins, request_origin}
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or "\\" in form.redirect_uri
            or parsed.path != f"/im/oauth/{kind}/callback"
            or origin not in origins
            or any(ch.isspace() for ch in form.redirect_uri)
        ):
            raise ValueError
        if kind == "wecom":
            decode_key(key)
            if not form.app_id.isascii() or not form.app_id.isdecimal() or len(form.app_id) > 10:
                raise ValueError
        if kind == "feishu" and not key:
            raise ValueError
        if any(
            ch in secret
            for ch in "\r\n\x00"
            for secret in (key, form.callback_token.get_secret_value())
        ):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "应用标识、回调设置或回跳地址无效") from None
    return key


def _lock_workspace(db: Session, admin: PermissionContext) -> int:
    workspace = admin.selected_workspace()
    db.execute(
        select(Workspace.id).where(Workspace.id == workspace).with_for_update(key_share=True)
    )
    require_fresh_web_authority(db, admin)
    return workspace


def save_config(
    db: Session,
    admin: PermissionContext,
    request: Request,
    kind: Provider,
    form: ProviderInput,
) -> dict[str, Any]:
    key = validate_config(request, kind, form)
    workspace = _lock_workspace(db, admin)
    row = get_config(db, workspace, kind, lock=True)
    before = config_view(row) if row is not None else None
    if row is None:
        row = ImConfig(workspace_id=workspace, provider=kind, revision=0, directory_revision=1)
        db.add(row)
    elif (row.tenant_id, row.app_id) != (form.tenant_id, form.app_id):
        row.directory_revision += 1
        row.synced_at = None
        row.sync_id = None
    row.tenant_id, row.app_id, row.redirect_uri = form.tenant_id, form.app_id, form.redirect_uri
    row.template_id, row.enabled = form.card_template_id, True
    row.revision += 1
    row.secrets = request.app.state.credential_cipher.encrypt(
        json.dumps(
            {
                "secret": form.app_secret.get_secret_value(),
                "token": form.callback_token.get_secret_value(),
                "key": key,
            }
        )
    )
    db.flush()
    history(
        db,
        workspace,
        admin.user_id,
        "provider",
        f"{kind} 应用配置",
        "enabled",
        {
            "before": _config_history(before),
            "after": _config_history(config_view(row)),
        },
        row.id,
    )
    audit(db, admin.user_id, workspace, "im.provider.configure", row.id)
    db.commit()
    return config_view(row)


def _config_history(data: dict[str, Any] | None) -> dict[str, JsonValue] | None:
    return {key: value for key, value in data.items() if key != "synced_at"} if data else None


def disable_config(db: Session, admin: PermissionContext, kind: Provider) -> None:
    workspace = _lock_workspace(db, admin)
    row = get_config(db, workspace, kind, lock=True)
    if row is None:
        raise HTTPException(404, "未配置办公平台")
    if row.enabled:
        row.enabled = False
        row.revision += 1
        row.directory_revision += 1
        row.synced_at = None
        row.sync_id = None
        history(
            db, workspace, admin.user_id, "provider", f"{kind} 应用配置", "disabled", {}, row.id
        )
        audit(db, admin.user_id, workspace, "im.provider.disable", row.id)
    db.commit()


def binding_context(db: Session, config: ImConfig, row: ImEmployee) -> PermissionContext:
    if (
        not config.enabled
        or row.config_id != config.id
        or row.directory_revision != config.directory_revision
        or not row.available
        or row.status != "active"
        or row.user_id is None
        or not row.role_ids
    ):
        raise denied()
    context = background_web_context(
        db, config.workspace_id, row.user_id, role_limit=tuple(row.role_ids)
    )
    if (
        context.is_fde_admin
        or context.dept_id is None
        or context.dept_id != row.dept_id
        or set(context.role_ids) != set(row.role_ids)
        or context.data_scope != row.data_scope
    ):
        raise denied()
    return context


def change_binding(
    db: Session,
    admin: PermissionContext,
    employee_id: int,
    form: ActivationInput | None,
) -> dict[str, Any]:
    workspace = _lock_workspace(db, admin)
    row = db.scalar(
        select(ImEmployee)
        .join(ImConfig, ImConfig.id == ImEmployee.config_id)
        .where(
            ImEmployee.id == employee_id,
            ImConfig.workspace_id == workspace,
            ImConfig.enabled,
            ImEmployee.directory_revision == ImConfig.directory_revision,
        )
        .with_for_update(of=ImEmployee)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise HTTPException(404, "外部成员不存在")
    previous = _binding_history(row)
    if form is None:
        revoke_binding(row)
    else:
        if not row.available:
            raise denied()
        user = db.get(User, form.user_id, populate_existing=True)
        if (
            user is None
            or user.workspace_id != workspace
            or user.is_fde_admin
            or user.dept_id is None
            or user.must_change_password
            or not active_user(db, user)
        ):
            raise denied()
        context = background_web_context(db, workspace, user.id, role_limit=tuple(form.role_ids))
        if set(context.role_ids) != set(form.role_ids) or context.data_scope != form.data_scope:
            raise denied()
        if (
            db.scalar(
                select(ImEmployee.id).where(
                    ImEmployee.config_id == row.config_id,
                    ImEmployee.directory_revision == row.directory_revision,
                    ImEmployee.user_id == user.id,
                    ImEmployee.id != row.id,
                )
            )
            is not None
        ):
            raise HTTPException(409, "该本地账号已关联同平台的其他成员")
        row.user_id, row.dept_id, row.data_scope = user.id, user.dept_id, form.data_scope
        row.role_ids, row.status = sorted(set(form.role_ids)), "active"
        row.revision += 1
    row.updated_at = utc_now()
    history(
        db,
        workspace,
        admin.user_id,
        "binding",
        row.name,
        row.status,
        {
            "employee_id": row.id,
            "before": previous,
            "after": _binding_history(row),
        },
        row.config_id,
    )
    audit(
        db,
        admin.user_id,
        workspace,
        "im.binding.activate" if form else "im.binding.disable",
        row.id,
    )
    db.commit()
    return employee_view(row)


def _binding_history(row: ImEmployee) -> dict[str, JsonValue]:
    return {
        "status": row.status,
        "user_id": row.user_id,
        "role_ids": list(row.role_ids),
        "data_scope": row.data_scope,
    }


def revoke_binding(row: ImEmployee) -> None:
    if row.status != "disabled" or row.user_id is not None:
        row.revision += 1
    row.status, row.user_id, row.dept_id, row.data_scope, row.role_ids = (
        "disabled",
        None,
        None,
        None,
        [],
    )


def apply_directory(
    db: Session,
    config: ImConfig,
    directory: Directory,
    actor: int | None,
) -> dict[str, JsonValue]:
    department_filter = (
        ImDepartment.config_id == config.id,
        ImDepartment.directory_revision == config.directory_revision,
    )
    departments = {
        row.external_id: row for row in db.scalars(select(ImDepartment).where(*department_filter))
    }
    for key, entry in directory.departments.items():
        row = departments.pop(key, None)
        if row is None:
            row = ImDepartment(
                config_id=config.id, directory_revision=config.directory_revision, external_id=key
            )
            db.add(row)
        row.name, row.parent_id, row.available = entry.name[:160], entry.parent, True
    for row in departments.values():
        row.available = False

    rows = db.scalars(
        select(ImEmployee)
        .where(
            ImEmployee.config_id == config.id,
            ImEmployee.directory_revision == config.directory_revision,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    previous = {row.external_id: row for row in rows}
    disabled = added = moved = 0
    for key, entry in directory.employees.items():
        row = previous.pop(key, None)
        assigned_departments = sorted(set(entry.departments))
        department_changed = row is not None and set(row.department_ids) != set(
            assigned_departments
        )
        if row is None:
            added += 1
            row = ImEmployee(
                config_id=config.id,
                directory_revision=config.directory_revision,
                external_id=key,
                revision=1,
                status="pending",
                role_ids=[],
            )
            db.add(row)
        row.name, row.available = entry.name[:160], entry.available
        row.department_ids, row.updated_at = assigned_departments, utc_now()
        if not entry.available:
            _directory_revoke(db, config, row, actor, "平台成员已停用或离职")
            disabled += 1
        elif department_changed and row.status == "active":
            _directory_revoke(db, config, row, actor, "平台部门已变更，请核对本地岗位后重新激活")
            moved += 1
    for row in previous.values():
        _directory_revoke(db, config, row, actor, "本次目录未返回该成员")
        row.available, row.updated_at = False, utc_now()
        disabled += 1
    return {
        "departments": len(directory.departments),
        "employees": len(directory.employees),
        "disabled": disabled,
        "added": added,
        "recheck_membership": moved,
    }


def _directory_revoke(
    db: Session, config: ImConfig, row: ImEmployee, actor: int | None, reason: str
) -> None:
    if row.status != "active":
        revoke_binding(row)
        return
    previous = _binding_history(row)
    revoke_binding(row)
    history(
        db,
        config.workspace_id,
        actor,
        "binding",
        row.name,
        row.status,
        {
            "employee_id": row.id,
            "reason": reason,
            "before": previous,
            "after": _binding_history(row),
        },
        config.id,
    )


def sync_directory(db: Session, admin: PermissionContext, request: Request, kind: Provider) -> int:
    workspace = admin.selected_workspace()
    row = get_config(db, workspace, kind)
    if row is None or not row.enabled:
        raise HTTPException(404, "未配置启用的办公平台")
    credentials = Credentials.read(row, request.app.state.credential_cipher)
    run = history(db, workspace, admin.user_id, "sync", f"{kind} 通讯录同步", "running", {}, row.id)
    db.commit()
    run_id = run.id
    try:
        directory = provider(request.app, credentials).directory()
    except (PlatformError, KeyError, AttributeError, TypeError, ValueError):
        run.status = "failed"
        run.detail = {"message": "平台通讯录读取失败，可重新同步"}
        db.commit()
        raise HTTPException(502, "平台通讯录读取失败，可重新同步") from None
    try:
        _lock_workspace(db, admin)
    except HTTPException:
        db.rollback()
        original = db.get(ImHistory, run_id)
        if original is not None and original.status == "running":
            original.status = "cancelled"
            original.detail = {"message": "发起会话已经失效，同步未写入目录"}
            db.commit()
        raise
    current = get_config(db, workspace, kind, lock=True)
    if (
        current is None
        or current.revision != credentials.revision
        or (current.sync_id or 0) > run.id
    ):
        run.status = "superseded"
        db.commit()
        raise HTTPException(409, "平台配置或同步批次已变化，请刷新")
    run.detail = apply_directory(db, current, directory, admin.user_id)
    run.status, current.synced_at, current.sync_id = "succeeded", utc_now(), run.id
    audit(db, admin.user_id, workspace, "im.directory.sync", run.id)
    db.commit()
    return run.id
