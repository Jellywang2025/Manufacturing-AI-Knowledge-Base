from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Path, Query, Request, UploadFile
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy import ColumnElement, String, cast, literal, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.pagination import Filters, ListPage
from app.core.policy import (
    PermissionContext,
    bearer,
    current_web_operation_condition,
    get_permission_context,
    get_web_context,
    require_current_web_session,
    require_fresh_web_authority,
    require_web_permission,
)
from app.infra.db import Database, db_session
from app.infra.document_export import MEDIA_TYPES, PdfUnavailable, render
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion import data_gap_service as gaps
from app.modules.ingestion import reconciliation_service as reconciliation
from app.modules.ingestion.data_gap_service import GapView
from app.modules.ingestion.quality_check_service import evaluate, record_check
from app.modules.ingestion.quality_exports import download_table
from app.modules.ingestion.quality_models import (
    DataGap,
    DataGapSupplement,
    QualityIssue,
    QualityRun,
)
from app.modules.ingestion.quality_results import get_run, quality_view
from app.modules.ingestion.quality_schemas import (
    Confirmation,
    FileFormat,
    GapInput,
    GapPatch,
    QualitySummary,
    QualityView,
    ReconciliationView,
)
from app.modules.ingestion.remediation import (
    RemediationOrderPayload,
    build_remediation_order_payload,
)
from app.modules.ingestion.remediation_export import remediation_document
from app.modules.system.models import User, as_utc
from app.modules.system.service import audit
from app.web_authority import current_web_authority

PERMISSIONS = {
    "ingestion:quality:read": "查看数据质量与白话核对单",
    "ingestion:quality:run": "执行六维质量体检",
    "ingestion:quality:confirm": "确认白话核对单",
    "ingestion:quality:export": "导出白话核对单",
    "ingestion:gap:read": "查看数据缺口台账与补录模板",
    "ingestion:gap:write": "登记、编辑和删除数据缺口",
    "ingestion:gap:upload": "上传数据缺口补录文件",
}
QualityRead = Annotated[
    PermissionContext, Depends(require_web_permission("ingestion:quality:read"))
]
require_quality_execute = require_web_permission("ingestion:quality:run")
QualityExecute = Annotated[PermissionContext, Depends(require_quality_execute)]
ReconciliationConfirm = Annotated[
    PermissionContext, Depends(require_web_permission("ingestion:quality:confirm"))
]
ReconciliationExport = Annotated[
    PermissionContext, Depends(require_web_permission("ingestion:quality:export"))
]
GapRead = Annotated[PermissionContext, Depends(require_web_permission("ingestion:gap:read"))]
GapWrite = Annotated[PermissionContext, Depends(require_web_permission("ingestion:gap:write"))]
GapUpload = Annotated[PermissionContext, Depends(require_web_permission("ingestion:gap:upload"))]
ResourceId = Annotated[int, Path(gt=0, le=2_147_483_647)]
RunFilter = Annotated[int | None, Query(gt=0, le=2_147_483_647)]
Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
router = APIRouter(prefix="/ingestion", tags=["数据体检与缺口"])


class GapSupplementSummary(BaseModel):
    id: int
    filename: str
    status: str
    row_count: int
    created_at: datetime


def _gap_read_condition(context: PermissionContext) -> ColumnElement[bool]:
    return current_web_operation_condition(context, "ingestion:gap:read")


@contextmanager
def _recheck_missing(authorize: Callable[[], object]) -> Iterator[None]:
    # 只有仍有权的调用方才能通过 404 区分记录是否存在，包括等待行锁后才发现的删除。
    try:
        yield
    except HTTPException as error:
        if error.status_code == 404:
            authorize()
        raise


def _check_read(
    db: Session, context: PermissionContext, request: Request,
    credentials: HTTPAuthorizationCredentials | None, permission: str,
) -> None:
    # 计数和正文共用一次交付裁决，任意一项失权都不得发布响应头。
    require_fresh_web_authority(db, context, permission)
    require_web_permission(permission)(current_web_authority(request, db, context, credentials))


def _check_gap_read(
    db: Session, context: PermissionContext, request: Request,
    credentials: HTTPAuthorizationCredentials | None,
) -> None:
    _check_read(db, context, request, credentials, "ingestion:gap:read")


def _authorize_write(
    db: Session,
    context: PermissionContext,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    permission: str,
    *,
    lock_actor: bool = True,
) -> PermissionContext:
    actor = (
        db.get(
            User,
            context.user_id,
            populate_existing=True,
            with_for_update={"read": True} if lock_actor else None,
        )
        if context.user_id is not None else None
    )
    require_current_web_session(context, actor, lock_binding=lock_actor)
    current = require_web_permission(permission)(get_permission_context(request, db, credentials))
    if current.selected_workspace() != context.selected_workspace():
        raise HTTPException(403, "当前账号无权修改此工作空间的数据")
    return current


