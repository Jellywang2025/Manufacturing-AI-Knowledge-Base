from dataclasses import replace
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.core.pagination import Filters, ListPage, Page
from app.core.policy import PermissionContext, WebContext
from app.decision_ports import fresh_actor
from app.infra.db import Database, db_session
from app.modules.analytics.overview_service import business_date
from app.modules.exploration.authority import (
    ASSET_CREATED,
    ASSET_UPDATED,
    ExploreContext,
    asset_scope,
)
from app.modules.exploration.models import AssetEvent, ExplorationAsset
from app.modules.exploration.planning import SAVE, TOOLS, Plan, Route, authorize_plan
from app.modules.exploration.service import Exploration
from app.modules.rule_assets.lifecycle import stage_asset
from app.modules.rule_assets.schemas import GuideContent, GuideStep, NewAsset
from app.modules.system.audit import audit
from app.modules.system.models import as_utc, utc_now
from app.modules.system.schemas import Id, Input, Label
from app.spec07_ports import ExploreInput, JsonObject
from app.web_authority import WebAuthority

router = APIRouter(prefix="/exploration/assets", tags=["经营查证资产"])
type Kind = Literal["guide", "monitor"]
type State = Literal["active", "disabled"]


class SaveInput(Input):
    kind: Kind
    title: Label
    follow_up: Label


class UpdateInput(Input):
    version: Id
    title: Label
    status: State


def service(request: Request) -> Exploration:
    return request.app.state.exploration


def lookup(db: Database, context: PermissionContext, asset_id: int, *, lock: bool = False) -> ExplorationAsset:
    statement = select(ExplorationAsset).where(*asset_scope(context), ExplorationAsset.id == asset_id)
    row = db.scalar(statement.with_for_update() if lock else statement)
    if row is None:
        raise HTTPException(404, "未找到可访问的查证资产")
    return row


def view(row: ExplorationAsset) -> JsonObject:
    return {
        "id": row.id, "kind": row.kind, "title": row.title, "status": row.status, "version": row.version,
        "guide_id": row.guide_id, "created_at": as_utc(row.created_at).isoformat(),
        "updated_at": as_utc(row.updated_at).isoformat(),
    }


def event(db: Database, row: ExplorationAsset, before: JsonObject | None) -> None:
    current = view(row)
    db.add(AssetEvent(
        asset_id=row.id, actor_id=row.actor_id, version=row.version, title=row.title,
        status=row.status, at=row.updated_at, before=before, after=current,
    ))
    audit(db, row.actor_id, row.workspace_id, ASSET_UPDATED if before else ASSET_CREATED, row.id,
          before=before, after=current)


def result_page(response: Response, page: Page, items: list[JsonObject]) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": list(items), "total": int(response.headers["X-Total-Count"]),
            "limit": page.limit or 20, "offset": page.offset}


def stage_guide(db: Database, context: PermissionContext, title: str, plan: Plan) -> int:
    workspace = context.selected_workspace()
    if context.user_id is None or not context.allows("rules:read"):
        raise HTTPException(403, "当前账号没有场景指导书权限")
    risk = "receivable" if "receivables" in plan.route.tools else "commitment"
    # M4 可共享的模板只保留工具任务，不带私有原单键、金额、原文或模型内容。
    terms = "，".join(TOOLS[tool][1] for tool in plan.route.tools)
    steps = [
        GuideStep(phase="query", title="核对数据与原文", instruction=terms, skill_template=terms),
        GuideStep(phase="diagnose", title="核对差异", instruction="按可验证的口径核对差异和限制。",
                  skill_template="列出经营差异、涉及指标及可核验出处。"),
        GuideStep(phase="advise", title="准备跟进", instruction="列出需补依据和需要责任人核准的事项。",
                  skill_template="按待补依据、责任岗位和人工确认事项组织建议。"),
    ]
    return stage_asset(db, workspace, context.user_id, NewAsset(
        kind="guide", object_type=risk, title=title,
        summary="从已授权的经营查证保存，按现有流程启用后供同事使用。",
        content=GuideContent(steps=steps),
    ), utc_now(), status="pending").id


