from collections.abc import Mapping
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import JSON, ColumnElement, Select, and_, case, func, literal, select
from sqlalchemy.orm import Session, aliased

from app.core.pagination import HistoryFilters, counted_page
from app.core.policy import PermissionContext
from app.decision_ports import ActivationCard, GuideView, Risk
from app.modules.rule_assets.access import (
    READ,
    asset_scope,
    can_decide,
    can_review,
    deferred_guide,
    draft_scope,
    exception_scope,
    exploration_guide_titles,
    guide_scope,
    join_exploration_guide_titles,
    shared_title,
)
from app.modules.rule_assets.exceptions import business_day, exception_status
from app.modules.rule_assets.models import Asset, AssetEvent, AssetVersion, OrderException
from app.modules.rule_assets.schemas import GuideContent, Kind
from app.modules.system.models import as_utc, utc_now


def read_page(
    db: Session, query: Select[Any], at: str, *, limit: int, offset: int,
) -> tuple[list[dict[str, Any]], int]:
    rows, total = counted_page(
        db, query.subquery(), ((at, True), ("id", True)),
        limit=limit, offset=offset, reuse_rows=False,
    )
    return [with_times(row) for row in rows], total


def with_times(row: Mapping[Any, Any]) -> dict[str, Any]:
    return {
        key: as_utc(value) if isinstance(value, datetime) else value
        for key, value in row.items() if key not in {"_page_has_item", "_page_total"}
    }


ASSET_STATES = frozenset({"draft", "pending", "returned", "declined", "active", "disabled"})


def safe_filters(filters: HistoryFilters, statuses: frozenset[str]) -> HistoryFilters:
    if filters.q and "\x00" in filters.q:
        raise HTTPException(422, "筛选关键词格式不正确")
    if filters.status is not None and filters.status not in statuses:
        raise HTTPException(422, "筛选状态格式不正确")
    return filters


def pending(
    db: Session, context: PermissionContext, *, limit: int, offset: int, filters: HistoryFilters | None = None,
) -> tuple[list[ActivationCard], int]:
    context.selected_workspace()
    filters = safe_filters(filters or HistoryFilters(), frozenset({"pending"}))
    if not can_decide(context) or not context.allows(READ):
        return [], 0
    titles = exploration_guide_titles(context.selected_workspace())
    title = shared_title(Asset.title, titles)
    query = select(
        Asset.id, Asset.id.label("asset_id"), Asset.workspace_id, Asset.version, Asset.kind, Asset.object_type,
        title.label("title"), Asset.summary, Asset.status, Asset.updated_at.label("created_at"),
    ).where(*asset_scope(context), ~deferred_guide(), draft_scope(context), Asset.status == "pending")
    query = filters.apply(
        join_exploration_guide_titles(query, titles),
        at=Asset.updated_at, status=Asset.status, text=(title, Asset.summary),
    )
    rows, total = read_page(db, query, "created_at", limit=limit, offset=offset)
    return [ActivationCard.model_validate({key: value for key, value in row.items() if key != "id"}) for row in rows], total


def published_version():
    return select(AssetEvent.id).where(
        AssetEvent.asset_id == AssetVersion.asset_id, AssetEvent.version == AssetVersion.version,
        AssetEvent.action == "activate",
    ).correlate(AssetVersion).exists()


def asset_list(
    db: Session, context: PermissionContext, kind: Kind, filters: HistoryFilters, *, limit: int, offset: int,
) -> tuple[list[dict[str, Any]], int]:
    reviewer = can_review(context)
    status = Asset.status if reviewer else literal("active")
    join_version = Asset.version if reviewer else Asset.active_version
    updated = Asset.updated_at if reviewer else func.coalesce(Asset.activated_at, Asset.updated_at)
    titles = exploration_guide_titles(context.selected_workspace())
    title = shared_title(AssetVersion.title, titles)
    query = (
        select(
            Asset.id, Asset.kind, Asset.object_type, Asset.source, title.label("title"), AssetVersion.summary,
            status.label("status"), AssetVersion.version, Asset.active_version,
            updated.label("updated_at"), Asset.created_at,
        )
        .join(AssetVersion, and_(AssetVersion.asset_id == Asset.id, AssetVersion.version == join_version))
        .where(*asset_scope(context), ~deferred_guide(), Asset.kind == kind)
    )
    if reviewer:
        query = query.where(draft_scope(context))
    else:
        query = query.where(Asset.active_version.is_not(None))
    filtered = safe_filters(filters, ASSET_STATES).apply(
        join_exploration_guide_titles(query, titles), at=updated,
        status=status, text=(title, AssetVersion.summary),
    )
    return read_page(db, filtered, "updated_at", limit=limit, offset=offset)


