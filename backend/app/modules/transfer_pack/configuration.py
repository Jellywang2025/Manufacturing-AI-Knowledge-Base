"""迁厂只读取各模块声明的配置字段，应用使用目标厂的配置入口和表。"""

from collections import defaultdict
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from hashlib import sha256
from json import dumps
from typing import Any

from fastapi import HTTPException
from sqlalchemy import ColumnElement, insert, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.exploration_asset import ExplorationAsset, ExplorationSource
from app.modules.fde_checklist.models import ChecklistItem, ItemStatus
from app.modules.knowledge.models import Document
from app.modules.margin.models import Policy, PolicyDraft
from app.modules.ontology.metric_models import MetricDefinition
from app.modules.ontology.object_models import BusinessObject, ObjectVersion
from app.modules.ontology.object_service import ScopedDefinition
from app.modules.rule_assets.access import deferred_guide
from app.modules.rule_assets.lifecycle import stage_asset
from app.modules.rule_assets.models import Asset, AssetVersion
from app.modules.rule_assets.schemas import NewAsset
from app.modules.system.models import DataScope, Permission, Role, RolePermission, utc_now
from app.modules.transfer_pack.models import (
    ConnectorTemplate,
    LocalReview,
    PortableAlias,
    PortableKey,
)
from app.modules.transfer_pack.portable import (
    aliases,
    builtin_asset,
    builtin_milestone,
    clean_asset,
    clean_metric,
    clean_milestone,
    clean_object,
    is_role_code,
    keys,
    opaque,
    remember,
    role_display,
    role_template,
)
from app.modules.transfer_pack.schemas import (
    Change,
    Industry,
    IndustryConfig,
    MarginPolicyTemplate,
    MetricTemplate,
    Milestone,
    OntologyTemplate,
    RoleTemplate,
    RuleTemplate,
    Section,
    Sections,
)
from app.spec07_ports import ActionsPort, ConnectorDefinition, JsonObject
from margin_domain_pack import COST, COST_CODE, MARGIN_COST_METRIC
from ontology_core.metric_evaluation import (
    MetricFormula,
    metric_columns,
    validate_metric_definition,
)
from ontology_core.metrics import MetricSpec
from ontology_core.objects import Attribute
from otc_domain_pack.mapping_templates import OTC_OBJECT_RELATIONS, OTC_PACK
from otc_domain_pack.metric_specs import OTC_METRIC_SPECS

BUILTIN_OBJECTS = [
    OntologyTemplate(
        code=obj.code, name=obj.name, fields=tuple(
            Attribute(code=field.code, name=field.name) for field in obj.fields
        ),
        capabilities=tuple(sorted(OTC_PACK.capabilities.get(obj.code, ()))),
        relations=OTC_OBJECT_RELATIONS.get(obj.code, ()),
    ) for obj in OTC_PACK.template.objects
] + [OntologyTemplate(code=COST_CODE, **COST.model_dump())]
BUILTIN_PACKS = [Industry(code="otc", version="1"), Industry(code="margin", version="1")]
type Config = (
    ConnectorDefinition | OntologyTemplate | MetricSpec | RuleTemplate |
    Milestone | RoleTemplate | Industry | MarginPolicyTemplate
)
type Key = tuple[Section, str]


BUILTIN_METRICS = [
    MetricTemplate.model_validate(item.model_dump()) for item in (*OTC_METRIC_SPECS.values(), MARGIN_COST_METRIC)
]
BUILTIN_FIELDS = {
    row.code: {field.code for field in row.fields} | {"raw_doc_no"} for row in BUILTIN_OBJECTS
}
PENDING_SCHEMAS = {"ontology": OntologyTemplate, "metrics": MetricTemplate, "milestones": Milestone, "guides": RuleTemplate}


def portable_guide_keys():
    return select(PortableKey.code).join(Asset, (
        (Asset.workspace_id == PortableKey.workspace_id) & (Asset.id == PortableKey.native_id)
    )).where(PortableKey.kind == "guide", Asset.kind == "guide")


