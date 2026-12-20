from asyncio import get_running_loop, run_coroutine_threadsafe, to_thread
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from functools import partial
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.pagination import Filters, ListPage
from app.core.policy import (
    PermissionContext,
    get_permission_context,
    get_web_context,
    require_web_permission,
)
from app.infra.db import Database, db_session
from app.modules.analytics import playbook_service, report_service
from app.modules.analytics.playbook_access import verify_scope
from app.modules.analytics.playbook_evidence import Scene
from app.modules.analytics.playbook_service import (
    PLAYBOOK_READ,
    RECEIVABLES_DOMAIN,
    AnalysisResult,
    GuidanceRequest,
)
from app.modules.analytics.report_service import (
    REPORT_READ,
    ReportDetail,
    ReportSummary,
    ShareOptions,
)
from app.modules.analytics.schemas import Input
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.knowledge.router import no_store
from app.modules.system.schemas import Id
from app.web_authority import Bearer, current_web_authority

router = APIRouter(prefix="/analysis", tags=["场景分析与报告"], dependencies=[Depends(no_store)])
PERMISSIONS = {
    PLAYBOOK_READ: "查看 OTC 场景分析",
    RECEIVABLES_DOMAIN: "查看回款场景敏感指标",
    REPORT_READ: "查看与管理分析报告",
}
require_playbook_read = require_web_permission(PLAYBOOK_READ)
ReportRead = Annotated[PermissionContext, Depends(require_web_permission(REPORT_READ))]


async def playbook_context(request: Request, credentials: Bearer) -> PermissionContext:
    async with db_session(request) as db:
        context = await run_in_threadpool(get_permission_context, request, db, credentials)
        return require_playbook_read(get_web_context(context))


PlaybookRead = Annotated[PermissionContext, Depends(playbook_context)]


class RunInput(Input):
    scene: Scene
    business_date: date


class RunView(AnalysisResult):
    analysis_id: int


class SaveInput(Input):
    analysis_id: Id
    title: str = Field(min_length=1, max_length=160)


class ShareInput(Input):
    user_ids: set[Id] = Field(default_factory=set, max_length=100)
    department_ids: set[Id] = Field(default_factory=set, max_length=100)
    acknowledge_restricted: bool = Field(default=False, strict=True)


@router.post("/otc/runs", status_code=201)
async def run(
    form: RunInput,
    request: Request,
    context: PlaybookRead,
    credentials: Bearer,
) -> RunView:
    state = request.app.state
    storage, gateway, cipher = state.storage_provider, state.model_gateway, state.credential_cipher

    def snapshot(db: Session) -> tuple[AnalysisResult, GuidanceRequest | None]:
        current_web_authority(request, db, context, credentials)
        result = playbook_service.calculate_otc_facts(
            context, form.scene, form.business_date, db=db, storage=storage,
        )
        guidance = playbook_service.prepare_guidance(result, db, context, gateway, cipher)
        return result, guidance

    async with db_session(request) as db:
        result, guidance = await run_in_threadpool(snapshot, db)

    def check_guidance(db: Session, prepared: GuidanceRequest, *, body: bool) -> None:
        workspace = context.selected_workspace()
        lock_mapping(db, workspace)
        playbook_service.require_guidance_config(db, workspace, cipher, gateway, prepared.config)
        if body:
            playbook_service.verify_web_result(db, context, result, storage)
            playbook_service.require_guidance_basis(db, context, result, prepared)
        else:
            playbook_service.require_analysis(db, verify_scope(db, context), result.scene)
        # 权限行锁可能需要等待，放行前用原令牌重新检查到期时间。
        current_web_authority(request, db, context, credentials)

    async def verify_outbound(prepared: GuidanceRequest, *, body: bool) -> None:
        async with db_session(request) as db:
            await run_in_threadpool(check_guidance, db, prepared, body=body)

    advice = ""
    if guidance is not None:
        loop = get_running_loop()

        @contextmanager
        def authorize(prepared: GuidanceRequest, *, body: bool) -> Iterator[None]:
            # 在模型线程等待独立的数据库事务完成，网络写出时 SQLite 会话锁也已释放。
            run_coroutine_threadsafe(verify_outbound(prepared, body=body), loop).result()
            yield

        # 模型调用使用独立线程池，校验仍可在 Starlette 的数据库工作线程执行。
        advice = await to_thread(
            playbook_service.request_model_advice,
            result.scene,
            guidance,
            gateway,
            partial(authorize, guidance, body=False),
            partial(authorize, guidance, body=True),
        )

    def save_run(db: Session) -> RunView:
        playbook_service.verify_web_result(db, context, result, storage)
        if guidance is not None:
            playbook_service.require_guidance_basis(db, context, result, guidance)
            playbook_service.require_guidance_config(
                db, context.selected_workspace(), cipher, gateway, guidance.config,
            )
        playbook_service.apply_model_advice(result, guidance, advice)
        current_web_authority(request, db, context, credentials)
        analysis_id = report_service.record_run(db, context, result)
        db.commit()
        return RunView(analysis_id=analysis_id, **result.model_dump())

    async with db_session(request) as db:
        return await run_in_threadpool(save_run, db)


@router.get("/reports")
def reports(
    db: Database, context: ReportRead, response: Response, filters: Filters, page: ListPage,
) -> list[ReportSummary]:
    return report_service.list_reports(db, context, filters, page, response)


@router.post("/reports", status_code=201)
def save(form: SaveInput, db: Database, context: ReportRead) -> ReportSummary:
    result = report_service.save_report(db, context, form.analysis_id, form.title)
    db.commit()
    return result


@router.get("/reports/{report_id}")
def view(report_id: Id, db: Database, context: ReportRead) -> ReportDetail:
    return report_service.read_report(db, context, report_id)


@router.get("/reports/{report_id}/export")
def export(
    report_id: Id, db: Database, context: ReportRead, format: Literal["json"] = "json"
) -> JSONResponse:
    report = report_service.read_report(db, context, report_id)
    return JSONResponse(
        report.model_dump(mode="json"),
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="analysis-{report_id}.{format}"',
        },
    )


@router.get("/reports/{report_id}/share-options")
def share_options(report_id: Id, db: Database, context: ReportRead) -> ShareOptions:
    return report_service.share_options(db, context, report_id)


@router.post("/reports/{report_id}/share", status_code=204)
def share(report_id: Id, form: ShareInput, db: Database, context: ReportRead) -> None:
    report_service.share(
        db, context, report_id, form.user_ids, form.department_ids, form.acknowledge_restricted
    )
    db.commit()
