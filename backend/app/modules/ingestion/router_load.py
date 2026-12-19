from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select

from app.core.config import Settings
from app.core.crypto import CredentialCipher, mask_secret
from app.core.policy import (
    PermissionContext,
    WebContext,
    bearer,
    get_permission_context,
    require_current_web_session,
    require_web_permission,
)
from app.infra.db import Database
from app.modules.ingestion import cde_catalog, schedule
from app.modules.ingestion.connectors_db import connection_url, fetch_rows
from app.modules.ingestion.loader_raw import (
    MAX_UPLOAD_BYTES,
    Archive,
    RawGrid,
    land_batch,
    parse_upload,
    target_table,
)
from app.modules.ingestion.models import Datasource, IngestionBatch
from app.modules.ingestion.schemas import (
    BatchView,
    CdeItem,
    DatasourceInput,
    DatasourceView,
    Role,
    ScheduleInput,
    ScheduleView,
    SyncInput,
)
from app.modules.system.models import User
from app.modules.system.service import audit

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


@router.get("/batches")
def list_batches(db: Database, context: Read) -> list[BatchView]:
    rows = db.scalars(
        select(IngestionBatch)
        .where(
            IngestionBatch.workspace_id == context.selected_workspace(),
        )
        .order_by(IngestionBatch.id.desc())
    )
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


@router.post("/datasources", status_code=201)
def add_datasource(
    payload: DatasourceInput, request: Request, db: Database, context: Configure,
    credentials: Bearer,
) -> DatasourceView:
    workspace_id = context.selected_workspace()
    cipher: CredentialCipher = request.app.state.credential_cipher
    try:
        uri, password = connection_url(
            payload.db_type,
            payload.connection_uri.get_secret_value(),
            payload.password.get_secret_value() if payload.password else "",
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if password and (
        any(char in password for char in "\r\n")
        or any(password in label for label in (payload.name, payload.source_system))
    ):
        raise HTTPException(422, "请在只读密码输入框中单独填写有效凭据")
    actor = (
        db.get(User, context.user_id, populate_existing=True, with_for_update={"read": True})
        if context.user_id is not None else None
    )
    require_current_web_session(context, actor)
    current = require_web_permission("ingestion:datasource:create")(
        get_permission_context(request, db, credentials)
    )
    if current.selected_workspace() != workspace_id:
        raise HTTPException(403, "无权配置当前工作空间的数据源")
    datasource = Datasource(
        workspace_id=workspace_id,
        name=payload.name,
        source_system=payload.source_system,
        db_type=payload.db_type,
        connection_encrypted=cipher.encrypt(uri.render_as_string(hide_password=False)),
        password_encrypted=cipher.encrypt(password) if password else None,
        password_masked=mask_secret(password),
    )
    db.add(datasource)
    db.flush()
    audit(
        db, context.user_id, workspace_id, "ingestion.datasource.create", datasource.id,
        after={"source_type": datasource.db_type},
    )
    db.commit()
    return DatasourceView.model_validate(datasource)


@router.get("/datasources")
def list_datasources(db: Database, context: WebContext) -> list[DatasourceView]:
    if not (context.allows("ingestion:read") or context.allows("ingestion:datasource:sync")):
        raise HTTPException(403, "当前账号缺少操作权限")
    rows = db.scalars(
        select(Datasource)
        .where(
            Datasource.workspace_id == context.selected_workspace(),
        )
        .order_by(Datasource.id)
    )
    return [DatasourceView.model_validate(row) for row in rows]


@router.post("/datasources/{datasource_id}/sync", status_code=201)
def sync_datasource(
    datasource_id: int,
    payload: SyncInput,
    request: Request,
    db: Database,
    context: Sync,
    credentials: Bearer,
) -> BatchView:
    workspace_id = context.selected_workspace()
    datasource = db.scalar(
        select(Datasource).where(
            Datasource.workspace_id == workspace_id,
            Datasource.id == datasource_id,
        )
    )
    if datasource is None:
        raise HTTPException(404, "只读数据源不存在")
    cipher: CredentialCipher = request.app.state.credential_cipher
    settings: Settings = request.app.state.settings
    public = DatasourceView.model_validate(datasource)
    try:
        target = target_table(payload.target_table)
        grid = fetch_rows(
            settings,
            workspace_id,
            public.db_type,
            cipher.decrypt(datasource.connection_encrypted),
            cipher.decrypt(datasource.password_encrypted) if datasource.password_encrypted else "",
            payload.query,
            allow_local_fixture=context.is_fde_admin,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    batch = IngestionBatch(
        workspace_id=workspace_id,
        datasource_id=datasource_id,
        source_system=datasource.source_system,
        target_table=target,
    )
    return _land(
        request, db, context, batch, [grid], payload.doc_no_column, credentials, "ingestion:datasource:sync",
    )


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