def deferred_codes():
    """同一部署的迁厂副本沿用源厂生成的稳定编码。只判编码是否停用，不传递源厂内容。"""
    return portable_guide_keys().where(deferred_guide())


def portable_guide_origins(db: Session, sections: Sections) -> Sequence[tuple[int, int | None, int | None]]:
    if not sections.guides:
        return ()
    # 导出前已登记便携编号。这里只取固定的来源关系，资格须在事务锁后查询。
    query = (
        portable_guide_keys().where(PortableKey.code.in_([row.code for row in sections.guides]))
        .outerjoin_from(Asset, ExplorationAsset, (
            (ExplorationAsset.workspace_id == Asset.workspace_id) & (ExplorationAsset.guide_id == Asset.id)
        ))
        .outerjoin(ExplorationSource, ExplorationSource.asset_id == ExplorationAsset.id)
        .outerjoin(Document, Document.id == ExplorationSource.document_id)
        .with_only_columns(PortableKey.workspace_id, Document.space_id, Document.id)
        .distinct()
    )
    return db.execute(query).tuples().all()


def deferred_review() -> ColumnElement[bool]:
    return (LocalReview.section == "guides") & LocalReview.code.in_(deferred_codes())


def available_reviews(workspace: int):
    return select(LocalReview).where(LocalReview.workspace_id == workspace, ~deferred_review())


def require_portable_guides(db: Session, sections: Sections) -> None:
    # 离线文件没有源厂 ID。只撤回已知的整包，不能悄悄改写已预览的内容。
    if sections.guides:
        blocked = deferred_codes().where(PortableKey.code.in_([row.code for row in sections.guides]))
        if db.scalar(select(blocked.exists())):
            raise HTTPException(409, "包内配置已不可用，请从源厂重新导出并预览")


def check_catalog_codes(sections: Sections) -> None:
    def require(valid: bool) -> None:
        if not valid:
            raise HTTPException(422, "迁厂包只接受已批准目录或标准便携编号")

    for row in sections.ontology or ():
        if row in BUILTIN_OBJECTS:
            continue
        require(opaque(row.code))
        require(all(opaque(field.code) for field in row.fields))
        require(all(opaque(part.code) and (opaque(part.target) or part.target in BUILTIN_FIELDS)
                    for part in row.relations))
    for metric in sections.metrics or ():
        if not isinstance(metric, MetricTemplate) or metric in BUILTIN_METRICS:
            continue
        require(opaque(metric.code) and (opaque(metric.object_code) or metric.object_code in BUILTIN_FIELDS))
        fields = BUILTIN_FIELDS.get(metric.object_code, set())
        for candidate in metric.candidates:
            formula = MetricFormula.parse(candidate.expression)
            require(opaque(candidate.code))
            require(all(code in fields or opaque(code) for code in metric_columns(metric, formula)))
        require(all(code in fields or opaque(code) for code in metric.dimensions))
    for role in sections.roles or ():
        require(is_role_code(role.code) or opaque(role.code))
    if sections.industry:
        for row in sections.industry.connectors:
            require(opaque(row.code))