@router.post("/quality/checks", status_code=201)
def run_check(
    db: Database, context: QualityExecute, request: Request,
    credentials: Bearer,
) -> QualityView:
    workspace_id = context.selected_workspace()
    authorize = partial(_authorize_write, db, context, request, credentials, "ingestion:quality:run")
    try:
        raw = RawWorkspace(db.connection(), workspace_id)
        # 串行发布体检与补录复检，同工作空间的查询不受这把锁影响。
        raw.lock_writes(gaps.QUALITY_WRITE_KEY)
        authorize(lock_actor=False)
        findings, evidence = evaluate(db, raw, workspace_id)
        run, issues = record_check(db, authorize(), findings, evidence)
        db.commit()
    except (SQLAlchemyError, OSError, ValueError):
        raise HTTPException(503, "暂时无法读取当前工作空间的落仓数据，请稍后重试") from None
    return quality_view(run, issues)


@router.get("/quality/checks")
def list_checks(
    db: Database, context: QualityRead, response: Response, filters: Filters, page: ListPage,
    request: Request, credentials: Bearer,
) -> list[QualitySummary]:
    query = filters.apply(
        select(QualityRun).where(
            QualityRun.workspace_id == context.selected_workspace(),
            current_web_operation_condition(context, "ingestion:quality:read"),
        ),
        at=QualityRun.created_at, status=literal("completed"),
        text=(literal("数据质量体检"), cast(QualityRun.id, String)),
    )
    runs = page.scalars(db, query, response, QualityRun.id.desc())
    result = [QualitySummary.model_validate(run) for run in runs]
    _check_read(db, context, request, credentials, "ingestion:quality:read")
    return result


@router.get("/quality/checks/latest")
def latest_check(
    db: Database, context: QualityRead, request: Request, credentials: Bearer,
) -> QualityView | None:
    workspace_id = context.selected_workspace()
    run = get_run(db, workspace_id)
    result = check_details(db, run) if run is not None else None
    _check_read(db, context, request, credentials, "ingestion:quality:read")
    return result


@router.get("/quality/checks/{check_id}")
def read_check(
    check_id: ResourceId, db: Database, context: QualityRead, request: Request, credentials: Bearer,
) -> QualityView:
    check = partial(_check_read, db, context, request, credentials, "ingestion:quality:read")
    with _recheck_missing(check):
        run = get_run(db, context.selected_workspace(), check_id)
        if run is None:
            raise HTTPException(404, "本工作空间没有这次体检")
    result = check_details(db, run)
    check()
    return result


def check_details(db: Session, run: QualityRun) -> QualityView:
    issues = db.scalars(
        select(QualityIssue)
        .where(QualityIssue.workspace_id == run.workspace_id, QualityIssue.run_id == run.id)
        .order_by(QualityIssue.id)
    )
    return quality_view(run, list(issues))


def _remediation_authority(
    request: Request,
    db: Session,
    context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
) -> PermissionContext:
    latest = current_web_authority(request, db, context, credentials)
    for permission in ("ingestion:quality:read", "ingestion:gap:read", "ingestion:quality:export"):
        require_web_permission(permission)(latest)
    return latest


@router.get("/quality/remediation")
def preview_remediation(
    request: Request,
    response: Response,
    db: Database,
    context: ReconciliationExport,
    credentials: Bearer,
    check_id: RunFilter = None,
) -> RemediationOrderPayload:
    check = partial(_remediation_authority, request, db, context, credentials)
    current = check()
    response.headers["Cache-Control"] = "no-store"
    with _recheck_missing(check):
        result = build_remediation_order_payload(db, current.selected_workspace(), check_id)
    require_fresh_web_authority(db, context, "ingestion:quality:export")
    check()
    return result


async def remediation_export_context(request: Request, credentials: Bearer) -> PermissionContext:
    async with db_session(request) as db:
        context = await run_in_threadpool(get_permission_context, request, db, credentials)
        return require_web_permission("ingestion:quality:export")(get_web_context(context))


RemediationExport = Annotated[PermissionContext, Depends(remediation_export_context)]


