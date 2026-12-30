from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.core.crypto import CredentialCipher
from app.core.pagination import Filters, ListPage
from app.core.policy import (
    PermissionContext,
    WebContext,
    bearer,
    current_web_operation_condition,
    get_permission_context,
    require_fresh_web_authority,
    require_web_permission,
)
from app.infra.db import Database
from app.modules.ingestion import cde_catalog, schedule
from app.modules.ingestion import connectors_bitable as bitable
from app.modules.ingestion import datasources as sources
from app.modules.ingestion.loader_raw import (
    MAX_UPLOAD_BYTES,
    Archive,
    RawGrid,
    land_batch,
    land_scheduled_batch,
    parse_upload,
    preview_upload,
    target_table,
)
from app.modules.ingestion.models import Datasource, DatasourceSchedule, IngestionBatch
from app.modules.ingestion.schemas import (
    BatchView,
    CdeItem,
    DatasourceInput,
    DatasourceView,
    DbType,
    Role,
    ScheduleInput,
    ScheduleView,
    SyncInput,
    UploadPreview,
    UploadSheet,
)
from app.modules.system.models import utc_now
from app.modules.system.service import audit, lock_organization

PERMISSIONS = {
    "ingestion:read": "查看最小取数清单、数据源与落仓批次",
    "ingestion:upload": "上传 Excel 或 CSV 落仓",
    "ingestion:datasource:create": "配置只读数据源",
    "ingestion:datasource:sync": "同步只读数据源",
}
Read = Annotated[PermissionContext, Depends(require_web_permission("ingestion:read"))]
Upload = Annotated[PermissionContext, Depends(require_web_permission("ingestion:upload"))]
Configure = Annotated[
    PermissionContext, Depends(require_web_permission("ingestion:datasource:create"))
]
Sync = Annotated[PermissionContext, Depends(require_web_permission("ingestion:datasource:sync"))]
Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
router = APIRouter(prefix="/ingestion", tags=["数据源与落仓"])


@router.get("/cde-list")
def cde_list(context: Read, role: Role | None = None) -> list[CdeItem]:
    context.selected_workspace()
    return cde_catalog.cde_list(role)


@router.get("/cde-list/export")
def export_cde(
    context: Read, format: Literal["csv", "xlsx"] = "xlsx", role: Role | None = None
) -> Response:
    context.selected_workspace()
    payload, media_type = (
        (cde_catalog.export_csv(role), cde_catalog.CSV_MIME)
        if format == "csv"
        else (cde_catalog.export_xlsx(role), cde_catalog.XLSX_MIME)
    )
    return Response(
        payload,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="otc-cde-{role or "all"}.{format}"',
        },
    )


def _land(
    request: Request,
    db: Database,
    context: PermissionContext,
    batch: IngestionBatch,
    grids: list[RawGrid],
    doc_no_column: str | None,
    credentials: HTTPAuthorizationCredentials | None,
    permission: str,
    archive: Archive | None = None,
) -> BatchView:
    def authorize_write() -> None:
        current = require_web_permission(permission)(get_permission_context(request, db, credentials))
        if current.selected_workspace() != batch.workspace_id:
            raise HTTPException(403, "批次不属于当前工作空间")

    try:
        result = land_batch(
            db,
            context,
            request.app.state.storage_provider,
            batch,
            grids,
            doc_no_column,
            archive,
            authorize_write=authorize_write,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return BatchView.model_validate(result)


@router.post("/uploads", status_code=201)
def upload_file(
    request: Request,
    db: Database,
    context: Upload,
    credentials: Bearer,
    file: UploadFile,
    source_system: Annotated[str, Form(min_length=1, max_length=120)],
    target_table_name: Annotated[str, Form(alias="target_table", min_length=1, max_length=128)],
    doc_no_column: Annotated[str | None, Form(max_length=128)] = None,
    sheet_name: Annotated[str | None, Form(max_length=31)] = None,
) -> BatchView:
    workspace_id = context.selected_workspace()
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if (
        not source_system.strip() or "\x00" in source_system
        or not filename or len(filename) > 255 or "\x00" in filename
    ):
        raise HTTPException(422, "请填写来源系统并选择有效文件")
    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "上传文件不得超过 25 MB，请拆分后再上传")
    try:
        target = target_table(target_table_name.strip())
        grids = parse_upload(filename, content, sheet_name)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    archive = Archive(filename, content)
    batch = IngestionBatch(
        workspace_id=workspace_id,
        source_system=source_system.strip(),
        target_table=target,
        filename=filename,
        sheet_name=sheet_name,
    )
    return _land(
        request, db, context, batch, grids, doc_no_column, credentials, "ingestion:upload", archive,
    )