def project_custom(
    db: Session, workspace: int, objects: list[OntologyTemplate], metrics: list[MetricTemplate],
) -> tuple[list[OntologyTemplate], list[MetricTemplate]]:
    custom = [row for row in objects if row not in BUILTIN_OBJECTS]
    measurements = [row for row in metrics if row not in BUILTIN_METRICS]
    requests = {("object", row.code) for row in custom}
    requests.update(("field", f"{row.code}:{field.code}") for row in custom for field in row.fields)
    requests.update(("relation", f"{row.code}:{relation.code}") for row in custom for relation in row.relations)
    requests.update(("metric", row.code) for row in measurements)
    requests.update(("candidate", f"{row.code}:{candidate.code}") for row in measurements for candidate in row.candidates)
    translated = aliases(db, workspace, requests)
    fields = {row.code: {field.code: translated["field", f"{row.code}:{field.code}"] for field in row.fields}
              for row in custom}
    names = {row.code: row.code for row in BUILTIN_OBJECTS}
    names.update({row.code: translated["object", row.code] for row in custom})
    projected = {row.code: clean_object(row.model_copy(update={
        "code": names[row.code],
        "fields": tuple(field.model_copy(update={"code": fields[row.code][field.code]}) for field in row.fields),
        "form_fields": tuple(fields[row.code][field] for field in row.form_fields),
        "relations": tuple(relation.model_copy(update={
            "code": translated["relation", f"{row.code}:{relation.code}"], "target": names[relation.target],
        }) for relation in row.relations),
    })) for row in custom}
    pending = {code for code, row in projected.items() if row.needs_local_review}
    # 依赖待补对象的定义也须留在复核队列，不能形成已启用的断链。
    dependants: dict[str, set[str]] = defaultdict(set)
    for row in custom:
        for relation in row.relations:
            dependants[relation.target].add(row.code)
    queue = list(pending)
    for target in queue:
        for code in dependants[target] - pending:
            pending.add(code)
            queue.append(code)
            projected[code] = clean_object(projected[code], dependency_review=True)

    def metric(row: MetricTemplate) -> MetricTemplate:
        available = fields.get(row.object_code, {code: code for code in BUILTIN_FIELDS.get(row.object_code, ())})
        candidates = []
        for candidate in row.candidates:
            formula = MetricFormula.parse(candidate.expression)
            args = ",".join(available[code] for code in (*formula.fields, formula.date_field))
            candidates.append(candidate.model_copy(update={
                "code": translated["candidate", f"{row.code}:{candidate.code}"],
                "expression": f"{formula.operation}({args})",
            }))
        return clean_metric(row.model_copy(update={
            "code": translated["metric", row.code], "object_code": names[row.object_code],
            "candidates": tuple(candidates),
            **{name: tuple(available[code] for code in getattr(row, name))
               for name in ("dimensions", "deduplicate_by", "evidence_fields")},
        }), dependency_review=row.object_code in pending)

    return (
        [projected.get(row.code, row) if row not in BUILTIN_OBJECTS else row for row in objects],
        [metric(row) if row not in BUILTIN_METRICS else row for row in metrics],
    )


def portable(sections: Sections) -> Sections:
    data: dict[str, Any] = {}
    if sections.ontology is not None:
        built = {row.code: row for row in BUILTIN_OBJECTS}
        data["ontology"] = [row if built.get(row.code) == row else clean_object(row) for row in sections.ontology]
    if sections.metrics is not None:
        data["metrics"] = [clean_metric(row) if isinstance(row, MetricTemplate) and row not in BUILTIN_METRICS
                           else row for row in sections.metrics]
    for name in ("rules", "guides"):
        group = getattr(sections, name)
        if group is not None:
            data[name] = [clean_asset(row) for row in group]
    if sections.milestones is not None:
        data["milestones"] = [clean_milestone(row) for row in sections.milestones]
    if sections.roles is not None:
        data["roles"] = [row.model_copy(update={
            "name": role_display(row.name), "active": row.active and row.data_scope != DataScope.CUSTOM_DEPT,
        }) for row in sections.roles]
    if sections.industry is not None:
        data["industry"] = sections.industry.model_copy(update={
            "connectors": [row.model_copy(update={"version": 1}) for row in sections.industry.connectors],
        })
    return sections.model_copy(update=data)


def encode(sections: Sections) -> dict[Key, Config]:
    items: dict[Key, Config] = {}

    def add(section: Section, code: str, row: Config) -> None:
        key = (section, code)
        if key in items and items[key] != row:
            raise HTTPException(422, "配置编号重复且定义不同")
        items[key] = row

    if sections.industry is not None:
        for pack in sections.industry.packs:
            add("industry", f"pack:{pack.code}", pack)
        for connector in sections.industry.connectors:
            add("industry", f"connector:{connector.code}", connector)
    for row in sections.ontology or ():
        add("ontology", row.code, row)
    for row in sections.metrics or ():
        add("metrics", f"{row.code}@{row.version}" if isinstance(row, MetricSpec) else row.code, row)
    for row in sections.rules or ():
        add("rules", row.code, row)
    for row in sections.guides or ():
        add("guides", row.code, row)
    for row in sections.milestones or ():
        add("milestones", row.code, row)
    for row in sections.roles or ():
        add("roles", row.code, row.model_copy(update={"permissions": sorted(set(row.permissions))}))
    return items


