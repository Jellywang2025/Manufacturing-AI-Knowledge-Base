from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.ingestion.quality_models import QualityIssue, QualityRun
from app.modules.ingestion.quality_schemas import IssueView, QualitySummary, QualityView


def get_run(db: Session, workspace_id: int, run_id: int | None = None) -> QualityRun | None:
    query = select(QualityRun).where(QualityRun.workspace_id == workspace_id)
    if run_id is None:
        return db.scalar(query.order_by(QualityRun.id.desc()).limit(1))
    run = db.scalar(query.where(QualityRun.id == run_id))
    if run is None:
        raise HTTPException(404, "质量体检记录不存在")
    return run


def quality_view(run: QualityRun, issues: list[QualityIssue]) -> QualityView:
    return QualityView(
        **QualitySummary.model_validate(run).model_dump(),
        issues=[IssueView.model_validate(issue) for issue in issues],
    )
