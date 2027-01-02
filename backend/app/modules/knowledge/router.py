from collections.abc import AsyncGenerator
from functools import partial
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from minio.error import MinioException
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from urllib3.exceptions import HTTPError

from app.core.policy import PermissionContext, WebContext, require_web_permission
from app.infra.db import Database
from app.infra.minio_client import StorageProvider
from app.modules.knowledge import preview, purpose, service
from app.modules.knowledge.document_acl_service import stage_document_acl
from app.modules.knowledge.models import Access, Document, Space, SpaceMember, Status
from app.modules.knowledge.permissions import DOWNLOAD, MANAGE, READ, UPLOAD, space_condition
from app.modules.knowledge.schemas import (
    AccessInput,
    DocumentPurposeInput,
    DocumentStatusInput,
    DocumentView,
    MembershipView,
    PermissionLogView,
    SpaceInput,
    SpaceView,
    UploadInput,
)
from app.modules.knowledge.service import NAMESPACE, NO_STORE
from app.modules.knowledge.web_upload_authority import current_upload_authority
from app.modules.system.models import Department, User
from app.modules.system.schemas import Id
from app.web_authority import Bearer, current_web_authority

Read = Annotated[PermissionContext, Depends(require_web_permission(READ))]
Upload = Annotated[PermissionContext, Depends(require_web_permission(UPLOAD))]
Download = Annotated[PermissionContext, Depends(require_web_permission(DOWNLOAD))]
Manage = Annotated[PermissionContext, Depends(require_web_permission(MANAGE))]
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_METADATA_BYTES = 256 * 1024


def no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


def access_catalog(context: WebContext) -> PermissionContext:
    if not (context.allows(READ) or context.allows(MANAGE)):
        raise HTTPException(403, "当前账号缺少操作权限", headers=NO_STORE)
    return context


Catalog = Annotated[PermissionContext, Depends(access_catalog)]


router = APIRouter(prefix="/knowledge", tags=["企业资料库"], dependencies=[Depends(no_store)])


@router.get("/spaces", response_model=list[SpaceView])
def spaces(context: WebContext, db: Database) -> list[Space]:
    if not any(context.allows(permission) for permission in (READ, UPLOAD, MANAGE)):
        raise HTTPException(403, "当前账号缺少操作权限", headers=NO_STORE)
    context.selected_workspace()
    return list(db.scalars(select(Space).where(space_condition(context)).order_by(Space.id)))


@router.post("/spaces", response_model=SpaceView, status_code=201)
def create_space(form: SpaceInput, context: Manage, db: Database) -> Space:
    return service.save_space(db, context, form)


@router.get("/member-options")
def member_options(context: Manage, db: Database) -> list[dict[str, int | str]]:
    users = select(User.id, User.username).where(User.workspace_id == context.selected_workspace())
    return [
        {"id": user_id, "username": name} for user_id, name in db.execute(users.order_by(User.id))
    ]


@router.get("/spaces/{space_id}/members", response_model=MembershipView)
def space_members(space_id: Id, context: Manage, db: Database) -> MembershipView:
    space = service.space_for(db, context, space_id, lock=True, operation=MANAGE)
    return service.space_membership(db, space)


@router.put("/spaces/{space_id}", response_model=SpaceView)
def change_space(space_id: Id, form: SpaceInput, context: Manage, db: Database) -> Space:
    space = service.space_for(db, context, space_id, lock=True, operation=MANAGE)
    return service.save_space(db, context, form, space)


@router.get("/spaces/{space_id}/grant-options")
def grant_options(
    space_id: Id, context: WebContext, db: Database
) -> dict[str, list[dict[str, int | str | None]]]:
    if not (context.allows(UPLOAD) or context.allows(MANAGE)):
        raise HTTPException(403, "当前账号缺少操作权限")
    space = service.space_for(db, context, space_id)
    users = select(User.id, User.username).where(User.workspace_id == space.workspace_id)
    if not context.allows(MANAGE):
        users = users.join(SpaceMember, SpaceMember.user_id == User.id).where(
            SpaceMember.space_id == space.id
        )
    departments = db.execute(
        select(Department.id, Department.name, Department.parent_id)
        .where(Department.workspace_id == space.workspace_id)
        .order_by(Department.id)
    )
    return {
        "users": [
            {"id": user_id, "username": name}
            for user_id, name in db.execute(users.order_by(User.id))
        ],
        "departments": [
            {"id": dept_id, "name": name, "parent_id": parent}
            for dept_id, name, parent in departments
        ],
    }


