from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion import data_gap_service as gaps
from app.modules.ingestion import quality_engine as engine
from app.modules.ingestion import quality_pg
from app.modules.ingestion import reconciliation_service as reconciliation
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_models import QualityIssue, QualityRun
from app.modules.ingestion.quality_schemas import CustomAtCheck, GapAtCheck
from app.modules.system.service import audit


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


def record_check(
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


def evaluate(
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
