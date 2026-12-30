from dataclasses import replace
from datetime import datetime
from typing import Literal

import anyio
from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from app.core.pagination import Filters, ListPage, Page
from app.core.policy import PermissionContext, WebContext
from app.decision_ports import fresh_actor
from app.infra.db import Database, db_session
from app.modules.analytics.overview_service import business_date
from app.modules.exploration.asset_paths import next_business_day, saved_input
from app.modules.exploration.authority import (
    ASSET_CREATED,
    ASSET_UPDATED,
    ExploreContext,
    asset_scope,
)
from app.modules.exploration.models import AssetEvent, ExplorationAsset, MonitorObservation
from app.modules.exploration.monitor import (
    AUTH_REQUIRED,
    audience,
    authority_deadline,
    authorization_expiry,
    epoch,
    monitor_actor,
    observe,
    require_monitor_access,
)
from app.modules.exploration.planning import READ, SAVE, TOOLS, Plan
from app.modules.exploration.reads import (
    METRICS,
    TIMEOUT,
    commit_with_budget,
    expired,
    statement_budget,
)
from app.modules.exploration.service import Exploration, left
from app.modules.knowledge.contract_projection_service import lock_contract_confirmation
from app.modules.rule_assets.lifecycle import stage_asset
from app.modules.rule_assets.models import Asset as RuleAsset
from app.modules.rule_assets.schemas import GuideContent, GuideStep, NewAsset
from app.modules.system.audit import audit
from app.modules.system.models import as_utc, utc_now
from app.modules.system.schemas import Id, Input, Label
from app.spec07_ports import JsonObject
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
    reauthorize: bool = False


def service(request: Request) -> Exploration:
    return request.app.state.exploration


async def asset_transaction(request: Request, operation):
    deadline = request.state.exploration_deadline

    def invoke(db: Database):
        with statement_budget(db, deadline):
            return operation(db)

    try:
        with anyio.fail_after(left(deadline)):
            async with db_session(request) as db:
                return await run_in_threadpool(invoke, db)
    except Exception as error:
        if expired(error):
            raise HTTPException(503, TIMEOUT) from None
        raise


def lookup(db: Database, context: PermissionContext, asset_id: int, *, lock: bool = False) -> ExplorationAsset:
    statement = select(ExplorationAsset).where(*asset_scope(context), ExplorationAsset.id == asset_id)
    row = db.scalar(statement.with_for_update().execution_options(populate_existing=True) if lock else statement)
    if row is None:
        raise HTTPException(404, "未找到可访问的查证资产")
    return row