@router.get(
    "/spaces/{space_id}/documents",
    response_model=list[DocumentView],
    response_model_exclude_none=True,
)
def documents(
    space_id: Id,
    context: Catalog,
    db: Database,
    response: Response,
    q: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
    status: Status | None = None,
    media_type: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
) -> list[DocumentView]:
    service.space_for(db, context, space_id)
    query = service.document_query(context).where(Document.space_id == space_id)
    access = query.selected_columns["access"]
    if q is not None:
        query = query.where(Document.filename.icontains(q, autoescape=True))
    if status is not None:
        query = query.where(access == Access.READ, Document.status == status)
    if media_type is not None:
        query = query.where(access == Access.READ, Document.media_type == media_type)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    response.headers["X-Total-Count"] = str(total)
    return [
        service.document_view(doc, level, context)
        for doc, level in db.execute(query.order_by(Document.id.desc()).limit(limit).offset(offset))
    ]


async def bounded_stream(request: Request) -> AsyncGenerator[bytes, None]:
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_FILE_BYTES + MAX_METADATA_BYTES + 16 * 1024:
            # 让 multipart 解析器先关闭已打开的临时文件。
            raise MultiPartException("文件过大")
        yield chunk


async def upload_parts(
    space_id: Id, request: Request, context: Upload, db: Database
) -> tuple[UploadInput, str, bytes]:
    # 拒绝未获空间权限的请求后，再读取文件。
    await run_in_threadpool(service.space_for, db, context, space_id)
    return await read_upload_parts(request)


async def read_upload_parts(request: Request) -> tuple[UploadInput, str, bytes]:
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "multipart/form-data":
        raise HTTPException(415, "请选择要上传的文件")
    parser = MultiPartParser(
        request.headers,
        bounded_stream(request),
        max_files=1,
        max_fields=1,
        max_part_size=MAX_METADATA_BYTES,
    )
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        if exc.message == "文件过大":
            raise HTTPException(413, "文件不得超过 25 MB") from None
        raise HTTPException(422, "文件或授权信息格式不正确") from None
    try:
        file = form.get("file")
        metadata = form.get("metadata", "{}")
        if not isinstance(file, UploadFile) or not isinstance(metadata, str):
            raise HTTPException(422, "请选择文件并填写授权信息")
        filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not 1 <= len(filename) <= 255 or any(ord(char) < 32 for char in filename):
            raise HTTPException(422, "文件名无效")
        try:
            settings = UploadInput.model_validate_json(metadata)
        except ValidationError:
            raise HTTPException(422, "请检查版本、状态或文件授权设置") from None
        data = await file.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(413, "文件不得超过 25 MB")
        return settings, filename, data
    finally:
        await form.close()


@router.post("/spaces/{space_id}/documents", status_code=201)
def upload(
    space_id: Id,
    request: Request,
    context: Upload,
    db: Database,
    parts: Annotated[tuple[UploadInput, str, bytes], Depends(upload_parts)],
    credentials: Bearer,
) -> dict[str, int]:
    form, filename, data = parts
    media_type = preview.validate_file(data, filename)
    storage: StorageProvider = request.app.state.storage_provider
    try:
        document_id = service.upload_document(
            db, context, space_id, form, storage, filename, media_type, data,
            authorize=partial(current_upload_authority, request, db, context, credentials),
        )
    except (MinioException, HTTPError, OSError):
        raise HTTPException(503, "文件暂时无法存储，请重试") from None
    return {"id": document_id}


@router.post("/documents/{document_id}/versions", status_code=201)
async def replace_document(
    document_id: Id, request: Request, context: Upload, db: Database, credentials: Bearer,
) -> dict[str, int]:
    source = await run_in_threadpool(service.editable_document, db, context, document_id)
    space_id = source.space_id
    form, filename, data = await read_upload_parts(request)
    media_type = await run_in_threadpool(preview.validate_file, data, filename)
    storage: StorageProvider = request.app.state.storage_provider
    try:
        replacement = await run_in_threadpool(
            service.upload_document, db, context, space_id, form, storage, filename, media_type, data,
            authorize=partial(current_upload_authority, request, db, context, credentials),
            replace_id=document_id,
        )
    except (MinioException, HTTPError, OSError):
        raise HTTPException(503, "文件暂时无法存储，请重试") from None
    return {"id": replacement}


