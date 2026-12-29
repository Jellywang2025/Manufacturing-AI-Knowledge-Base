from datetime import date

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import Select, case, select
from sqlalchemy.orm import Session, aliased

from app.core.policy import PermissionContext
from app.modules.ingestion.quality_values import business_event_date, decimal_value
from app.modules.ontology.access import RULING_CONFIRM, RULING_READ
from app.modules.ontology.facade import ontology_queries
from app.modules.ontology.identity import workspace_members
from app.modules.ontology.metric_access import metric_definition_scope
from app.modules.ontology.metric_models import MetricCard, MetricDefinition, MetricVersion
from app.modules.ontology.metric_sources import custom_metric_object, metric_facts
from app.modules.ontology.object_access import OBJECT_READ
from app.modules.system.models import DataScope, User, as_utc, utc_now
from app.modules.system.schemas import Id
from app.modules.system.service import audit
from ontology_core.metric_evaluation import (
    MetricFormula,
    evaluate_metric,
    metric_columns,
    validate_metric_definition,
)
from ontology_core.metrics import MetricSpec
from ontology_core.objects import ObjectCode, Title
from ontology_core.registry import Capability
from otc_domain_pack.mapping_templates import OBJECTS, OTC_PACK
from otc_domain_pack.metric_specs import OTC_METRIC_SPECS


class MetricInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Position(MetricInput):
    department_id: Id
    candidate: ObjectCode


class CreateMetricCard(MetricInput):
    metric_code: ObjectCode
    name: Title
    owner_user_id: Id
    batch_id: Id | None = None
    positions: tuple[Position, ...] = Field(min_length=1, max_length=20)


class CardEdit(MetricInput):
    name: Title
    active: bool = True


class ConfirmMetric(MetricInput):
    candidate: ObjectCode
    effective_on: date
    first_confirmation_only: StrictBool = False
    expected_version: int = Field(ge=0, le=2_147_483_647)


class SeriesInput(MetricInput):
    card_ids: tuple[Id, ...] = Field(min_length=1, max_length=2)
    start_on: date
    end_on: date
    as_of: date | None = None


class SnapshotRequest(MetricInput):
    business_date: date
    version_id: Id | None = None


def company_context(context: PermissionContext) -> PermissionContext:
    if context.data_scope != DataScope.ALL:
        raise HTTPException(403, "指标口径裁决需要全公司数据权限")
    context.selected_workspace()
    return context


def metric_cards(context: PermissionContext) -> Select[tuple[MetricCard, MetricDefinition]]:
    return select(MetricCard, MetricDefinition).join(MetricDefinition).where(
        MetricCard.workspace_id == context.selected_workspace(),
        metric_definition_scope(context),
    )


def card_read_rows(context: PermissionContext):
    """一个权限快照同时取得卡片与两种内嵌签字版本。"""
    latest = aliased(MetricVersion, name="latest_metric_signature")
    effective = aliased(MetricVersion, name="effective_metric_signature")
    version_ids = select(MetricVersion.id).where(MetricVersion.card_id == MetricCard.id).correlate(MetricCard)
    latest_id = version_ids.order_by(MetricVersion.version.desc()).limit(1).scalar_subquery()
    today = business_event_date(utc_now()) or date.today()
    effective_id = version_ids.where(MetricVersion.effective_on <= today).order_by(
        MetricVersion.effective_on.desc(), MetricVersion.version.desc(),
    ).limit(1).scalar_subquery()
    return metric_cards(context).add_columns(latest, effective).outerjoin(
        latest, latest.id == latest_id,
    ).outerjoin(effective, effective.id == effective_id)


