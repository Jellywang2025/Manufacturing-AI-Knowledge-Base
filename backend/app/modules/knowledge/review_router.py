from asyncio import to_thread
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.policy import (
    PermissionContext,
    _build_context,
    active_user,
    bearer,
    get_permission_context,
    get_web_context,
    require_web_permission,
)
from app.infra.db import Database, db_session
from app.infra.model_gateway import ModelConfig, ModelGateway
from app.modules.knowledge import preview, recognition_queue, review_service, service
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import MANAGE, READ, current_operation_condition
from app.modules.knowledge.recognition import OcrProvider, OfflineOcr, RecognitionError
from app.modules.knowledge.review_extraction import Fact
from app.modules.knowledge.review_models import RecognitionJob, ReviewFact
from app.modules.knowledge.review_types import (
    BatchDecision,
    RecognitionInput,
    RecognitionPage,
    SourceLine,
    VisualInput,
)
from app.modules.knowledge.router import Read, no_store, original
from app.modules.knowledge.table_review import document_tables
from app.modules.system.models import User
from app.modules.system.schemas import Id
from app.modules.system.service import effective_model

router = APIRouter(prefix="/knowledge", tags=["资料复核"], dependencies=[Depends(no_store)])
require_visual_read = require_web_permission(READ)


def visual_document(
    db: Session,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    document_id: int,
) -> tuple[PermissionContext, Document]:
    context = require_visual_read(get_web_context(get_permission_context(request, db, credentials)))
    return context, review_service.writable_document(db, context, document_id, lock=False)


def visual_source(
    db: Session,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    document_id: int,
    form: VisualInput,
    render_locally: bool,
) -> tuple[PermissionContext, Document, tuple[int, str | None] | None, ModelConfig | None]:
    context, document = visual_document(db, request, credentials, document_id)
    if form.engine == "CLOUD":
        raise HTTPException(403, "离线识别禁止调用云端视觉服务", headers=service.NO_STORE)
    watermark = None
    if render_locally and not document.allow_download:
        viewer = service.actor_id(context)
        name = db.scalar(select(User.username).where(User.id == viewer))
        watermark = (viewer, name)
    config = None
    if render_locally:
        configured, source = effective_model(
            db,
            context.selected_workspace(),
            request.app.state.credential_cipher,
            request.app.state.model_gateway,
            "vision",
        )
        if source == "workspace":
            config = configured
    db.expunge(document)
    return context, document, watermark, config


def current_visual_source(
    db: Session,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    document_id: int,
    form: VisualInput,
    render_locally: bool,
    original_context: PermissionContext,
) -> tuple[PermissionContext, Document, tuple[int, str | None] | None, ModelConfig | None]:
    try:
        return visual_source(db, request, credentials, document_id, form, render_locally)
    except HTTPException as error:
        if (
            error.status_code != 401
            or original_context.is_fde_admin
            or original_context.user_id is None
        ):
            raise
        # 进入复核后岗位权限被收回，沿用资料不可访问的响应。已作废会话始终拒绝。
        user = db.get(User, original_context.user_id, populate_existing=True)
        if user is not None and active_user(db, user) and not user.must_change_password:
            workspace = original_context.selected_workspace()
            if user.workspace_id == workspace:
                latest = _build_context(
                    db, workspace, user, None, web_auth_version=user.auth_version
                )
                if not (latest.allows(READ) and latest.allows(MANAGE)):
                    raise service.unavailable() from None
        raise


def visual_hints(
    gateway: ModelGateway,
    raster: bytes,
    config: ModelConfig | None,
) -> list[dict[str, Any]]:
    try:
        return (
            gateway.local_visual_hints(raster)
            if config is None
            else gateway.local_visual_hints(raster, config)
        )
    except ValueError as error:
        raise HTTPException(503, str(error), headers=service.NO_STORE) from None


@router.get("/documents/{document_id}/recognition")
def recognition(document_id: Id, context: Read, db: Database) -> dict[str, Any]:
    service.readable_document(db, context, document_id)
    job = db.get(RecognitionJob, document_id)
    if job is None:
        return {"status": "UNPROCESSED", "pages": [], "tables": []}
    pages = [RecognitionPage.model_validate(page) for page in job.pages]
    facts = [
        Fact.model_validate(row.data)
        for row in db.scalars(review_service.facts_query(document_id).where(ReviewFact.active))
    ]
    tables = document_tables(pages, facts)
    service.readable_document(db, context, document_id)
    return {"status": job.status, "pages": job.pages, "tables": tables, "error": job.error}


@router.post("/documents/{document_id}/recognition", status_code=202)
def request_recognition(
    document_id: Id,
    form: RecognitionInput,
    context: Read,
    db: Database,
) -> dict[str, str]:
    review_service.writable_document(db, context, document_id)
    job = recognition_queue.enqueue(db, document_id, force=form.force_ocr)
    db.commit()
    return {"status": job.status}