@router.put("/documents/{document_id}/status", status_code=204)
def update_document_status(
    document_id: Id, form: DocumentStatusInput, request: Request,
    context: Manage, db: Database, credentials: Bearer,
) -> None:
    service.change_lifecycle(
        db, context, document_id, status=form.status,
        authorize=partial(current_web_authority, request, db, context, credentials),
    )


@router.put("/documents/{document_id}/purpose", status_code=204)
def document_purpose(
    document_id: Id, form: DocumentPurposeInput, request: Request,
    context: WebContext, db: Database, credentials: Bearer,
) -> None:
    purpose.register(
        db, context, document_id, form,
        authorize=partial(current_web_authority, request, db, context, credentials),
    )


@router.delete("/documents/{document_id}", status_code=204)
def delete_document(
    document_id: Id, request: Request, context: Manage, db: Database, credentials: Bearer,
) -> None:
    service.change_lifecycle(
        db, context, document_id, status=None,
        authorize=partial(current_web_authority, request, db, context, credentials),
    )


@router.get(
    "/documents/{document_id}", response_model=DocumentView, response_model_exclude_none=True
)
def detail(document_id: Id, context: Catalog, db: Database) -> DocumentView:
    doc, access = service.find_document(db, context, document_id)
    return service.document_view(doc, access, context)


def original(request: Request, context: PermissionContext, document: Document) -> bytes:
    storage: StorageProvider = request.app.state.storage_provider
    try:
        return storage.get(NAMESPACE, context.selected_workspace(), document.object_key)
    except FileNotFoundError:
        raise service.unavailable() from None
    except (MinioException, HTTPError, OSError):
        raise HTTPException(503, "原件暂时无法读取，请重试", headers=NO_STORE) from None


@router.get("/documents/{document_id}/preview")
def online_preview(
    document_id: Id,
    request: Request,
    context: Read,
    db: Database,
    page: Annotated[int, Query(ge=1, le=2_147_483_647)] = 1,
) -> Response:
    doc = service.readable_document(db, context, document_id)
    data = original(request, context, doc)
    viewer = service.preview_identity(db, context)
    protected = not doc.allow_download
    body, count, bounds = preview.render_page(
        data, doc.media_type, page, viewer if protected else None
    )
    # 渲染期间如果权限被收回，阻止返回已生成的页面；新启用保护则重新盖水印。
    doc = service.readable_document(db, context, document_id)
    if not doc.allow_download and not protected:
        body, count, bounds = preview.render_page(data, doc.media_type, page, viewer)
        service.readable_document(db, context, document_id)
    return Response(
        body,
        media_type="image/png",
        headers={**NO_STORE, "X-Page-Count": str(count), "X-Page-Content-Box": bounds},
    )


@router.get("/documents/{document_id}/download")
def download(document_id: Id, request: Request, context: Download, db: Database) -> Response:
    doc = service.readable_document(db, context, document_id, download=True)
    data = original(request, context, doc)
    doc = service.readable_document(db, context, document_id, download=True)
    return Response(
        data,
        media_type="application/octet-stream",
        headers={
            **NO_STORE,
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(doc.filename, safe='')}",
        },
    )


@router.get("/documents/{document_id}/acl", response_model=AccessInput)
def acl(document_id: Id, context: Manage, db: Database) -> AccessInput:
    doc = service.editable_document(db, context, document_id, lock=True)
    form = service.read_acl(db, doc)
    service.editable_document(db, context, document_id)
    return form


@router.put("/documents/{document_id}/acl", status_code=204)
def change_acl(
    document_id: Id, form: AccessInput, request: Request, context: Manage, db: Database,
    credentials: Bearer,
) -> None:
    authorize = partial(current_web_authority, request, db, context, credentials)
    stage_document_acl(document_id, form, context, db, authorize=authorize)
    db.commit()


@router.get("/documents/{document_id}/permission-logs", response_model=list[PermissionLogView])
def logs(document_id: Id, context: Catalog, db: Database) -> list[PermissionLogView]:
    doc = service.log_document(db, context, document_id)
    entries = service.permission_logs(db, context, doc)
    service.log_document(db, context, document_id)
    return list(entries)