def asset_record(db: Session, context: PermissionContext, identifier: int) -> dict[str, Any]:
    reviewer = can_review(context)
    target = Asset.version if reviewer else Asset.active_version
    status = Asset.status if reviewer else literal("active")
    titles = exploration_guide_titles(context.selected_workspace(), identifier)
    title = shared_title(AssetVersion.title, titles)
    query = (
        select(
            Asset.id, Asset.workspace_id, Asset.kind, Asset.object_type, Asset.source, title.label("title"),
            AssetVersion.summary, AssetVersion.content, AssetVersion.version, status.label("status"),
            Asset.active_version, Asset.created_at,
            (Asset.updated_at if reviewer else Asset.activated_at).label("updated_at"),
        )
        .join(AssetVersion, and_(AssetVersion.asset_id == Asset.id, AssetVersion.version == target))
        .where(*asset_scope(context), ~deferred_guide(), Asset.id == identifier)
    )
    if reviewer:
        query = query.where(draft_scope(context))
    row = db.execute(join_exploration_guide_titles(query, titles)).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "未找到可访问的规则或指导书")
    return with_times(row)


def history_title(title: ColumnElement[str]) -> ColumnElement[str]:
    return case((deferred_guide(), "历史指导书（暂停使用）"), else_=title)


def history_summary():
    return case((deferred_guide(), "仅保留版本与审批记录"), else_=AssetVersion.summary)


def history_reason():
    return case((deferred_guide(), None), else_=AssetEvent.reason)


def version_query(context: PermissionContext, identifier: int, filters: HistoryFilters | None = None):
    titles = exploration_guide_titles(context.selected_workspace(), identifier)
    title = history_title(shared_title(AssetVersion.title, titles))
    summary = history_summary()
    query = (
        select(
            AssetVersion.id, AssetVersion.asset_id, AssetVersion.version,
            title.label("title"), summary.label("summary"),
            case((deferred_guide(), literal({"steps": []}, type_=JSON)), else_=AssetVersion.content).label("content"),
            AssetVersion.actor_id, AssetVersion.created_at,
        )
        .join(Asset, AssetVersion.asset_id == Asset.id)
        .where(*asset_scope(context), AssetVersion.asset_id == identifier)
    )
    query = join_exploration_guide_titles(query, titles).where(
        draft_scope(context) if can_review(context) else published_version(),
    )
    if filters is not None:
        query = filters.apply(
            query, at=AssetVersion.created_at, status=literal("recorded"),
            actor=AssetVersion.actor_id, text=(title, summary),
        )
    return query


def versions(
    db: Session, context: PermissionContext, identifier: int, filters: HistoryFilters, *, limit: int, offset: int,
) -> tuple[list[dict[str, Any]], int]:
    require_asset_history(db, context, identifier)
    query = version_query(context, identifier, safe_filters(filters, frozenset({"recorded"})))
    return read_page(db, query, "created_at", limit=limit, offset=offset)


def version_item(
    db: Session, context: PermissionContext, identifier: int, value: int, *, by_id: bool = False,
) -> dict[str, Any]:
    field = AssetVersion.id if by_id else AssetVersion.version
    row = db.execute(version_query(context, identifier).where(field == value)).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "未找到可访问的资产版本")
    return with_times(row)


def event_visibility(context: PermissionContext):
    if can_review(context):
        return draft_scope(context)
    activated = aliased(AssetEvent)
    return AssetEvent.action.in_(("activate", "disable")) & select(activated.id).where(
        activated.asset_id == AssetEvent.asset_id, activated.version == AssetEvent.version,
        activated.action == "activate",
    ).correlate(AssetEvent).exists()