@router.get("/quality/remediation/export", response_class=Response)
async def export_remediation(
    request: Request,
    context: RemediationExport,
    credentials: Bearer,
    format: Literal["pdf", "docx"] = "pdf",
    check_id: RunFilter = None,
) -> Response:
    def snapshot(db: Session) -> RemediationOrderPayload:
        check = partial(_remediation_authority, request, db, context, credentials)
        current = check()
        with _recheck_missing(check):
            return build_remediation_order_payload(db, current.selected_workspace(), check_id)

    async with db_session(request) as db:
        payload = await run_in_threadpool(snapshot, db)
    try:
        content = await run_in_threadpool(lambda: render(remediation_document(payload), format))
    except PdfUnavailable as error:
        raise HTTPException(503, str(error)) from None

    def record_export(db: Session) -> None:
        require_fresh_web_authority(db, context, "ingestion:quality:export")
        current = _remediation_authority(request, db, context, credentials)
        audit(
            db,
            current.user_id,
            current.selected_workspace(),
            "ingestion.quality.remediation_export",
            payload.check_id,
        )
        db.commit()

    async with db_session(request) as db:
        await run_in_threadpool(record_export, db)
    return Response(
        content,
        media_type=MEDIA_TYPES[format],
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="remediation-{payload.check_id}.{format}"',
        },
    )


@router.get("/quality/reconciliation")
def list_items(
    db: Database, context: QualityRead, request: Request, credentials: Bearer, run_id: RunFilter = None,
) -> list[ReconciliationView]:
    workspace_id = context.selected_workspace()
    check = partial(_check_read, db, context, request, credentials, "ingestion:quality:read")
    with _recheck_missing(check):
        run = get_run(db, workspace_id, run_id)
    result = reconciliation.list_items(db, workspace_id, run.id) if run else []
    check()
    return result


@router.get("/quality/reconciliation/export")
def export_reconciliation(
    db: Database,
    context: ReconciliationExport,
    request: Request,
    credentials: Bearer,
    format: FileFormat = "xlsx",
    run_id: RunFilter = None,
) -> Response:
    workspace_id = context.selected_workspace()
    check = partial(_check_read, db, context, request, credentials, "ingestion:quality:export")
    with _recheck_missing(check):
        run = get_run(db, workspace_id, run_id)
    items = reconciliation.list_items(db, workspace_id, run.id) if run else []
    response = download_table(
        "reconciliation",
        "白话核对单",
        reconciliation.export_rows(items),
        format,
    )
    check()
    audit(
        db,
        context.user_id,
        workspace_id,
        "ingestion.reconciliation.export",
        run.id if run else None,
    )
    db.commit()
    return response


@router.patch("/quality/reconciliation/{item_id}")
def confirm_item(
    item_id: ResourceId,
    payload: Confirmation,
    db: Database,
    context: ReconciliationConfirm,
    request: Request,
    credentials: Bearer,
) -> ReconciliationView:
    authorize = partial(
        _authorize_write, db, context, request, credentials, "ingestion:quality:confirm"
    )
    with _recheck_missing(authorize):
        return reconciliation.confirm(db, context, item_id, payload, authorize)


@router.get("/data-gaps")
def list_gaps(
    db: Database, context: GapRead, response: Response, filters: Filters, page: ListPage,
    request: Request, credentials: Bearer,
) -> list[GapView]:
    workspace_id = context.selected_workspace()
    query = filters.apply(
        select(DataGap).where(
            DataGap.workspace_id == workspace_id, DataGap.deleted_at.is_(None),
            _gap_read_condition(context),
        ),
        at=DataGap.created_at, status=DataGap.status, text=(DataGap.title, DataGap.owner_name),
    )
    rows = page.scalars(db, query, response, DataGap.id.desc())
    result = gaps.gap_views(db, workspace_id, rows, read_condition=_gap_read_condition(context))
    _check_gap_read(db, context, request, credentials)
    return result


@router.post("/data-gaps", status_code=201)
def create_gap(
    payload: GapInput, db: Database, context: GapWrite, request: Request, credentials: Bearer,
) -> GapView:
    authorize = partial(_authorize_write, db, context, request, credentials, "ingestion:gap:write")
    return gaps.create_gap(db, context, payload, authorize)


def _gap(db: Session, context: PermissionContext, gap_id: int) -> DataGap:
    return gaps.get_gap(db, context.selected_workspace(), gap_id)


def _readable_gap(
    db: Session, context: PermissionContext, gap_id: int, request: Request,
    credentials: HTTPAuthorizationCredentials | None,
) -> DataGap:
    with _recheck_missing(partial(_check_gap_read, db, context, request, credentials)):
        return gaps.get_gap(
            db, context.selected_workspace(), gap_id, read_condition=_gap_read_condition(context),
        )


