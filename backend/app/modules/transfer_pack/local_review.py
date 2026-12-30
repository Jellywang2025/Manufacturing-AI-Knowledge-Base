"""保留脱敏骨架，核对目标厂已按原生流程生效的本地配置。"""

from hashlib import sha256
from json import dumps

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.fde_checklist.models import ChecklistItem
from app.modules.ontology.metric_models import MetricCard, MetricDefinition, MetricVersion
from app.modules.ontology.object_models import BusinessObject, ObjectVersion
from app.modules.ontology.object_service import ScopedDefinition
from app.modules.rule_assets.models import Asset, AssetVersion
from app.modules.rule_assets.schemas import GuideContent
from app.modules.system.service import audit
from app.modules.transfer_pack.models import LocalReview
from app.modules.transfer_pack.schemas import (
    MetricTemplate,
    Milestone,
    OntologyTemplate,
    ReviewSection,
    RuleTemplate,
)
from app.modules.transfer_pack.service import (
    configuration_lock,
    fresh,
    guard_native_writers,
    workspace_for,
)
from app.spec07_ports import JsonObject
from app.web_authority import WebAuthority
from ontology_core.metric_evaluation import MetricFormula


def approved_targets(
    db: Session, workspace: int, section: str, identifiers: set[int],
) -> dict[int, tuple[str, object]]:
    if not identifiers:
        return {}
    rows: dict[int, tuple[object, object]]
    if section == "guides":
        query = select(Asset.id, Asset.object_type, Asset.active_version, AssetVersion.content).join(AssetVersion).where(
            Asset.workspace_id == workspace, Asset.id.in_(identifiers), Asset.kind == "guide", Asset.status == "active",
            Asset.active_version == AssetVersion.version,
        )
        rows = {identifier: ((risk, tuple(step.phase for step in GuideContent.model_validate(content).steps)),
                             (version, content)) for identifier, risk, version, content in db.execute(query)}
    elif section == "milestones":
        query = select(ChecklistItem).where(
            ChecklistItem.workspace_id == workspace, ChecklistItem.id.in_(identifiers), ~ChecklistItem.deletion_pending,
        )
        rows = {row.id: ((row.stage_code, row.tool_path), (row.title, row.guide))
                for row in db.scalars(query) if row.guide.strip()}
    elif section == "ontology":
        query = select(BusinessObject.id, ObjectVersion.version, ObjectVersion.definition).join(ObjectVersion).where(
            BusinessObject.workspace_id == workspace, BusinessObject.id.in_(identifiers),
            BusinessObject.active, BusinessObject.version == ObjectVersion.version,
        )
        rows = {identifier: (object_shape(ScopedDefinition.model_validate(definition)), (version, definition))
                for identifier, version, definition in db.execute(query)}
    else:
        confirmed = select(MetricVersion.id).join(MetricCard).where(
            MetricCard.workspace_id == workspace, MetricCard.spec_id == MetricDefinition.id, MetricCard.active,
        ).exists()
        query = select(MetricDefinition.id, MetricDefinition.definition).where(
            MetricDefinition.workspace_id == workspace, MetricDefinition.id.in_(identifiers), confirmed,
        )
        rows = {identifier: (metric_shape(MetricTemplate.model_validate(definition)), definition)
                for identifier, definition in db.execute(query)}
    return {identifier: (sha256(dumps(values, sort_keys=True, default=str).encode()).hexdigest(), shape)
            for identifier, (shape, values) in rows.items()}


def object_shape(row: ScopedDefinition | OntologyTemplate):
    return (tuple(sorted(row.capabilities)), tuple(sorted(
        (field.kind, field.required, field.code in row.form_fields) for field in row.fields
    )), len(row.relations))


def metric_shape(row: MetricTemplate):
    return row.tax_basis, tuple(MetricFormula.parse(item.expression).operation for item in row.candidates)


def required_shape(row: LocalReview) -> object:
    if row.section == "guides":
        guide = RuleTemplate.model_validate(row.definition)
        assert isinstance(guide.content, GuideContent)
        return guide.object_type, tuple(step.phase for step in guide.content.steps)
    if row.section == "milestones":
        node = Milestone.model_validate(row.definition)
        return node.stage, node.tool
    if row.section == "ontology":
        return object_shape(OntologyTemplate.model_validate(row.definition))
    return metric_shape(MetricTemplate.model_validate(row.definition))


def as_item(row: LocalReview, targets: dict[int, tuple[str, object]]) -> JsonObject:
    valid = row.bound_id is not None and targets.get(row.bound_id) == (row.bound_witness, required_shape(row))
    return {"section": row.section, "code": row.code,
            "bound_id": row.bound_id if valid else None, "status": "bound" if valid else "pending"}


def review_page(
    db: Session, initial: PermissionContext, *, limit: int, offset: int,
) -> JsonObject:
    actor = WebAuthority.capture(initial).recheck(db)
    workspace = workspace_for(actor)
    query = select(LocalReview).where(LocalReview.workspace_id == workspace)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(LocalReview.section, LocalReview.code).offset(offset).limit(limit)).all()
    targets = {section: approved_targets(db, workspace, section, {
        row.bound_id for row in rows if row.section == section and row.bound_id is not None
    }) for section in {row.section for row in rows}}
    return {"items": [as_item(row, targets[row.section]) for row in rows], "total": total, "limit": limit, "offset": offset}


def bind_review(
    db: Session, initial: PermissionContext, section: ReviewSection, code: str, target_id: int,
) -> JsonObject:
    workspace = workspace_for(initial)
    configuration_lock(db, workspace)
    guard_native_writers(db, {section})
    actor = fresh(db, initial)
    row = db.get(LocalReview, (workspace, section, code), populate_existing=True)
    if row is None:
        raise HTTPException(404, "没有找到待补的本地配置")
    targets = approved_targets(db, workspace, section, {target_id})
    target = targets.get(target_id)
    if target is None or target[1] != required_shape(row):
        raise HTTPException(422, "目标配置未就绪，或结构与本地复核清单不符")
    row.bound_id, row.bound_witness = target_id, target[0]
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "该配置已经关联到其他复核项") from None
    audit(db, actor.user_id, workspace, "transfer.local_review_bound", after={"section": section, "code": code})
    return as_item(row, targets)
