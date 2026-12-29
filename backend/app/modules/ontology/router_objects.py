from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr
from sqlalchemy import case, literal, select
from sqlalchemy.orm import Session

from app.core.pagination import Filters, ListPage
from app.core.policy import PermissionContext, require_fde_admin, require_web_permission
from app.infra.db import Database
from app.modules.ontology.object_access import (
    FORM_SUBMIT,
    OBJECT_READ,
    current_permission,
    fresh_write,
    object_scope,
)
from app.modules.ontology.object_models import BusinessObject, FormEntry, ObjectVersion
from app.modules.ontology.object_service import (
    CreateObject,
    EditObject,
    ScopedDefinition,
    available_codes,
    builtin_objects,
    capable,
    get_object,
    object_definitions,
    object_versions,
    object_view,
    read_definition,
    write_definition,
)
from app.modules.system.models import DataScope
from app.modules.system.schemas import Id
from app.modules.system.service import audit
from app.web_authority import Bearer, current_web_authority
from ontology_core.objects import ObjectCode
from ontology_core.registry import Capability

Read = Annotated[PermissionContext, Depends(require_web_permission(OBJECT_READ))]
Submit = Annotated[PermissionContext, Depends(require_web_permission(FORM_SUBMIT))]
Fde = Annotated[PermissionContext, Depends(require_fde_admin)]
_object_routes = APIRouter(prefix="/ontology/objects", tags=["业务对象"])
_form_routes = APIRouter(prefix="/ontology/forms", tags=["单对象表单"])


class ExpectedVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Id


class EntryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_version: Id
    values: dict[ObjectCode, StrictStr | StrictInt | None] = Field(max_length=100)


def _current_version(current: tuple[BusinessObject, ObjectVersion], expected: int) -> None:
    if current[0].version != expected:
        raise HTTPException(409, "业务对象或表单已更新，请刷新后重试")