@router.post("/uploads/preview")
def sniff_upload(file: UploadFile, context: Upload) -> UploadPreview:
    context.selected_workspace()
    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "上传文件不得超过 25 MB，请拆分后再上传")
    try:
        sheets = preview_upload(file.filename or "", content)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return UploadPreview(sheets=[
        UploadSheet(sheet_name=name, columns=columns) for name, columns in sheets
    ])


@router.get("/batches")
def list_batches(
    db: Database, context: Read, response: Response, filters: Filters, page: ListPage,
    target_table: Annotated[str | None, Query(max_length=128)] = None,
    datasource_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
    row_count_order: Annotated[Literal["asc", "desc"] | None, Query()] = None,
) -> list[BatchView]:
    query = select(IngestionBatch).where(
        IngestionBatch.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, "ingestion:read"),
    )
    if target_table is not None:
        query = query.where(IngestionBatch.target_table == target_table)
    if datasource_id is not None:
        query = query.where(IngestionBatch.datasource_id == datasource_id)
    query = filters.apply(
        query, at=IngestionBatch.created_at, status=IngestionBatch.status,
        text=(IngestionBatch.filename, IngestionBatch.target_table, IngestionBatch.source_system),
    )
    order = (IngestionBatch.id.desc(),)
    if row_count_order == "asc":
        order = (IngestionBatch.row_count.asc(), *order)
    elif row_count_order == "desc":
        order = (IngestionBatch.row_count.desc(), *order)
    rows = page.scalars(db, query, response, *order)
    return [BatchView.model_validate(row) for row in rows]


@router.get("/batches/{batch_id}")
def batch_details(batch_id: int, db: Database, context: Read) -> BatchView:
    batch = db.scalar(
        select(IngestionBatch).where(
            IngestionBatch.workspace_id == context.selected_workspace(),
            IngestionBatch.id == batch_id,
        )
    )
    if batch is None:
        raise HTTPException(404, "落仓批次不存在")
    return BatchView.model_validate(batch)


def _source_admin(context: PermissionContext, db: Database) -> None:
    lock_organization(db, context.selected_workspace())
    require_fresh_web_authority(db, context, "ingestion:datasource:create")


@router.post("/datasources/test")
def test_source_connection(
    payload: DatasourceInput, request: Request, context: Configure,
) -> dict[str, bool]:
    try:
        sources.verify_candidate(
            request.app.state.settings, context.selected_workspace(), payload,
            local_fixture=context.is_fde_admin,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"reachable": True}


@router.post("/datasources", status_code=201)
def add_datasource(
    payload: DatasourceInput, request: Request, db: Database, context: Configure,
) -> DatasourceView:
    workspace_id = context.selected_workspace()
    cipher: CredentialCipher = request.app.state.credential_cipher
    _source_admin(context, db)
    datasource = Datasource(workspace_id=workspace_id)
    try:
        sources.configure_source(datasource, payload, cipher)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    db.add(datasource)
    db.flush()
    audit(
        db, context.user_id, workspace_id, "ingestion.datasource.create", datasource.id,
        after={"source_type": datasource.db_type},
    )
    db.commit()
    return DatasourceView.model_validate(datasource)


class DatasourceManagementView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    datasource_id: int = Field(validation_alias="id")
    name: str
    source_system: str
    db_type: DbType


def _source_full_view(context: PermissionContext) -> bool:
    if context.allows("ingestion:read") or context.allows("ingestion:datasource:sync"):
        return True
    if context.allows("ingestion:datasource:create"):
        return False
    raise HTTPException(403, "当前账号缺少操作权限")