def role_templates(db: Session, workspace: int) -> list[RoleTemplate]:
    rows = db.execute(select(Role, RolePermission.permission_code).outerjoin(RolePermission).where(
        Role.workspace_id == workspace, Role.deleted_at.is_(None),
    ).order_by(Role.code, RolePermission.permission_code))
    roles: dict[str, Role] = {}
    grants: dict[str, list[str]] = defaultdict(list)
    for role, code in rows:
        roles[role.code] = role
        if code is not None:
            grants[role.code].append(code)
    names = aliases(db, workspace, {("role", code) for code in roles if not is_role_code(code)})
    return [role_template(role, grants[code], names.get(("role", code), code)) for code, role in roles.items()]


def ontology_templates(db: Session, workspace: int) -> list[OntologyTemplate]:
    rows = db.execute(select(BusinessObject, ObjectVersion).join(ObjectVersion).where(
        BusinessObject.workspace_id == workspace, BusinessObject.version == ObjectVersion.version,
    ).order_by(BusinessObject.code))
    projected = BUILTIN_OBJECTS.copy()
    for obj, raw in rows:
        definition = ScopedDefinition.model_validate(raw.definition)
        projected.append(OntologyTemplate(code=obj.code, **definition.model_dump(
            exclude={"owner_user_id", "department_id"},
        )))
    return projected


def asset_templates(db: Session, workspace: int, sections: AbstractSet[str]) -> dict[str, list[RuleTemplate]]:
    kinds = [kind for kind, key in (("rule", "rules"), ("guide", "guides")) if key in sections]
    rows = db.execute(select(Asset, AssetVersion).join(AssetVersion).where(
        Asset.workspace_id == workspace, Asset.kind.in_(kinds), Asset.version == AssetVersion.version,
        Asset.status != "disabled", ~deferred_guide(),
    ).order_by(Asset.kind, Asset.object_type, Asset.id)).all()
    projected: dict[str, list[RuleTemplate]] = {"rules": [], "guides": []}
    standard = {asset.id: value for asset, version in rows if (value := builtin_asset(asset, version)) is not None}
    identities = {kind: keys(db, workspace, kind, {asset.id for asset, _ in rows
                                                   if asset.kind == kind and asset.id not in standard})
                  for kind in kinds}
    for asset, version in rows:
        key = "rules" if asset.kind == "rule" else "guides"
        value = standard.get(asset.id)
        projected[key].append(value or RuleTemplate.model_validate({
            "code": identities[asset.kind][asset.id], "kind": asset.kind,
            "object_type": asset.object_type, "title": asset.title,
            "summary": asset.summary, "content": version.content,
        }))
    return {key: sorted(items, key=lambda item: item.code) for key, items in projected.items()}


def milestone_templates(db: Session, workspace: int) -> list[Milestone]:
    rows = db.scalars(select(ChecklistItem).where(
        ChecklistItem.workspace_id == workspace, ~ChecklistItem.deletion_pending,
    ).order_by(ChecklistItem.sort_order, ChecklistItem.id)).all()
    standard = {row.id: value for row in rows if (value := builtin_milestone(row)) is not None}
    identities = keys(db, workspace, "milestone", {row.id for row in rows if row.id not in standard})
    projected = [standard.get(row.id) or Milestone.model_validate({
        "code": identities[row.id], "stage": row.stage_code,
        "title": row.title, "guide": row.guide, "tool": row.tool_path, "sort_order": row.sort_order,
    }) for row in rows]
    return sorted(projected, key=lambda row: (row.sort_order, row.code))