@router.post("", status_code=201)
async def create(
    request: Request, response: Response, context: ExploreContext, form: SaveInput,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    if context.is_fde_admin or not context.allows(SAVE) or context.user_id is None:
        raise HTTPException(403, "当前账号不能保存查证路径")
    actor = context.user_id
    exploration = service(request)
    saved = exploration.path(context, form.follow_up, verified=True)
    plan = saved.plan
    tools = [tool for tool in plan.route.tools if tool not in {"draft_stop", "inbox"}]
    if not tools:
        raise HTTPException(409, "此结果没有可保存的只读查证路径")
    route = plan.route.model_copy(update={"tools": tools})
    plan = replace(plan, route=route, action=None, customer=None)
    authority = WebAuthority.capture(context)
    form_for_read = saved.form.model_copy(update={"follow_up": form.follow_up})
    callback = await exploration.prepare(context, form_for_read, recheck=authority.recheck)

    def write(db: Database) -> JsonObject:
        check = callback(db)
        if check["status"] not in {"ok", "partial"}:
            raise HTTPException(409, "查证路径未能重新通过授权，请再试")
        current = fresh_actor(db, context, SAVE, enterprise_only=True)
        workspace = current.selected_workspace()
        guide = stage_guide(db, current, form.title, plan) if form.kind == "guide" else None
        now = utc_now()
        row = ExplorationAsset(
            workspace_id=workspace, actor_id=actor, guide_id=guide,
            title=form.title, kind=form.kind, status="pending" if guide else "active", version=1,
            path={"route": route.model_dump(mode="json"), "space_id": plan.space,
                  "question": saved.form.question},
            created_at=now, updated_at=now,
        )
        db.add(row)
        db.flush()
        event(db, row, None)
        db.commit()
        return {"id": row.id, "version": row.version, "status": row.status, "guide_id": guide}

    async with db_session(request) as db:
        return await run_in_threadpool(write, db)


@router.get("")
def list_assets(
    db: Database, response: Response, context: WebContext, filters: Filters, page: ListPage, kind: Kind | None = None,
) -> JsonObject:
    statement = select(ExplorationAsset).where(*asset_scope(context))
    if kind is not None:
        statement = statement.where(ExplorationAsset.kind == kind)
    statement = filters.apply(statement, at=ExplorationAsset.updated_at, status=ExplorationAsset.status,
                              actor=ExplorationAsset.actor_id, text=(ExplorationAsset.title,))
    rows = page.scalars(db, statement, response, ExplorationAsset.updated_at.desc(),
                        ExplorationAsset.id.desc(), default_limit=20)
    return result_page(response, page, [view(row) for row in rows])


@router.get("/{asset_id}")
def detail(db: Database, response: Response, context: WebContext, asset_id: Id) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    return view(lookup(db, context, asset_id))


@router.put("/{asset_id}")
def update(db: Database, response: Response, context: WebContext, asset_id: Id, form: UpdateInput) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    row = lookup(db, context, asset_id, lock=True)
    current = fresh_actor(db, context, SAVE, enterprise_only=True)
    if current.user_id != row.actor_id:
        raise HTTPException(404, "未找到可访问的查证资产")
    if row.version != form.version:
        raise HTTPException(409, "资产版本已变化，请刷新后重试")
    if row.kind != "monitor":
        raise HTTPException(409, "请在场景指导书库管理指导书")
    before = view(row)
    row.title, row.status, row.updated_at = form.title, form.status, utc_now()
    row.version += 1
    event(db, row, before)
    db.commit()
    return view(row)


@router.post("/{asset_id}/run")
async def run_monitor(
    response: Response, context: ExploreContext, asset_id: Id, request: Request,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    async with db_session(request) as db:
        row = await run_in_threadpool(lookup, db, context, asset_id)
    if row.kind != "monitor" or row.status != "active":
        raise HTTPException(409, "监控卡片当前未启用")
    # 时间筛选按本次业务日更新，固定参数仍须经过原授权。
    route = Route.model_validate(row.path["route"])
    form = ExploreInput.model_validate({"question": row.path["question"], "space_id": row.path["space_id"]})
    exploration = service(request)
    # 已保存路径内没有命令工具，重跑也不能恢复被剔除的草案或待办。
    plan = replace(authorize_plan(context, form, route, business_date()), action=None, customer=None)
    plan = replace(plan, route=route) if not plan.restricted else plan
    token = exploration.remember(context, form, plan, verified=False)
    authority = WebAuthority.capture(context)
    version = row.version
    callback = await exploration.prepare(context, form.model_copy(update={"follow_up": token}), recheck=authority.recheck)

    def deliver(db: Database) -> JsonObject:
        latest = lookup(db, context, asset_id, lock=True)
        if latest.version != version or latest.status != "active":
            raise HTTPException(409, "监控卡片已更新，请重新读取")
        value = callback(db)
        db.commit()
        return value

    async with db_session(request) as db:
        return await run_in_threadpool(deliver, db)


def project_event(row: AssetEvent) -> JsonObject:
    return {"id": row.id, "version": row.version, "at": as_utc(row.at).isoformat(),
            "status": row.status, "actor_id": row.actor_id, "before": row.before, "after": row.after}


@router.get("/{asset_id}/history")
def history(
    db: Database, response: Response, context: WebContext, asset_id: Id, filters: Filters, page: ListPage,
) -> JsonObject:
    lookup(db, context, asset_id)
    statement = filters.apply(select(AssetEvent).where(AssetEvent.asset_id == asset_id),
                              at=AssetEvent.at, status=AssetEvent.status, actor=AssetEvent.actor_id,
                              text=(AssetEvent.title,))
    rows = page.scalars(db, statement, response, AssetEvent.at.desc(), AssetEvent.id.desc(), default_limit=20)
    return result_page(response, page, [project_event(row) for row in rows])


@router.get("/{asset_id}/history/{event_id}")
def history_detail(
    db: Database, response: Response, context: WebContext, asset_id: Id, event_id: Id,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    lookup(db, context, asset_id)
    row = db.scalar(select(AssetEvent).where(AssetEvent.asset_id == asset_id, AssetEvent.id == event_id))
    if row is None:
        raise HTTPException(404, "未找到可访问的资产历史")
    return project_event(row)