@router.post("/documents/{document_id}/recognition/visual-review")
async def visual_review(
    document_id: Id,
    form: VisualInput,
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> dict[str, Any]:
    provider = cast(OfflineOcr | OcrProvider, request.app.state.ocr_provider)
    async with db_session(request) as db:
        context, document, watermark, config = await run_in_threadpool(
            visual_source,
            db,
            request,
            credentials,
            document_id,
            form,
            isinstance(provider, OfflineOcr),
        )

    async def check_current_source() -> None:
        async with db_session(request) as db:
            _, current, current_watermark, current_config = await run_in_threadpool(
                current_visual_source,
                db,
                request,
                credentials,
                document_id,
                form,
                isinstance(provider, OfflineOcr),
                context,
            )
            if (
                current.object_key != document.object_key
                or current.media_type != document.media_type
                or current.allow_download != document.allow_download
                or current_watermark != watermark
                or current_config != config
            ):
                raise HTTPException(
                    409, "资料授权或视觉配置已更新，请重试", headers=service.NO_STORE
                )

    # 原件读取、渲染与网络调用期间均不持有数据库会话。
    failure = None
    try:
        data = await to_thread(original, request, context, document)
        if isinstance(provider, OfflineOcr):
            raster, _, _ = await to_thread(
                preview.render_page,
                data,
                document.media_type,
                form.page_no,
                watermark,
                max_edge=1152,
            )
            await check_current_source()
            suggestions = await to_thread(
                visual_hints, request.app.state.model_gateway, raster, config
            )
        else:
            await check_current_source()
            suggestions = await to_thread(
                provider.recognize_page, data, form.page_no, engine="LOCAL_VISION"
            )
    except HTTPException as error:
        suggestions = []
        failure = error
    # 已撤权的会话不应收到本次视觉调用的结果或错误。
    await check_current_source()
    if failure is not None:
        raise failure
    return {"page_no": form.page_no, "suggestions": suggestions}


@router.get("/spaces/{space_id}/review-items")
def queue(space_id: Id, context: Read, db: Database) -> list[dict[str, Any]]:
    return review_service.review_queue(db, context, space_id)


@router.get("/documents/{document_id}/review-items/{item_id}")
def item(document_id: Id, item_id: Id, context: Read, db: Database) -> dict[str, Any]:
    service.readable_document(db, context, document_id)
    row = db.scalar(
        review_service.facts_query(document_id).where(ReviewFact.id == item_id, ReviewFact.active)
    )
    if row is None:
        raise service.unavailable()
    can_review = bool(db.scalar(select(current_operation_condition(context, MANAGE))))
    document = service.readable_document(db, context, document_id)
    return review_service.item_view(row, document, can_review=can_review)


def prepare_decisions(
    db: Session,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    document_id: int,
    form: BatchDecision,
) -> tuple[PermissionContext, review_service.DateSourceNeeded, Engine] | None:
    context = require_visual_read(get_web_context(get_permission_context(request, db, credentials)))
    try:
        review_service.apply_decisions(db, context, document_id, form.items)
    except review_service.DateSourceNeeded as needed:
        engine = cast(Engine, db.get_bind())
        db.expunge(needed.document)
        return context, needed, engine
    return None


@router.post("/documents/{document_id}/review-decisions", status_code=204)
async def decisions(
    document_id: Id,
    form: BatchDecision,
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    async with db_session(request) as db:
        pending = await run_in_threadpool(
            prepare_decisions, db, request, credentials, document_id, form
        )
    if pending is None:
        return
    context, needed, engine = pending
    # 补读期间不占用数据库会话、资料锁或 SQLite 的请求锁。
    failure = None
    try:
        pages = await to_thread(
            read_date_pages, request, context, needed.document, sorted(needed.pages), engine
        )
    except HTTPException as error:
        pages = []
        failure = error
    async with db_session(request) as db:
        context, _ = await run_in_threadpool(visual_document, db, request, credentials, document_id)
        if failure is not None:
            raise failure
        await run_in_threadpool(
            review_service.apply_decisions,
            db,
            context,
            document_id,
            needed.decisions,
            checked_pages={page.page_no: page for page in pages},
        )


def read_date_pages(
    request: Request,
    context: PermissionContext,
    document: Document,
    page_numbers: list[int],
    engine: Engine,
) -> list[RecognitionPage]:
    data = original(request, context, document)
    provider = cast(OfflineOcr | OcrProvider, request.app.state.ocr_provider)
    try:
        if isinstance(provider, OfflineOcr):
            with recognition_queue.document_slot(engine) as acquired:
                if not acquired:
                    raise HTTPException(
                        503, "离线识别正在处理其他资料，请稍后重试", headers=service.NO_STORE
                    )
                return provider.recognize_pages(data, page_numbers)
        return [
            RecognitionPage(
                page_no=number,
                source="LOCAL_CPU",
                lines=[
                    SourceLine.model_validate(raw | {"page_no": number})
                    for raw in provider.recognize_page(data, number, engine="LOCAL_CPU")
                ],
            )
            for number in page_numbers
        ]
    except (OSError, RecognitionError):
        raise HTTPException(
            503, "暂时无法重读日期原页，可保留待核对", headers=service.NO_STORE
        ) from None


@router.get("/documents/{document_id}/formal-evidence")
def evidence(document_id: Id, context: Read, db: Database) -> list[dict[str, Any]]:
    return review_service.current_evidence(db, context, document_id)


@router.get("/documents/{document_id}/formal-evidence/{evidence_id}")
def evidence_reference(
    document_id: Id, evidence_id: Id, context: Read, db: Database
) -> dict[str, Any]:
    return review_service.reference(db, context, document_id, evidence_id)


@router.get("/documents/{document_id}/calibration-logs")
def logs(document_id: Id, context: Read, db: Database) -> list[dict[str, Any]]:
    service.readable_document(db, context, document_id)
    entries = review_service.calibration_logs(db, document_id)
    service.readable_document(db, context, document_id)
    return entries
