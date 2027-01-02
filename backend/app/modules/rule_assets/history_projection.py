from collections.abc import Callable
from typing import Any

from sqlalchemy import CTE, literal, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.rule_assets.access import (
    READ,
    asset_scope,
    can_review,
    draft_scope,
    exception_scope,
    exploration_guide_titles,
    join_exploration_guide_titles,
    shared_title,
)
from app.modules.rule_assets.exceptions import business_day, exception_status
from app.modules.rule_assets.models import Asset, AssetEvent, AssetVersion, OrderException
from app.modules.rule_assets.paths import PREFIX
from app.modules.rule_assets.queries import (
    event_visibility,
    history_summary,
    history_title,
    published_version,
)
from app.modules.rule_assets.schemas import Kind
from app.modules.system.models import utc_now

HISTORY_DETAILS = {
    "rule_rule_version": f"{PREFIX}/{{parent_id}}/version-entries/{{id}}",
    "rule_guide_version": f"{PREFIX}/{{parent_id}}/version-entries/{{id}}",
    "rule_rule_event": f"{PREFIX}/{{parent_id}}/events/{{id}}",
    "rule_guide_event": f"{PREFIX}/{{parent_id}}/events/{{id}}",
    "rule_exception": f"{PREFIX}/exceptions/{{id}}",
    "rule_exception_revoked": f"{PREFIX}/exceptions/{{id}}",
}


def add_history(db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any]) -> None:
    if not include("business", READ):
        return
    titles = exploration_guide_titles(context.selected_workspace())
    add_asset_history(context, add, "rule", titles)
    add_asset_history(context, add, "guide", titles)
    query = select(OrderException).where(*exception_scope(context))
    add(
        "business", "rule_exception", query,
        OrderException.id, OrderException.created_at, OrderException.object_id,
        exception_status(business_day(utc_now())), actor=OrderException.actor_id,
        permission=READ, extra_text=(OrderException.reason,),
    )
    add(
        "business", "rule_exception_revoked", query.where(OrderException.revoked_at.is_not(None)),
        OrderException.id, OrderException.revoked_at, OrderException.object_id, literal("revoked"),
        actor=OrderException.revoked_by, permission=READ,
    )


def add_asset_history(context: PermissionContext, add: Callable[..., Any], kind: Kind, titles: CTE) -> None:
    versions = (
        select(AssetVersion).join(Asset, Asset.id == AssetVersion.asset_id)
        .where(
            *asset_scope(context), AssetVersion.kind == kind,
            draft_scope(context) if can_review(context) else published_version(),
        )
    )
    add(
        "business", f"rule_{kind}_version", join_exploration_guide_titles(versions, titles),
        AssetVersion.id, AssetVersion.created_at, history_title(shared_title(AssetVersion.title, titles)),
        literal("recorded"), actor=AssetVersion.actor_id, parent=AssetVersion.asset_id,
        permission=READ, extra_text=(history_summary(),),
    )
    events = (
        select(AssetEvent).join(Asset, Asset.id == AssetEvent.asset_id)
        .where(*asset_scope(context), AssetEvent.kind == kind, event_visibility(context))
    )
    add(
        "business", f"rule_{kind}_event", join_exploration_guide_titles(events, titles),
        AssetEvent.id, AssetEvent.created_at, history_title(shared_title(AssetEvent.title, titles)),
        AssetEvent.status, actor=AssetEvent.actor_id, parent=AssetEvent.asset_id, permission=READ,
    )