def view(row: ExplorationAsset, status: str | None = None) -> JsonObject:
    expiry = authorization_expiry(row)
    return {
        "id": row.id, "kind": row.kind, "title": row.title, "status": status or row.status, "version": row.version,
        "guide_id": row.guide_id, "created_at": as_utc(row.created_at).isoformat(),
        "updated_at": as_utc(row.updated_at).isoformat(),
        "next_run_at": as_utc(row.next_run_at).isoformat() if row.next_run_at else None,
        "last_run_at": as_utc(row.last_run_at).isoformat() if row.last_run_at else None,
        "last_run_status": row.last_run_status,
        "authorization_expires_at": expiry.isoformat() if expiry else None,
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


def stage_guide(db: Database, context: PermissionContext, title: str, plan: Plan, checked: JsonObject) -> int:
    workspace = context.selected_workspace()
    if context.user_id is None or not context.allows("rules:read"):
        raise HTTPException(403, "当前账号没有场景指导书权限")
    risk = "receivable" if "receivables" in plan.route.tools else "commitment"
    # M4 可共享的模板只保留工具任务，不带私有原单键、金额、原文或模型内容。
    instructions = []
    for tool in plan.route.tools:
        instruction = TOOLS[tool][1]
        if tool in {"receivables", "delivery", "margin"}:
            route = plan.for_tool(tool)
            period = {"current": "本月", "previous": "上月"}.get(route.month or "", "截至当前业务日")
            instruction += f"，期间为{period}"
            if route.order_no:
                instruction += "，限本轮明确输入、当前可访问的原单号"
            if route.region:
                instruction += "，请重选当前被授权的地区"
            if tool == "margin":
                basis = {"contract": "签约收入", "invoice": "开票收入", "received": "实收"}
                instruction += "，" + basis.get(route.basis or "", "按当前生效口径")
                if route.include_expedite is None:
                    instruction += "，按生效配置处理加急费"
                else:
                    instruction += "，分摊加急费" if route.include_expedite else "，不分摊加急费"
                if route.compare:
                    instruction += "，使用同一口径比较前一自然月与当期"
        instructions.append(instruction)
    terms = "；".join(instructions) + "。"
    metrics = checked.get("metrics")
    missing = [METRICS.get(str(item.get("code")), "未核指标") for item in metrics
               if isinstance(item, dict) and item.get("value") is None] if isinstance(metrics, list) else []
    gaps = "需重核 " + "、".join(missing) + " 的依据。" if missing else "记录本轮不能核实的资料。"
    steps = [
        GuideStep(phase="query", title="核对数据与原文", instruction=terms, skill_template=terms),
        GuideStep(phase="diagnose", title="核对差异", instruction="按可验证的口径核对差异和限制。",
                  skill_template="列出经营差异、涉及指标及可核验出处。"),
        GuideStep(phase="advise", title="准备跟进", instruction=gaps,
                  skill_template=gaps + "按待补依据、责任岗位和人工确认事项组织建议。"),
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
    if context.is_fde_admin or not context.allows(SAVE) or not context.allows(READ) or context.user_id is None:
        raise HTTPException(403, "当前账号不能保存查证路径")
    actor = context.user_id
    exploration = service(request)
    saved = exploration.path(context, form.follow_up, verified=True)
    plan = saved.plan
    tools = [tool for tool in plan.route.tools if tool not in {"draft_stop", "inbox"}]
    if not tools:
        raise HTTPException(409, "此结果没有可保存的只读查证路径")
    route = plan.route.model_copy(update={"tools": tools})
    plan = replace(plan, route=route, action=None, customer=None, draft_order=None)
    authority = WebAuthority.capture(context)
    form_for_read = saved.form.model_copy(update={"follow_up": None})
    deadline = request.state.exploration_deadline
    callback = await exploration.prepare(context, form_for_read, recheck=authority.recheck, saved_plan=plan,
                                         deadline=deadline, permission=SAVE)

    def write(db: Database) -> JsonObject:
        check = callback(db)
        if check["status"] not in {"ok", "partial"} or not check["evidence"]:
            raise HTTPException(409, "查证路径未能重新通过授权，请再试")
        current = fresh_actor(db, context, SAVE, enterprise_only=True)
        workspace = current.selected_workspace()
        if not current.allows(READ):
            raise HTTPException(403, "当前账号没有经营查证权限")
        guide = stage_guide(db, current, form.title, plan, check) if form.kind == "guide" else None
        now = utc_now()
        row = ExplorationAsset(
            workspace_id=workspace, actor_id=actor, guide_id=guide,
            title=form.title, kind=form.kind, status="pending" if guide else "active", version=1,
            path={"route": route.model_dump(mode="json"), "space_id": plan.space,
                  "question": saved.form.question, "authority": authority.model_dump(mode="json"),
                  "authorization_expires_at": request.state.exploration_session_expires_at.isoformat(),
                  "audience": audience(current), "epoch": 1,
                  "scopes": {tool: scope.model_dump(mode="json") for tool, scope in (plan.scopes or {}).items()}},
            created_at=now, updated_at=now,
            next_run_at=now if form.kind == "monitor" else None,
        )
        db.add(row)
        db.flush()
        event(db, row, None)
        commit_with_budget(db, deadline)
        return {"id": row.id, "version": row.version, "status": row.status, "guide_id": guide}

    return await asset_transaction(request, write)


@router.get("")
def list_assets(
    db: Database, response: Response, context: WebContext, filters: Filters, page: ListPage, kind: Kind | None = None,
) -> JsonObject:
    status = func.coalesce(RuleAsset.status, ExplorationAsset.status).label("current_status")
    statement = select(ExplorationAsset, status).outerjoin(RuleAsset, (
        RuleAsset.id == ExplorationAsset.guide_id
    ) & (RuleAsset.workspace_id == ExplorationAsset.workspace_id)).where(*asset_scope(context))
    if kind is not None:
        statement = statement.where(ExplorationAsset.kind == kind)
    statement = filters.apply(statement, at=ExplorationAsset.updated_at, status=status,
                              actor=ExplorationAsset.actor_id, text=(ExplorationAsset.title,))
    rows = page.rows(db, statement, response, ExplorationAsset.updated_at.desc(),
                        ExplorationAsset.id.desc(), default_limit=20)
    return result_page(response, page, [view(row, current_status) for row, current_status in rows])


@router.get("/{asset_id}")
def detail(db: Database, response: Response, context: WebContext, asset_id: Id) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    row = lookup(db, context, asset_id)
    status = db.scalar(select(RuleAsset.status).where(
        RuleAsset.id == row.guide_id, RuleAsset.workspace_id == row.workspace_id,
    )) if row.guide_id else None
    return view(row, status)


@router.put("/{asset_id}")
async def update(
    response: Response, context: ExploreContext, request: Request, asset_id: Id, form: UpdateInput,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    deadline = request.state.exploration_deadline
    return await asset_transaction(request, lambda db: edit_monitor(
        db, context, asset_id, form, deadline, request.state.exploration_session_expires_at,
    ))


def edit_monitor(
    db: Database, context: PermissionContext, asset_id: Id, form: UpdateInput, deadline: float, expires_at: datetime,
) -> JsonObject:
    lock_contract_confirmation(db, context.selected_workspace())
    row = lookup(db, context, asset_id, lock=True)
    current = fresh_actor(db, context, SAVE, enterprise_only=True)
    if current.user_id != row.actor_id or not current.allows(READ):
        raise HTTPException(404, "未找到可访问的查证资产")
    if row.version != form.version:
        raise HTTPException(409, "资产版本已变化，请刷新后重试")
    if row.kind != "monitor":
        raise HTTPException(409, "请在场景指导书库管理指导书")
    before = view(row)
    row.title, row.status, row.updated_at = form.title, form.status, utc_now()
    expiry = authorization_expiry(row)
    row.next_run_at = (
        min(next_business_day(row.updated_at), expiry) if row.status == "active" and expiry
        and expiry > row.updated_at and row.last_run_status != AUTH_REQUIRED else None
    )
    if form.reauthorize:
        require_monitor_access(row, current)
        previous = WebAuthority.model_validate(row.path.get("authority"))
        renewed = WebAuthority.capture(current)
        if previous.im_binding != renewed.im_binding and (
            previous.im_binding is None or renewed.im_binding is None
            or previous.im_binding[0] != renewed.im_binding[0]
        ):
            raise HTTPException(403, "请从原绑定身份重新授权")
        row.path = dict(row.path, authority=renewed.model_dump(mode="json"), audience=audience(current),
                        epoch=epoch(row) + 1, authorization_expires_at=expires_at.isoformat())
        row.last_run_at = row.last_run_status = None
        if row.status == "active":
            row.next_run_at = row.updated_at
    row.version += 1
    event(db, row, before)
    commit_with_budget(db, deadline)
    return view(row)


@router.post("/{asset_id}/run")
async def run_monitor(
    response: Response, context: ExploreContext, asset_id: Id, request: Request,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    if not context.allows(SAVE):
        raise HTTPException(403, "当前账号不能更新监控卡片")
    row = await asset_transaction(request, lambda db: lookup(db, context, asset_id))
    if row.kind != "monitor" or row.status != "active":
        raise HTTPException(409, "监控卡片当前未启用")
    # 时间筛选按本次业务日更新，固定参数仍须经过原授权。
    try:
        form, plan = saved_input(row, business_date())
    except ValueError:
        raise HTTPException(409, "保存的查证路径不完整，请重新查证并保存") from None
    exploration = service(request)
    # 已保存路径内没有命令工具，重跑也不能恢复被剔除的草案或待办。
    authority = WebAuthority.capture(context)
    version = row.version
    require_monitor_access(row, context)
    deadline = authority_deadline(row, request.state.exploration_deadline)
    callback = await exploration.prepare(context, form, recheck=authority.recheck, saved_plan=plan,
                                         permission=SAVE, deadline=deadline)

    def deliver(db: Database) -> JsonObject:
        with statement_budget(db, deadline):
            lock_contract_confirmation(db, context.selected_workspace())
            latest = lookup(db, context, asset_id, lock=True)
            if latest.version != version or latest.status != "active":
                raise HTTPException(409, "监控卡片已更新，请重新读取")
            monitor_actor(db, latest)
            value = callback(db)
            monitor_actor(db, latest)
            require_monitor_access(latest, exploration.after_lock(db, context, authority.recheck, SAVE))
            valid_until = authority_deadline(latest, deadline)
            observe(db, latest, utc_now(), str(value["status"]), value)
            commit_with_budget(db, valid_until)
            return value

    return await asset_transaction(request, deliver)


@router.get("/{asset_id}/observations")
def observations(
    db: Database, response: Response, context: WebContext, asset_id: Id, page: ListPage,
) -> JsonObject:
    row = lookup(db, context, asset_id)
    require_monitor_access(row, context)
    try:
        monitor_actor(db, row)
    except (HTTPException, ValueError):
        response.headers["Cache-Control"] = "private, no-store"
        return {
            "items": [], "total": 0, "limit": page.limit or 20, "offset": page.offset, "authorization": AUTH_REQUIRED,
        }
    statement = select(MonitorObservation).where(MonitorObservation.asset_id == row.id)
    entries = page.scalars(db, statement, response, MonitorObservation.at.desc(),
                           MonitorObservation.id.desc(), default_limit=20)
    monitor_actor(db, row)
    return result_page(response, page, [{
        "id": entry.id, "at": as_utc(entry.at).isoformat(), "status": entry.status,
        "metrics": entry.summary["metrics"] if entry.epoch == epoch(row) else [],
    } for entry in entries])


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
