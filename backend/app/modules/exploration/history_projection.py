from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.exploration.authority import asset_scope
from app.modules.exploration.models import AssetEvent, ExplorationAsset
from app.modules.exploration.monitor import monitor_title
from app.modules.exploration.planning import READ

HISTORY_DETAILS = {"exploration_asset": "/exploration/assets/{parent_id}/history/{id}"}


def add_history(
    db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any],
) -> None:
    if context.is_fde_admin or not include("business", READ):
        return
    query = select(AssetEvent).join(ExplorationAsset, ExplorationAsset.id == AssetEvent.asset_id).where(*asset_scope(context))
    add(
        "business", "exploration_asset", query, AssetEvent.id, AssetEvent.at, monitor_title(context, AssetEvent.title),
        AssetEvent.status, actor=AssetEvent.actor_id, parent=AssetEvent.asset_id, permission=READ,
    )
