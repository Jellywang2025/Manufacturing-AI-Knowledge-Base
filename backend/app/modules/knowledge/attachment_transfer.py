from collections.abc import Callable
from hashlib import sha256
from json import dumps
from typing import Protocol
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.minio_client import StorageProvider
from app.modules.knowledge import preview, service
from app.modules.knowledge.models import PendingUpload, Scope, Space
from app.modules.knowledge.permissions import UPLOAD
from app.modules.knowledge.qa_models import AttachmentTransfer
from app.modules.knowledge.schemas import UploadInput
from app.modules.system.schemas import Id
from app.modules.system.service import audit


class TransferInput(UploadInput):
    space_id: Id
    scope_type: Scope = Field(...)


class TransferAttachment(Protocol):
    @property
    def id(self) -> int: ...

    @property
    def filename(self) -> str: ...

    @property
    def object_id(self) -> str: ...


class TransferSource[Attachment: TransferAttachment](Protocol):
    db: Session
    storage: StorageProvider

    def locked_attachment(self, attachment_id: int) -> Attachment: ...

    def attachment_data(self, attachment: Attachment) -> bytes: ...


def transfer[Attachment: TransferAttachment](
    origin: TransferSource[Attachment],
    context: PermissionContext,
    attachment_id: int,
    form: TransferInput,
    *,
    before_transfer: Callable[[], None] | None = None,
    expected_object_id: str | None = None,
) -> int:
    db = origin.db
    storage = origin.storage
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
        return service.space_for(db, context, form.space_id, lock=True, operation=UPLOAD)

    def source() -> Attachment:
        attachment = origin.locked_attachment(attachment_id)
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
        data = origin.attachment_data(attachment)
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
        audit(db, context.user_id, workspace_id, "knowledge.document.transfer", document_id)
        db.commit()
        return document_id
    except (HTTPException, SQLAlchemyError, *service.STORAGE_FAILURES) as error:
        # 回收登记先于对象写入提交。未知提交结果也由现有回收流程核对引用。
        db.rollback()
        if isinstance(error, service.STORAGE_FAILURES):
            raise HTTPException(503, "文件暂时无法转存，请重试", headers=service.NO_STORE) from None
        raise
