from collections import defaultdict
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, UploadFile
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.policy import (
    PermissionContext,
    bearer,
    get_permission_context,
    get_web_context,
    require_current_web_session,
    require_web_permission,
)
from app.infra.db import Database, db_session
from app.infra.document_export import MEDIA_TYPES, PdfUnavailable, render
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion import data_gap_service as gaps
from app.modules.ingestion import quality_engine as engine
from app.modules.ingestion import quality_pg
from app.modules.ingestion import reconciliation_service as reconciliation
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_exports import download_table
from app.modules.ingestion.quality_models import DataGap, QualityIssue, QualityRun
from app.modules.ingestion.quality_results import get_run, quality_view
from app.modules.ingestion.quality_schemas import (
    Confirmation,
    CustomAtCheck,
    FileFormat,
    GapAtCheck,
    GapInput,
    GapPatch,
    GapView,
    QualitySummary,
    QualityView,
    ReconciliationView,
)
from app.modules.ingestion.remediation import (
    RemediationOrderPayload,
    build_remediation_order_payload,
)
from app.modules.ingestion.remediation_export import remediation_document
from app.modules.system.models import User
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
    require_current_web_session(context, actor)
    current = require_web_permission(permission)(get_permission_context(request, db, credentials))
    if current.selected_workspace() != context.selected_workspace():
        raise HTTPException(403, "当前账号无权修改此工作空间的数据")
    return current


def _raw_batches(
    db: Session, workspace_id: int, custom: engine.CustomTargets,
) -> dict[str, list[int]]:
    raw_batches: dict[str, list[int]] = defaultdict(list)
    target = func.lower(IngestionBatch.target_table)
    batch_rows = db.execute(
        select(target, IngestionBatch.id).where(
            IngestionBatch.workspace_id == workspace_id,
            IngestionBatch.status == "completed",
            target.in_(set(engine.TABLES) | {table for table, _ in custom}),
        )
    )
    for table, batch_id in batch_rows.tuples():
        raw_batches[table].append(batch_id)
    return raw_batches


@dataclass(frozen=True)
class CheckEvidence:
    raw_batches: dict[str, list[int]]
    allocation_batches: dict[str, list[int]]
    gap_snapshot: list[GapAtCheck]
    custom_snapshot: list[CustomAtCheck]


def _record_check(
    db: Session,
    context: PermissionContext,
    findings: engine.Findings,
    evidence: CheckEvidence,
) -> tuple[QualityRun, list[QualityIssue]]:
    workspace_id = context.selected_workspace()
    dimensions = findings.dimensions()
    rates = [
        (entry.total_count - entry.issue_count) / entry.total_count * 100
        for entry in dimensions
        if entry.total_count
    ]
    run = QualityRun(
        workspace_id=workspace_id,
        overall_score=round(sum(rates) / len(rates), 2) if rates else 0,
        alignment_rate=next(entry.pass_rate for entry in dimensions if entry.code == "alignment"),
        dimensions=[entry.model_dump() for entry in dimensions],
        raw_batches=evidence.raw_batches,
        allocation_batches=evidence.allocation_batches,
        gap_snapshot=[gap.model_dump() for gap in evidence.gap_snapshot],
        custom_batch_snapshot=[binding.model_dump() for binding in evidence.custom_snapshot],
    )
    db.add(run)
    db.flush()
    issues = [
        QualityIssue(workspace_id=workspace_id, run_id=run.id, **found.model_dump())
        for found in findings.issues
    ]
    db.add_all(issues)
    db.flush()
    reconciliation.create_items(db, issues)
    audit(
        db, context.user_id, workspace_id, "ingestion.quality.run", run.id,
        after={"finding_count": len(issues)},
    )
    return run, issues


def _evaluate(
    db: Session, raw: RawWorkspace, workspace_id: int,
) -> tuple[engine.Findings, CheckEvidence]:
    gap_snapshot = gaps.remediation_gaps(db, workspace_id)
    custom = gaps.custom_targets(db, workspace_id)
    batches = _raw_batches(db, workspace_id, custom)
    targets = gaps.supplement_targets(db, workspace_id)
    allocation_batches: dict[str, list[int]] = defaultdict(list)
    for batch_id, (kind, table) in targets.items():
        if kind == gaps.ALLOCATION:
            allocation_batches[table].append(batch_id)
    custom_snapshot = [
        CustomAtCheck(table_name=table, field_name=field, batches=sources)
        for (table, field), sources in custom.items()
    ]
    evidence = CheckEvidence(batches, dict(allocation_batches), gap_snapshot, custom_snapshot)
    if raw.postgres:
        return quality_pg.assess(raw, batches, targets, custom), evidence
    tables, supplements = engine.read_evidence(raw, batches, targets, custom)
    return engine.assess(tables, supplements, custom), evidence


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
        findings, evidence = _evaluate(db, raw, workspace_id)
        run, issues = _record_check(db, authorize(), findings, evidence)
        db.commit()
    except (SQLAlchemyError, OSError, ValueError):
        raise HTTPException(503, "暂时无法读取当前工作空间的落仓数据，请稍后重试") from None
    return quality_view(run, issues)


