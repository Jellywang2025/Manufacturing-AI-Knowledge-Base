from collections.abc import Sequence
from dataclasses import dataclass
from logging import getLogger
from pathlib import PurePosixPath
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from minio.error import S3Error
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from urllib3.exceptions import HTTPError

from app.core.policy import PermissionContext
from app.infra.minio_client import StorageProvider
from app.modules.analytics.models import SettlementAttachment, SettlementRevision
from app.modules.analytics.schemas import AttachmentView, SupplementInput, SupplementView
from app.modules.knowledge.contract_router import lock_mapping
from app.modules.system.models import User
from app.modules.system.service import audit

MAX_ATTACHMENTS = 8
FILE_LIMIT = 5 * 1024 * 1024
NAMESPACE = "enterprise-docs"
ALLOWED_EXTENSIONS = {".doc", ".docx", ".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}
STORAGE_ERRORS = (OSError, ValueError, S3Error, HTTPError)


@dataclass(frozen=True)
class AttachmentContent:
    filename: str
    content: bytes


def read_uploads(uploads: Sequence[UploadFile], existing_count: int) -> list[AttachmentContent]:
    if len(uploads) + existing_count > MAX_ATTACHMENTS:
        raise HTTPException(422, "每次最多保留 8 份附件")
    files = []
    for upload in uploads:
        filename = PurePosixPath((upload.filename or "").replace("\\", "/")).name
        if (
            not 1 <= len(filename) <= 240
            or any(ord(char) < 32 or ord(char) == 127 for char in filename)
            or PurePosixPath(filename).suffix.lower() not in ALLOWED_EXTENSIONS
        ):
            raise HTTPException(422, "请选择 Word、PDF 或常用图片格式的附件")
        content = upload.file.read(FILE_LIMIT + 1)
        if not content or len(content) > FILE_LIMIT:
            raise HTTPException(422, "附件不能为空，单份附件最多 5 MB")
        files.append(AttachmentContent(filename, content))
    return files


def revisions_for(
    db: Session, context: PermissionContext, record_key: str
) -> list[SettlementRevision]:
    return list(
        db.scalars(
            select(SettlementRevision)
            .where(
                SettlementRevision.workspace_id == context.selected_workspace(),
                SettlementRevision.record_key == record_key,
            )
            .order_by(SettlementRevision.version.desc())
        )
    )


def attachment_rows(
    db: Session, context: PermissionContext, record_key: str, ids: set[int]
) -> dict[int, SettlementAttachment]:
    if not ids:
        return {}
    return {
        row.id: row
        for row in db.scalars(
            select(SettlementAttachment).where(
                SettlementAttachment.workspace_id == context.selected_workspace(),
                SettlementAttachment.record_key == record_key,
                SettlementAttachment.id.in_(ids),
            )
        )
    }


def history(db: Session, context: PermissionContext, record_key: str) -> list[SupplementView]:
    rows = revisions_for(db, context, record_key)
    attachments = attachment_rows(
        db, context, record_key, {item for row in rows for item in row.attachment_ids}
    )
    return [
        SupplementView(
            id=row.id,
            user_id=row.user_id,
            username=row.username,
            created_at=row.created_at,
            version=row.version,
            due_date=row.due_date,
            trigger_date=row.trigger_date,
            payment_node=row.payment_node,
            confirmed_amount=row.confirmed_amount,
            explanation=row.explanation,
            attachment_ids=row.attachment_ids,
            attachments=[
                AttachmentView(id=item, filename=attachments[item].filename)
                for item in row.attachment_ids
                if item in attachments
            ],
        )
        for row in rows
    ]


def save_revision(
    db: Session,
    context: PermissionContext,
    storage: StorageProvider,
    record_key: str,
    form: SupplementInput,
    files: list[AttachmentContent],
    previous: SettlementRevision | None,
) -> None:
    workspace = context.selected_workspace()
    actor = db.get(User, context.user_id) if context.user_id is not None else None
    if actor is None:
        raise HTTPException(403, "当前账号无权补录")
    version = previous.version if previous else 0
    if form.base_version is not None and form.base_version != version:
        raise HTTPException(409, "结算依据已更新，请关闭后重新打开补录")
    existing_ids = previous.attachment_ids if previous else []
    retained = list(
        dict.fromkeys(
            form.attachment_ids if "attachment_ids" in form.model_fields_set else existing_ids
        )
    )
    if len(retained) + len(files) > MAX_ATTACHMENTS:
        raise HTTPException(422, "每次最多保留 8 份附件")
    if set(retained) != set(attachment_rows(db, context, record_key, set(retained))):
        raise HTTPException(422, "附件不属于当前结算记录")
    basis = {
        name: getattr(form, name)
        if getattr(form, name) is not None
        else getattr(previous, name, None)
        for name in ("due_date", "trigger_date", "payment_node", "confirmed_amount")
    }
    uploaded: list[str] = []
    committed_identity = None
    try:
        for entry in files:
            key = f"analytics-settlement/{uuid4().hex}"
            uploaded.append(key)
            storage.put(NAMESPACE, workspace, key, entry.content)
            attachment = SettlementAttachment(
                workspace_id=workspace,
                record_key=record_key,
                filename=entry.filename,
                object_key=key,
            )
            db.add(attachment)
            db.flush()
            retained.append(attachment.id)
        saved = SettlementRevision(
            workspace_id=workspace,
            record_key=record_key,
            version=version + 1,
            due_date=basis["due_date"],
            trigger_date=basis["trigger_date"],
            payment_node=basis["payment_node"],
            confirmed_amount_text=(
                str(basis["confirmed_amount"]) if basis["confirmed_amount"] is not None else None
            ),
            explanation=form.explanation,
            attachment_ids=retained,
            user_id=actor.id,
            username=actor.username,
        )
        db.add(saved)
        db.flush()
        audit(db, actor.id, workspace, "analytics.settlement.supplement", saved.id)
        committed_identity = (saved.id, saved.version, saved.created_at)
        db.commit()
    except Exception as error:
        db.rollback()
        if committed_identity is not None:
            revision_id, expected_version, created_at = committed_identity
            try:
                # 等待原工作空间的写事务结束，再核对最终可见的版本。
                lock_mapping(db, workspace, write=True)
                persisted = db.scalar(
                    select(SettlementRevision.id).where(
                        SettlementRevision.id == revision_id,
                        SettlementRevision.workspace_id == workspace,
                        SettlementRevision.record_key == record_key,
                        SettlementRevision.version == expected_version,
                        SettlementRevision.created_at == created_at,
                    )
                )
            except SQLAlchemyError:
                # 回执未知时保留附件，避免误删可能已提交的结算凭证。
                raise HTTPException(503, "暂时无法确认保存结果，请查看补录历史") from None
            if persisted is not None:
                return
            # 提交结果未能证实。保留受控附件以免删除可能已提交的依据。
            raise HTTPException(503, "暂时无法确认保存结果，请查看补录历史") from None
        for key in uploaded:
            try:
                storage.delete(NAMESPACE, workspace, key)
            except STORAGE_ERRORS:
                getLogger(__name__).warning("清理未生效的结算依据附件失败")
        if isinstance(error, STORAGE_ERRORS):
            raise HTTPException(503, "附件暂时无法保存，请稍后重试") from None
        if isinstance(error, SQLAlchemyError):
            raise HTTPException(503, "结算依据暂时无法保存，请稍后重试") from None
        raise
