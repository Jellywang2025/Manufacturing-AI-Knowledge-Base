from collections.abc import Sequence
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from app.core.policy import PermissionContext, bearer, require_web_permission
from app.infra.db import Database
from app.modules.ontology.mapping_models import (
    MappingVersion,
)
from app.modules.ontology.mapping_schemas import (
    Draft,
    SourceRef,
    Template,
    Validation,
    WarehouseSource,
)
from app.modules.ontology.mapping_service import (
    ACTIVATE,
    READ,
    activate_mapping,
    mapping_warehouse,
    require_mapping_workspace,
)
from app.modules.ontology.mapping_templates import TEMPLATE
from app.modules.ontology.mapping_validation import validate_mapping
from app.modules.system.models import as_utc

ReadPermission = Annotated[PermissionContext, Depends(require_web_permission(READ))]
Activate = Annotated[PermissionContext, Depends(require_web_permission(ACTIVATE))]
router = APIRouter(prefix="/ontology/mappings", tags=["对象与表映射"])


class VersionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_by: int
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def timestamp_utc(cls, value: datetime) -> datetime:
        return as_utc(value)


class VersionView(VersionSummary):
    draft: dict[str, object] = Field(validation_alias="public_draft")
    yaml: str


def require_mapping_read(context: ReadPermission) -> PermissionContext:
    return require_mapping_workspace(context)


Read = Annotated[PermissionContext, Depends(require_mapping_read)]


@router.get("/templates")
def templates(_context: Read) -> Template:
    return TEMPLATE


@router.get("/sources")
def sources(request: Request, db: Database, context: Read) -> list[WarehouseSource]:
    with mapping_warehouse(request, db, context) as warehouse:
        return [table.public_source(name) for name, table in warehouse.tables.items()]


@router.get("/sources/columns")
def source_columns(
    source: Annotated[SourceRef, Query()],
    request: Request,
    response: Response,
    db: Database,
    context: Read,
) -> list[str]:
    with mapping_warehouse(request, db, context) as warehouse:
        try:
            available = warehouse.columns(source)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        response.headers["Cache-Control"] = "no-store"
        return [
            column for column in warehouse.tables[source.table_name].columns if column in available
        ]


@router.post("/validate")
def validate(
    draft: Draft,
    request: Request,
    db: Database,
    context: Read,
    allocation_page: Annotated[int, Query(ge=1, le=100_000_000)] = 1,
) -> Validation:
    with mapping_warehouse(request, db, context) as warehouse:
        return validate_mapping(warehouse, draft, allocation_page)


@router.get("/versions", response_model=list[VersionSummary])
def list_versions(db: Database, context: Read) -> Sequence[MappingVersion]:
    return db.scalars(
        select(MappingVersion)
        .where(MappingVersion.workspace_id == context.selected_workspace())
        .order_by(MappingVersion.id.desc())
    ).all()


@router.get("/versions/{version_id}", response_model=VersionView)
def read_version(version_id: int, db: Database, context: Read) -> MappingVersion:
    result = db.scalar(
        select(MappingVersion).where(
            MappingVersion.workspace_id == context.selected_workspace(),
            MappingVersion.id == version_id,
        )
    )
    if result is None:
        raise HTTPException(404, "映射记录不存在")
    return result


@router.post("/versions", response_model=VersionView, status_code=201)
def activate(
    draft: Draft, request: Request, db: Database, context: Read, _write: Activate,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> MappingVersion:
    version = activate_mapping(draft, request, db, context, credentials)
    db.commit()
    return version
