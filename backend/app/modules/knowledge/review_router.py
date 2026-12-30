from asyncio import CancelledError, create_task, sleep, to_thread
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from threading import Event
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from psycopg.errors import QueryCanceled
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app.core.pagination import Filters, ListPage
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
from app.infra.worker_queue import lock_timed_out, ticks, utc_now
from app.modules.knowledge import preview, qa_material, recognition_queue, review_service, service
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import MANAGE, READ, current_operation_condition
from app.modules.knowledge.recognition import OcrProvider, OfflineOcr, RecognitionError
from app.modules.knowledge.recognition_dates import read_pages as read_queued_date_pages
from app.modules.knowledge.recognition_dates import unavailable as date_unavailable
from app.modules.knowledge.review_extraction import Fact
from app.modules.knowledge.review_models import ReviewFact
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


@dataclass(frozen=True, slots=True)
class VisualSource:
    context: PermissionContext
    document: Document
    watermark: tuple[int, str, str | None] | None
    config: ModelConfig | None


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
) -> VisualSource:
    context, document = visual_document(db, request, credentials, document_id)
    if form.engine == "CLOUD":
        raise HTTPException(403, "离线识别禁止调用云端视觉服务", headers=service.NO_STORE)
    watermark = None
    if render_locally and not document.allow_download:
        watermark = service.preview_identity(db, context)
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
    return VisualSource(context, document, watermark, config)


def current_visual_source(
    db: Session,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    document_id: int,
    form: VisualInput,
    render_locally: bool,
    original_context: PermissionContext,
) -> VisualSource:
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
                    db, workspace, user, None, web_auth_version=user.auth_version,
                    role_limit=original_context.role_ids, web_session_id=original_context.web_session_id,
                )
                if not (latest.allows(READ) and latest.allows(MANAGE)):
                    raise service.unavailable() from None
        raise


def require_current_visual_source(
    db: Session, request: Request, credentials: HTTPAuthorizationCredentials | None,
    form: VisualInput, offline: bool, expected: VisualSource,
) -> None:
    workspace = expected.context.selected_workspace()
    qa_material.lock_material(db, workspace, expected.document.space_id, {expected.document.id})
    qa_material.lock_readers(db, workspace, {service.actor_id(expected.context)})
    current = current_visual_source(
        db, request, credentials, expected.document.id, form, offline, expected.context,
    )
    if (
        current.document.object_key != expected.document.object_key
        or current.document.media_type != expected.document.media_type
        or current.document.allow_download != expected.document.allow_download
        or current.watermark != expected.watermark
        or current.config != expected.config
    ):
        raise HTTPException(409, "资料授权或视觉配置已更新，请重试", headers=service.NO_STORE)


def visual_hints(
    request: Request, credentials: HTTPAuthorizationCredentials | None,
    form: VisualInput, provider: OfflineOcr | OcrProvider, source: VisualSource, prepared: bytes,
) -> list[dict[str, Any]]:
    offline = isinstance(provider, OfflineOcr)
    factory: sessionmaker[Session] = request.app.state.session_factory

    @contextmanager
    def authorize() -> Iterator[None]:
        with factory() as db:
            require_current_visual_source(db, request, credentials, form, offline, source)
        yield

    # 在线程真正运行时复查，避免发送任务在队列中等待时沿用旧授权。
    with authorize():
        pass
    if not offline:
        return provider.recognize_page(prepared, form.page_no, engine="LOCAL_VISION")
    gateway: ModelGateway = request.app.state.model_gateway
    try:
        return gateway.local_visual_hints(prepared, source.config, authorize=authorize)
    except ValueError as error:
        raise HTTPException(503, str(error), headers=service.NO_STORE) from None


@router.get("/documents/{document_id}/recognition")
def recognition(document_id: Id, context: Read, db: Database) -> dict[str, Any]:
    service.readable_document(db, context, document_id)
    snapshot = recognition_queue.recognition_snapshot(db, document_id)
    if snapshot is None:
        return {
            "status": "UNPROCESSED", "pages": [], "tables": [],
            "current_page": 0, "total_pages": 0,
            "critical_pending": 0, "noncritical_released": 0,
        }
    job, task = snapshot
    pages = [RecognitionPage.model_validate(page) for page in job.pages]
    facts = [
        Fact.model_validate(row.data)
        for row in db.scalars(review_service.facts_query(document_id).where(ReviewFact.active))
    ]
    tables = document_tables(pages, facts)
    service.readable_document(db, context, document_id)
    status, current_page, total_pages = recognition_queue.recognition_state(job, task)
    error = "识别任务已重试三次，请检查离线识别后重新提交" if status == "DEAD_LETTER" else job.error
    return {
        "status": "FAILED" if status == "DEAD_LETTER" else status,
        "pages": job.pages, "tables": tables, "error": error,
        "current_page": current_page, "total_pages": total_pages,
        "critical_pending": job.critical_pending, "noncritical_released": job.noncritical_released,
    }


