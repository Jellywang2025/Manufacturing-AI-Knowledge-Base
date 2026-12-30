"""监控授权以保存时的岗位和行域为上限。查证和记录同一当前许可。"""

from datetime import datetime
from time import perf_counter
from typing import cast

from fastapi import HTTPException
from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, require_fresh_web_authority
from app.modules.exploration.models import ExplorationAsset, MonitorObservation, MonitorRevocation
from app.modules.exploration.planning import READ, SAVE
from app.modules.exploration.reads import METRICS
from app.modules.system.audit import audit
from app.modules.system.models import utc_now
from app.spec07_ports import JsonObject
from app.web_authority import WebAuthority

AUDIT_ACTION = "exploration.monitor.run"
AUDIT_DENIED = "exploration.monitor.authorization_denied"
AUTH_REQUIRED = "reauthorize"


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


def require_monitor_access(row: ExplorationAsset, current: PermissionContext) -> None:
    if (
        current.is_fde_admin or current.user_id != row.actor_id
        or current.selected_workspace() != row.workspace_id
        or not current.allows(READ) or not current.allows(SAVE)
        or (row.path.get("audience") is not None and row.path["audience"] != audience(current))
    ):
        raise HTTPException(403, "当前授权无法沿用此监控路径，请重新查证并保存")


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
) -> PermissionContext:
    authority_deadline(row, float("inf"), at=at)
    authority = WebAuthority.model_validate(row.path.get("authority"))
    if authority.session_id is None:
        raise HTTPException(403, "监控授权缺少原登录会话，请重新授权")
    current = authority.recheck(db)
    if lock:
        require_fresh_web_authority(db, current, SAVE)
        current = authority.recheck(db)
    if row.originating_session_id is not None and (
        row.originating_session_id != authority.session_id
        or db.get(MonitorRevocation, row.originating_session_id, populate_existing=True) is not None
    ):
        raise HTTPException(403, "日常监控委托已撤回，请重新授权")
    require_monitor_access(row, current)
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