def event_query(context: PermissionContext, identifier: int, filters: HistoryFilters | None = None):
    titles = exploration_guide_titles(context.selected_workspace(), identifier)
    title = history_title(shared_title(AssetEvent.title, titles))
    reason = history_reason()
    query = (
        select(
            AssetEvent.id, AssetEvent.asset_id, AssetEvent.version, AssetEvent.action, AssetEvent.status,
            title.label("title"), reason.label("reason"),
            AssetEvent.actor_id, AssetEvent.created_at,
        )
        .join(Asset, Asset.id == AssetEvent.asset_id)
        .where(*asset_scope(context), event_visibility(context), AssetEvent.asset_id == identifier)
    )
    query = join_exploration_guide_titles(query, titles)
    if filters is not None:
        query = filters.apply(
            query, at=AssetEvent.created_at, status=AssetEvent.status,
            actor=AssetEvent.actor_id, text=(title, reason),
        )
    return query


def require_asset_history(db: Session, context: PermissionContext, identifier: int) -> None:
    if db.scalar(version_query(context, identifier).with_only_columns(AssetVersion.id).limit(1)) is None:
        raise HTTPException(404, "未找到可访问的规则或指导书")


def events(
    db: Session, context: PermissionContext, identifier: int, filters: HistoryFilters, *, limit: int, offset: int,
) -> tuple[list[dict[str, Any]], int]:
    require_asset_history(db, context, identifier)
    query = event_query(context, identifier, safe_filters(filters, ASSET_STATES))
    return read_page(db, query, "created_at", limit=limit, offset=offset)


def event_item(db: Session, context: PermissionContext, identifier: int, event_id: int) -> dict[str, Any]:
    row = db.execute(event_query(context, identifier).where(AssetEvent.id == event_id)).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "未找到可访问的操作记录")
    return with_times(row)


def exception_page(
    db: Session, context: PermissionContext, filters: HistoryFilters, *, limit: int, offset: int, risk: Risk | None,
) -> tuple[list[dict[str, Any]], int]:
    filters = safe_filters(filters, frozenset({"active", "expired", "revoked"}))
    today = business_day(utc_now())
    state = exception_status(today)
    query = select(
        OrderException.id, OrderException.proposal_id, OrderException.risk, OrderException.object_id,
        OrderException.expires_on, OrderException.reason, OrderException.created_at, OrderException.actor_id,
        state.label("status"),
    ).where(*exception_scope(context))
    if risk is not None:
        query = query.where(OrderException.risk == risk)
    if filters.status == "active":
        query = query.where(OrderException.revoked_at.is_(None), OrderException.expires_on >= today)
    elif filters.status == "expired":
        query = query.where(OrderException.revoked_at.is_(None), OrderException.expires_on < today)
    elif filters.status == "revoked":
        query = query.where(OrderException.revoked_at.is_not(None))
    query = filters.apply(
        query, at=OrderException.created_at, status=state, text=(OrderException.object_id, OrderException.reason),
        actor=OrderException.actor_id,
    )
    return read_page(db, query, "created_at", limit=limit, offset=offset)


def exception_view(row: OrderException) -> dict[str, Any]:
    status = "expired" if row.expires_on < business_day(utc_now()) else "active"
    return {
        "id": row.id, "proposal_id": row.proposal_id, "risk": row.risk, "object_id": row.object_id,
        "expires_on": row.expires_on, "status": "revoked" if row.revoked_at is not None else status,
        "reason": row.reason, "actor_id": row.actor_id, "created_at": as_utc(row.created_at),
        "proposed_asset_id": row.proposed_asset_id, "revoked_by": row.revoked_by,
        "revoked_at": as_utc(row.revoked_at) if row.revoked_at is not None else None,
    }


def guides(db: Session, context: PermissionContext, object_type: str) -> list[GuideView]:
    titles = exploration_guide_titles(context.selected_workspace())
    query = (
        select(Asset.id, AssetVersion.version, shared_title(AssetVersion.title, titles), AssetVersion.content)
        .join(AssetVersion, and_(AssetVersion.asset_id == Asset.id, AssetVersion.version == Asset.active_version))
        .where(*guide_scope(context), Asset.kind == "guide", Asset.object_type == object_type)
        .order_by(Asset.activated_at.desc(), Asset.id.desc())
    )
    rows = db.execute(join_exploration_guide_titles(query, titles))
    return [
        GuideView(
            asset_id=identifier, version=version, object_type=object_type, title=title,
            steps=[step.model_dump(mode="json") for step in GuideContent.model_validate(content).steps],
        )
        for identifier, version, title, content in rows
    ]
