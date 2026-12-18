from collections import defaultdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, UploadFile
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    bearer,
    get_permission_context,
    require_web_permission,
)
from app.infra.db import Database
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion import data_gap_service as gaps
from app.modules.ingestion import quality_engine as engine
from app.modules.ingestion import reconciliation_service as reconciliation
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_exports import download_table
from app.modules.ingestion.quality_models import DataGap, QualityIssue, QualityRun
from app.modules.ingestion.quality_schemas import (
    Confirmation,
    FileFormat,
    GapInput,
    GapPatch,
    GapView,
    IssueView,
    QualitySummary,
    QualityView,
    ReconciliationView,
)
from app.modules.system.service import audit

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
QualityExecute = Annotated[
    PermissionContext, Depends(require_web_permission("ingestion:quality:run"))
]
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
router = APIRouter(prefix="/ingestion", tags=["数据体检与缺口"])


def _run(db: Session, workspace_id: int, run_id: int | None = None) -> QualityRun | None:
    query = select(QualityRun).where(QualityRun.workspace_id == workspace_id)
    if run_id is None:
        return db.scalar(query.order_by(QualityRun.id.desc()).limit(1))
    result = db.scalar(query.where(QualityRun.id == run_id))
    if result is None:
        raise HTTPException(404, "质量体检记录不存在")
    return result


def _view(run: QualityRun, issues: list[QualityIssue]) -> QualityView:
    return QualityView(
        **QualitySummary.model_validate(run).model_dump(),
        issues=[IssueView.model_validate(issue) for issue in issues],
    )


def _raw_batches(db: Session, workspace_id: int) -> dict[str, list[int]]:
    raw_batches: dict[str, list[int]] = defaultdict(list)
    target = func.lower(IngestionBatch.target_table)
    batch_rows = db.execute(
        select(target, IngestionBatch.id).where(
            IngestionBatch.workspace_id == workspace_id,
            IngestionBatch.status == "completed",
            target.in_(engine.TABLES),
        )
    )
    for table, batch_id in batch_rows.tuples():
        raw_batches[table].append(batch_id)
    return raw_batches


def _record_check(
    db: Session,
    context: PermissionContext,
    tables: engine.Tables,
    supplements: engine.Tables,
) -> tuple[QualityRun, list[QualityIssue]]:
    workspace_id = context.selected_workspace()
    findings = engine.assess(tables, supplements)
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


@router.post("/quality/checks", status_code=201)
def run_check(db: Database, context: QualityExecute) -> QualityView:
    workspace_id = context.selected_workspace()
    raw = RawWorkspace(db.connection(), workspace_id)
    # 串行发布体检与补录复检，同一工作空间的查询不受这把锁影响。
    raw.lock_writes(gaps.QUALITY_WRITE_KEY)
    try:
        tables, supplements = engine.read_evidence(
            raw, _raw_batches(db, workspace_id), gaps.supplement_targets(db, workspace_id),
        )
        run, issues = _record_check(db, context, tables, supplements)
        db.commit()
    except (SQLAlchemyError, OSError, ValueError):
        raise HTTPException(503, "暂时无法读取当前工作空间的落仓数据，请稍后重试") from None
    return _view(run, issues)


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
    run = _run(db, workspace_id)
    if run is None:
        return None
    issues = db.scalars(
        select(QualityIssue)
        .where(QualityIssue.workspace_id == workspace_id, QualityIssue.run_id == run.id)
        .order_by(QualityIssue.id)
    )
    return _view(run, list(issues))


@router.get("/quality/reconciliation")
def list_items(
    db: Database, context: QualityRead, run_id: RunFilter = None
) -> list[ReconciliationView]:
    workspace_id = context.selected_workspace()
    run = _run(db, workspace_id, run_id)
    return reconciliation.list_items(db, workspace_id, run.id) if run else []


@router.get("/quality/reconciliation/export")
def export_reconciliation(
    db: Database,
    context: ReconciliationExport,
    format: FileFormat = "xlsx",
    run_id: RunFilter = None,
) -> Response:
    workspace_id = context.selected_workspace()
    run = _run(db, workspace_id, run_id)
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
) -> ReconciliationView:
    return reconciliation.confirm(db, context, item_id, payload)


@router.get("/data-gaps")
def list_gaps(db: Database, context: GapRead) -> list[GapView]:
    return gaps.list_gaps(db, context.selected_workspace())


@router.post("/data-gaps", status_code=201)
def create_gap(payload: GapInput, db: Database, context: GapWrite) -> GapView:
    return gaps.create_gap(db, context, payload)


def _gap(db: Session, context: PermissionContext, gap_id: int) -> DataGap:
    return gaps.get_gap(db, context.selected_workspace(), gap_id)


@router.get("/data-gaps/{gap_id}")
def read_gap(gap_id: ResourceId, db: Database, context: GapRead) -> GapView:
    gap = _gap(db, context, gap_id)
    return gaps.gap_views(db, gap.workspace_id, [gap])[0]


@router.patch("/data-gaps/{gap_id}")
def update_gap(gap_id: ResourceId, payload: GapPatch, db: Database, context: GapWrite) -> GapView:
    return gaps.update_gap(db, context, _gap(db, context, gap_id), payload)


@router.delete("/data-gaps/{gap_id}", status_code=204)
def delete_gap(gap_id: ResourceId, db: Database, context: GapWrite) -> None:
    gaps.delete_gap(db, context, _gap(db, context, gap_id))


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
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> GapView:
    workspace_id = context.selected_workspace()

    def authorize_write() -> None:
        actor = require_web_permission("ingestion:gap:upload")(
            get_permission_context(request, db, credentials)
        )
        if actor.selected_workspace() != workspace_id:
            raise HTTPException(403, "补录批次不属于当前工作空间")

    def refresh_quality(raw: RawWorkspace) -> None:
        raw_batches = _raw_batches(db, workspace_id)
        if raw_batches or _run(db, workspace_id) is not None:
            tables, supplements = engine.read_evidence(
                raw, raw_batches, gaps.supplement_targets(db, workspace_id)
            )
            _record_check(db, context, tables, supplements)

    return gaps.upload_supplements(
        db,
        context,
        _gap(db, context, gap_id),
        request.app.state.storage_provider,
        file,
        refresh_quality,
        authorize_write,
    )
