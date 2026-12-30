"""迁厂只读取各模块声明的配置字段，应用使用目标厂的配置入口和表。"""

from collections import defaultdict
from collections.abc import Set as AbstractSet
from hashlib import sha256
from json import dumps
from typing import Any

from fastapi import HTTPException
from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.fde_checklist.models import ChecklistItem, ItemStatus
from app.modules.margin.models import Policy, PolicyDraft
from app.modules.ontology.metric_models import MetricDefinition
from app.modules.ontology.object_models import BusinessObject, ObjectVersion
from app.modules.ontology.object_service import ScopedDefinition
from app.modules.rule_assets.lifecycle import stage_asset
from app.modules.rule_assets.models import Asset, AssetVersion
from app.modules.rule_assets.schemas import NewAsset
from app.modules.system.models import DataScope, Permission, Role, RolePermission, utc_now
from app.modules.transfer_pack.models import ConnectorTemplate, PortableKey
from app.modules.transfer_pack.portable import (
    builtin_asset,
    builtin_milestone,
    clean_asset,
    clean_metric,
    clean_milestone,
    clean_object,
    keys,
    role_display,
    role_template,
)
from app.modules.transfer_pack.schemas import (
    Change,
    Industry,
    IndustryConfig,
    MarginPolicyTemplate,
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


BUILTIN_METRICS = [*OTC_METRIC_SPECS.values(), MARGIN_COST_METRIC]


def portable(sections: Sections) -> Sections:
    data: dict[str, Any] = {}
    if sections.ontology is not None:
        built = {row.code: row for row in BUILTIN_OBJECTS}
        data["ontology"] = [row if built.get(row.code) == row else clean_object(row) for row in sections.ontology]
    if sections.metrics is not None:
        data["metrics"] = [clean_metric(row) if isinstance(row, MetricSpec) and row not in BUILTIN_METRICS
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
    roles, grants = {}, defaultdict(list)
    for role, code in rows:
        roles[role.code] = role
        if code is not None:
            grants[role.code].append(code)
    return [role_template(role, grants[role.code]) for role in roles.values()]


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
        Asset.status != "disabled",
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
    if "industry" in sections:
        local = {item.code: item for item in actions.definitions(db, context)}
        for row in db.scalars(select(ConnectorTemplate).where(ConnectorTemplate.workspace_id == workspace)):
            local.setdefault(row.code, ConnectorDefinition.model_validate(row.definition))
        config["industry"] = IndustryConfig(packs=BUILTIN_PACKS, connectors=sorted(
            local.values(), key=lambda item: item.code,
        ))
    if "ontology" in sections:
        config["ontology"] = ontology_templates(db, workspace)
    if "metrics" in sections:
        records = db.scalars(select(MetricDefinition).where(
            MetricDefinition.workspace_id == workspace,
        ).order_by(MetricDefinition.code, MetricDefinition.version))
        metrics = {(row.code, row.version): row for row in BUILTIN_METRICS}
        for row in records:
            metrics[(row.code, row.version)] = MetricSpec.model_validate(row.definition)
        definitions = sorted(metrics.values(), key=lambda item: (item.code, item.version))
        metric_templates: list[MetricSpec | MarginPolicyTemplate] = list(definitions)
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
    objects = {row.code: row for row in ontology_templates(db, workspace)}
    objects.update({value.code: value for value in incoming.values() if isinstance(value, OntologyTemplate)})
    for key, value in incoming.items():
        if isinstance(value, OntologyTemplate):
            if value.code.startswith("raw_") or any(
                part.target not in objects or not objects[part.target].active for part in value.relations
            ):
                raise HTTPException(422, "业务对象关系引用了不可用的配置")
        elif isinstance(value, MetricSpec) and existing.get(key) != value:
            try:
                validate_metric_definition(value)
                target = objects[value.object_code]
                fields = ({field.code for field in target.fields} | {"raw_doc_no"}
                          if target in BUILTIN_OBJECTS else set(target.form_fields))
                required = set(value.dimensions).union(*(
                    metric_columns(value, MetricFormula.parse(item.expression)) for item in value.candidates
                ))
                if not target.active or "RulableMetric" not in target.capabilities or not required <= fields:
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
    if any(key[0] == "roles" for key in incoming):
        reserved.update(("roles", code) for code in db.scalars(select(Role.code).where(
            Role.workspace_id == workspace, Role.deleted_at.is_not(None),
        )))
    changes, conflicts, diff = [], [], []
    for (section, code), proposed in sorted(incoming.items()):
        old = existing.get((section, code))
        if old == proposed:
            continue
        action = "conflict" if old is not None or (section, code) in reserved else "add"
        entry = Change(section=section, code=code, action=action)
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
    selected = [incoming[(change.section, change.code)] for change in changes]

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
             "definition": item.model_dump(mode="json", exclude={"code"})}
            for item in ontology
        ])
    metrics = [item for item in selected if isinstance(item, MetricSpec)]
    if metrics:
        db.execute(insert(MetricDefinition), [
            {"workspace_id": workspace, "code": item.code, "version": item.version,
             "actor_id": actor, "definition": item.model_dump(mode="json")}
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
            asset = stage_asset(db, workspace, actor, NewAsset.model_validate(value.model_dump(exclude={"code"})), utc_now())
            db.add(PortableKey(workspace_id=workspace, kind=value.kind, native_id=asset.id, code=value.code))
        elif isinstance(value, ConnectorDefinition):
            db.add(ConnectorTemplate(workspace_id=workspace, code=value.code,
                                     definition=value.model_dump(mode="json")))
        elif isinstance(value, MarginPolicyTemplate):
            db.add(PolicyDraft(workspace_id=workspace, basis=value.basis,
                               include_expedite=value.include_expedite, redline=str(value.redline)))
