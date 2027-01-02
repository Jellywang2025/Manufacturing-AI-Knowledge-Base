"""监控授权以保存时的岗位和行域为上限。查证和记录同一当前许可。"""

from datetime import datetime
from time import perf_counter
from typing import cast

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import ColumnElement, case, exists, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import SQLCoreOperations

from app.core.policy import PermissionContext, background_web_context, require_fresh_web_authority
from app.exploration_asset import DocumentPurpose, ExplorationSource
from app.modules.exploration.models import ExplorationAsset, MonitorObservation, MonitorRevocation
from app.modules.exploration.planning import READ, SAVE
from app.modules.exploration.reads import METRICS
from app.modules.knowledge.models import Document, Space
from app.modules.knowledge.permissions import readable_documents
from app.modules.knowledge.qa_material import lock_material
from app.modules.system.audit import audit
from app.modules.system.models import User, utc_now
from app.spec07_ports import JsonObject
from app.web_authority import WebAuthority

AUDIT_ACTION = "exploration.monitor.run"
AUDIT_DENIED = "exploration.monitor.authorization_denied"
AUTH_REQUIRED = "reauthorize"
HISTORY_TITLE = "历史监控"
OBSERVATION_STATUSES = frozenset({"ok", "restricted", "missing", "timeout", "partial", "changed", AUTH_REQUIRED})
ACCESS_DENIED = "当前授权无法沿用此监控路径，请重新查证并保存"


def revoke_session(db: Session, identifier: str) -> None:
    """由退出事务持有用户锁调用，仅为已发出的委托保留不可清理的撤回标记。"""
    delegated = select(exists().where(ExplorationAsset.originating_session_id == identifier))
    if db.scalar(delegated) and db.get(MonitorRevocation, identifier) is None:
        db.add(MonitorRevocation(identifier=identifier))


def audience(context: PermissionContext) -> JsonObject:
    return cast(JsonObject, {
        "roles": sorted(context.role_ids), "permissions": sorted(context.permissions),
        "data_scope": context.data_scope.value, "departments": sorted(context.allowed_dept_ids),
        "include_self": context.include_self,
        "binding": context.im_binding[0] if context.im_binding is not None else None,
    })


def epoch(row: ExplorationAsset) -> int:
    value = row.path.get("epoch", 1)
    return value if isinstance(value, int) else 1


def require_monitor_access(
    row: ExplorationAsset, current: PermissionContext, *, history: bool = False,
) -> None:
    saved_audience = row.path.get("audience")
    if (
        (row.deferred and not history) or current.is_fde_admin or current.user_id != row.actor_id
        or current.selected_workspace() != row.workspace_id
        or not current.allows(READ) or not current.allows(SAVE)
        or (history and saved_audience is None)
        or (saved_audience is not None and saved_audience != audience(current))
    ):
        raise HTTPException(403, ACCESS_DENIED)


def unreadable_monitor_sources(context: PermissionContext) -> ColumnElement[bool]:
    source = ExplorationSource
    registered = select(DocumentPurpose.id).where(
        DocumentPurpose.id == source.purpose_id,
        DocumentPurpose.document_id == source.document_id,
        DocumentPurpose.workspace_id == ExplorationAsset.workspace_id,
    ).correlate(source, ExplorationAsset).exists()
    readable = readable_documents(context).with_only_columns(Document.id)
    return select(source.id).where(
        source.asset_id == ExplorationAsset.id,
        or_(~registered, source.document_id.not_in(readable)),
    ).correlate(ExplorationAsset).exists()


def history_monitor(context: PermissionContext) -> ColumnElement[bool]:
    return (ExplorationAsset.kind == "monitor") & (
        ExplorationAsset.deferred | unreadable_monitor_sources(context)
    )


def monitor_title(context: PermissionContext, title: SQLCoreOperations[str]) -> ColumnElement[str]:
    return case((history_monitor(context), HISTORY_TITLE), else_=title)


def require_monitor_sources(db: Session, row: ExplorationAsset, *, lock: bool = False) -> bool:
    """核对留存出处的完整性，并按既有资料锁顺序锁定来源。"""
    sources = db.execute(
        select(ExplorationSource.document_id, Space.id)
        .outerjoin(Document, Document.id == ExplorationSource.document_id)
        .outerjoin(Space, (Space.id == Document.space_id) & (Space.workspace_id == row.workspace_id))
        .where(ExplorationSource.asset_id == row.id),
    ).all()
    count = row.path.get("source_count", 0)
    if (
        type(count) is not int or count != len(sources)
        or (not sources and row.path.get("confirmation") is not None)
    ):
        raise HTTPException(403, ACCESS_DENIED)
    spaces: dict[int, set[int]] = {}
    for document, space in sources:
        if space is None:
            raise HTTPException(403, ACCESS_DENIED)
        spaces.setdefault(space, set()).add(document)
    if lock:
        for space, documents in sorted(spaces.items()):
            lock_material(db, row.workspace_id, space, documents)
    return bool(sources)


