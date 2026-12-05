from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated

from duckdb import Error as DuckDBError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from app.core.policy import PermissionContext, require_web_permission
from app.infra.db import Database
from app.modules.ontology.mapping_models import (
    CONTRACT_HISTORY,
    ContractVersionHistory,
    MappingVersion,
)
from app.modules.ontology.mapping_schemas import (
    Draft,
    SourceRef,
    Template,
    Validation,
    WarehouseSource,
)
from app.modules.ontology.mapping_sources import Warehouse, open_warehouse
from app.modules.ontology.mapping_templates import TEMPLATE
from app.modules.ontology.mapping_validation import validate_mapping
from app.modules.ontology.ruling_sources import active_mapping
from app.modules.system.models import DataScope, Workspace, as_utc
from app.modules.system.service import audit

READ = "ontology:mapping:read"
ACTIVATE = "ontology:mapping:activate"
PERMISSIONS = {
    READ: "查看对象与表映射及校验落仓数据",
    ACTIVATE: "保存并生效对象与表映射",
}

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


def require_mapping_workspace(context: ReadPermission) -> PermissionContext:
    # 配置包含全厂数据结构，校验会读取原始台账。原始层没有部门归属，限全公司数据权限。
    if context.data_scope != DataScope.ALL:
        raise HTTPException(403, "对象与表映射需要全公司数据权限")
    context.selected_workspace()
    return context


Read = Annotated[PermissionContext, Depends(require_mapping_workspace)]


@contextmanager
def _warehouse(request: Request, db: Database, context: Read) -> Iterator[Warehouse]:
    try:
        with open_warehouse(
            db,
            request.app.state.duckdb_manager,
            request.app.state.storage_provider,
            context.selected_workspace(),
        ) as warehouse:
            yield warehouse
    except (DuckDBError, OSError, ValueError):
        raise HTTPException(503, "暂时无法读取工作空间的落仓数据，请稍后重试") from None


@router.get("/templates")
def templates(_context: Read) -> Template:
    return TEMPLATE


@router.get("/sources")
def sources(request: Request, db: Database, context: Read) -> list[WarehouseSource]:
    with _warehouse(request, db, context) as warehouse:
        return [table.public_source(name) for name, table in warehouse.tables.items()]


@router.get("/sources/columns")
def source_columns(
    source: Annotated[SourceRef, Query()],
    request: Request,
    response: Response,
    db: Database,
    context: Read,
) -> list[str]:
    with _warehouse(request, db, context) as warehouse:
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
    with _warehouse(request, db, context) as warehouse:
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


def contract_handoff(
    warehouse: Warehouse, previous: MappingVersion | None
) -> ContractVersionHistory:
    if previous is None:
        return ContractVersionHistory()
    draft = Draft.model_validate(previous.public_draft)
    sources = {
        binding.source.table_name
        for binding in draft.bindings
        if binding.object == "contracts" and binding.kind == "main"
    }
    batch_ids = {
        batch_id
        for table_name in sources
        if (table := warehouse.tables.get(table_name)) is not None
        for batch_id in table.batches
    }
    return ContractVersionHistory(
        previous_version_id=previous.id, completed_batch_ids=sorted(batch_ids)
    )


@router.post("/versions", response_model=VersionView, status_code=201)
def activate(
    draft: Draft, request: Request, db: Database, context: Read, _write: Activate
) -> MappingVersion:
    workspace_id = context.selected_workspace()
    assert context.user_id is not None
    # 同一空间串行生效，最新记录按递增 ID 确定。历史只有查询入口。
    db.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    previous = active_mapping(db, workspace_id)
    with _warehouse(request, db, context) as warehouse:
        checked = validate_mapping(warehouse, draft)
        history = contract_handoff(warehouse, previous)
    if not checked.valid:
        raise HTTPException(422, f"映射校验未通过。{checked.issues[0].message}")
    stored_draft = draft.model_dump(mode="json", exclude_unset=True)
    stored_draft[CONTRACT_HISTORY] = history.model_dump(mode="json")
    version = MappingVersion(
        workspace_id=workspace_id,
        created_by=context.user_id,
        draft=stored_draft,
        yaml=checked.yaml,
    )
    db.add(version)
    db.flush()
    audit(db, context.user_id, workspace_id, "ontology.mapping.activate", version.id)
    db.commit()
    return version
