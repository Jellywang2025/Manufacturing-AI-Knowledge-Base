from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import AwareDatetime
from sqlalchemy import BigInteger, cast, func, select
from sqlalchemy.orm import load_only

from app.core.policy import WebContext
from app.infra.db import Database
from app.infra.model_gateway import ModelInvocation
from app.modules.system.models import utc_now
from app.modules.system.schemas import Id, Label
from app.modules.system.service import audit
from app.modules.transfer_pack.history_projection import title
from app.modules.transfer_pack.local_review import bind_review, review_detail, review_page
from app.modules.transfer_pack.models import Transfer
from app.modules.transfer_pack.schemas import (
    ApplyCommand,
    ConnectorBind,
    ExportCommand,
    HistoryDetail,
    Preview,
    Receipt,
    ReviewBind,
    ReviewSection,
)
from app.modules.transfer_pack.service import (
    MAX_BYTES,
    active_preview,
    apply_preview,
    bind_connector,
    canonical,
    check_stored_guides,
    connector_views,
    create_export,
    create_preview,
    detail,
    find,
    history_entry,
    workspace_for,
)
from app.spec07_ports import ActionsPort, JsonObject
from app.web_authority import WebAuthority

router = APIRouter(prefix="/transfer-pack", tags=["脱敏迁厂"])
type Limit = Annotated[int, Query(ge=1, le=100)]
type Offset = Annotated[int, Query(ge=0)]
type Status = Literal["exported", "preview", "applied", "unchanged"]


def actions_for(request: Request) -> ActionsPort:
    return request.app.state.external_actions


def deny(db: Database, context: WebContext, status: int) -> None:
    db.rollback()
    audit(db, context.user_id, context.workspace_id, "transfer.denied", after={"status": status})
    db.commit()


@router.post("/exports", status_code=201)
def export(command: ExportCommand, context: WebContext, db: Database, request: Request) -> Receipt:
    try:
        result = create_export(db, context, command, actions_for(request))
        db.commit()
    except HTTPException as error:
        deny(db, context, error.status_code)
        raise
    return result


@router.get("/exports/{identifier}/download")
def download(identifier: Id, context: WebContext, db: Database) -> Response:
    result = find(db, WebAuthority.capture(context).recheck(db), identifier, kind="export")
    check_stored_guides(db, result)
    return Response(canonical(result.package), media_type="application/json; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="factory-config-{identifier}.json"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/previews", status_code=201)
def preview(
    file: Annotated[UploadFile, File()], context: WebContext, db: Database, request: Request,
) -> Preview:
    try:
        workspace_for(context)
        result = create_preview(db, context, file.file.read(MAX_BYTES + 1), actions_for(request))
        db.commit()
    except HTTPException as error:
        deny(db, context, error.status_code)
        raise
    finally:
        file.file.close()
    return result


@router.post("/previews/{identifier}/apply")
def apply(
    identifier: Id, command: ApplyCommand, context: WebContext, db: Database, request: Request,
) -> Preview:
    try:
        result = apply_preview(db, context, identifier, command, actions_for(request))
        db.commit()
    except HTTPException as error:
        deny(db, context, error.status_code)
        raise
    return result


@router.get("/previews/{identifier}")
def read_preview(identifier: Id, context: WebContext, db: Database) -> Preview:
    return active_preview(db, context, identifier)


@router.get("/connector-templates")
def connector_templates(context: WebContext, db: Database, request: Request) -> list[JsonObject]:
    return connector_views(db, context, actions_for(request))


@router.put("/connector-templates/{code}/binding")
def update_connector_binding(
    code: Label, form: ConnectorBind,
    context: WebContext, db: Database, request: Request,
) -> JsonObject:
    try:
        result = bind_connector(db, context, actions_for(request), code, form.target_code)
        db.commit()
    except HTTPException as error:
        deny(db, context, error.status_code)
        raise
    return result


@router.get("/local-review")
def list_review(
    context: WebContext, db: Database, limit: Limit = 20, offset: Offset = 0, release_only: bool = False,
) -> JsonObject:
    return review_page(db, context, limit=limit, offset=offset, release_only=release_only)