@router.get("/quality/checks")
def list_checks(db: Database, context: QualityRead) -> list[QualitySummary]:
    runs = db.scalars(
        select(QualityRun)
        .where(QualityRun.workspace_id == context.selected_workspace())
        .order_by(QualityRun.id.desc())
    )
    return [QualitySummary.model_validate(run) for run in runs]


@router.get("/quality/checks/latest")
def latest_check(db: Database, context: QualityRead) -> QualityView | None:
    workspace_id = context.selected_workspace()
    run = get_run(db, workspace_id)
    if run is None:
        return None
    issues = db.scalars(
        select(QualityIssue)
        .where(QualityIssue.workspace_id == workspace_id, QualityIssue.run_id == run.id)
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
    current = _remediation_authority(request, db, context, credentials)
    response.headers["Cache-Control"] = "no-store"
    return build_remediation_order_payload(db, current.selected_workspace(), check_id)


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
        current = _remediation_authority(request, db, context, credentials)
        return build_remediation_order_payload(db, current.selected_workspace(), check_id)

    async with db_session(request) as db:
        payload = await run_in_threadpool(snapshot, db)
    try:
        content = await run_in_threadpool(lambda: render(remediation_document(payload), format))
    except PdfUnavailable as error:
        raise HTTPException(503, str(error)) from None

    def record_export(db: Session) -> None:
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
    db: Database, context: QualityRead, run_id: RunFilter = None
) -> list[ReconciliationView]:
    workspace_id = context.selected_workspace()
    run = get_run(db, workspace_id, run_id)
    return reconciliation.list_items(db, workspace_id, run.id) if run else []


@router.get("/quality/reconciliation/export")
def export_reconciliation(
    db: Database,
    context: ReconciliationExport,
    format: FileFormat = "xlsx",
    run_id: RunFilter = None,
) -> Response:
    workspace_id = context.selected_workspace()
    run = get_run(db, workspace_id, run_id)
    items = reconciliation.list_items(db, workspace_id, run.id) if run else []
    response = download_table(
        "reconciliation",
        "白话核对单",
        reconciliation.export_rows(items),
        format,
    )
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
    return reconciliation.confirm(db, context, item_id, payload, authorize)


@router.get("/data-gaps")
def list_gaps(db: Database, context: GapRead) -> list[GapView]:
    return gaps.list_gaps(db, context.selected_workspace())


@router.post("/data-gaps", status_code=201)
def create_gap(
    payload: GapInput, db: Database, context: GapWrite, request: Request, credentials: Bearer,
) -> GapView:
    authorize = partial(_authorize_write, db, context, request, credentials, "ingestion:gap:write")
    return gaps.create_gap(db, context, payload, authorize)


def _gap(db: Session, context: PermissionContext, gap_id: int) -> DataGap:
    return gaps.get_gap(db, context.selected_workspace(), gap_id)


@router.get("/data-gaps/{gap_id}")
def read_gap(gap_id: ResourceId, db: Database, context: GapRead) -> GapView:
    gap = _gap(db, context, gap_id)
    return gaps.gap_views(db, gap.workspace_id, [gap])[0]


@router.patch("/data-gaps/{gap_id}")
def update_gap(
    gap_id: ResourceId, payload: GapPatch, db: Database, context: GapWrite,
    request: Request, credentials: Bearer,
) -> GapView:
    authorize = partial(_authorize_write, db, context, request, credentials, "ingestion:gap:write")
    return gaps.update_gap(db, context, _gap(db, context, gap_id), payload, authorize)


@router.delete("/data-gaps/{gap_id}", status_code=204)
def delete_gap(
    gap_id: ResourceId, db: Database, context: GapWrite, request: Request, credentials: Bearer,
) -> None:
    authorize = partial(_authorize_write, db, context, request, credentials, "ingestion:gap:write")
    gaps.delete_gap(db, context, _gap(db, context, gap_id), authorize)


@router.get("/data-gaps/{gap_id}/template")
def export_template(
    gap_id: ResourceId,
    db: Database,
    context: GapRead,
    format: FileFormat = "xlsx",
) -> Response:
    gap = _gap(db, context, gap_id)
    spec = gaps.SUPPLEMENTS[gap.gap_type]
    response = download_table(
        f"gap-{gap.id}", "补录记录", [list(spec.required + spec.optional)], format
    )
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
) -> GapView:
    workspace_id = context.selected_workspace()

    def authorize_write(lock_actor: bool) -> PermissionContext:
        return _authorize_write(
            db, context, request, credentials, "ingestion:gap:upload", lock_actor=lock_actor,
        )

    def refresh_quality(raw: RawWorkspace) -> None:
        findings, evidence = _evaluate(db, raw, workspace_id)
        if evidence.raw_batches or get_run(db, workspace_id) is not None:
            _record_check(db, context, findings, evidence)

    return gaps.upload_supplements(
        db,
        context,
        _gap(db, context, gap_id),
        request.app.state.storage_provider,
        file,
        refresh_quality,
        authorize_write,
    )
