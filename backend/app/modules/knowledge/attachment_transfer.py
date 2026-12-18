from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from json import dumps
from logging import getLogger
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, require_current_web_session
from app.infra.minio_client import StorageProvider
from app.modules.knowledge import preview, service
from app.modules.knowledge.models import PendingUpload, Scope, Space
from app.modules.knowledge.permissions import UPLOAD
from app.modules.knowledge.qa_models import AttachmentTransfer
from app.modules.knowledge.schemas import UploadInput
from app.modules.system.models import User
from app.modules.system.schemas import Id
from app.modules.system.service import audit


class TransferInput(UploadInput):
    space_id: Id
    scope_type: Scope = Field(...)


@dataclass(frozen=True)
class TransferAttachment:
    id: int
    filename: str
    object_id: str


def recover_copy(
    db: Session,
    storage: StorageProvider,
    workspace: int,
    space_id: int,
    key: str,
) -> None:
    try:
        db.rollback()
        with db.begin():
            # 等待可能已提交的正式转存；只有未引用的唯一预留键可回收。
            db.scalar(select(Space.id).where(Space.id == space_id).with_for_update())
            pending = db.get(PendingUpload, key, populate_existing=True) is not None
        if pending:
            storage.delete(service.NAMESPACE, workspace, key)
            with db.begin():
                db.execute(delete(PendingUpload).where(PendingUpload.object_key == key))
    except (SQLAlchemyError, *service.STORAGE_FAILURES):
        db.rollback()
        getLogger(__name__).warning("转存暂存对象留待后续回收")


def transfer(
    db: Session,
    storage: StorageProvider,
    context: PermissionContext,
    attachment_id: int,
    form: TransferInput,
    *,
    lock_source: Callable[[], TransferAttachment],
    read_source: Callable[[TransferAttachment], bytes],
    before_transfer: Callable[[], None] | None = None,
    expected_object_id: str | None = None,
) -> int:
    metadata = form.model_dump(mode="json", exclude={"revision"})
    metadata["user_grants"].sort(key=lambda item: item["user_id"])
    metadata["department_grants"].sort(key=lambda item: item["dept_id"])
    metadata["allow_download"] = form.allow_download is True
    digest = sha256(dumps(metadata, sort_keys=True).encode()).hexdigest()
    compatible_digests = {digest}
    if not metadata["allow_download"]:
        # 旧回执可能保留 null，上传服务历来将它与 false 都保存为禁止下载。
        legacy = dict(metadata, allow_download=None)
        compatible_digests.add(sha256(dumps(legacy, sort_keys=True).encode()).hexdigest())
    acl_fields = {"scope_type", "user_grants", "department_grants", "allow_download"}

    def target() -> Space:
        space = service.space_for(db, context, form.space_id, lock=True, operation=UPLOAD)
        user = db.get(User, context.user_id, populate_existing=True) if context.user_id else None
        require_current_web_session(context, user)
        return space

    def source() -> TransferAttachment:
        attachment = lock_source()
        if expected_object_id is not None and attachment.object_id != expected_object_id:
            raise HTTPException(409, "过程附件已变化，请重新提交转存草案", headers=service.NO_STORE)
        return attachment

    def prior() -> int | None:
        record = db.get(AttachmentTransfer, (attachment_id, form.space_id), populate_existing=True)
        if record is None:
            return None
        if record.settings_digest not in compatible_digests:
            raise HTTPException(
                409, "附件已转存到此空间，可在企业资料库调整授权", headers=service.NO_STORE
            )
        if expected_object_id is not None:
            document = service.editable_document(db, context, record.document_id, lock=True)
            access = service.read_acl(db, document).model_dump(mode="json", include=acl_fields)
            wanted = {field: metadata[field] for field in acl_fields}
            if (
                document.version != form.version
                or document.status != form.status
                or access != wanted
            ):
                raise HTTPException(
                    409,
                    "目标资料的版本或阅读范围已变化，请在企业资料库核对",
                    headers=service.NO_STORE,
                )
        return record.document_id

    # 固定锁顺序。空间行锁使重复提交只生成一份资料，附件锁与内部删除共用。
    space = target()
    attachment = source()
    if existing := prior():
        if before_transfer is not None:
            # 以与首次转存相同的顺序加锁，避免已转存的重试与新审批互相等待。
            db.rollback()
            before_transfer()
            target()
            source()
            if prior() != existing:
                raise HTTPException(409, "原转存资料已变化，请重新核对", headers=service.NO_STORE)
            db.commit()
        return existing
    service.verify_targets(db, context, form)
    workspace_id = space.workspace_id
    original_id = attachment.object_id
    filename = attachment.filename
    key = uuid4().hex
    db.add(PendingUpload(space_id=space.id, object_key=key))
    db.commit()
    try:
        # 对象读写在持锁事务之外；准备完毕后重新核对草案及源附件。
        data = read_source(attachment)
        media = preview.validate_file(data)
        storage.put(service.NAMESPACE, workspace_id, key, data, content_type=media)
        if before_transfer is not None:
            before_transfer()
        space = target()
        attachment = source()
        if attachment.object_id != original_id or attachment.filename != filename:
            raise HTTPException(409, "过程附件已变化，请重新转存", headers=service.NO_STORE)
        if existing := prior():
            # 同时提交的事务已生成回执。保留未引用对象的回收登记。
            db.commit()
            recover_copy(db, storage, workspace_id, form.space_id, key)
            return existing
        document_id = service.stage_upload(db, context, space, form, key, filename, media)
        service.space_for(db, context, space.id, operation=UPLOAD)
        service.verify_targets(db, context, form)
        db.add(
            AttachmentTransfer(
                attachment_id=attachment.id,
                space_id=space.id,
                document_id=document_id,
                settings_digest=digest,
            )
        )
        audit(
            db,
            context.user_id,
            workspace_id,
            "knowledge.document.transfer",
            document_id,
            after={
                "space_id": space.id,
                "scope_type": form.scope_type,
                "allow_download": form.allow_download is True,
            },
        )
        db.commit()
        return document_id
    except Exception as error:
        recover_copy(db, storage, workspace_id, form.space_id, key)
        if isinstance(error, service.STORAGE_FAILURES):
            raise HTTPException(503, "文件暂时无法转存，请重试", headers=service.NO_STORE) from None
        raise