@router.get("/local-review/{section}/{code}")
def local_review_detail(
    section: ReviewSection, code: Label, context: WebContext, db: Database,
    q: Annotated[str, Query(max_length=120)] = "", limit: Limit = 20, offset: Offset = 0,
) -> JsonObject:
    return review_detail(db, context, section, code, limit=limit, offset=offset, search=q.strip())


@router.delete("/local-review/{section}/{code}/binding")
def clear_local_review_binding(
    section: ReviewSection, code: Label, context: WebContext, db: Database, version: Id,
) -> JsonObject:
    try:
        item = bind_review(db, context, section, code, None, expected_version=version)
        db.commit()
    except HTTPException as error:
        deny(db, context, error.status_code)
        raise
    return item


@router.put("/local-review/{section}/{code}/binding")
def bind_local_review(
    section: ReviewSection, code: Label, form: ReviewBind, context: WebContext, db: Database,
) -> JsonObject:
    try:
        item = bind_review(db, context, section, code, form)
        db.commit()
    except HTTPException as error:
        deny(db, context, error.status_code)
        raise
    return item


@router.get("/history")
def history(
    context: WebContext, db: Database, q: Annotated[str | None, Query(max_length=120)] = None,
    status: Status | None = None, start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    end: Annotated[AwareDatetime | None, Query(alias="to")] = None, limit: Limit = 20, offset: Offset = 0,
):
    actor = WebAuthority.capture(context).recheck(db)
    query = select(Transfer).where(Transfer.workspace_id == workspace_for(actor))
    if q:
        query = query.where(title().contains(q, autoescape=True))
    if status:
        query = query.where(Transfer.status == status)
    if start:
        query = query.where(Transfer.created_at >= start)
    if end:
        query = query.where(Transfer.created_at <= end)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.options(load_only(
        Transfer.id, Transfer.kind, Transfer.version, Transfer.status, Transfer.actor_id,
        Transfer.section_codes, Transfer.created_at, Transfer.updated_at,
    )).order_by(Transfer.created_at.desc(), Transfer.id.desc()).limit(limit).offset(offset))
    return {"items": [history_entry(row) for row in rows], "total": total, "limit": limit, "offset": offset}


@router.get("/history/{identifier}")
def history_detail(identifier: Id, context: WebContext, db: Database) -> HistoryDetail:
    return detail(find(db, WebAuthority.capture(context).recheck(db), identifier))


@router.get("/model-observation")
def observe_models(context: WebContext, db: Database, request: Request):
    # 既有 SDK 观测为部署级。仅 FDE 可看分路汇总，不返回模型名称、端点或逐请求日志。
    workspace_for(WebAuthority.capture(context).recheck(db))
    cutoff = utc_now() - timedelta(days=7)
    kinds = {"chat": "chat", "chat_stream": "chat", "vision": "vision",
             "ocr": "vision", "embedding": "embedding"}
    kind = ModelInvocation.kind
    tokens = ModelInvocation.usage["total_tokens"].as_integer()
    result = {slot: {"kind": slot, "calls": 0, "latency_ms": None, "tokens": None}
              for slot in ("chat", "vision", "embedding")}
    counts: dict[str, int] = {slot: 0 for slot in result}
    rows = db.execute(select(
        kind, func.count(), func.sum(cast(ModelInvocation.latency_ms, BigInteger)),
        func.sum(cast(tokens, BigInteger)),
    ).where(kind.in_(kinds), ModelInvocation.created_at >= cutoff).group_by(kind))
    for provider, count, latency, token_sum in rows:
        slot = kinds[provider]
        result[slot]["calls"] += count
        counts[slot] += latency
        if token_sum is not None:
            result[slot]["tokens"] = (result[slot]["tokens"] or 0) + token_sum
    for slot, latency in counts.items():
        if result[slot]["calls"]:
            result[slot]["latency_ms"] = round(latency / result[slot]["calls"])
    has_vision = bool(getattr(request.app.state, "vision_observation_enabled", False) or result["vision"]["calls"])
    for slot, value in result.items():
        value["available"] = slot != "vision" or has_vision
    return {"days": 7, "scope": "deployment", "items": list(result.values())}