def require_source_readers(db: Session, row: ExplorationAsset, *readers: PermissionContext) -> None:
    blocked = select(ExplorationAsset.id).where(
        ExplorationAsset.id == row.id, or_(*(unreadable_monitor_sources(reader) for reader in readers)),
    )
    if db.scalar(blocked) is not None:
        raise HTTPException(403, ACCESS_DENIED)


def scheduled_sources_readable(db: Session, row: ExplorationAsset, *, lock: bool = False) -> bool:
    """按当事人在委托岗位上限内的当前原件读权检查，委托期限另行处理。"""
    try:
        if not require_monitor_sources(db, row, lock=lock):
            return True
        authority = WebAuthority.model_validate(row.path.get("authority"))
        if authority.user_id != row.actor_id or authority.workspace_id != row.workspace_id:
            return False
        if lock and db.get_bind().dialect.name == "postgresql":
            db.scalar(select(User.id).where(User.id == row.actor_id).with_for_update(read=True))
        reader = background_web_context(
            db, row.workspace_id, row.actor_id, role_limit=authority.role_ids,
        )
        if reader.is_fde_admin:
            return False
        require_source_readers(db, row, reader)
    except (HTTPException, ValidationError):
        return False
    return True


def authorization_expiry(row: ExplorationAsset) -> datetime | None:
    stored = row.path.get("authorization_expires_at")
    if not isinstance(stored, str):
        return None
    try:
        expires_at = datetime.fromisoformat(stored)
    except ValueError:
        return None
    return expires_at if expires_at.utcoffset() is not None else None


def authority_deadline(row: ExplorationAsset, deadline: float, *, at: datetime | None = None) -> float:
    if row.last_run_status == AUTH_REQUIRED or row.status != "active":
        raise HTTPException(403, "监控授权已到期或收回，请重新授权")
    if row.originating_session_id is not None:
        return deadline
    expires_at = authorization_expiry(row)
    now = max(utc_now(), at) if at is not None else utc_now()
    if expires_at is None or expires_at <= now:
        raise HTTPException(403, "监控授权已到期或收回，请重新授权")
    return min(deadline, perf_counter() + (expires_at - now).total_seconds())


def monitor_actor(
    db: Session, row: ExplorationAsset, *, at: datetime | None = None, lock: bool = False,
    history: bool = False,
) -> PermissionContext:
    authority_deadline(row, float("inf"), at=at)
    try:
        authority = WebAuthority.model_validate(row.path.get("authority"))
        if authority.session_id is None:
            raise HTTPException(403, "监控授权缺少原登录会话，请重新授权")
        current = authority.recheck(db)
        if lock:
            require_fresh_web_authority(db, current, SAVE)
            current = authority.recheck(db)
    except ValidationError:
        raise HTTPException(403, ACCESS_DENIED) from None
    except HTTPException as error:
        if history and error.status_code == 401:
            raise HTTPException(403, ACCESS_DENIED) from None
        raise
    if row.originating_session_id is not None and (
        row.originating_session_id != authority.session_id
        or db.get(MonitorRevocation, row.originating_session_id, populate_existing=True) is not None
    ):
        raise HTTPException(403, "日常监控委托已撤回，请重新授权")
    require_monitor_access(row, current, history=history)
    return current


def observe(db: Session, row: ExplorationAsset, at: datetime, status: str, result: JsonObject | None = None) -> None:
    metrics = result.get("metrics") if result and status in {"ok", "partial"} else None
    checked = [
        {"code": item["code"], "label": METRICS[str(item["code"])], "value": item["value"], "unit": item["unit"]}
        for item in metrics if isinstance(item, dict) and item.get("code") in METRICS
    ] if isinstance(metrics, list) else []
    row.last_run_at, row.last_run_status = at, status
    db.add(MonitorObservation(asset_id=row.id, epoch=epoch(row), at=at, status=status, summary={"metrics": checked}))
    if status == AUTH_REQUIRED:
        row.next_run_at = None
    audit(db, row.actor_id, row.workspace_id, AUDIT_DENIED if status == AUTH_REQUIRED else AUDIT_ACTION,
          row.id, after={"status": status})


def record_scheduled_run(
    db: Session, row: ExplorationAsset, started: datetime, now: datetime,
    status: str, result: JsonObject | None,
) -> None:
    """派送后委托可能退出。沿用发布事务的资产、原件锁，拒绝不算一次原件查证。"""
    if row.path.get("source_count"):
        try:
            actor = monitor_actor(db, row, at=now, lock=True)
            require_source_readers(db, row, actor)
        except HTTPException:
            status = AUTH_REQUIRED
        if status == AUTH_REQUIRED:
            row.next_run_at = None
            audit(db, row.actor_id, row.workspace_id, AUDIT_DENIED, row.id, after={"status": status})
            return
    observe(db, row, started, status, result)
