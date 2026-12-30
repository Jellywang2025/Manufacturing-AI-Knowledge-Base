from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import Select, and_, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, active_department_condition, active_user_condition
from app.modules.ontology.object_access import OBJECT_READ, object_scope
from app.modules.ontology.object_models import BusinessObject, ObjectVersion
from app.modules.system.models import DataScope, User
from app.modules.system.schemas import Id
from app.modules.system.service import audit
from margin_domain_pack import COST, COST_CODE, MARGIN_PACK
from ontology_core.objects import ObjectCode, ObjectDefinition
from ontology_core.registry import Capability, CapabilityRegistry
from otc_domain_pack.mapping_templates import OBJECTS, OTC_OBJECT_RELATIONS, OTC_PACK

BUILTIN_CODES = frozenset(OBJECTS) | {COST_CODE}


class ScopedDefinition(ObjectDefinition):
    owner_user_id: Id | None = None
    department_id: Id | None = None
    active: bool = True


class CreateObject(ScopedDefinition):
    code: ObjectCode


class EditObject(ScopedDefinition):
    version: int = Field(ge=1, le=2_147_483_647)


def object_versions(context: PermissionContext, permission: str = OBJECT_READ) -> Select[tuple[BusinessObject, ObjectVersion]]:
    return select(BusinessObject, ObjectVersion).join(ObjectVersion).where(object_scope(context, permission))


def object_definitions(context: PermissionContext, permission: str = OBJECT_READ) -> Select[tuple[BusinessObject, ObjectVersion]]:
    return object_versions(context, permission).where(BusinessObject.version == ObjectVersion.version)


def get_object(db: Session, context: PermissionContext, object_id: int) -> tuple[BusinessObject, ObjectVersion]:
    row = db.execute(object_definitions(context).where(BusinessObject.id == object_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "当前数据范围内找不到该业务对象")
    return row[0], row[1]


def available_codes(db: Session, context: PermissionContext, *, active: bool = True) -> set[str]:
    query = select(BusinessObject.code).where(object_scope(context))
    if active:
        query = query.where(BusinessObject.active)
    return set(db.scalars(query)) | (BUILTIN_CODES if context.data_scope == DataScope.ALL else set())


def read_definition(version: ObjectVersion, visible_codes: set[str]) -> ScopedDefinition:
    definition = ScopedDefinition.model_validate(version.definition)
    relations = tuple(relation for relation in definition.relations if relation.target in visible_codes)
    return definition.model_copy(update={"relations": relations})


def capable(object_: BusinessObject, definition: ScopedDefinition, capability: Capability) -> bool:
    registry = CapabilityRegistry()
    definition.register(registry, "custom", str(object_.version), object_.code)
    return capability in registry.for_object("custom", str(object_.version), object_.code)


def object_view(
    object_: BusinessObject, version: ObjectVersion, visible_codes: set[str],
) -> dict[str, object]:
    return {
        **read_definition(version, visible_codes).model_dump(mode="json"), "id": object_.id,
        "code": object_.code, "version": object_.version, "built_in": False,
    }


def builtin_objects() -> list[dict[str, object]]:
    registry = CapabilityRegistry()
    registry.register(OTC_PACK)
    registry.register(MARGIN_PACK)
    return [{
        "code": item.code, "name": item.name, "fields": [field.model_dump() for field in item.fields],
        "capabilities": sorted(registry.for_object(OTC_PACK.code, OTC_PACK.version, item.code)),
        "built_in": True, "active": True, "form_fields": [],
        "relations": [relation.model_dump() for relation in OTC_OBJECT_RELATIONS.get(item.code, ())],
    } for item in OTC_PACK.template.objects] + [{
        **COST.model_dump(mode="json"), "code": COST_CODE, "built_in": True, "active": True,
        "capabilities": sorted(registry.for_object(MARGIN_PACK.code, MARGIN_PACK.version, COST_CODE)),
    }]


def write_definition(
    db: Session, context: PermissionContext, code: str, definition: ScopedDefinition,
    current: tuple[BusinessObject, ObjectVersion] | None = None,
) -> tuple[BusinessObject, ObjectVersion]:
    if not context.is_fde_admin or context.user_id is None:
        raise HTTPException(403, "对象配置由 FDE 管理")
    workspace_id = context.selected_workspace()
    if current is None and (
        code.startswith("raw_") or code in BUILTIN_CODES or db.scalar(select(BusinessObject.id).where(
            BusinessObject.workspace_id == workspace_id, BusinessObject.code == code,
        )) is not None
    ):
        raise HTTPException(409, "该对象编号已使用或为系统保留编号")
    existing_targets = available_codes(db, context)
    existing_targets.discard(code)
    if definition.active:
        existing_targets.add(code)
    # 停用目标只豁免原样保留的关系，新关系仍须指向启用对象。
    prior = ScopedDefinition.model_validate(current[1].definition).relations if current is not None else ()
    if any(relation.target not in existing_targets and relation not in prior for relation in definition.relations):
        raise HTTPException(422, "关联对象须属于当前工作空间并处于启用状态")
    if definition.department_id is not None and not db.scalar(
        select(active_department_condition(workspace_id, definition.department_id)),
    ):
        raise HTTPException(422, "请选择本企业的有效部门")
    if definition.owner_user_id is not None and not db.scalar(select(select(User.id).where(and_(
        User.id == definition.owner_user_id, User.workspace_id == workspace_id, active_user_condition(),
    )).exists())):
        raise HTTPException(422, "请选择本企业的有效负责人")
    if current is None:
        before = None
        object_ = BusinessObject(workspace_id=workspace_id, code=code, version=1)
        db.add(object_)
    else:
        object_ = current[0]
        before = {"version": object_.version, "active": object_.active}
        object_.version += 1
    object_.name = definition.name
    object_.active = definition.active
    object_.owner_user_id = definition.owner_user_id
    object_.department_id = definition.department_id
    db.flush()
    version = ObjectVersion(
        object_id=object_.id, version=object_.version, definition=definition.model_dump(mode="json"),
        actor_id=context.user_id,
    )
    db.add(version)
    db.flush()
    audit(db, context.user_id, workspace_id, "ontology.object.configure", object_.id, before=before,
          after={"version": version.version, "active": object_.active})
    return object_, version