@router.get("/datasources")
def list_datasources(
    db: Database, context: WebContext, response: Response,
    q: Annotated[str | None, Query(max_length=120)] = None, db_type: DbType | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[DatasourceView | DatasourceManagementView]:
    full_view = _source_full_view(context)
    query = select(Datasource).where(
        Datasource.workspace_id == context.selected_workspace(), Datasource.deleted_at.is_(None),
    )
    if q:
        query = query.where(or_(Datasource.name.icontains(q, autoescape=True),
                                Datasource.source_system.icontains(q, autoescape=True)))
    if db_type:
        query = query.where(Datasource.db_type == db_type)
    response.headers["X-Total-Count"] = str(db.scalar(
        select(func.count()).select_from(query.subquery()),
    ))
    page = query.order_by(Datasource.id).limit(limit).offset(offset)
    if full_view:
        return [DatasourceView.model_validate(row) for row in db.scalars(page)]
    rows = db.execute(page.with_only_columns(
        Datasource.id, Datasource.name, Datasource.source_system, Datasource.db_type,
    )).all()
    require_fresh_web_authority(db, context, "ingestion:datasource:create")
    response.headers["Cache-Control"] = "private, no-store"
    return [DatasourceManagementView.model_validate(row) for row in rows]


@router.get("/datasources/{datasource_id}")
def read_datasource(
    datasource_id: int, db: Database, context: WebContext, response: Response,
) -> DatasourceView | DatasourceManagementView:
    full_view = _source_full_view(context)
    source = sources.source_for(db, context.selected_workspace(), datasource_id)
    if full_view:
        return DatasourceView.model_validate(source)
    require_fresh_web_authority(db, context, "ingestion:datasource:create")
    response.headers["Cache-Control"] = "private, no-store"
    return DatasourceManagementView.model_validate(source)


@router.put("/datasources/{datasource_id}")
def edit_datasource(
    datasource_id: int, payload: DatasourceInput, request: Request, db: Database,
    context: Configure,
) -> DatasourceView:
    workspace = context.selected_workspace()
    _source_admin(context, db)
    source = sources.source_for(db, workspace, datasource_id, lock=True)
    before = {"source_type": source.db_type}
    try:
        sources.configure_source(source, payload, request.app.state.credential_cipher)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    plan = db.get(DatasourceSchedule, source.id, with_for_update=True)
    if plan is not None:
        config = request.app.state.credential_cipher.decrypt(plan.sync_encrypted)
        try:
            sources.validate_sync(
                sources.snapshot(source, request.app.state.credential_cipher),
                SyncInput.model_validate_json(config),
            )
        except ValueError:
            plan.enabled = False
            plan.next_run_at = None
        plan.version += 1
    audit(db, context.user_id, workspace, "ingestion.datasource.update", source.id,
          before=before, after={"source_type": source.db_type})
    db.commit()
    return DatasourceView.model_validate(source)


@router.delete("/datasources/{datasource_id}", status_code=204)
def delete_datasource(datasource_id: int, db: Database, context: Configure) -> Response:
    workspace = context.selected_workspace()
    _source_admin(context, db)
    source = sources.source_for(db, workspace, datasource_id, lock=True)
    source.deleted_at = utc_now()
    source.version += 1
    plan = db.get(DatasourceSchedule, source.id, with_for_update=True)
    if plan is not None:
        plan.enabled = False
        plan.next_run_at = None
        plan.version += 1
    audit(db, context.user_id, workspace, "ingestion.datasource.delete", source.id,
          before={"enabled": True}, after={"enabled": False})
    db.commit()
    return Response(status_code=204)


def _sync_source(
    request: Request, db: Database, context: PermissionContext, datasource_id: int,
    payload: SyncInput | None, credentials: HTTPAuthorizationCredentials | None,
    *, previous: IngestionBatch | None = None,
) -> BatchView:
    workspace = context.selected_workspace()
    cipher: CredentialCipher = request.app.state.credential_cipher
    settings: Settings = request.app.state.settings
    source = sources.snapshot(sources.source_for(db, workspace, datasource_id), cipher)
    previous_id = previous.id if previous else None
    through = None
    empty = False
    publish_cursor = previous is None
    if previous is not None:
        if previous.sync_encrypted is None:
            raise HTTPException(409, "该批次未保存可重跑的同步配置")
        instructions = sources.SyncInstructions.model_validate_json(
            cipher.decrypt(previous.sync_encrypted),
        )
        if instructions.version != source.version:
            raise HTTPException(409, "数据源配置已更新，请从当前配置发起同步")
        payload = instructions.sync
        start, through = instructions.start, instructions.end
        empty = previous.status == "completed" and previous.row_count == 0
        publish_cursor = previous.status == "failed" and start == sources.cursor_for(source, payload)
    else:
        assert payload is not None
        start = sources.cursor_for(source, payload)
    # 读取外部系统前先结束查询事务，写入时重新验证权限、源配置及游标。
    db.rollback()
    try:
        grid, advance = sources.read_source(
            settings, source, payload, start, local_fixture=context.is_fde_admin,
            end=through, empty=empty, app=request.app,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    target_cursor = advance if publish_cursor else None

    def authorize_write(*, publish: bool = False) -> None:
        lock_organization(db, workspace)
        current = require_web_permission("ingestion:datasource:sync")(
            get_permission_context(request, db, credentials),
        )
        require_fresh_web_authority(db, current, "ingestion:datasource:sync")
        if current.selected_workspace() != workspace:
            raise HTTPException(403, "批次不属于当前工作空间")
        sources.check_source_write(db, source, payload, start, target_cursor, publish=publish)

    authorize_write()
    batch = sources.make_batch(source, payload, start, cipher, retry_of=previous_id, end=advance)
    db.add(batch)
    db.flush()
    batch_id = batch.id
    db.commit()
    try:
        authorize_write()
        land_scheduled_batch(
            db, context, batch, grid, sources.document_column(source, payload, grid),
            lambda: authorize_write(publish=True), writer=bitable.land if source.options else None,
        )
        db.commit()
    except (ValueError, SQLAlchemyError, OSError, HTTPException) as error:
        db.rollback()
        revoked = isinstance(error, HTTPException) and error.status_code in (401, 403, 404)
        if _record_sync_failure(db, context, batch_id, revoked=revoked):
            return BatchView.model_validate(batch)
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(503, "落仓未完成，请查看批次台账后重试") from None
    return BatchView.model_validate(batch)


def _record_sync_failure(
    db: Database, context: PermissionContext, batch_id: int, *, revoked: bool,
) -> bool:
    workspace = context.selected_workspace()
    try:
        batch = db.scalar(select(IngestionBatch).where(
            IngestionBatch.id == batch_id, IngestionBatch.workspace_id == workspace,
        ).with_for_update().execution_options(populate_existing=True))
        if batch is None or batch.status != "processing":
            return batch is not None and batch.status == "completed"
        if revoked:
            db.delete(batch)
        else:
            batch.status = "failed"
            audit(db, context.user_id, workspace, "ingestion.batch.failed", batch_id,
                  before={"status": "processing"}, after={"status": "failed", "batch_id": batch_id})
        db.commit()
    except SQLAlchemyError:
        db.rollback()
    return False


@router.post("/datasources/{datasource_id}/sync", status_code=201)
def sync_datasource(
    datasource_id: int, payload: SyncInput, request: Request, db: Database, context: Sync,
    credentials: Bearer,
) -> BatchView:
    return _sync_source(request, db, context, datasource_id, payload, credentials)


@router.post("/batches/{batch_id}/rerun", status_code=201)
def rerun_batch(
    batch_id: int, request: Request, db: Database, context: Sync, credentials: Bearer,
) -> BatchView:
    batch = db.scalar(select(IngestionBatch).where(
        IngestionBatch.workspace_id == context.selected_workspace(), IngestionBatch.id == batch_id,
    ))
    if batch is None:
        raise HTTPException(404, "落仓批次不存在")
    if batch.datasource_id is None:
        raise HTTPException(409, "只有只读数据源同步批次支持重跑")
    return _sync_source(request, db, context, batch.datasource_id, None, credentials, previous=batch)


@router.get("/datasources/{datasource_id}/schedule")
def read_schedule(
    datasource_id: int, request: Request, response: Response, db: Database, context: WebContext,
) -> ScheduleView:
    response.headers["Cache-Control"] = "private, no-store"
    return schedule.get(db, context, request.app.state.credential_cipher, datasource_id)


@router.put("/datasources/{datasource_id}/schedule")
def configure_schedule(
    datasource_id: int, payload: ScheduleInput, request: Request, response: Response,
    db: Database, context: WebContext,
) -> ScheduleView:
    response.headers["Cache-Control"] = "private, no-store"
    return schedule.configure(db, context, request.app.state.credential_cipher, datasource_id, payload)
