from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from json import dumps

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.minio_client import StorageProvider
from app.modules.knowledge import preview, service
from app.modules.knowledge.models import Scope
from app.modules.knowledge.permissions import UPLOAD
from app.modules.knowledge.qa_models import AttachmentTransfer
from app.modules.knowledge.schemas import UploadInput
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


def transfer(
    db: Session,
    storage: StorageProvider,
    context: PermissionContext,
    attachment_id: int,
    form: TransferInput,
    *,
    authorize: Callable[[], PermissionContext],
    lock_source: Callable[[], TransferAttachment],
    read_source: Callable[[TransferAttachment], bytes],
    check_transfer: Callable[[], None] | None = None,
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
    space = service.upload_target(db, context, form.space_id, form, authorize=authorize)
    attachment = source()
    existing = prior()
    authorize()
    if existing:
        if before_transfer is not None:
            # 以与首次转存相同的顺序加锁，避免已转存的重试与新审批互相等待。
            db.rollback()
            service.upload_target(db, context, form.space_id, form, authorize=authorize)
            before_transfer()
            source()
            if prior() != existing:
                raise HTTPException(409, "原转存资料已变化，请重新核对", headers=service.NO_STORE)
            authorize()
            db.commit()
        return existing
    workspace_id = space.workspace_id
    filename = attachment.filename
    key = service.reserve_upload(db, storage, space)

    def verify_transfer() -> None:
        service.upload_target(db, context, form.space_id, form, authorize=authorize)
        if check_transfer is not None:
            check_transfer()
        if source() != attachment:
            raise HTTPException(409, "过程附件已变化，请重新转存", headers=service.NO_STORE)

    writer_settled = True
    try:
        try:
            data = read_source(attachment)
        except FileNotFoundError:
            # 预留提交后源附件可能已被移除。仅在原引用仍有效时报告存储故障。
            with db.begin():
                verify_transfer()
                authorize()
            raise
        media = preview.validate_file(data)
        with db.begin():
            verify_transfer()
            service.start_upload(db, form.space_id, key)
            authorize()
        writer_settled = False
        storage.put(service.NAMESPACE, workspace_id, key, data, content_type=media)
        writer_settled = True
        space = service.upload_target(db, context, form.space_id, form, authorize=authorize)
        if before_transfer is not None:
            before_transfer()
        if source() != attachment:
            raise HTTPException(409, "过程附件已变化，请重新转存", headers=service.NO_STORE)
        if existing := prior():
            # 同时提交的事务已生成回执。保留未引用对象的回收登记。
            authorize()
            db.commit()
            service.recover_upload(
                db, storage, workspace_id, form.space_id, key, writer_settled=True,
            )
            return existing
        document_id = service.stage_upload(db, context, space, form, key, filename, media)
        current = authorize()
        service.space_for(db, current, space.id, operation=UPLOAD)
        service.verify_targets(db, current, form)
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
        authorize()
        db.commit()
        return document_id
    except Exception as error:
        service.recover_upload(
            db, storage, workspace_id, form.space_id, key, writer_settled=writer_settled,
        )
        if isinstance(error, service.STORAGE_FAILURES):
            raise HTTPException(503, "文件暂时无法转存，请重试", headers=service.NO_STORE) from None
        raise
