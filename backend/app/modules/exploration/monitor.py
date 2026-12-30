"""监控授权以保存时的岗位和行域为上限。查证和记录同一当前许可。"""

from datetime import datetime
from typing import cast

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.exploration.models import ExplorationAsset, MonitorObservation
from app.modules.exploration.planning import READ, SAVE
from app.modules.exploration.reads import METRICS
from app.modules.system.audit import audit
from app.spec07_ports import JsonObject
from app.web_authority import WebAuthority

AUDIT_ACTION = "exploration.monitor.run"
AUDIT_DENIED = "exploration.monitor.authorization_denied"
AUTH_REQUIRED = "reauthorize"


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


def monitor_actor(db: Session, row: ExplorationAsset) -> PermissionContext:
    authority = WebAuthority.model_validate(row.path.get("authority"))
    current = authority.recheck(db)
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
