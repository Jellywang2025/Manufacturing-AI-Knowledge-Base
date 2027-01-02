"""核实登记当前原件用途。只记录人工决定及其已核识别依据。"""

from collections.abc import Callable

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.decision_ports import fresh_actor
from app.exploration_asset import DocumentPurpose
from app.modules.knowledge.contract_projection_service import (
    CONTRACT_LABEL,
    lock_contract_confirmation,
    original_contract,
)
from app.modules.knowledge.models import Document
from app.modules.knowledge.ocr_release import number_anchor_text
from app.modules.knowledge.permissions import (
    MANAGE,
    READ,
    current_operation_condition,
    readable_documents,
)
from app.modules.knowledge.qa_index import Stamp, source_stamps
from app.modules.knowledge.qa_material import lock_material
from app.modules.knowledge.qa_models import ContractLink
from app.modules.knowledge.review_extraction import page_lines, quality_issue, valid_contract_number
from app.modules.knowledge.review_models import FormalEvidence, RecognitionJob, ReviewFact
from app.modules.knowledge.review_types import RecognitionPage
from app.modules.knowledge.schemas import DocumentPurposeInput
from app.modules.knowledge.service import NO_STORE
from app.modules.system.audit import audit
from app.modules.system.models import utc_now

CHANGED = "资料原件、版本或识别依据已变化，请重新打开原页核对"
CONTRACT_ONLY = "该资料已有合同依据，只能登记为合同"
REGISTERED = "knowledge.document.purpose"
DENIED = "knowledge.document.purpose.denied"


class PurposeRefused(HTTPException):
    def __init__(self, detail: str, status_code: int = 409) -> None:
        super().__init__(status_code, detail, headers=NO_STORE)


def managed_space(db: Session, context: PermissionContext, document_id: int) -> int:
    if context.is_fde_admin or not (context.allows(MANAGE) and context.allows(READ)):
        raise PurposeRefused("当前账号不能登记资料用途", 403)
    space = db.scalar(
        readable_documents(context).with_only_columns(Document.space_id).where(
            Document.id == document_id, current_operation_condition(context, MANAGE),
        )
    )
    if space is None:
        raise PurposeRefused("未找到可访问的资料", 404)
    return space


def source_stamp(
    db: Session, context: PermissionContext, document_id: int, space_id: int,
) -> Stamp | None:
    return source_stamps(
        db, context.selected_workspace(), {document_id}, context, space_id,
    ).get(document_id)


def recognition_pages(
    db: Session, document_id: int, stamp: Stamp,
) -> tuple[RecognitionJob, list[RecognitionPage]]:
    job = db.get(RecognitionJob, document_id, populate_existing=True)
    if (
        job is None or job.status != "READY" or not job.pages
        or stamp.recognition_id <= 0 or job.worker_task_id != stamp.recognition_id
    ):
        raise PurposeRefused(CHANGED)
    try:
        pages = [RecognitionPage.model_validate(page) for page in job.pages]
    except ValidationError:
        raise PurposeRefused(CHANGED) from None
    return job, pages


def has_contract_origin(
    db: Session, document_id: int, recognition: RecognitionJob, pages: list[RecognitionPage],
) -> bool:
    if db.get(ContractLink, document_id, populate_existing=True) is not None:
        return True
    corrected_number = db.scalar(
        select(FormalEvidence.data["value"].as_string())
        .join(ReviewFact, ReviewFact.current_evidence_id == FormalEvidence.id)
        .where(
            FormalEvidence.document_id == document_id, FormalEvidence.field == "contract_number",
            ReviewFact.document_id == document_id, ReviewFact.field == "contract_number",
            ReviewFact.active,
        ),
    )
    if corrected_number and valid_contract_number(corrected_number):
        return True
    # 仅采合同登记字段所在的原页框。普通段落提及合同或编号不构成依据。
    for page in pages:
        for line in page_lines(page):
            label = CONTRACT_LABEL.fullmatch(line.text)
            if (
                label and valid_contract_number(number_anchor_text(label["value"]))
                and not quality_issue(line.sources)
            ):
                return True
    # 沿用既有台账自动关联所需的原件编号和签约方，保留旧识别代次的合同边界。
    return original_contract(recognition.pages) is not None


def register(
    db: Session, context: PermissionContext, document_id: int, command: DocumentPurposeInput, *,
    authorize: Callable[[], PermissionContext],
) -> None:
    actor = context.user_id
    workspace = context.selected_workspace()
    if context.credential_type != "web" or actor is None:
        raise HTTPException(403, "请使用有效的工作台身份", headers=NO_STORE)

    audit_resource = None
    try:
        space = managed_space(db, context, document_id)
        initial = source_stamp(db, context, document_id, space)
        lock_contract_confirmation(db, workspace)
        lock_material(db, workspace, space, {document_id})
        current = fresh_actor(db, context, MANAGE, enterprise_only=True)
        # 等待业务锁后复核来请求凭证的时效，操作范围仍由原会话上限约束。
        authorize()
        if current.selected_workspace() != workspace or current.user_id != actor:
            raise HTTPException(403, "当前账号的授权身份已变化", headers=NO_STORE)
        if managed_space(db, current, document_id) != space:
            raise PurposeRefused("未找到可访问的资料", 404)
        audit_resource = document_id
        if not command.reviewed:
            raise PurposeRefused("请先核对原页并明确确认")
        current_stamp = source_stamp(db, current, document_id, space)
        if (
            current_stamp is None or current_stamp != initial
            or current_stamp.document_version != command.version
        ):
            raise PurposeRefused(CHANGED)
        recognition, pages = recognition_pages(db, document_id, current_stamp)
        existing = db.scalar(
            select(DocumentPurpose).where(DocumentPurpose.document_id == document_id)
            .execution_options(populate_existing=True),
        )
        if existing is not None and existing.workspace_id != workspace:
            raise PurposeRefused("未找到可访问的资料", 404)
        if command.purpose == "general" and (
            (existing is not None and existing.purpose == "contract")
            or has_contract_origin(db, document_id, recognition, pages)
        ):
            raise PurposeRefused(CONTRACT_ONLY)
        same_registration = (
            existing is not None and existing.purpose == command.purpose
            and (existing.recognition_id, existing.document_version, existing.fact_revision) == current_stamp
        )
        # 同用途同依据再次确认仍留审计，原核验人继续为已保存路径提供依据。
        if not same_registration:
            if existing is None:
                existing = DocumentPurpose(document_id=document_id, workspace_id=workspace)
                db.add(existing)
            existing.actor_id = actor
            existing.purpose = command.purpose
            existing.document_version = current_stamp.document_version
            existing.recognition_id = current_stamp.recognition_id
            existing.fact_revision = current_stamp.fact_revision
            existing.updated_at = utc_now()
    except PurposeRefused:
        db.rollback()
        audit(db, actor, workspace, DENIED, audit_resource)
        db.commit()
        raise

    audit(db, actor, workspace, REGISTERED, document_id)
    db.commit()