@router.get("/data-gaps/{gap_id}")
def read_gap(
    gap_id: ResourceId, db: Database, context: GapRead, request: Request, credentials: Bearer,
) -> GapView:
    gap = _readable_gap(db, context, gap_id, request, credentials)
    views = gaps.gap_views(db, gap.workspace_id, [gap], read_condition=_gap_read_condition(context))
    _check_gap_read(db, context, request, credentials)
    if not views:
        raise HTTPException(404, "数据缺口不存在")
    return views[0]


@router.get("/data-gaps/{gap_id}/supplements")
def list_gap_supplements(
    gap_id: ResourceId, db: Database, context: GapRead, response: Response,
    filters: Filters, page: ListPage, request: Request, credentials: Bearer,
    supplement_id: RunFilter = None,
) -> list[GapSupplementSummary]:
    gap = _readable_gap(db, context, gap_id, request, credentials)
    query = select(DataGapSupplement).join(DataGap).where(
        DataGap.deleted_at.is_(None),
        _gap_read_condition(context),
        DataGapSupplement.workspace_id == gap.workspace_id, DataGapSupplement.gap_id == gap.id,
    )
    if supplement_id is not None:
        query = query.where(DataGapSupplement.id == supplement_id)
    query = filters.apply(
        query, at=DataGapSupplement.created_at, status=DataGapSupplement.status,
        text=(DataGapSupplement.filename,),
    )
    result = [
        GapSupplementSummary(
            id=row.id, filename=row.filename, status=row.status,
            row_count=row.row_count, created_at=as_utc(row.created_at),
        )
        for row in page.scalars(db, query, response, DataGapSupplement.id.desc())
    ]
    _check_gap_read(db, context, request, credentials)
    return result


@router.patch("/data-gaps/{gap_id}")
def update_gap(
    gap_id: ResourceId, payload: GapPatch, db: Database, context: GapWrite,
    request: Request, credentials: Bearer, require_unresolved: bool = False,
) -> GapView:
    authorize = partial(_authorize_write, db, context, request, credentials, "ingestion:gap:write")
    with _recheck_missing(authorize):
        return gaps.update_gap(
            db, context, _gap(db, context, gap_id), payload, authorize,
            require_unresolved=require_unresolved,
        )


@router.delete("/data-gaps/{gap_id}", status_code=204)
def delete_gap(
    gap_id: ResourceId, db: Database, context: GapWrite, request: Request, credentials: Bearer,
    require_unresolved: bool = False,
) -> None:
    authorize = partial(_authorize_write, db, context, request, credentials, "ingestion:gap:write")
    with _recheck_missing(authorize):
        gaps.delete_gap(
            db, context, _gap(db, context, gap_id), authorize, require_unresolved=require_unresolved,
        )


@router.get("/data-gaps/{gap_id}/template")
def export_template(
    gap_id: ResourceId,
    db: Database,
    context: GapRead,
    request: Request,
    credentials: Bearer,
    format: FileFormat = "xlsx",
) -> Response:
    gap = _readable_gap(db, context, gap_id, request, credentials)
    spec = gaps.SUPPLEMENTS[gap.gap_type]
    response = download_table(
        f"gap-{gap.id}", "补录记录", [list(spec.required + spec.optional)], format
    )
    _check_gap_read(db, context, request, credentials)
    audit(db, context.user_id, gap.workspace_id, "ingestion.gap.template", gap.id)
    db.commit()
    return response


@router.post("/data-gaps/{gap_id}/supplements", status_code=201)
def upload_supplements(
    gap_id: ResourceId,
    request: Request,
    db: Database,
    context: GapUpload,
    file: UploadFile,
    credentials: Bearer,
    supplement_target_revision: Annotated[str | None, Form()] = None,
    require_unresolved: bool = False,
) -> GapView:
    workspace_id = context.selected_workspace()

    def authorize_write(lock_actor: bool) -> PermissionContext:
        return _authorize_write(
            db, context, request, credentials, "ingestion:gap:upload", lock_actor=lock_actor,
        )

    def refresh_quality(raw: RawWorkspace) -> None:
        findings, evidence = evaluate(db, raw, workspace_id)
        if evidence.raw_batches or get_run(db, workspace_id) is not None:
            record_check(db, context, findings, evidence)

    with _recheck_missing(partial(authorize_write, True)):
        return gaps.upload_supplements(
            db, context, _gap(db, context, gap_id), request.app.state.storage_provider, file,
            refresh_quality, authorize_write, supplement_target_revision,
            require_unresolved=require_unresolved,
        )