def configuration(
    db: Session, context: PermissionContext, sections: AbstractSet[str], actions: ActionsPort,
) -> Sections:
    workspace = context.selected_workspace()
    config: dict[str, Any] = {}
    projected: list[MetricTemplate] = []
    if "industry" in sections:
        templates = db.scalars(select(ConnectorTemplate).where(ConnectorTemplate.workspace_id == workspace)).all()
        bound = {row.bound_code for row in templates}
        installed = [item for item in actions.definitions(db, context) if item.code not in bound]
        portable_codes = aliases(db, workspace, {("connector", item.code) for item in installed})
        local = {portable_codes["connector", item.code]: item.model_copy(update={"code": portable_codes["connector", item.code]})
                 for item in installed}
        local.update({row.code: ConnectorDefinition.model_validate(row.definition) for row in templates})
        config["industry"] = IndustryConfig(packs=BUILTIN_PACKS, connectors=sorted(
            local.values(), key=lambda item: item.code,
        ))
    if sections & {"ontology", "metrics"}:
        definitions = ontology_templates(db, workspace)
        records = db.scalars(select(MetricDefinition).where(
            MetricDefinition.workspace_id == workspace,
        ).order_by(MetricDefinition.code, MetricDefinition.version)) if "metrics" in sections else ()
        metrics = {(row.code, row.version): row for row in BUILTIN_METRICS}
        for row in records:
            metrics[(row.code, row.version)] = MetricTemplate.model_validate(row.definition)
        objects, projected = project_custom(db, workspace, definitions, list(metrics.values()))
        if "ontology" in sections:
            config["ontology"] = objects
    if "metrics" in sections:
        metric_templates: list[MetricTemplate | MarginPolicyTemplate] = list(projected)
        local = db.get(Policy, workspace, populate_existing=True)
        pending = db.get(PolicyDraft, workspace, populate_existing=True)
        if active := local or pending:
            metric_templates.append(MarginPolicyTemplate.model_validate(active, from_attributes=True))
        config["metrics"] = metric_templates
    if "rules" in sections or "guides" in sections:
        config.update({name: value for name, value in asset_templates(db, workspace, sections).items()
                       if name in sections})
    if "milestones" in sections:
        config["milestones"] = milestone_templates(db, workspace)
    if "roles" in sections:
        config["roles"] = role_templates(db, workspace)
    pending = set(PENDING_SCHEMAS) & sections
    if pending:
        for row in db.scalars(available_reviews(workspace).where(LocalReview.section.in_(pending))):
            config[row.section].append(PENDING_SCHEMAS[row.section].model_validate(row.definition))
    for name in sections - {"industry"}:
        config[name].sort(key=lambda row: (row.code, getattr(row, "version", 1)))
    return portable(Sections.model_validate(config))


def native_revision(db: Session, workspace: int, sections: AbstractSet[str]) -> str:
    """只供预览基准比对使用，遮盖后的文本变化仍使旧预览失效。"""
    queries = []
    if "roles" in sections:
        queries.append(select(Role.id, Role.name, Role.is_active, Role.deleted_at)
                       .where(Role.workspace_id == workspace).order_by(Role.id))
    if "ontology" in sections:
        queries.append(select(BusinessObject.id, BusinessObject.version)
                       .where(BusinessObject.workspace_id == workspace).order_by(BusinessObject.id))
    if sections & {"rules", "guides"}:
        queries.append(select(Asset.id, Asset.version, Asset.updated_at)
                       .where(Asset.workspace_id == workspace).order_by(Asset.id))
    if "milestones" in sections:
        queries.append(select(ChecklistItem.id, ChecklistItem.title, ChecklistItem.guide, ChecklistItem.deletion_pending)
                       .where(ChecklistItem.workspace_id == workspace).order_by(ChecklistItem.id))
    witness = sha256()
    for statement in queries:
        for row in db.execute(statement):
            witness.update(dumps(tuple(row), default=str, ensure_ascii=False).encode())
    return witness.hexdigest()


