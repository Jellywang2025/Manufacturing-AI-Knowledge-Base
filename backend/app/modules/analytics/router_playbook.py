from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from app.core.policy import PermissionContext, require_web_permission
from app.infra.db import Database
from app.modules.analytics import report_service
from app.modules.analytics.playbook_evidence import Scene
from app.modules.analytics.playbook_service import (
    PLAYBOOK_READ,
    RECEIVABLES_DOMAIN,
    AnalysisResult,
    analyze_otc,
)
from app.modules.analytics.report_service import (
    REPORT_READ,
    ReportDetail,
    ReportSummary,
    ShareOptions,
)
from app.modules.analytics.schemas import Input
from app.modules.knowledge.router import no_store
from app.modules.system.schemas import Id

router = APIRouter(prefix="/analysis", tags=["场景分析与报告"], dependencies=[Depends(no_store)])
PERMISSIONS = {
    PLAYBOOK_READ: "查看 OTC 场景分析",
    RECEIVABLES_DOMAIN: "查看回款场景敏感指标",
    REPORT_READ: "查看与管理分析报告",
}
PlaybookRead = Annotated[PermissionContext, Depends(require_web_permission(PLAYBOOK_READ))]
ReportRead = Annotated[PermissionContext, Depends(require_web_permission(REPORT_READ))]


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
def run(form: RunInput, request: Request, db: Database, context: PlaybookRead) -> RunView:
    state = request.app.state
    result = analyze_otc(
        context,
        form.scene,
        form.business_date,
        db=db,
        manager=state.duckdb_manager,
        storage=state.storage_provider,
        gateway=state.model_gateway,
        cipher=state.credential_cipher,
    )
    analysis_id = report_service.record_run(db, context, result)
    db.commit()
    return RunView(analysis_id=analysis_id, **result.model_dump())


@router.get("/reports")
def reports(db: Database, context: ReportRead) -> list[ReportSummary]:
    return report_service.list_reports(db, context)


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
