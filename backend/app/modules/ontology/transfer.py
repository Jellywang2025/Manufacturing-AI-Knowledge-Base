"""迁厂配置的本体读写入口。只在调用方的工作空间和事务内投影配置，不交出 ORM 实体。"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import insert, or_, select
from sqlalchemy.orm import Session

from app.modules.ontology.facade import current_mapping_id
from app.modules.ontology.metric_models import MetricCard, MetricDefinition, MetricVersion
from app.modules.ontology.object_models import BusinessObject, ObjectVersion
from app.modules.ontology.object_service import ScopedDefinition
from ontology_core.metrics import MetricSpec
from ontology_core.objects import ObjectDefinition


@dataclass(frozen=True)
class ObjectTarget:
    id: int
    code: str
    version: int
    definition: ScopedDefinition


@dataclass(frozen=True)
class MetricChoice:
    id: int
    candidate: str
    version: int
    effective_on: date


def transfer_objects(db: Session, workspace: int, *, active_only: bool) -> Iterator[ObjectTarget]:
    statement = select(BusinessObject, ObjectVersion.definition).join(ObjectVersion).where(
        BusinessObject.workspace_id == workspace, BusinessObject.version == ObjectVersion.version,
    )
    if active_only:
        statement = statement.where(BusinessObject.active)
    else:
        statement = statement.order_by(BusinessObject.code)
    for row, definition in db.execute(statement):
        yield ObjectTarget(row.id, row.code, row.version, ScopedDefinition.model_validate(definition))


def transfer_metrics(db: Session, workspace: int):
    return db.execute(select(MetricDefinition.code, MetricDefinition.version, MetricDefinition.definition).where(
        MetricDefinition.workspace_id == workspace,
    ).order_by(MetricDefinition.code, MetricDefinition.version))


def object_revisions(workspace: int):
    return select(BusinessObject.id, BusinessObject.version).where(
        BusinessObject.workspace_id == workspace,
    ).order_by(BusinessObject.id)


def object_codes(db: Session, workspace: int):
    return db.scalars(select(BusinessObject.code).where(BusinessObject.workspace_id == workspace))


def metric_keys(db: Session, workspace: int):
    return db.execute(select(MetricDefinition.code, MetricDefinition.version).where(
        MetricDefinition.workspace_id == workspace,
    ))


def approved_metrics(
    db: Session, workspace: int, day: date, identifiers: set[int] | None, search: str,
):
    effective = select(MetricVersion.id).where(
        MetricVersion.card_id == MetricCard.id, MetricVersion.effective_on <= day,
    ).order_by(MetricVersion.effective_on.desc(), MetricVersion.version.desc()).limit(1).correlate(MetricCard).scalar_subquery()
    query = select(
        MetricCard.id, MetricCard.name, MetricCard.mapping_version_id, MetricCard.batch_id,
        MetricCard.positions, MetricDefinition.definition, MetricVersion,
    ).select_from(MetricCard).join(MetricDefinition).join(
        MetricVersion, MetricVersion.id == effective,
    ).where(MetricCard.workspace_id == workspace, MetricDefinition.workspace_id == workspace, MetricCard.active,
            or_(MetricCard.mapping_version_id.is_(None), MetricCard.mapping_version_id == current_mapping_id(workspace)))
    if identifiers is not None:
        query = query.where(MetricCard.id.in_(identifiers))
    if search:
        query = query.where(MetricCard.name.icontains(search, autoescape=True))
    for card, name, mapping, batch, positions, definition, version in db.execute(query):
        if any(item["candidate"] == version.candidate for item in positions):
            choice = MetricChoice(version.id, version.candidate, version.version, version.effective_on)
            yield card, name, mapping, batch, positions, definition, choice


def stage_templates(
    db: Session, workspace: int, actor: int,
    objects: Sequence[tuple[str, bool, ObjectDefinition]], metrics: Sequence[MetricSpec],
) -> None:
    if objects:
        object_ids = dict(db.execute(insert(BusinessObject).returning(BusinessObject.code, BusinessObject.id), [
            {"workspace_id": workspace, "code": code, "name": item.name, "active": active, "version": 1}
            for code, active, item in objects
        ]).tuples().all())
        db.execute(insert(ObjectVersion), [
            {"object_id": object_ids[code], "version": 1, "actor_id": actor,
             "definition": item.model_dump(mode="json", exclude={"code", "needs_local_review"})}
            for code, _, item in objects
        ])
    if metrics:
        db.execute(insert(MetricDefinition), [
            {"workspace_id": workspace, "code": item.code, "version": item.version,
             "actor_id": actor, "definition": item.model_dump(mode="json", exclude={"needs_local_review"})}
            for item in metrics
        ])
