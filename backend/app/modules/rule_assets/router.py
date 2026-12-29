from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.core.pagination import Filters, ListPage
from app.core.policy import PermissionContext, WebContext, require_permission
from app.decision_ports import ActivationCard, ActivationCommand, GuideView, Risk, RuleAssetsPort
from app.infra.db import Database
from app.modules.rule_assets import lifecycle, queries
from app.modules.rule_assets.access import READ, Read
from app.modules.rule_assets.exceptions import read_exception, revoke_exception
from app.modules.rule_assets.paths import PREFIX
from app.modules.rule_assets.rules import DEFAULTS
from app.modules.rule_assets.schemas import (
    DisableCommand,
    EditAsset,
    Kind,
    NewAsset,
    VersionCommand,
)
from app.modules.system.audit import audit
from app.modules.system.schemas import Id, Input

router = APIRouter(prefix=PREFIX, tags=["规则和场景指导书"])
ReuseRead = Annotated[PermissionContext, Depends(require_permission(READ))]


def envelope[T](rows: list[T], total: int, limit: int, offset: int) -> dict[str, Any]:
    return {"items": rows, "total": total, "limit": limit, "offset": offset}


def commit[T](db: Session, context: PermissionContext, operation: Callable[[], T]) -> T:
    try:
        result = operation()
        db.commit()
        return result
    except HTTPException as error:
        db.rollback()
        if error.status_code in {401, 403, 409}:
            audit(
                db, context.user_id, context.workspace_id, "rule.asset.rejected",
                after={"status": error.status_code},
            )
            db.commit()
        raise


@router.get("")
def list_assets(
    db: Database, context: Read, filters: Filters, page: ListPage, kind: Kind = "rule",
) -> dict[str, Any]:
    limit = page.limit or 20
    rows, total = queries.asset_list(db, context, kind, filters, limit=limit, offset=page.offset)
    return envelope(rows, total, limit, page.offset)


@router.get("/defaults")
def defaults(context: Read) -> list[dict[str, Any]]:
    context.selected_workspace()
    return [
        {"object_type": risk, "title": rule.title, "summary": rule.summary, "content": rule.content()}
        for risk, rule in DEFAULTS.items()
    ]


@router.get("/guides")
def guides(request: Request, db: Database, context: ReuseRead, object_type: Risk) -> list[GuideView]:
    service: RuleAssetsPort = request.app.state.rule_assets
    return service.guides(db, context, object_type)


@router.get("/pending")
def pending(db: Database, context: Read, filters: Filters, page: ListPage) -> dict[str, Any]:
    limit = page.limit or 20
    rows, total = queries.pending(db, context, limit=limit, offset=page.offset, filters=filters)
    return envelope(rows, total, limit, page.offset)


@router.get("/exceptions")
def list_exceptions(
    db: Database, context: Read, filters: Filters, page: ListPage, risk: Risk | None = None,
) -> dict[str, Any]:
    limit = page.limit or 20
    rows, total = queries.exception_page(db, context, filters, limit=limit, offset=page.offset, risk=risk)
    return envelope(rows, total, limit, page.offset)


@router.get("/exceptions/{exception_id}")
def get_exception(db: Database, context: Read, exception_id: Id) -> dict[str, Any]:
    return queries.exception_view(read_exception(db, context, exception_id))


@router.post("/exceptions/{exception_id}/revoke")
def revoke(db: Database, context: Read, exception_id: Id, _form: Input) -> dict[str, Any]:
    return commit(db, context, lambda: queries.exception_view(revoke_exception(db, context, exception_id)))


@router.post("", status_code=201)
def create(db: Database, context: Read, form: NewAsset) -> ActivationCard:
    return commit(db, context, lambda: lifecycle.create_asset(db, context, form))


@router.get("/{asset_id}")
def detail(db: Database, context: Read, asset_id: Id) -> dict[str, Any]:
    return queries.asset_record(db, context, asset_id)


@router.patch("/{asset_id}")
def edit(db: Database, context: Read, asset_id: Id, form: EditAsset) -> ActivationCard:
    return commit(db, context, lambda: lifecycle.edit_asset(db, context, asset_id, form))


@router.post("/{asset_id}/submit")
def submit(db: Database, context: Read, asset_id: Id, form: VersionCommand) -> ActivationCard:
    return commit(db, context, lambda: lifecycle.submit_asset(db, context, asset_id, form.version))


@router.post("/{asset_id}/decisions")
def decide(
    request: Request, db: Database, context: WebContext, asset_id: Id, form: ActivationCommand,
) -> ActivationCard:
    service: RuleAssetsPort = request.app.state.rule_assets
    return commit(db, context, lambda: service.decide(db, context, asset_id, form))


@router.post("/{asset_id}/disable")
def disable(db: Database, context: Read, asset_id: Id, form: DisableCommand) -> ActivationCard:
    return commit(db, context, lambda: lifecycle.disable_asset(db, context, asset_id, form))


@router.get("/{asset_id}/versions")
def versions(db: Database, context: Read, asset_id: Id, filters: Filters, page: ListPage) -> dict[str, Any]:
    limit = page.limit or 20
    rows, total = queries.versions(db, context, asset_id, filters, limit=limit, offset=page.offset)
    return envelope(rows, total, limit, page.offset)


@router.get("/{asset_id}/versions/{version}")
def version_detail(db: Database, context: Read, asset_id: Id, version: Id) -> dict[str, Any]:
    return queries.version_item(db, context, asset_id, version)


@router.get("/{asset_id}/version-entries/{record_id}")
def version_entry(db: Database, context: Read, asset_id: Id, record_id: Id) -> dict[str, Any]:
    return queries.version_item(db, context, asset_id, record_id, by_id=True)


@router.get("/{asset_id}/diff")
def diff(
    db: Database, context: Read, asset_id: Id,
    before: Annotated[Id, Query()], after: Annotated[Id, Query()],
) -> dict[str, Any]:
    previous = queries.version_item(db, context, asset_id, before)
    current = queries.version_item(db, context, asset_id, after)
    return {"before": previous, "after": current}


@router.get("/{asset_id}/events")
def list_events(db: Database, context: Read, asset_id: Id, filters: Filters, page: ListPage) -> dict[str, Any]:
    limit = page.limit or 20
    rows, total = queries.events(db, context, asset_id, filters, limit=limit, offset=page.offset)
    return envelope(rows, total, limit, page.offset)


@router.get("/{asset_id}/events/{event_id}")
def event_detail(db: Database, context: Read, asset_id: Id, event_id: Id) -> dict[str, Any]:
    entry = queries.event_item(db, context, asset_id, event_id)
    return {**entry, "snapshot": queries.version_item(db, context, asset_id, entry["version"])}