def validate_references(
    db: Session, workspace: int, incoming: dict[Key, Config], existing: dict[Key, Config],
    connector_fields: dict[str, dict],
) -> None:
    codes = {code for value in incoming.values() if isinstance(value, RoleTemplate)
             for code in value.permissions}
    known = set(db.scalars(select(Permission.code))) if codes else set()
    if codes - known:
        raise HTTPException(422, "迁厂包引用了未登记的操作权限")
    objects = {row.code: row for row in BUILTIN_OBJECTS}
    native = ontology_templates(db, workspace)
    objects.update({row.code: row for row in native if opaque(row.code)})
    objects.update({value.code: value for value in existing.values() if isinstance(value, OntologyTemplate)})
    objects.update({value.code: value for value in incoming.values() if isinstance(value, OntologyTemplate)})
    for key, value in incoming.items():
        if isinstance(value, OntologyTemplate):
            if value.code.startswith("raw_") or any(
                part.target not in objects or (not objects[part.target].active and not value.needs_local_review)
                for part in value.relations
            ):
                raise HTTPException(422, "业务对象关系引用了不可用的配置")
        elif isinstance(value, MetricTemplate) and existing.get(key) != value:
            try:
                validate_metric_definition(value)
                target = objects[value.object_code]
                fields = ({field.code for field in target.fields} | {"raw_doc_no"}
                          if target in BUILTIN_OBJECTS else set(target.form_fields))
                required = set(value.dimensions).union(*(
                    metric_columns(value, MetricFormula.parse(item.expression)) for item in value.candidates
                ))
                if ((not target.active and not value.needs_local_review) or "RulableMetric" not in target.capabilities
                        or not required <= fields):
                    raise ValueError("指标引用未登记配置")
            except (KeyError, ValueError):
                raise HTTPException(422, "指标引用了不可用对象、属性或口径表达式") from None
        elif isinstance(value, Industry) and value not in BUILTIN_PACKS:
            raise HTTPException(422, "目标系统未安装对应的行业包版本")
        elif isinstance(value, ConnectorDefinition) and connector_fields.get(value.kind) != value.fields:
            raise HTTPException(422, "目标系统没有匹配的连接器类型及字段模板")


def changes_for(
    db: Session, workspace: int, incoming: dict[Key, Config], existing: dict[Key, Config],
) -> tuple[list[Change], list[Change], list[JsonObject]]:
    reserved: set[Key] = set()
    sections = {key[0] for key in incoming}
    if "roles" in sections:
        reserved.update(("roles", code) for code in db.scalars(select(Role.code).where(Role.workspace_id == workspace)))
        reserved.update(("roles", code) for code in db.scalars(select(PortableAlias.code).where(
            PortableAlias.workspace_id == workspace, PortableAlias.kind == "role",
        )))
    kinds: dict[str, Section] = {"rule": "rules", "guide": "guides", "milestone": "milestones"}
    for kind, code in db.execute(select(PortableKey.kind, PortableKey.code).where(
        PortableKey.workspace_id == workspace, PortableKey.kind.in_([key for key, section in kinds.items() if section in sections]),
    )):
        reserved.add((kinds[kind], code))
    if "ontology" in sections:
        reserved.update(("ontology", code) for code in db.scalars(select(BusinessObject.code).where(
            BusinessObject.workspace_id == workspace,
        )))
    if "metrics" in sections:
        reserved.update(("metrics", f"{code}@{version}") for code, version in db.execute(
            select(MetricDefinition.code, MetricDefinition.version).where(MetricDefinition.workspace_id == workspace)
        ))
    changes, conflicts, diff = [], [], []
    for (section, code), proposed in sorted(incoming.items()):
        old = existing.get((section, code))
        if old == proposed:
            continue
        action = "conflict" if old is not None or (section, code) in reserved else "add"
        entry = Change(section=section, code=code, action=action, needs_local_review=bool(getattr(proposed, "needs_local_review", False)))
        (changes if action == "add" else conflicts).append(entry)
        diff.append({
            **entry.model_dump(mode="json"),
            "before": old.model_dump(mode="json") if old is not None else None,
            "after": proposed.model_dump(mode="json"),
        })
    return changes, conflicts, diff


