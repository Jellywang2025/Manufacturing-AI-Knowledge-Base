from collections import defaultdict
from collections.abc import Iterable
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
from app.modules.knowledge.qa_material import lock_material
from app.modules.margin.service import workspace_guard
from app.modules.system.models import as_utc, utc_now
from app.modules.system.service import audit, lock_organization
from app.modules.transfer_pack.configuration import (
    add_configuration,
    changes_for,
    check_catalog_codes,
    configuration,
    encode,
    native_revision,
    portable,
    portable_guide_origins,
    require_portable_guides,
    validate_references,
)
from app.modules.transfer_pack.models import ConnectorTemplate, Transfer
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
from app.spec07_ports import ActionsPort, ConnectorDefinition, JsonObject
from app.web_authority import WebAuthority

TTL = timedelta(minutes=30)
MAX_BYTES = 32 * 1024 * 1024
ACTIONS = {
    "transfer.export": "导出脱敏配置", "transfer.preview": "预览脱敏配置",
    "transfer.apply": "应用迁厂配置", "transfer.denied": "拒绝迁厂请求",
    "transfer.connector_bind": "绑定迁厂连接器字段模板",
    "transfer.local_review_bound": "关联已就绪的本地配置",
    "transfer.local_review_unbound": "解除本地配置关联",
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
    workspace = workspace_for(initial)
    configuration_lock(db, workspace)
    actor = fresh(db, initial)
    try:
        package = Package(schema_version=1, sections=configuration(db, actor, set(command.sections), actions))
    except (KeyError, ValueError, ValidationError):
        raise HTTPException(422, "存在无法投影的旧配置，请先在源厂核对所选配置段") from None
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
    require_portable_guides(db, package.sections)
    base = configuration(db, actor, set(package.sections.model_fields_set), actions)
    incoming, existing = encode(package.sections), encode(base)
    has_connectors = any(isinstance(item, ConnectorDefinition) for item in incoming.values())
    catalog = actions.template_fields(db, actor) if has_connectors else {}
    validate_references(db, workspace, incoming, existing, catalog)
    changes, conflicts, diff = changes_for(db, workspace, incoming, existing)
    baseline = sha256((digest(existing) + native_revision(
        db, workspace, package.sections.model_fields_set,
    )).encode()).hexdigest()
    return incoming, baseline, changes, conflicts, diff


def create_preview(
    db: Session, initial: PermissionContext, contents: bytes, actions: ActionsPort,
) -> Preview:
    workspace = workspace_for(initial)
    package = parse_package(contents)
    configuration_lock(db, workspace)
    actor = fresh(db, initial)
    try:
        check_catalog_codes(package.sections)
        if portable(package.sections) != package.sections:
            raise HTTPException(422, "文件包含未核准的配置内容，请从源厂重新生成脱敏包")
        _, baseline, changes, conflicts, diff = target_plan(db, actor, package, actions)
    except (KeyError, ValueError, ValidationError):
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
    lock_apply_configuration(db, initial, identifier)
    record = find(db, initial, identifier, kind="preview", lock=True)
    if record.actor_id != initial.user_id:
        raise HTTPException(404, "没有找到当前空间的迁厂预览")
    guard_native_writers(db, set(record.section_codes))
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


def lock_apply_configuration(db: Session, actor: PermissionContext, identifier: int) -> None:
    workspace = workspace_for(actor)
    if db.get_bind().dialect.name != "postgresql":
        # SQLite 先取写锁，涵盖本库所有工厂。
        configuration_lock(db, workspace)
        return
    preview = find(db, actor, identifier, kind="preview")
    if preview.actor_id != actor.user_id:
        raise HTTPException(404, "没有找到当前空间的迁厂预览")
    # 预览包不随应用更新。只用它定位锁，版本、资格与基准由持锁后的流程重读。
    origins = ()
    if "guides" in preview.section_codes:
        origins = portable_guide_origins(db, Package.model_validate(preview.package).sections)
    configuration_lock(db, workspace, sources=(source for source, _, _ in origins))
    documents: dict[tuple[int, int], set[int]] = defaultdict(set)
    for source, space, document in origins:
        if space is not None and document is not None:
            documents[source, space].add(document)
    for (source, space), document_ids in sorted(documents.items()):
        lock_material(db, source, space, document_ids)


def configuration_lock(db: Session, workspace: int, *, sources: Iterable[int] = ()) -> None:
    # 双向迁厂按工厂编号升序锁。先工作空间，后组织和原件，与用途改记的加锁顺序兼容。
    for factory in sorted({workspace, *sources}):
        workspace_guard(db, factory, read=False)
    lock_organization(db, workspace)


def guard_native_writers(db: Session, sections: set[str]) -> None:
    if db.get_bind().dialect.name != "postgresql":
        return
    # 规则和里程碑的普通入口尚无共同作用域锁。用原有表的 DML 锁覆盖重读至提交的插入窗口。
    if sections.intersection({"rules", "guides"}):
        db.connection().exec_driver_sql("LOCK TABLE rule_asset, rule_asset_version IN SHARE ROW EXCLUSIVE MODE")
    if "milestones" in sections:
        db.connection().exec_driver_sql("LOCK TABLE fde_checklist_item IN SHARE ROW EXCLUSIVE MODE")


def check_stored_guides(db: Session, row: Transfer) -> None:
    if "guides" in row.section_codes:
        require_portable_guides(db, Package.model_validate(row.package).sections)


def active_preview(db: Session, initial: PermissionContext, identifier: int) -> Preview:
    actor = WebAuthority.capture(initial).recheck(db)
    row = find(db, actor, identifier, kind="preview")
    if row.actor_id != actor.user_id:
        raise HTTPException(404, "没有找到当前空间的迁厂预览")
    # 过期和终态仍带完整的计划与冲突，须与待应用预览执行相同的内容核验。
    check_stored_guides(db, row)
    view = preview_view(row)
    if row.status == "preview" and utc_now() - as_utc(row.created_at) > TTL:
        return view.model_copy(update={"status": "expired"})
    return view


def connector_views(db: Session, initial: PermissionContext, actions: ActionsPort) -> list[JsonObject]:
    actor = WebAuthority.capture(initial).recheck(db)
    workspace = workspace_for(actor)
    installed = {item.code: item for item in actions.definitions(db, actor)}
    output = []
    for row in db.scalars(select(ConnectorTemplate).where(ConnectorTemplate.workspace_id == workspace)
                          .order_by(ConnectorTemplate.code)):
        value = ConnectorDefinition.model_validate(row.definition)
        bound = installed.get(row.bound_code) if row.bound_code else None
        valid = bound is not None and bound.kind == value.kind and bound.fields == value.fields
        output.append({**value.model_dump(mode="json"), "bound_code": row.bound_code if valid else None,
                       "status": "configured" if valid else "pending_binding"})
    return output


def bind_connector(
    db: Session, initial: PermissionContext, actions: ActionsPort, code: str, target_code: str,
) -> JsonObject:
    workspace = workspace_for(initial)
    configuration_lock(db, workspace)
    row = db.get(ConnectorTemplate, (workspace, code), populate_existing=True, with_for_update=True)
    if row is None:
        raise HTTPException(404, "没有找到可绑定的迁厂字段模板")
    actor = fresh(db, initial)
    definition = ConnectorDefinition.model_validate(row.definition)
    existing = next((item for item in actions.definitions(db, actor) if item.code == target_code), None)
    if existing is None or existing.kind != definition.kind or existing.fields != definition.fields:
        raise HTTPException(422, "请选择当前工厂已配置且字段匹配的连接器")
    row.bound_code = target_code
    audit(db, actor.user_id, workspace, "transfer.connector_bind", after={"template": code, "target": target_code})
    return {"code": code, "bound_code": target_code, "status": "configured"}
