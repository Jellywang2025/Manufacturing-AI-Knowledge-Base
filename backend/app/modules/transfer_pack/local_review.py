"""对照便携字段、关系及实际生效口径，并保存本地关联见证。"""

from dataclasses import dataclass
from hashlib import sha256
from json import dumps

from fastapi import HTTPException
from pydantic import JsonValue
from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.analytics.overview_service import business_date
from app.modules.fde_checklist.models import ChecklistItem
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.metric_models import MetricCard, MetricDefinition, MetricVersion
from app.modules.ontology.object_models import BusinessObject, ObjectVersion
from app.modules.ontology.object_service import ScopedDefinition
from app.modules.rule_assets.access import (
    deferred_guide,
    exploration_guide_titles,
    join_exploration_guide_titles,
    shared_title,
)
from app.modules.rule_assets.models import Asset, AssetVersion
from app.modules.rule_assets.schemas import GuideContent
from app.modules.system.service import audit
from app.modules.transfer_pack.configuration import (
    BUILTIN_FIELDS,
    available_reviews,
    deferred_review,
)
from app.modules.transfer_pack.models import LocalReview, PortableAlias
from app.modules.transfer_pack.schemas import (
    MetricTemplate,
    Milestone,
    OntologyTemplate,
    ReviewBind,
    ReviewPlan,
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


@dataclass(frozen=True)
class ObjectTarget:
    id: int
    code: str
    version: int
    definition: ScopedDefinition


@dataclass(frozen=True)
class MetricTarget:
    spec: MetricTemplate
    effective: MetricVersion


@dataclass(frozen=True)
class Target:
    id: int
    name: str
    witness: str
    payload: ObjectTarget | MetricTarget | tuple[object, ...]


@dataclass(frozen=True)
class ObjectDirectory:
    by_id: dict[int, ObjectTarget]
    by_code: dict[str, ObjectTarget]
    portable: frozenset[str]
    planned: dict[str, LocalReview]


def witness(*parts: object) -> str:
    return sha256(dumps(parts, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


def object_directory(db: Session, workspace: int) -> ObjectDirectory:
    statement = select(BusinessObject, ObjectVersion.definition).join(ObjectVersion).where(
        BusinessObject.workspace_id == workspace, BusinessObject.active,
        BusinessObject.version == ObjectVersion.version,
    )
    by_id = {
        row.id: ObjectTarget(row.id, row.code, row.version, ScopedDefinition.model_validate(definition))
        for row, definition in db.execute(statement)
    }
    imported = db.scalars(select(PortableAlias.code).where(
        PortableAlias.workspace_id == workspace, PortableAlias.kind == "object",
        PortableAlias.local_key == PortableAlias.code,
    ))
    prepared = db.scalars(select(LocalReview).where(LocalReview.workspace_id == workspace, LocalReview.section == "ontology"))
    return ObjectDirectory(by_id, {item.code: item for item in by_id.values()}, frozenset(imported),
                           {item.code: item for item in prepared})


def approved_targets(
    db: Session, workspace: int, section: str, identifiers: set[int] | None = None, *,
    search: str = "", directory: ObjectDirectory | None = None,
) -> dict[int, Target]:
    if identifiers is not None and not identifiers:
        return {}
    if section == "ontology":
        directory = directory or object_directory(db, workspace)
        return {target.id: Target(
            target.id, target.definition.name, witness(target.code, target.version, target.definition.model_dump(mode="json")),
            target,
        ) for target in directory.by_id.values() if identifiers is None or target.id in identifiers}
    if section == "guides":
        titles = exploration_guide_titles(workspace)
        name = shared_title(Asset.title, titles)
        query = select(Asset.id, name, Asset.object_type, Asset.active_version, AssetVersion.content).join(
            AssetVersion,
        ).where(
            Asset.workspace_id == workspace, Asset.kind == "guide", Asset.status == "active",
            Asset.active_version == AssetVersion.version, ~deferred_guide(),
        )
        if identifiers is not None:
            query = query.where(Asset.id.in_(identifiers))
        if search:
            query = query.where(name.icontains(search, autoescape=True))
        return {identifier: Target(identifier, title, witness(version, content),
                                   (risk, tuple(step.phase for step in GuideContent.model_validate(content).steps)))
                for identifier, title, risk, version, content in db.execute(join_exploration_guide_titles(query, titles))}
    if section == "milestones":
        query = select(ChecklistItem).where(ChecklistItem.workspace_id == workspace, ~ChecklistItem.deletion_pending)
        if identifiers is not None:
            query = query.where(ChecklistItem.id.in_(identifiers))
        if search:
            query = query.where(ChecklistItem.title.icontains(search, autoescape=True))
        return {row.id: Target(row.id, row.title, witness(row.title, row.guide, row.sort_order, row.stage_code, row.tool_path),
                               (row.stage_code, row.tool_path))
                for row in db.scalars(query) if row.guide.strip()}

    latest_mapping = select(MappingVersion.id).where(
        MappingVersion.workspace_id == workspace,
    ).order_by(MappingVersion.id.desc()).limit(1).scalar_subquery()
    effective = select(MetricVersion.id).where(
        MetricVersion.card_id == MetricCard.id, MetricVersion.effective_on <= business_date(),
    ).order_by(MetricVersion.effective_on.desc(), MetricVersion.version.desc()).limit(1).correlate(MetricCard).scalar_subquery()
    query = select(MetricCard, MetricDefinition.definition, MetricVersion).join(MetricDefinition).join(
        MetricVersion, MetricVersion.id == effective,
    ).where(MetricCard.workspace_id == workspace, MetricDefinition.workspace_id == workspace, MetricCard.active,
            or_(MetricCard.mapping_version_id.is_(None), MetricCard.mapping_version_id == latest_mapping))
    if identifiers is not None:
        query = query.where(MetricCard.id.in_(identifiers))
    if search:
        query = query.where(MetricCard.name.icontains(search, autoescape=True))
    return {row.id: Target(
        row.id, row.name, witness(definition, row.mapping_version_id, row.batch_id, row.positions,
                                  version.id, version.candidate, version.effective_on),
        MetricTarget(MetricTemplate.model_validate(definition), version),
    ) for row, definition, version in db.execute(query)
        if any(item["candidate"] == version.candidate for item in row.positions)}


def shape(definition: ScopedDefinition | OntologyTemplate):
    forms = set(definition.form_fields)
    return (set(definition.capabilities), sorted(
        (field.kind, field.required, field.code in forms) for field in definition.fields
    ), len(definition.relations))


def local_value(value: str) -> bool:
    return value.startswith("本地取值待核 ")


def enum_matches(expected: tuple[str, ...], actual: tuple[str, ...]) -> bool:
    return len(expected) == len(actual) and all(
        not local_value(target) and (local_value(required) or required == target)
        for required, target in zip(expected, actual, strict=True)
    )


def mapping_is_complete(mapping: dict[str, str], source: set[str], target: set[str]) -> bool:
    return set(mapping) == source and len(set(mapping.values())) == len(source) and set(mapping.values()) == target


def identity_plan(expected: OntologyTemplate, identifier: int) -> ReviewPlan:
    return ReviewPlan(target_id=identifier, fields={field.code: field.code for field in expected.fields},
                      relations={relation.code: relation.code for relation in expected.relations})


def target_object(
    code: str, directory: ObjectDirectory,
) -> tuple[ObjectTarget, OntologyTemplate | None, ReviewPlan | None] | None:
    planned = directory.planned.get(code)
    if planned is not None:
        expected = OntologyTemplate.model_validate(planned.definition)
        if planned.bound_id is not None and planned.binding is not None:
            actual = directory.by_id.get(planned.bound_id)
            if actual is not None:
                return actual, expected, ReviewPlan.model_validate(planned.binding)
        # 循环关系可使用按便携编码创建并已原生启用的对象。仍逐字段验证。
        actual = directory.by_code.get(code)
        return (actual, expected, identity_plan(expected, actual.id)) if actual is not None else None
    actual = directory.by_code.get(code)
    return (actual, None, None) if actual is not None and code in directory.portable else None


def object_proof(
    expected: OntologyTemplate, actual: ObjectTarget, plan: ReviewPlan, directory: ObjectDirectory,
) -> str | None:
    # 一次遍历同一依赖图，防止循环或共享依赖造成重复读取及递归失控。
    seen: dict[str, tuple[int, str]] = {}
    pending = [(expected, actual, plan)]
    for portable, native, mapping in pending:
        stamp = witness(native.code, native.version, native.definition.model_dump(mode="json"),
                        mapping.fields, mapping.relations)
        if portable.code in seen:
            if seen[portable.code] != (native.id, stamp):
                return None
            continue
        seen[portable.code] = (native.id, stamp)
        spec = native.definition
        if shape(portable) != shape(spec):
            return None
        attributes = {item.code: item for item in spec.fields}
        relations = {item.code: item for item in spec.relations}
        if not mapping_is_complete(mapping.fields, {item.code for item in portable.fields}, set(attributes)):
            return None
        if not mapping_is_complete(mapping.relations, {item.code for item in portable.relations}, set(relations)):
            return None
        if tuple(mapping.fields[key] for key in portable.form_fields) != spec.form_fields:
            return None
        for field in portable.fields:
            value = attributes[mapping.fields[field.code]]
            if ((field.kind, field.required) != (value.kind, value.required)
                    or not enum_matches(field.options, value.options)):
                return None
        for relation in portable.relations:
            mapped = relations[mapping.relations[relation.code]]
            if relation.target == portable.code:
                code = native.code
            elif relation.target in BUILTIN_FIELDS:
                code = relation.target
            elif (resolved := target_object(relation.target, directory)) is not None:
                other, other_template, other_plan = resolved
                code = other.code
                if other_template is not None and other_plan is not None:
                    pending.append((other_template, other, other_plan))
                else:
                    stamp_key = "native:" + relation.target
                    seen[stamp_key] = (other.id, witness(other.code, other.version, other.definition.model_dump(mode="json")))
            else:
                return None
            if mapped.target != code:
                return None
    return witness(seen)


def metric_matches(
    expected: MetricTemplate, target: MetricTarget, directory: ObjectDirectory,
) -> tuple[list[str], str | None]:
    native = target.spec
    if (expected.tax_basis != native.tax_basis or expected.missing_value != native.missing_value
            or native.unit == "本地单位待核" or (expected.unit != "本地单位待核" and expected.unit != native.unit)):
        return [], None
    baseline = expected.object_code
    if baseline in BUILTIN_FIELDS:
        actual_code = baseline
        fields = {key: key for key in BUILTIN_FIELDS[baseline]}
        proof = witness(baseline)
    elif (resolved := target_object(baseline, directory)) is not None:
        obj, template, plan = resolved
        actual_code = obj.code
        if template is not None and plan is not None:
            proof = object_proof(template, obj, plan, directory)
            fields = plan.fields
        else:
            proof = witness(obj.id, obj.version, obj.definition.model_dump(mode="json"))
            fields = {field.code: field.code for field in obj.definition.fields}
    else:
        return [], None
    if proof is None or native.object_code != actual_code:
        return [], None
    for key in ("dimensions", "deduplicate_by", "evidence_fields"):
        if tuple(fields.get(name) for name in getattr(expected, key)) != getattr(native, key):
            return [], None
    effective = next((candidate for candidate in native.candidates if candidate.code == target.effective.candidate), None)
    if effective is None:
        return [], None
    formula = MetricFormula.parse(effective.expression)
    actual = (formula.operation, formula.fields, formula.date_field)
    matched = []
    for candidate in expected.candidates:
        desired = MetricFormula.parse(candidate.expression)
        if (desired.operation, tuple(fields.get(key) for key in desired.fields), fields.get(desired.date_field)) == actual:
            matched.append(candidate.code)
    return matched, proof


def simple_shape(row: LocalReview) -> tuple[object, ...]:
    if row.section == "guides":
        guide = RuleTemplate.model_validate(row.definition)
        assert isinstance(guide.content, GuideContent)
        return guide.object_type, tuple(step.phase for step in guide.content.steps)
    node = Milestone.model_validate(row.definition)
    return node.stage, node.tool


def binding_witness(
    row: LocalReview, target: Target, plan: ReviewPlan, directory: ObjectDirectory | None,
) -> str | None:
    payload = target.payload
    if isinstance(payload, ObjectTarget):
        assert directory is not None
        proof = object_proof(OntologyTemplate.model_validate(row.definition), payload, plan, directory)
        return witness(target.witness, proof) if proof is not None and plan.candidate is None else None
    if isinstance(payload, MetricTarget):
        assert directory is not None
        candidates, proof = metric_matches(MetricTemplate.model_validate(row.definition), payload, directory)
        return witness(target.witness, plan.candidate, proof) if plan.candidate in candidates and not (plan.fields or plan.relations) else None
    return target.witness if not (plan.fields or plan.relations or plan.candidate) and simple_shape(row) == payload else None


def as_item(row: LocalReview, targets: dict[int, Target], directory: ObjectDirectory | None) -> JsonObject:
    target = targets.get(row.bound_id) if row.bound_id is not None else None
    plan = ReviewPlan.model_validate(row.binding) if target is not None and row.binding is not None else None
    valid = target is not None and plan is not None and row.bound_witness is not None and (
        binding_witness(row, target, plan, directory) == row.bound_witness
    )
    return {"section": row.section, "code": row.code, "bound_id": row.bound_id if valid else None,
            "occupied_id": row.bound_id, "version": row.version, "status": "bound" if valid else "pending"}


def review_page(
    db: Session, initial: PermissionContext, *, limit: int, offset: int, release_only: bool = False,
) -> JsonObject:
    workspace = workspace_for(WebAuthority.capture(initial).recheck(db))
    query = available_reviews(workspace)
    if release_only:
        query = select(LocalReview).where(
            LocalReview.workspace_id == workspace, deferred_review(), LocalReview.bound_id.is_not(None),
        )
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = query.order_by(LocalReview.section, LocalReview.code).offset(offset).limit(limit)
    if release_only:
        rows_to_release = db.execute(page.with_only_columns(
            LocalReview.section, LocalReview.code, LocalReview.version, LocalReview.bound_id,
        ))
        return {"items": [
            {"section": section, "code": code, "version": version, "target_id": target}
            for section, code, version, target in rows_to_release
        ], "total": total, "limit": limit, "offset": offset}

    rows = db.scalars(page).all()
    directory = object_directory(db, workspace) if any(
        row.bound_id is not None and row.section in {"ontology", "metrics"} for row in rows
    ) else None
    targets = {section: approved_targets(db, workspace, section, {
        row.bound_id for row in rows if row.section == section and row.bound_id is not None
    }, directory=directory) for section in {row.section for row in rows}}
    return {"items": [as_item(row, targets[row.section], directory) for row in rows],
            "total": total, "limit": limit, "offset": offset}


def candidate_view(
    row: LocalReview, target: Target, directory: ObjectDirectory | None, conflict: str | None,
) -> JsonObject | None:
    view: JsonObject = {"id": target.id, "name": target.name, "revision": target.witness, "occupied_by": conflict}
    payload = target.payload
    if isinstance(payload, ObjectTarget):
        expected = OntologyTemplate.model_validate(row.definition)
        if shape(expected) != shape(payload.definition):
            return None
        view.update({"code": payload.code, "version": payload.version,
                     "fields": [field.model_dump(mode="json") for field in payload.definition.fields],
                     "relations": [relation.model_dump(mode="json") for relation in payload.definition.relations]})
    elif isinstance(payload, MetricTarget):
        assert directory is not None
        matched, _ = metric_matches(MetricTemplate.model_validate(row.definition), payload, directory)
        if not matched:
            return None
        choice = next(item for item in payload.spec.candidates if item.code == payload.effective.candidate)
        view.update({"version": payload.effective.version, "effective_on": payload.effective.effective_on.isoformat(),
                     "unit": payload.spec.unit, "formula": choice.expression, "matches": list[JsonValue](matched)})
    elif payload != simple_shape(row):
        return None
    return view


def current_review(
    db: Session, workspace: int, section: ReviewSection, code: str, *, releasing: bool = False,
) -> tuple[LocalReview, bool]:
    deferred = deferred_review()
    visible = or_(~deferred, LocalReview.bound_id.is_not(None)) if releasing else ~deferred
    query = select(LocalReview, deferred).where(
        LocalReview.workspace_id == workspace, LocalReview.section == section, LocalReview.code == code, visible,
    )
    result = db.execute(query.execution_options(populate_existing=True)).one_or_none()
    if result is None:
        raise HTTPException(404, "没有找到待补的本地配置")
    return result[0], result[1]


def review_detail(
    db: Session, initial: PermissionContext, section: ReviewSection, code: str, *, limit: int, offset: int, search: str,
) -> JsonObject:
    workspace = workspace_for(WebAuthority.capture(initial).recheck(db))
    row, _ = current_review(db, workspace, section, code)
    directory = object_directory(db, workspace) if section in {"ontology", "metrics"} else None
    targets = approved_targets(db, workspace, section, search=search, directory=directory)
    # 唯一约束也覆盖延期复核的占用，候选只显示中性提示。
    occupied = {key: item_code for key, item_code in db.execute(select(
        LocalReview.bound_id, case((deferred_review(), "历史复核项"), else_=LocalReview.code),
    ).where(
        LocalReview.workspace_id == workspace, LocalReview.section == section, LocalReview.code != code,
        LocalReview.bound_id.is_not(None),
    ))}
    matches = []
    for target in sorted(targets.values(), key=lambda item: (item.name, item.id)):
        if search and search.casefold() not in target.name.casefold():
            continue
        view = candidate_view(row, target, directory, occupied.get(target.id))
        if view is not None:
            matches.append(view)
    bound = targets if row.bound_id is None or row.bound_id in targets else approved_targets(
        db, workspace, section, {row.bound_id}, directory=directory,
    )
    return {**as_item(row, bound, directory), "definition": row.definition, "saved_mapping": row.binding,
            "candidates": matches[offset:offset + limit], "total": len(matches), "limit": limit, "offset": offset}


def bind_review(
    db: Session, initial: PermissionContext, section: ReviewSection, code: str, plan: ReviewBind | None, *,
    expected_version: int | None = None,
) -> JsonObject:
    workspace = workspace_for(initial)
    configuration_lock(db, workspace)
    guard_native_writers(db, {section})
    actor = fresh(db, initial)
    row, deferred = current_review(db, workspace, section, code, releasing=plan is None)
    version = plan.review_version if plan is not None else expected_version
    if version is None:
        raise HTTPException(422, "缺少复核单版本，请重新读取")
    if row.version != version:
        raise HTTPException(409, "本地复核已变化，请刷新后核对")
    if plan is None:
        previous = row.bound_id
        row.bound_id = row.bound_witness = row.binding = None
        if previous is not None:
            row.version += 1
            audit(db, actor.user_id, workspace, "transfer.local_review_unbound",
                  after={"section": section, "code": code, "previous_target_id": previous})
        if deferred:
            return {"version": row.version, "released": True}
        return as_item(row, {}, None)
    directory = object_directory(db, workspace) if section in {"ontology", "metrics"} else None
    targets = approved_targets(db, workspace, section, {plan.target_id}, directory=directory)
    target = targets.get(plan.target_id)
    proof = binding_witness(row, target, plan, directory) if target is not None else None
    if target is None or proof is None:
        raise HTTPException(422, "目标配置未就绪，或字段、关系及生效口径与清单不符")
    if plan.revision != target.witness:
        raise HTTPException(409, "候选目标已变化，请刷新后核对")
    if row.bound_id == plan.target_id and row.bound_witness == proof:
        return as_item(row, targets, directory)
    row.bound_id, row.bound_witness = plan.target_id, proof
    row.binding = plan.model_dump(mode="json", exclude={"review_version", "revision"})
    row.version += 1
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "该配置已经关联到其他复核项，请先解除旧关联") from None
    audit(db, actor.user_id, workspace, "transfer.local_review_bound",
          after={"section": section, "code": code, "target_id": plan.target_id, "local_witness": proof})
    return as_item(row, targets, directory)