def add_configuration(
    db: Session, context: PermissionContext, incoming: dict[Key, Config], changes: list[Change],
) -> None:
    workspace, actor = context.selected_workspace(), context.user_id
    assert actor is not None
    pending = [change for change in changes if change.needs_local_review]
    if pending:
        db.execute(insert(LocalReview), [
            {"workspace_id": workspace, "section": change.section, "code": change.code,
             "definition": incoming[(change.section, change.code)].model_dump(mode="json")} for change in pending
        ])
    selected = [incoming[(change.section, change.code)] for change in changes if not change.needs_local_review]
    imported_aliases = {("role", item.code, item.code) for item in selected if isinstance(item, RoleTemplate) and opaque(item.code)}
    for item in selected:
        if isinstance(item, OntologyTemplate):
            imported_aliases.add(("object", item.code, item.code))
            imported_aliases.update(("field", f"{item.code}:{field.code}", field.code) for field in item.fields)
            imported_aliases.update(("relation", f"{item.code}:{relation.code}", relation.code) for relation in item.relations)
        elif isinstance(item, MetricSpec):
            imported_aliases.add(("metric", item.code, item.code))
            imported_aliases.update(("candidate", f"{item.code}:{candidate.code}", candidate.code) for candidate in item.candidates)
    remember(db, workspace, imported_aliases)

    # 批量新增岗位及操作码。指定部门的岗位先停用，等待目标厂重新选择部门。
    roles = [item for item in selected if isinstance(item, RoleTemplate)]
    if roles:
        role_ids = dict(db.execute(insert(Role).returning(Role.code, Role.id), [
            {"workspace_id": workspace, "code": role.code, "name": role.name,
             "data_scope": role.data_scope.value, "is_active": role.active}
            for role in roles
        ]).tuples().all())
        grants = [{"role_id": role_ids[role.code], "permission_code": code}
                  for role in roles for code in role.permissions]
        if grants:
            db.execute(insert(RolePermission), grants)

    ontology = [item for item in selected if isinstance(item, OntologyTemplate)]
    if ontology:
        object_ids = dict(db.execute(insert(BusinessObject).returning(BusinessObject.code, BusinessObject.id), [
            {"workspace_id": workspace, "code": item.code, "name": item.name,
             "active": item.active, "version": 1}
            for item in ontology
        ]).tuples().all())
        db.execute(insert(ObjectVersion), [
            {"object_id": object_ids[item.code], "version": 1, "actor_id": actor,
             "definition": item.model_dump(mode="json", exclude={"code", "needs_local_review"})}
            for item in ontology
        ])
    metrics = [item for item in selected if isinstance(item, MetricSpec)]
    if metrics:
        db.execute(insert(MetricDefinition), [
            {"workspace_id": workspace, "code": item.code, "version": item.version,
             "actor_id": actor, "definition": item.model_dump(mode="json", exclude={"needs_local_review"})}
            for item in metrics
        ])
    milestones = [item for item in selected if isinstance(item, Milestone)]
    if milestones:
        ids = db.scalars(insert(ChecklistItem).returning(ChecklistItem.id, sort_by_parameter_order=True), [
            {"workspace_id": workspace, "stage_code": item.stage.value, "title": item.title,
             "guide": item.guide, "tool_path": item.tool, "status": ItemStatus.PENDING,
             "sort_order": item.sort_order}
            for item in milestones
        ]).all()
        db.execute(insert(PortableKey), [
            {"workspace_id": workspace, "kind": "milestone", "native_id": identifier, "code": item.code}
            for identifier, item in zip(ids, milestones, strict=True)
        ])
    for value in selected:
        if isinstance(value, RuleTemplate):
            asset = stage_asset(db, workspace, actor, NewAsset.model_validate(value.model_dump(exclude={"code", "needs_local_review"})), utc_now())
            db.add(PortableKey(workspace_id=workspace, kind=value.kind, native_id=asset.id, code=value.code))
        elif isinstance(value, ConnectorDefinition):
            db.add(ConnectorTemplate(workspace_id=workspace, code=value.code,
                                     definition=value.model_dump(mode="json")))
        elif isinstance(value, MarginPolicyTemplate):
            db.add(PolicyDraft(workspace_id=workspace, basis=value.basis,
                               include_expedite=value.include_expedite, redline=str(value.redline)))
