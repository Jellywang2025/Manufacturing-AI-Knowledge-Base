from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from logging import getLogger
from pathlib import PurePosixPath
from uuid import uuid4

from fastapi import HTTPException, Request, Response, UploadFile
from fastapi.security import HTTPAuthorizationCredentials
from minio.error import S3Error
from sqlalchemy import inspect, literal, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from urllib3.exceptions import HTTPError

from app.core.pagination import HistoryFilters, Page
from app.core.policy import (
    PermissionContext,
    current_web_operation_condition,
    get_permission_context,
    require_current_web_session,
)
from app.infra.minio_client import StorageProvider
from app.modules.analytics.models import SettlementAttachment, SettlementRevision
from app.modules.analytics.overview_service import (
    business_date,
    payments,
    receivable_view,
    warning_days,
)
from app.modules.analytics.schemas import (
    READ,
    SUPPLEMENT,
    AttachmentView,
    SupplementInput,
    SupplementView,
)
from app.modules.analytics.warehouse import AnalyticsWarehouse, ContractRow
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_projection_service import link_number, lock_mapping
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.system.models import User
from app.modules.system.service import audit

MAX_ATTACHMENTS = 8
FILE_LIMIT = 5 * 1024 * 1024
NO_STORE = {"Cache-Control": "no-store"}
NAMESPACE = "enterprise-docs"
ALLOWED_EXTENSIONS = {".doc", ".docx", ".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}
STORAGE_ERRORS = (OSError, ValueError, S3Error, HTTPError)


@dataclass(frozen=True)
class AttachmentContent:
    filename: str
    content: bytes


@dataclass(frozen=True)
class StoredAttachment:
    filename: str
    object_key: str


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


def history(
    db: Session, context: PermissionContext, record_key: str, filters: HistoryFilters,
    page: Page, response: Response, *, revision_id: int | None = None,
) -> list[SupplementView]:
    query = select(SettlementRevision).where(
        SettlementRevision.workspace_id == context.selected_workspace(),
        SettlementRevision.record_key == record_key,
        current_web_operation_condition(context, READ),
    )
    if revision_id is not None:
        query = query.where(SettlementRevision.id == revision_id)
    query = filters.apply(
        query, at=SettlementRevision.created_at, status=literal("recorded"),
        actor=SettlementRevision.user_id,
        text=(SettlementRevision.explanation, SettlementRevision.username),
    )
    rows = page.scalars(db, query, response, SettlementRevision.version.desc())
    return history_views(db, context, rows)


def history_views(
    db: Session, context: PermissionContext, rows: Sequence[SettlementRevision],
) -> list[SupplementView]:
    if not rows:
        return []
    record_key = rows[0].record_key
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


@contextmanager
def overview_source(
    request: Request,
    db: Session,
    context: PermissionContext,
    *,
    write: bool = False,
    day: date | None = None,
) -> Iterator[AnalyticsWarehouse | None]:
    workspace = context.selected_workspace()
    lock_mapping(db, workspace, write=write)
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        yield None
        return
    with read_landed_catalog(db, context) as warehouse:
        yield AnalyticsWarehouse(warehouse, context, mapping, day=day)


def visible_record(
    db: Session, warehouse: AnalyticsWarehouse | None, record_id: str
) -> ContractRow:
    number = link_number(record_id)
    if number is not None and warehouse is not None:
        for row in warehouse.contracts(db, number):
            if row.id == record_id:
                return row
    raise HTTPException(404, "当前可查范围内没有这条合同记录", headers=NO_STORE)


def _download_entry(
    record_id: str,
    attachment_id: int,
    request: Request,
    db: Session,
    context: PermissionContext,
) -> StoredAttachment:
    with overview_source(request, db, context, day=business_date()) as warehouse:
        record = visible_record(db, warehouse, record_id)
        revisions = revisions_for(db, context, record.settlement_key)
        if any(attachment_id in row.attachment_ids for row in revisions):
            attachment = attachment_rows(db, context, record.settlement_key, {attachment_id}).get(
                attachment_id
            )
            if attachment is not None:
                return StoredAttachment(attachment.filename, attachment.object_key)
    raise HTTPException(404, "补录附件不存在", headers=NO_STORE)


def _refresh_web_actor(db: Session, context: PermissionContext, *, lock: bool) -> None:
    actor = (
        db.get(
            User,
            context.user_id,
            populate_existing=True,
            with_for_update={"read": True} if lock else None,
        )
        if context.user_id is not None else None
    )
    require_current_web_session(context, actor, lock_binding=lock)


def _download_context(
    request: Request,
    db: Session,
    workspace: int,
    credentials: HTTPAuthorizationCredentials | None,
) -> PermissionContext:
    current = get_permission_context(request, db, credentials)
    if current.credential_type != "web" or not current.allows(READ):
        raise HTTPException(403, "当前账号缺少经营预警查看权限", headers=NO_STORE)
    if current.selected_workspace() != workspace:
        raise HTTPException(404, "补录附件不存在", headers=NO_STORE)
    return current


def _authorized_download_entry(
    record_id: str,
    attachment_id: int,
    request: Request,
    db: Session,
    context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
) -> StoredAttachment:
    workspace = context.selected_workspace()
    lock_mapping(db, workspace)
    _refresh_web_actor(db, context, lock=False)
    current = _download_context(request, db, workspace, credentials)
    attachment = _download_entry(record_id, attachment_id, request, db, current)
    _refresh_web_actor(db, current, lock=True)
    final = _download_context(request, db, workspace, credentials)
    if final != current:
        attachment = _download_entry(record_id, attachment_id, request, db, final)
    return attachment


def read_supplement_attachment(
    record_id: str,
    attachment_id: int,
    request: Request,
    db: Session,
    context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
) -> tuple[str, bytes]:
    workspace = context.selected_workspace()
    attachment = _authorized_download_entry(record_id, attachment_id, request, db, context, credentials)
    db.rollback()
    storage: StorageProvider = request.app.state.storage_provider
    try:
        content = storage.get(NAMESPACE, workspace, attachment.object_key)
    except STORAGE_ERRORS:
        raise HTTPException(503, "暂时无法读取附件，请稍后重试", headers=NO_STORE) from None
    final = _authorized_download_entry(record_id, attachment_id, request, db, context, credentials)
    if final != attachment:
        raise HTTPException(404, "补录附件不存在", headers=NO_STORE)
    db.rollback()
    return attachment.filename, content


def stage_supplement(
    record_id: str,
    request: Request,
    db: Session,
    context: PermissionContext,
    form: SupplementInput,
    credentials: HTTPAuthorizationCredentials | None,
    files: Sequence[StoredAttachment] = (),
) -> SettlementRevision:
    final, record_key, previous = _authorized_supplement_entry(
        record_id, request, db, context, credentials, write=True,
    )
    return stage_revision(db, final, record_key, form, files, previous, record_id=record_id)


def _authorized_supplement_entry(
    record_id: str,
    request: Request,
    db: Session,
    context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    write: bool = False,
) -> tuple[PermissionContext, str, SettlementRevision | None]:
    workspace = context.selected_workspace()
    lock_mapping(db, workspace, write=write)
    _refresh_web_actor(db, context, lock=False)
    current = _supplement_context(request, db, workspace, credentials)
    record_key, previous = _supplement_entry(record_id, request, db, current)
    _refresh_web_actor(db, current, lock=True)
    final = _supplement_context(request, db, workspace, credentials)
    if final != current:
        record_key, previous = _supplement_entry(record_id, request, db, final)
    return final, record_key, previous


def _supplement_context(
    request: Request,
    db: Session,
    workspace: int,
    credentials: HTTPAuthorizationCredentials | None,
) -> PermissionContext:
    context = get_permission_context(request, db, credentials)
    if (
        context.credential_type != "web"
        or context.selected_workspace() != workspace
        or not context.allows(SUPPLEMENT)
    ):
        raise HTTPException(403, "当前账号缺少结算依据补录权限", headers=NO_STORE)
    if not context.allows(READ):
        raise HTTPException(403, "当前账号缺少经营预警查看权限", headers=NO_STORE)
    return context


def _supplement_entry(
    record_id: str, request: Request, db: Session, context: PermissionContext,
) -> tuple[str, SettlementRevision | None]:
    today = business_date()
    with overview_source(request, db, context, day=today) as warehouse:
        contract = visible_record(db, warehouse, record_id)
        assert warehouse is not None
        if contract.signed_on is None:
            raise HTTPException(409, "请先核对合同签订日期", headers=NO_STORE)
        if not contract.unambiguous:
            raise HTTPException(409, "存在同号合同，请先核对合同台账", headers=NO_STORE)
        previous = next(iter(revisions_for(db, context, contract.settlement_key)), None)
        if previous is None:
            paid, _ = payments(warehouse, [contract], today)
            number = text_value(contract.values["contract_no"])
            current = receivable_view(
                contract, paid.get(number), None, today, warning_days(db, context), True
            )
            if current is None or not current.can_supplement:
                raise HTTPException(409, "当前合同无需补录结算依据", headers=NO_STORE)
        return contract.settlement_key, previous


def _validate_revision(
    db: Session,
    context: PermissionContext,
    record_key: str,
    form: SupplementInput,
    incoming: int,
    previous: SettlementRevision | None,
) -> tuple[int, list[int]]:
    version = previous.version if previous else 0
    if form.base_version is not None and form.base_version != version:
        raise HTTPException(409, "结算依据已更新，请关闭后重新打开补录")
    existing_ids = previous.attachment_ids if previous else []
    retained = list(
        dict.fromkeys(
            form.attachment_ids if "attachment_ids" in form.model_fields_set else existing_ids
        )
    )
    if len(retained) + incoming > MAX_ATTACHMENTS:
        raise HTTPException(422, "每次最多保留 8 份附件")
    if set(retained) != set(attachment_rows(db, context, record_key, set(retained))):
        raise HTTPException(422, "附件不属于当前结算记录")
    return version, retained


def stage_revision(
    db: Session,
    context: PermissionContext,
    record_key: str,
    form: SupplementInput,
    files: Sequence[StoredAttachment],
    previous: SettlementRevision | None,
    *,
    record_id: str,
) -> SettlementRevision:
    workspace = context.selected_workspace()
    actor = db.get(User, context.user_id) if context.user_id is not None else None
    if actor is None:
        raise HTTPException(403, "当前账号无权补录")
    version, retained = _validate_revision(db, context, record_key, form, len(files), previous)
    basis = {
        name: getattr(form, name)
        if getattr(form, name) is not None
        else getattr(previous, name, None)
        for name in ("due_date", "trigger_date", "payment_node", "confirmed_amount")
    }
    for entry in files:
        attachment = SettlementAttachment(
            workspace_id=workspace,
            record_key=record_key,
            filename=entry.filename,
            object_key=entry.object_key,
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
    # 结算键包含来源指纹，不可逆推出合同原单。仅将已核准的原单键交给本事务观察者。
    inspect(saved).info["source_record_id"] = record_id
    db.add(saved)
    db.flush()
    audit(
        db, actor.id, workspace, "analytics.settlement.supplement", saved.id,
        before={"version": version, "record_id": previous.id if previous else None},
        after={"version": saved.version, "record_id": saved.id},
    )
    return saved


def save_supplement(
    record_id: str,
    request: Request,
    db: Session,
    context: PermissionContext,
    form: SupplementInput,
    credentials: HTTPAuthorizationCredentials | None,
    files: Sequence[AttachmentContent] = (),
) -> None:
    workspace = context.selected_workspace()
    storage: StorageProvider = request.app.state.storage_provider
    uploaded: list[StoredAttachment] = []
    committed_identity = None
    try:
        if files:
            db.rollback()
        for entry in files:
            # 每份附件单独核对授权与版本，然后结束事务再写对象。
            current, record_key, previous = _authorized_supplement_entry(
                record_id, request, db, context, credentials,
            )
            _validate_revision(db, current, record_key, form, len(files), previous)
            db.rollback()
            key = f"analytics-settlement/{uuid4().hex}"
            uploaded.append(StoredAttachment(entry.filename, key))
            storage.put(NAMESPACE, workspace, key, entry.content)
        saved = stage_supplement(record_id, request, db, context, form, credentials, uploaded)
        committed_identity = (saved.id, saved.record_key, saved.version, saved.created_at)
        db.commit()
    except Exception as error:
        db.rollback()
        if committed_identity is not None:
            revision_id, record_key, expected_version, created_at = committed_identity
            try:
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
                raise HTTPException(503, "暂时无法确认保存结果，请查看补录历史") from None
            if persisted is not None:
                return
            # 提交回执未能证实，按原有规则保留可能已生效的结算凭证。
            raise HTTPException(503, "暂时无法确认保存结果，请查看补录历史") from None
        for entry in uploaded:
            try:
                storage.delete(NAMESPACE, workspace, entry.object_key)
            except STORAGE_ERRORS:
                getLogger(__name__).warning("清理未生效的结算依据附件失败")
        if isinstance(error, STORAGE_ERRORS):
            raise HTTPException(503, "附件暂时无法保存，请稍后重试") from None
        if isinstance(error, SQLAlchemyError):
            raise HTTPException(503, "结算依据暂时无法保存，请稍后重试") from None
        raise