@_object_routes.get("/graph")
def object_graph(db: Database, context: Read, response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    objects = db.execute(object_definitions(context).where(BusinessObject.active).order_by(BusinessObject.id)).all()
    builtin = builtin_objects() if context.data_scope == DataScope.ALL else []
    visible = {row[0].code for row in objects} | {str(item["code"]) for item in builtin}
    return {
        "capabilities": list(Capability),
        "objects": [*builtin, *(object_view(obj, version, visible) for obj, version in objects)],
    }


@_object_routes.get("")
def list_objects(
    db: Database, context: Read, response: Response, filters: Filters, page: ListPage,
) -> list[dict[str, object]]:
    response.headers["Cache-Control"] = "no-store"
    query = filters.apply(
        object_definitions(context), at=BusinessObject.created_at,
        status=case((BusinessObject.active, "active"), else_="inactive"),
        actor=ObjectVersion.actor_id, text=(BusinessObject.code, BusinessObject.name),
    )
    rows = page.rows(db, query, response, BusinessObject.id.desc(), default_limit=20)
    visible = available_codes(db, context)
    return [object_view(obj, version, visible) for obj, version in rows]


@_object_routes.get("/{object_id}")
@_form_routes.get("/{object_id}")
def object_detail(
    object_id: Id, db: Database, context: Read, response: Response, request: Request,
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    obj, version = get_object(db, context, object_id)
    if "/forms/" in request.url.path:
        _require_form(obj, version)
    return object_view(obj, version, available_codes(db, context, active=not context.is_fde_admin))


@_object_routes.post("", status_code=201)
def create_object(
    form: CreateObject, request: Request, db: Database, context: Fde, credentials: Bearer,
) -> dict[str, object]:
    authorize = partial(current_web_authority, request, db, context, credentials)
    current = fresh_write(db, context, OBJECT_READ, authorize)
    definition = ScopedDefinition.model_validate(form.model_dump(exclude={"code"}))
    obj, version = write_definition(db, current, form.code, definition)
    view = object_view(obj, version, available_codes(db, current, active=False))
    current_permission(authorize, OBJECT_READ)
    db.commit()
    return view


@_object_routes.put("/{object_id}")
@_object_routes.delete("/{object_id}")
def change_object(
    object_id: Id, form: EditObject | ExpectedVersion, request: Request, db: Database, context: Fde,
    credentials: Bearer,
) -> dict[str, object]:
    if (request.method == "PUT") != isinstance(form, EditObject):
        raise HTTPException(422, "编辑时请提供完整对象配置，停用时请提供当前版本")
    authorize = partial(current_web_authority, request, db, context, credentials)
    current = fresh_write(db, context, OBJECT_READ, authorize)
    old = get_object(db, current, object_id)
    _current_version(old, form.version)
    definition = (
        ScopedDefinition.model_validate(form.model_dump(exclude={"version"})) if isinstance(form, EditObject)
        else ScopedDefinition.model_validate(old[1].definition).model_copy(update={"active": False})
    )
    obj, version = write_definition(db, current, old[0].code, definition, old)
    view = object_view(obj, version, available_codes(db, current, active=False))
    current_permission(authorize, OBJECT_READ)
    db.commit()
    return view


@_object_routes.get("/{object_id}/versions")
def list_versions(
    object_id: Id, db: Database, context: Read, response: Response, filters: Filters, page: ListPage,
    version_id: Id | None = None,
) -> list[dict[str, object]]:
    response.headers["Cache-Control"] = "no-store"
    get_object(db, context, object_id)
    query = object_versions(context).where(BusinessObject.id == object_id)
    if version_id is not None:
        query = query.where(ObjectVersion.id == version_id)
    query = filters.apply(
        query, at=ObjectVersion.created_at,
        status=case((ObjectVersion.definition["active"].as_boolean(), "active"), else_="inactive"),
        actor=ObjectVersion.actor_id, text=(ObjectVersion.definition["name"].as_string(),),
    )
    visible = available_codes(db, context, active=False)
    return [{
        "id": version.id, "version": version.version, "actor_id": version.actor_id,
        "created_at": version.created_at, "definition": read_definition(version, visible),
    } for _, version in page.rows(db, query, response, ObjectVersion.version.desc(), default_limit=20)]


def _require_form(obj: BusinessObject, version: ObjectVersion) -> ScopedDefinition:
    definition = ScopedDefinition.model_validate(version.definition)
    if not definition.form_fields or not capable(obj, definition, Capability.Supplementable):
        raise HTTPException(404, "该对象没有可填写的补录表单")
    return definition


def _entry_view(row: FormEntry) -> dict[str, object]:
    return {"id": row.id, "object_id": row.object_id, "object_version": row.object_version,
            "values": row.values, "actor_id": row.actor_id, "created_at": row.created_at}


@_form_routes.get("")
def list_forms(
    db: Database, context: Read, response: Response, filters: Filters, page: ListPage,
) -> list[dict[str, object]]:
    response.headers["Cache-Control"] = "no-store"
    configured = ObjectVersion.definition["form_fields"].as_string()
    query = filters.apply(
        object_definitions(context).where(configured.is_not(None), configured != "[]"),
        at=ObjectVersion.created_at, status=case((BusinessObject.active, "active"), else_="inactive"),
        actor=ObjectVersion.actor_id, text=(BusinessObject.name, BusinessObject.code),
    )
    visible = available_codes(db, context)
    return [object_view(obj, version, visible) for obj, version in page.rows(
        db, query, response, BusinessObject.id.desc(), default_limit=20,
    )]


def _entries(db: Session, context: PermissionContext, object_id: int):
    get_object(db, context, object_id)
    return select(FormEntry).join(BusinessObject, BusinessObject.id == FormEntry.object_id).where(
        FormEntry.object_id == object_id, object_scope(context),
    )


@_form_routes.get("/{object_id}/entries")
def list_entries(
    object_id: Id, db: Database, context: Read, response: Response, filters: Filters, page: ListPage,
) -> list[dict[str, object]]:
    response.headers["Cache-Control"] = "no-store"
    query = filters.apply(
        _entries(db, context, object_id), at=FormEntry.created_at, status=literal("recorded"),
        actor=FormEntry.actor_id, text=(BusinessObject.name,),
    )
    return [_entry_view(row) for row in page.scalars(db, query, response, FormEntry.id.desc(), default_limit=20)]


@_form_routes.get("/{object_id}/entries/{entry_id}")
def entry_detail(object_id: Id, entry_id: Id, db: Database, context: Read, response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    row = db.scalar(_entries(db, context, object_id).where(FormEntry.id == entry_id))
    if row is None:
        raise HTTPException(404, "当前数据范围内找不到该补录记录")
    schema = db.scalar(select(ObjectVersion).where(
        ObjectVersion.object_id == row.object_id, ObjectVersion.version == row.object_version,
    ))
    if schema is None:
        raise HTTPException(503, "暂时无法读取补录原始表单版本")
    definition = ScopedDefinition.model_validate(schema.definition)
    return {**_entry_view(row), "field_labels": {field.code: field.name for field in definition.fields}}


@_form_routes.post("/{object_id}/entries", status_code=201)
def submit_entry(
    object_id: Id, form: EntryInput, request: Request, db: Database, context: Read, _submit: Submit,
    credentials: Bearer,
) -> dict[str, object]:
    authorize = partial(current_web_authority, request, db, context, credentials)
    fresh_write(db, context, FORM_SUBMIT, authorize)
    current = current_permission(authorize, OBJECT_READ)
    obj, version = get_object(db, current, object_id)
    _current_version((obj, version), form.object_version)
    if not obj.active:
        raise HTTPException(409, "业务对象已停用")
    try:
        values = _require_form(obj, version).validate_form(form.values)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    assert current.user_id is not None
    row = FormEntry(object_id=obj.id, object_version=version.version, values=values, actor_id=current.user_id)
    db.add(row)
    db.flush()
    audit(db, current.user_id, current.selected_workspace(), "ontology.form.submit", row.id,
          after={"object_id": obj.id, "object_version": row.object_version})
    final = current_permission(authorize, FORM_SUBMIT)
    get_object(db, current_permission(lambda: final, OBJECT_READ), object_id)
    db.commit()
    return _entry_view(row)


router = APIRouter()
router.include_router(_object_routes)
router.include_router(_form_routes)
