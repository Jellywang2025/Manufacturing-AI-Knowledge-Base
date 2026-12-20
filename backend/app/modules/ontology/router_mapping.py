from datetime import datetime
from pathlib import PurePath
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from minio.error import MinioException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import String, cast, literal, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from urllib3.exceptions import HTTPError

from app.core.pagination import Filters, ListPage
from app.core.policy import (
    PermissionContext,
    bearer,
    current_web_operation_condition,
    get_permission_context,
    get_web_context,
    require_web_permission,
)
from app.infra.db import Database, db_session
from app.infra.minio_client import StorageProvider
from app.modules.ingestion.models import IngestionBatch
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
from app.web_authority import Bearer, current_web_authority

require_read = require_web_permission(READ)
ReadPermission = Annotated[PermissionContext, Depends(require_read)]
Activate = Annotated[PermissionContext, Depends(require_web_permission(ACTIVATE))]
router = APIRouter(prefix="/ontology/mappings", tags=["对象与表映射"])
RAW_ARCHIVE = "raw-uploads"
UNVERIFIED_HEADER = "无法核实该批次的原始表头，请检查落仓归档"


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


def batch_archive_key(batch: IngestionBatch) -> str:
    stored = batch.storage_key or ""
    prefix = f"{RAW_ARCHIVE}/{batch.workspace_id}/"
    if not stored.startswith(prefix):
        raise HTTPException(422, UNVERIFIED_HEADER)
    relative = stored.removeprefix(prefix)
    pieces = relative.split("/")
    extension = PurePath(batch.filename or "").suffix.lower()
    if pieces[0] == str(batch.id) and pieces[-1] == f"original{extension}":
        if len(pieces) == 2:
            return relative
        if len(pieces) == 3 and batch.fde_request_key:
            attempt = pieces[1]
            if len(attempt) == 32 and all(char in "0123456789abcdef" for char in attempt):
                return relative
    raise HTTPException(422, UNVERIFIED_HEADER)


def column_snapshot(
    source: SourceRef,
    request: Request,
    db: Session,
    credentials: HTTPAuthorizationCredentials | None,
    initial: PermissionContext | None = None,
) -> tuple[PermissionContext, list[str], str | None]:
    if initial is None:
        current = get_web_context(get_permission_context(request, db, credentials))
    else:
        current = current_web_authority(request, db, initial, credentials)
    context = require_mapping_read(require_read(current))
    with mapping_warehouse(request, db, context) as warehouse:
        try:
            available = warehouse.columns(source)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        table = warehouse.tables[source.table_name]
        archive = batch_archive_key(table.batches[source.batch_id]) if source.batch_id is not None else None
        return context, [column for column in table.columns if column in available], archive


@router.get("/sources/columns")
async def source_columns(
    source: Annotated[SourceRef, Query()],
    request: Request,
    response: Response,
    credentials: Bearer,
) -> list[str]:
    async with db_session(request) as db:
        context, columns, archive = await run_in_threadpool(
            column_snapshot, source, request, db, credentials,
        )
    if archive is not None:
        # 归档只用于确认存在。对象 I/O 前释放数据库会话及 SQLite 请求锁。
        storage: StorageProvider = request.app.state.storage_provider
        try:
            exists = await run_in_threadpool(
                storage.exists, RAW_ARCHIVE, context.selected_workspace(), archive,
            )
        except (OSError, MinioException, HTTPError, ValueError):
            exists = False
        async with db_session(request) as db:
            _, columns, current_archive = await run_in_threadpool(
                column_snapshot, source, request, db, credentials, context,
            )
        if not exists or current_archive != archive:
            raise HTTPException(422, UNVERIFIED_HEADER)
    response.headers["Cache-Control"] = "no-store"
    return columns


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
def list_versions(
    db: Database, context: Read, response: Response, filters: Filters, page: ListPage,
) -> list[VersionSummary]:
    query = filters.apply(
        select(MappingVersion.id, MappingVersion.created_by, MappingVersion.created_at).where(
            MappingVersion.workspace_id == context.selected_workspace(),
            current_web_operation_condition(context, READ, all_company=True),
        ),
        at=MappingVersion.created_at, status=literal("published"), actor=MappingVersion.created_by,
        text=(MappingVersion.yaml, cast(MappingVersion.id, String)),
    )
    return [
        VersionSummary(id=version_id, created_by=actor_id, created_at=created_at)
        for version_id, actor_id, created_at in page.rows(db, query, response, MappingVersion.id.desc())
    ]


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