@router.post("/documents/{document_id}/recognition", status_code=202)
def request_recognition(
    document_id: Id,
    form: RecognitionInput,
    context: Read,
    db: Database,
) -> dict[str, str]:
    document = review_service.writable_document(db, context, document_id)
    service.require_latest(document)
    job = recognition_queue.enqueue(db, context.selected_workspace(), document_id, force=form.force_ocr)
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
        source = await run_in_threadpool(
            visual_source,
            db,
            request,
            credentials,
            document_id,
            form,
            isinstance(provider, OfflineOcr),
        )

    # 原件读取、渲染与网络调用期间均不持有数据库会话。
    failure = None
    try:
        prepared = await to_thread(original, request, source.context, source.document)
        if isinstance(provider, OfflineOcr):
            prepared, _, _ = await to_thread(
                preview.render_page,
                prepared,
                source.document.media_type,
                form.page_no,
                source.watermark,
                max_edge=1152,
            )
        suggestions = await to_thread(visual_hints, request, credentials, form, provider, source, prepared)
    except HTTPException as error:
        suggestions = []
        failure = error
    # 已撤权的会话不应收到本次视觉调用的结果或错误。
    async with db_session(request) as db:
        await run_in_threadpool(
            require_current_visual_source, db, request, credentials, form,
            isinstance(provider, OfflineOcr), source,
        )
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
) -> tuple[PermissionContext, review_service.DateSourceNeeded] | None:
    context = require_visual_read(get_web_context(get_permission_context(request, db, credentials)))
    try:
        review_service.apply_decisions(db, context, document_id, form.items)
    except review_service.DateSourceNeeded as needed:
        db.expunge(needed.document)
        return context, needed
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
    context, needed = pending
    # 补读期间不占用数据库会话、资料锁或 SQLite 的请求锁。
    failure = None
    deadline = None
    try:
        provider = request.app.state.ocr_provider
        if isinstance(provider, OfflineOcr) and request.app.state.worker_uses_postgres:
            deadline = ticks(utc_now()) + request.app.state.settings.worker_date_timeout_seconds * 1000
            pages = await read_queued_date_pages(
                request, context, needed.document, sorted(needed.pages), deadline,
            )
        else:
            pages = await to_thread(
                read_date_pages, request, context, needed.document, sorted(needed.pages),
            )
    except HTTPException as error:
        pages = []
        failure = error
    cancelled = Event()

    async def watch_disconnect() -> None:
        while not await request.is_disconnected():
            await sleep(0.05)
        cancelled.set()

    def finalize(db: Session) -> None:
        def check_source() -> None:
            _, current = visual_document(db, request, credentials, document_id)
            if current.version != needed.document.version or current.object_key != needed.document.object_key:
                raise HTTPException(409, "原件已变化，请重新打开资料复核", headers=service.NO_STORE)
            if cancelled.is_set() or (deadline is not None and ticks(utc_now()) >= deadline):
                raise date_unavailable()

        if failure is not None:
            visual_document(db, request, credentials, document_id)
            raise failure
        if deadline is not None:
            remaining = max(1, deadline - ticks(utc_now()))
            db.execute(text("SELECT set_config('lock_timeout', :remaining, true)"), {
                "remaining": f"{remaining}ms",
            })
        check_source()
        review_service.apply_decisions(
            db, context, document_id, needed.decisions,
            checked_pages={page.page_no: page for page in pages}, require_current=check_source,
        )

    watch = create_task(watch_disconnect())
    try:
        async with db_session(request) as db:
            await run_in_threadpool(finalize, db)
    except OperationalError as error:
        statement_timed_out = failure is None and isinstance(error.orig, QueryCanceled)
        if deadline is not None and (lock_timed_out(error) or statement_timed_out):
            raise date_unavailable() from None
        raise
    finally:
        watch.cancel()
        with suppress(CancelledError):
            await watch


def read_date_pages(
    request: Request,
    context: PermissionContext,
    document: Document,
    page_numbers: list[int],
) -> list[RecognitionPage]:
    data = original(request, context, document)
    provider = cast(OfflineOcr | OcrProvider, request.app.state.ocr_provider)
    try:
        if isinstance(provider, OfflineOcr):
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
def logs(
    document_id: Id, context: Read, db: Database, response: Response, filters: Filters, page: ListPage,
    log_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
) -> list[dict[str, Any]]:
    service.readable_document(db, context, document_id)
    entries = review_service.calibration_logs(
        db, context, document_id, filters=filters, page=page, response=response, log_id=log_id,
    )
    service.readable_document(db, context, document_id)
    return entries