def read_card_view(db: Session, context: PermissionContext, card_id: int) -> dict[str, object]:
    row = db.execute(card_read_rows(context).where(MetricCard.id == card_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "当前工作空间内找不到该指标裁决卡")
    card, spec, latest, effective = row
    return card_view(card, MetricSpec.model_validate(spec.definition), latest, effective)


def get_metric(db: Session, context: PermissionContext, card_id: int) -> tuple[MetricCard, MetricSpec]:
    row = db.execute(metric_cards(context).where(MetricCard.id == card_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "当前工作空间内找不到该指标裁决卡")
    return row[0], MetricSpec.model_validate(row[1].definition)


def metric_status():
    signed = select(MetricVersion.id).where(MetricVersion.card_id == MetricCard.id).exists()
    return case((~MetricCard.active, "inactive"), (signed, "confirmed"), else_="pending")


def available_specs(db: Session, context: PermissionContext) -> dict[str, MetricSpec]:
    specs = OTC_METRIC_SPECS.copy()
    for row in db.scalars(select(MetricDefinition).where(
        metric_definition_scope(context),
    ).order_by(MetricDefinition.version)):
        specs[row.code] = MetricSpec.model_validate(row.definition)
    return specs


def validate_spec_for_object(db: Session, context: PermissionContext, spec: MetricSpec) -> None:
    try:
        validate_metric_definition(spec)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    if spec.object_code in OBJECTS:
        if Capability.RulableMetric not in OTC_PACK.capabilities.get(spec.object_code, ()):
            raise HTTPException(422, "该行业对象尚未挂载可裁决指标能力")
        fields = {field.code for field in OBJECTS[spec.object_code].fields} | {"raw_doc_no"}
    else:
        _, obj = custom_metric_object(db, context, spec.object_code, enabled=True)
        fields = set(obj.form_fields)
    required = set(spec.dimensions).union(*(
        metric_columns(spec, MetricFormula.parse(candidate.expression)) for candidate in spec.candidates
    ))
    if not required <= fields:
        raise HTTPException(422, "口径必须引用所属对象已配置的业务属性")


def save_spec(db: Session, context: PermissionContext, spec: MetricSpec) -> MetricDefinition:
    workspace = context.selected_workspace()
    existing = db.scalar(select(MetricDefinition).where(
        MetricDefinition.workspace_id == workspace, MetricDefinition.code == spec.code,
        MetricDefinition.version == spec.version,
    ))
    if existing is not None:
        if MetricSpec.model_validate(existing.definition) != spec:
            raise HTTPException(409, "同一指标声明版本不可覆盖")
        return existing
    assert context.user_id is not None
    definition = MetricDefinition(
        workspace_id=workspace, code=spec.code, version=spec.version,
        definition=spec.model_dump(mode="json"), actor_id=context.user_id,
    )
    db.add(definition)
    db.flush()
    audit(db, context.user_id, workspace, "ontology.metric.specify", definition.id,
          after={"code": spec.code, "version": spec.version})
    return definition


def build_card(db: Session, context: PermissionContext, form: CreateMetricCard) -> tuple[MetricCard, MetricSpec]:
    spec = available_specs(db, context).get(form.metric_code)
    if spec is None:
        raise HTTPException(404, "找不到该指标声明")
    validate_spec_for_object(db, context, spec)
    candidates = {option.code for option in spec.candidates}
    if {position.candidate for position in form.positions} != candidates or len(form.positions) != len(candidates):
        raise HTTPException(422, "每项候选口径须登记一个主张部门")
    queries = ontology_queries(db, context)
    owners = queries.eligible_owners(form.owner_user_id)
    if not owners:
        raise HTTPException(422, "请选择本企业具备签字权限的数据所有者")
    if spec.object_code not in OBJECTS and db.scalar(workspace_members(
        context.selected_workspace(), RULING_READ, RULING_CONFIRM, OBJECT_READ,
    ).with_only_columns(User.id).where(User.id == form.owner_user_id)) is None:
        raise HTTPException(422, "自定义指标的数据所有者须同时具备该业务对象的查看权限")
    dept_ids = {position.department_id for position in form.positions}
    departments = {row.id: row.name for row in queries.eligible_departments(dept_ids)}
    if departments.keys() != dept_ids:
        raise HTTPException(422, "请选择本企业的有效主张部门")
    mapping = queries.active_mapping() if spec.object_code in OBJECTS else None
    if spec.object_code in OBJECTS and mapping is None:
        raise HTTPException(409, "先配置并生效该对象的数据映射")
    if mapping is None and form.batch_id is not None:
        raise HTTPException(422, "自定义对象指标使用表单事实，无须选择落仓批次")
    definition = save_spec(db, context, spec)
    card = MetricCard(
        workspace_id=context.selected_workspace(), spec_id=definition.id, name=form.name, active=True,
        owner_user_id=form.owner_user_id, mapping_version_id=mapping.id if mapping else None,
        batch_id=form.batch_id, created_by=context.user_id,
        positions=[{**row.model_dump(), "department_name": departments[row.department_id]} for row in form.positions],
    )
    if mapping is not None:
        for candidate in spec.candidates:
            columns = metric_columns(spec, MetricFormula.parse(candidate.expression))
            with metric_facts(db, context, card, spec.object_code, columns):
                pass  # 登记时核对每个候选来源，事实在试算、查询或重算时读取。
    db.add(card)
    db.flush()
    audit(db, context.user_id, context.selected_workspace(), "ontology.metric.create", card.id,
          after={"code": spec.code, "spec_version": spec.version})
    return card, spec


def versions(context: PermissionContext, card: MetricCard) -> Select[tuple[MetricVersion]]:
    return select(MetricVersion).join(MetricCard).join(MetricDefinition).where(
        MetricVersion.card_id == card.id, metric_definition_scope(context),
    )


def effective_version(db: Session, context: PermissionContext, card: MetricCard, as_of: date) -> MetricVersion | None:
    return db.scalar(versions(context, card).where(MetricVersion.effective_on <= as_of).order_by(
        MetricVersion.effective_on.desc(), MetricVersion.version.desc(),
    ).limit(1))


def version_view(version: MetricVersion, spec: MetricSpec) -> dict[str, object]:
    candidates = {candidate.code: candidate for candidate in spec.candidates}
    current = candidates[version.candidate]
    previous = candidates.get(version.previous_candidate) if version.previous_candidate is not None else None
    return {
        "id": version.id, "version": version.version, "candidate": version.candidate,
        "definition": current.label, "expression": current.expression,
        "previous_candidate": version.previous_candidate,
        "old_definition": previous.label if previous else None,
        "previous_expression": previous.expression if previous else None,
        "effective_on": version.effective_on, "confirmed_by": version.confirmed_by,
        "confirmed_by_name": version.confirmed_by_name, "confirmed_at": as_utc(version.confirmed_at),
    }


def card_view(
    card: MetricCard, spec: MetricSpec, latest: MetricVersion | None = None, effective: MetricVersion | None = None,
) -> dict[str, object]:
    return {
        "id": card.id, "name": card.name, "active": card.active, "owner_user_id": card.owner_user_id,
        "batch_id": card.batch_id, "mapping_version_id": card.mapping_version_id, "positions": card.positions,
        "spec": spec.model_dump(mode="json"), "status": "inactive" if not card.active else (
            "confirmed" if latest else "pending"
        ), "latest": version_view(latest, spec) if latest else None,
        "effective": version_view(effective, spec) if effective else None,
    }


def compute_series(
    db: Session, context: PermissionContext, card: MetricCard, spec: MetricSpec, candidate_code: str,
    start_on: date, end_on: date, version: MetricVersion | None,
) -> dict[str, object]:
    candidate = next((row for row in spec.candidates if row.code == candidate_code), None)
    if candidate is None or candidate_code not in {position["candidate"] for position in card.positions}:
        raise HTTPException(422, "请选择本卡已登记的候选口径")
    formula = MetricFormula.parse(candidate.expression)
    if spec.object_code in OBJECTS:
        attributes = OBJECTS[spec.object_code].fields
    else:
        _, definition = custom_metric_object(db, context, spec.object_code, enabled=False)
        attributes = definition.fields
    date_label = next((field.name for field in attributes if field.code == formula.date_field), formula.date_field)
    with metric_facts(db, context, card, spec.object_code, metric_columns(spec, formula)) as (rows, cutoff, evidence):
        try:
            points, missing = evaluate_metric(
                spec, candidate, rows, start_on=start_on, end_on=end_on,
                parse_date=business_event_date, parse_number=decimal_value,
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
    return {
        "card_id": card.id, "metric_code": spec.code, "name": spec.label, "spec_version": spec.version,
        "unit": spec.unit, "tax_basis": spec.tax_basis, "candidate": candidate.code,
        "definition": candidate.label, "date_field": formula.date_field, "date_field_label": date_label,
        "start_on": start_on.isoformat(),
        "end_on": end_on.isoformat(), "effective_on": version.effective_on.isoformat() if version else None,
        "version": version.version if version else None, "version_id": version.id if version else None,
        "data_cutoff": cutoff.isoformat() if cutoff else None, "missing_rows": missing, "sources": evidence,
        "points": [{"date": point.date.isoformat(), "value": format(point.value, "f") if point.value is not None else None,
                    "evidence_count": point.evidence_count} for point in points],
    }
