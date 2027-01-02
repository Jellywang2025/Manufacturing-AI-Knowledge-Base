from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.decision_ports import ActivationCard, ActivationCommand, fresh_actor
from app.modules.rule_assets.access import (
    ACTIVATE,
    READ,
    lock_asset,
    require_author,
    require_decider,
)
from app.modules.rule_assets.models import Asset, AssetEvent, AssetVersion
from app.modules.rule_assets.schemas import (
    AssetFields,
    DisableCommand,
    EditAsset,
    NewAsset,
    validate_content,
)
from app.modules.system.audit import audit
from app.modules.system.models import as_utc, utc_now

ACTIONS = {
    "rule.asset.create": "新建规则或指导书草案",
    "rule.asset.edit": "修订规则或指导书",
    "rule.asset.submit": "提交待激活",
    "rule.asset.activate": "激活规则或指导书",
    "rule.asset.decline": "暂不启用规则或指导书",
    "rule.asset.return": "退回规则或指导书微调",
    "rule.asset.disable": "停用规则或指导书",
    "rule.asset.rejected": "拒绝变更规则或指导书",
    "rule.exception.grant": "登记本单特批",
    "rule.exception.revoke": "撤销本单特批",
}


def mark_rule_change(db: Session, asset: Asset) -> None:
    if asset.kind == "rule":
        db.info.setdefault("harness_rule_changes", set()).add((asset.workspace_id, asset.object_type))


def card(asset: Asset, title: str | None = None) -> ActivationCard:
    return ActivationCard(
        workspace_id=asset.workspace_id, asset_id=asset.id, version=asset.version,
        kind=asset.kind, object_type=asset.object_type, title=title if title is not None else asset.title,
        summary=asset.summary,
        status=asset.status, created_at=as_utc(asset.updated_at),
    )


def actor_id(context: PermissionContext) -> int:
    if context.user_id is None:
        raise HTTPException(401, "登录凭证无效或已过期")
    return context.user_id


def record(
    db: Session, asset: Asset, actor: int, action: str, *, reason: str | None = None,
    published: AssetVersion | None = None,
) -> None:
    version, title = (published.version, published.title) if published is not None else (asset.version, asset.title)
    db.add(AssetEvent(
        asset_id=asset.id, workspace_id=asset.workspace_id, kind=asset.kind, version=version,
        title=title, action=action, status=asset.status, reason=reason, actor_id=actor,
        created_at=asset.updated_at,
    ))
    audit(db, actor, asset.workspace_id, f"rule.asset.{action}", asset.id, after={
        "version": asset.version, "status": asset.status,
    })


def save_snapshot(db: Session, asset: Asset, actor: int, form: AssetFields) -> None:
    db.add(AssetVersion(
        workspace_id=asset.workspace_id, asset_id=asset.id, kind=asset.kind,
        version=asset.version, title=form.title, summary=form.summary, content=form.content.model_dump(mode="json"),
        actor_id=actor, created_at=asset.updated_at,
    ))


def stage_asset(
    db: Session, workspace: int, actor: int, form: NewAsset, now: datetime, *,
    source: str = "factory", status: str = "draft",
) -> Asset:
    active = status == "active"
    asset = Asset(
        workspace_id=workspace, kind=form.kind, object_type=form.object_type, title=form.title, summary=form.summary,
        source=source, status=status, version=1, active_version=1 if active else None,
        created_at=now, updated_at=now, activated_at=now if active else None,
    )
    db.add(asset)
    db.flush()
    save_snapshot(db, asset, actor, form)
    record(db, asset, actor, "create")
    if active:
        record(db, asset, actor, "activate")
    elif status == "pending":
        record(db, asset, actor, "submit")
    return asset


def create_asset(db: Session, context: PermissionContext, form: NewAsset) -> ActivationCard:
    require_author(context)
    current = fresh_actor(db, context, READ)
    require_author(current)
    return card(stage_asset(db, current.selected_workspace(), actor_id(current), form, utc_now()))


def check_version(asset: Asset, version: int, statuses: set[str]) -> None:
    if asset.source != "factory" or asset.version != version or asset.status not in statuses:
        raise HTTPException(409, "资产状态或版本已变化，请刷新后重试")


def edit_asset(db: Session, context: PermissionContext, asset_id_: int, form: EditAsset) -> ActivationCard:
    require_author(context)
    asset, title = lock_asset(db, context, asset_id_, READ)
    check_version(asset, form.version, {"draft", "returned", "declined", "active", "disabled"})
    try:
        validate_content(asset.kind, asset.object_type, form.content)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    # 停用后的旧版本保留历史，但提交新草案不恢复旧规则。
    asset.version += 1
    asset.title, asset.summary = form.title, form.summary
    asset.status, asset.updated_at = "draft", utc_now()
    actor = actor_id(context)
    save_snapshot(db, asset, actor, form)
    record(db, asset, actor, "edit")
    return card(asset, title)


def submit_asset(db: Session, context: PermissionContext, asset_id_: int, version: int) -> ActivationCard:
    require_author(context)
    asset, title = lock_asset(db, context, asset_id_, READ)
    check_version(asset, version, {"draft"})
    asset.status, asset.updated_at = "pending", utc_now()
    record(db, asset, actor_id(context), "submit")
    return card(asset, title)


def decide_asset(db: Session, context: PermissionContext, asset_id_: int, command: ActivationCommand) -> ActivationCard:
    require_decider(context)
    if command.reason and "\x00" in command.reason:
        raise HTTPException(422, "处置意见格式不正确")
    asset, title = lock_asset(db, context, asset_id_, ACTIVATE)
    check_version(asset, command.version, {"pending"})
    asset.status = {"activate": "active", "return": "returned", "decline": "declined"}[command.action]
    asset.updated_at = utc_now()
    if command.action == "activate":
        asset.active_version = asset.version
        asset.activated_at = asset.updated_at
        mark_rule_change(db, asset)
    record(db, asset, actor_id(context), command.action, reason=command.reason)
    return card(asset, title)


def disable_asset(db: Session, context: PermissionContext, asset_id_: int, command: DisableCommand) -> ActivationCard:
    permission = READ if context.is_fde_admin else ACTIVATE
    if not context.is_fde_admin:
        require_decider(context)
    asset, title = lock_asset(db, context, asset_id_, permission)
    check_version(asset, command.version, {"draft", "pending", "returned", "declined", "active"})
    if command.expected_status is not None and asset.status != command.expected_status:
        raise HTTPException(409, "资产状态或版本已变化，请刷新后重试")
    published = None
    if asset.active_version is not None:
        if context.is_fde_admin:
            raise HTTPException(403, "仅企业决策者可停用已生效版本")
        published = db.scalar(select(AssetVersion).where(
            AssetVersion.asset_id == asset.id, AssetVersion.version == asset.active_version,
        ))
        asset.active_version = None
        asset.activated_at = None
        mark_rule_change(db, asset)
    asset.status, asset.updated_at = "disabled", utc_now()
    record(db, asset, actor_id(context), "disable", published=published)
    return card(asset, title)
