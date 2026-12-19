from collections.abc import AsyncGenerator, Iterator
from functools import partial
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.core.policy import PermissionContext, require_fde_admin, require_fresh_web_authority
from app.infra.db import Database
from app.modules.fde_checklist.attachment_transfer import transfer_archive_attachment
from app.modules.fde_checklist.schemas import (
    ArchiveView,
    AttachmentView,
    ChecklistView,
    ItemInput,
    ItemPatch,
    ItemView,
    NoteInput,
    NoteView,
)
from app.modules.fde_checklist.service import (
    MAX_ATTACHMENT_BYTES,
    OCTET_STREAM,
    WorkspaceChecklist,
    attachment_filename,
    attachment_media_type,
)
from app.modules.knowledge.attachment_transfer import TransferInput
from app.modules.knowledge.service import NO_STORE
from app.modules.knowledge.web_upload_authority import current_upload_authority
from app.modules.system.schemas import Id
from app.web_authority import Bearer

router = APIRouter(prefix="/fde", tags=["FDE 入企治理"])
Admin = Annotated[PermissionContext, Depends(require_fde_admin)]


def workspace_checklist(context: Admin, request: Request, db: Database) -> WorkspaceChecklist:
    return WorkspaceChecklist(
        db,
        context.selected_workspace(),
        context.user_id,
        request.app.state.storage_provider,
        authorize_write=partial(require_fresh_web_authority, db, context),
    )


Checklist = Annotated[WorkspaceChecklist, Depends(workspace_checklist)]


@router.get("/checklists")
def get_checklist(checklist: Checklist) -> ChecklistView:
    return checklist.checklist()


@router.post("/checklists/items", status_code=201)
def create_item(form: ItemInput, checklist: Checklist) -> ItemView:
    return checklist.create_item(form)


@router.get("/checklists/items/{item_id}")
def get_item(item_id: Id, checklist: Checklist) -> ItemView:
    return checklist.item(item_id)


@router.patch("/checklists/items/{item_id}")
def update_item(item_id: Id, form: ItemPatch, checklist: Checklist) -> ItemView:
    return checklist.update_item(item_id, form)


@router.delete("/checklists/items/{item_id}", status_code=204)
def delete_item(item_id: Id, checklist: Checklist) -> None:
    checklist.delete_item(item_id)


@router.get("/checklists/items/{item_id}/notes")
def list_notes(item_id: Id, checklist: Checklist) -> list[NoteView]:
    return checklist.notes(item_id)


@router.post("/checklists/items/{item_id}/notes", status_code=201)
def create_note(item_id: Id, form: NoteInput, checklist: Checklist) -> NoteView:
    return checklist.create_note(item_id, form.content)


@router.patch("/checklists/notes/{note_id}")
def update_note(note_id: Id, form: NoteInput, checklist: Checklist) -> NoteView:
    return checklist.update_note(note_id, form.content)


@router.delete("/checklists/notes/{note_id}", status_code=204)
def delete_note(note_id: Id, checklist: Checklist) -> None:
    checklist.delete_note(note_id)


@router.get("/checklists/items/{item_id}/attachments")
def list_attachments(item_id: Id, checklist: Checklist) -> list[AttachmentView]:
    return checklist.attachments(item_id)


class BodyTooLarge(MultiPartException):
    pass


async def bounded_form_stream(request: Request) -> AsyncGenerator[bytes, None]:
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_ATTACHMENT_BYTES + 64 * 1024:
            raise BodyTooLarge("附件超过 25 MiB")
        yield chunk


@router.post("/checklists/items/{item_id}/attachments", status_code=201)
async def upload_attachment(item_id: Id, request: Request, checklist: Checklist) -> AttachmentView:
    # 先鉴权再读取上传正文。为 multipart 边界和文件元数据预留少量空间。
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "multipart/form-data"
    ):
        raise HTTPException(422, "请选择要上传的附件")
    try:
        form = await MultiPartParser(
            request.headers, bounded_form_stream(request), max_files=1, max_fields=0
        ).parse()
    except BodyTooLarge:
        raise HTTPException(413, "附件不能超过 25 MiB") from None
    except MultiPartException:
        raise HTTPException(422, "附件上传格式不正确") from None
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(422, "请选择要上传的附件")
        filename = attachment_filename(file.filename or "")
        data = await file.read(MAX_ATTACHMENT_BYTES + 1)
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(413, "附件不能超过 25 MiB")
        if not data:
            raise HTTPException(422, "附件内容不能为空")
        return await run_in_threadpool(
            checklist.upload, item_id, filename, attachment_media_type(file.content_type), data
        )
    finally:
        await form.close()


@router.get("/checklists/attachments/{attachment_id}/download", response_class=StreamingResponse)
def download_attachment(attachment_id: Id, checklist: Checklist) -> StreamingResponse:
    attachment, data = checklist.download(attachment_id)

    def chunks() -> Iterator[bytes]:
        for start in range(0, len(data), 64 * 1024):
            yield data[start : start + 64 * 1024]

    return StreamingResponse(
        chunks(),
        media_type=OCTET_STREAM,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(attachment.filename, safe='')}",
            "Content-Length": str(len(data)),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/checklists/attachments/{attachment_id}", status_code=204)
def delete_attachment(attachment_id: Id, checklist: Checklist) -> None:
    checklist.delete_attachment(attachment_id)


@router.post("/checklists/attachments/{attachment_id}/transfer", status_code=201)
def transfer_attachment(
    attachment_id: Id, form: TransferInput, response: Response, context: Admin, checklist: Checklist,
    request: Request, credentials: Bearer,
) -> dict[str, int]:
    response.headers.update(NO_STORE)
    authorize = partial(current_upload_authority, request, checklist.db, context, credentials, admin=True)
    return {"id": transfer_archive_attachment(checklist, context, attachment_id, form, authorize=authorize)}


@router.get("/archive")
def get_archive(checklist: Checklist) -> ArchiveView:
    return checklist.archive()
