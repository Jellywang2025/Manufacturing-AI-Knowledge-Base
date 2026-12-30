from datetime import timedelta
from hashlib import sha256
from json import dumps, loads
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.decision_ports import fresh_actor
from app.modules.margin.service import workspace_guard
from app.modules.system.models import as_utc, utc_now
from app.modules.system.service import audit, lock_organization
from app.modules.transfer_pack.configuration import (
    add_configuration,
    changes_for,
    configuration,
    encode,
    validate_references,
)
from app.modules.transfer_pack.models import Transfer
from app.modules.transfer_pack.schemas import (
    PERMISSION,
    ApplyCommand,
    ExportCommand,
    HistoryDetail,
    HistoryEntry,
    Package,
    Preview,
    Receipt,
)
from app.spec07_ports import ActionsPort, JsonObject
from app.web_authority import WebAuthority

TTL = timedelta(minutes=30)
MAX_BYTES = 32 * 1024 * 1024
ACTIONS = {
    "transfer.export": "导出脱敏配置", "transfer.preview": "预览脱敏配置",
    "transfer.apply": "应用迁厂配置", "transfer.denied": "拒绝迁厂请求",
}


def workspace_for(context: PermissionContext) -> int:
    if not context.is_fde_admin or context.user_id is None:
        raise HTTPException(403, "迁厂配置由 FDE 管理")
    return context.selected_workspace()


def fresh(db: Session, initial: PermissionContext) -> PermissionContext:
    fresh_actor(db, initial, PERMISSION)
    result = WebAuthority.capture(initial).recheck(db, lock_binding=True)
    workspace_for(result)
    return result


def canonical(value: Any) -> str:
    return dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def unique_keys(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("配置存在重复字段")
    return result


def parse_package(contents: bytes) -> Package:
    if len(contents) > MAX_BYTES:
        raise HTTPException(422, "迁厂文件超出上传容量")
    try:
        raw = loads(contents.decode("utf-8"), object_pairs_hook=unique_keys)
        if not isinstance(raw, dict) or type(raw.get("schema_version")) is not int:
            raise ValueError("缺少配置包版本")
        return Package.model_validate(raw)
    except (UnicodeError, ValueError, RecursionError):
        raise HTTPException(422, "迁厂包含无效版本、字段或配置结构") from None


def snapshot(package: Package) -> JsonObject:
    return package.model_dump(mode="json", exclude={
        "sections": set(type(package.sections).model_fields) - package.sections.model_fields_set,
    })


def receipt(row: Transfer) -> Receipt:
    return Receipt(id=row.id, status=row.status, version=row.version)


def preview_view(row: Transfer) -> Preview:
    return Preview.model_validate({
        **receipt(row).model_dump(), "changes": row.changes, "conflicts": row.conflicts,
    })


def history_entry(row: Transfer) -> HistoryEntry:
    return HistoryEntry.model_validate({
        **receipt(row).model_dump(), "kind": row.kind, "actor_id": row.actor_id,
        "sections": row.section_codes,
        "created_at": as_utc(row.created_at), "updated_at": as_utc(row.updated_at),
    })


def detail(row: Transfer) -> HistoryDetail:
    return HistoryDetail.model_validate({
        **history_entry(row).model_dump(), "diff": row.diff, "changes": row.changes, "conflicts": row.conflicts,
    })


def find(
    db: Session, context: PermissionContext, identifier: int, *,
    kind: str | None = None, lock: bool = False,
) -> Transfer:
    query = select(Transfer).where(Transfer.workspace_id == workspace_for(context), Transfer.id == identifier)
    if kind is not None:
        query = query.where(Transfer.kind == kind)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = db.scalar(query)
    if row is None:
        raise HTTPException(404, "没有找到当前空间的迁厂记录")
    return row


def create_export(
    db: Session, initial: PermissionContext, command: ExportCommand, actions: ActionsPort,
) -> Receipt:
    actor = fresh(db, initial)
    workspace = workspace_for(actor)
    package = Package(schema_version=1, sections=configuration(db, actor, set(command.sections), actions))
    row = Transfer(workspace_id=workspace, actor_id=actor.user_id, kind="export", status="exported",
                   version=1, package=snapshot(package), section_codes=sorted(package.sections.model_fields_set),
                   changes=[], conflicts=[], diff=[])
    db.add(row)
    db.flush()
    audit(db, actor.user_id, workspace, "transfer.export", row.id,
          after={"sections": list(command.sections)})
    return receipt(row)


def digest(existing: dict) -> str:
    normalized = [[section, code, row.model_dump(mode="json")] for (section, code), row in sorted(existing.items())]
    return sha256(canonical(normalized).encode("utf-8")).hexdigest()


def target_plan(db: Session, actor: PermissionContext, package: Package, actions: ActionsPort):
    workspace = workspace_for(actor)
    base = configuration(db, actor, set(package.sections.model_fields_set), actions)
    incoming, existing = encode(package.sections), encode(base)
    validate_references(db, workspace, incoming, existing)
    changes, conflicts, diff = changes_for(db, workspace, incoming, existing)
    return incoming, digest(existing), changes, conflicts, diff


def create_preview(
    db: Session, initial: PermissionContext, contents: bytes, actions: ActionsPort,
) -> Preview:
    workspace = workspace_for(initial)
    package = parse_package(contents)
    actor = fresh(db, initial)
    try:
        _, baseline, changes, conflicts, diff = target_plan(db, actor, package, actions)
    except (ValueError, ValidationError):
        raise HTTPException(422, "迁厂包配置或引用不可用") from None
    row = Transfer(workspace_id=workspace, actor_id=actor.user_id, kind="preview", status="preview",
                   version=1, package=snapshot(package), baseline=baseline,
                   section_codes=sorted(package.sections.model_fields_set),
                   changes=[entry.model_dump(mode="json") for entry in changes],
                   conflicts=[entry.model_dump(mode="json") for entry in conflicts], diff=diff)
    db.add(row)
    db.flush()
    audit(db, actor.user_id, workspace, "transfer.preview", row.id,
          after={"changes": len(changes), "conflicts": len(conflicts)})
    return preview_view(row)


def apply_preview(
    db: Session, initial: PermissionContext, identifier: int, command: ApplyCommand, actions: ActionsPort,
) -> Preview:
    workspace = workspace_for(initial)
    lock_organization(db, workspace)
    record = find(db, initial, identifier, kind="preview", lock=True)
    if record.actor_id != initial.user_id:
        raise HTTPException(404, "没有找到当前空间的迁厂预览")
    if "metrics" in record.section_codes:
        workspace_guard(db, workspace, read=False)
    actor = fresh(db, initial)
    if record.version != command.version or record.status != "preview":
        raise HTTPException(409, "迁厂预览已应用或版本已变化")
    now = utc_now()
    if now - as_utc(record.created_at) > TTL:
        raise HTTPException(409, "迁厂预览已过期，请重新上传")
    package = Package.model_validate(record.package)
    try:
        incoming, current, changes, conflicts, _ = target_plan(db, actor, package, actions)
    except (HTTPException, ValueError):
        raise HTTPException(409, "目标配置引用已变化，请重新预览") from None
    if current != record.baseline or conflicts or record.conflicts:
        raise HTTPException(409, "目标配置已变化或有冲突，请重新预览")
    try:
        add_configuration(db, actor, incoming, changes)
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "目标配置已变化，请重新预览") from None
    record.status, record.updated_at = ("applied" if changes else "unchanged"), now
    record.version += 1
    audit(db, actor.user_id, workspace, "transfer.apply", record.id,
          after={"status": record.status, "changes": len(changes)})
    return preview_view(record)
