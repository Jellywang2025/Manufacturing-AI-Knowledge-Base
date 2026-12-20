from datetime import datetime
from functools import partial
from typing import Any, Literal

from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, require_current_web_session, require_fde_admin
from app.modules.analytics import supplement_service
from app.modules.analytics.schemas import SupplementInput
from app.modules.fde_checklist.attachment_transfer import transfer_archive_attachment
from app.modules.fde_checklist.service import WorkspaceChecklist
from app.modules.knowledge import service as knowledge
from app.modules.knowledge.attachment_transfer import TransferInput
from app.modules.knowledge.document_acl_service import stage_document_acl
from app.modules.knowledge.permissions import UPLOAD
from app.modules.knowledge.qa_models import AttachmentTransfer
from app.modules.knowledge.schemas import AccessInput
from app.modules.knowledge.web_upload_authority import current_upload_authority
from app.modules.mcp_server.models import GovernanceDraft
from app.modules.mcp_server.publication_service import stage_publication
from app.modules.mcp_server.schemas import PublicationInput
from app.modules.ontology.mapping_schemas import Draft
from app.modules.ontology.mapping_service import activate_mapping
from app.modules.ontology.ruling_schemas import CardInput
from app.modules.ontology.ruling_service import stage_card
from app.modules.ontology.ruling_sources import active_mapping
from app.modules.system.models import User, as_utc, utc_now
from app.modules.system.schemas import Id, Input
from app.modules.system.service import audit
from app.web_authority import current_web_authority

type Decision = Literal["confirm", "reject"]


class MappingProposal(Input):
    mapping: Draft


class ReviewedMapping(MappingProposal):
    base_mapping_version_id: int = Field(ge=0)


class RulingProposal(Input):
    card: CardInput


class SettlementProposal(SupplementInput):
    record_id: str = Field(min_length=1, max_length=256)


class AccessProposal(Input):
    document_id: Id
    acl: AccessInput


class ReviewedAccess(AccessProposal):
    filename: str


class TransferProposal(TransferInput):
    attachment_id: Id


class ReviewedTransfer(TransferProposal):
    source_object_id: str
    filename: str
    space_name: str


class PublicationProposal(Input):
    published: bool = Field(strict=True)


PROPOSALS = {
    "mapping": (MappingProposal, "生效对象与表映射"),
    "ruling": (RulingProposal, "创建指标口径裁决卡"),
    "settlement": (SettlementProposal, "补录结算依据"),
    "acl": (AccessProposal, "变更文档阅读范围"),
    "transfer": (TransferProposal, "转存过程附件到企业空间"),
    "publication": (PublicationProposal, "调整企业 MCP 发布状态"),
}
DRAFT_SCHEMA = {
    **{kind: item[0] for kind, item in PROPOSALS.items()},
    "mapping": ReviewedMapping,
    "acl": ReviewedAccess,
    "transfer": ReviewedTransfer,
}
DRAFT_TOOLS = {
    "fde_draft_mapping": "mapping",
    "fde_draft_ruling": "ruling",
    "fde_draft_settlement": "settlement",
    "fde_draft_document_acl": "acl",
    "fde_draft_archive_transfer": "transfer",
    "fde_draft_publication": "publication",
}


class DraftSummary(BaseModel):
    id: int
    kind: str
    title: str
    status: str
    created_at: datetime
    review_url: str


class DraftDetail(DraftSummary):
    arguments: dict[str, Any]
    decided_at: datetime | None
    applied_document_id: int | None = None


def summary(draft: GovernanceDraft) -> DraftSummary:
    return DraftSummary(
        id=draft.id,
        kind=draft.kind,
        title=PROPOSALS[draft.kind][1],
        status=draft.status,
        created_at=as_utc(draft.created_at),
        review_url=f"/services/mcp/fde?workspace={draft.workspace_id}&draft={draft.id}",
    )


def detail(db: Session, draft: GovernanceDraft) -> DraftDetail:
    arguments = {key: value for key, value in draft.arguments.items() if key != "source_object_id"}
    if draft.kind == "acl":
        arguments["acl"] = {
            key: value for key, value in arguments["acl"].items() if key != "revision"
        }
    elif draft.kind == "transfer":
        arguments.pop("revision", None)
    applied_document_id = None
    if draft.kind == "transfer" and draft.status == "CONFIRMED":
        receipt = db.get(AttachmentTransfer, (arguments["attachment_id"], arguments["space_id"]))
        if receipt is not None:
            applied_document_id = receipt.document_id
    return DraftDetail(
        **summary(draft).model_dump(),
        arguments=arguments,
        decided_at=as_utc(draft.decided_at) if draft.decided_at else None,
        applied_document_id=applied_document_id,
    )


def save_proposal(
    request: Request,
    db: Session,
    context: PermissionContext,
    token_id: int,
    kind: str,
    form: BaseModel,
) -> DraftSummary:
    # 记录所见文件授权版本，避免网页确认覆盖其后已经修改的权限。
    workspace = context.selected_workspace()
    if isinstance(form, MappingProposal):
        previous = active_mapping(db, workspace)
        form = ReviewedMapping(
            mapping=form.mapping, base_mapping_version_id=previous.id if previous else 0
        )
    elif isinstance(form, SettlementProposal) and form.base_version is None:
        with supplement_service.overview_source(request, db, context) as warehouse:
            contract = supplement_service.visible_record(db, warehouse, form.record_id)
            previous_basis = next(
                iter(supplement_service.revisions_for(db, context, contract.settlement_key)), None
            )
            form.base_version = previous_basis.version if previous_basis else 0
    elif isinstance(form, AccessProposal):
        # 先锁住当前文档，授权信息及其版本在同一份快照中读取。
        document = knowledge.editable_document(db, context, form.document_id, lock=True)
        knowledge.verify_targets(db, context, form.acl)
        if form.acl.revision is None:
            form.acl.revision = knowledge.read_acl(db, document).revision
        form = ReviewedAccess(
            document_id=form.document_id, acl=form.acl, filename=document.filename
        )
    elif isinstance(form, TransferProposal):
        space = knowledge.space_for(db, context, form.space_id, operation=UPLOAD)
        knowledge.verify_targets(db, context, form)
        checklist = WorkspaceChecklist(
            db, workspace, context.user_id, request.app.state.storage_provider
        )
        attachment = checklist.locked_attachment(form.attachment_id)
        form.allow_download = form.allow_download is True
        form = ReviewedTransfer(
            **form.model_dump(),
            source_object_id=attachment.object_id,
            filename=attachment.filename,
            space_name=space.name,
        )
    draft = GovernanceDraft(
        workspace_id=workspace,
        token_id=token_id,
        kind=kind,
        arguments=form.model_dump(
            mode="json", exclude_unset=not isinstance(form, (AccessProposal, TransferProposal))
        ),
    )
    db.add(draft)
    db.flush()
    return summary(draft)


def find_draft(
    db: Session, workspace: int, draft_id: int, *, lock: bool = False
) -> GovernanceDraft:
    query = select(GovernanceDraft).where(
        GovernanceDraft.workspace_id == workspace, GovernanceDraft.id == draft_id
    )
    draft = db.scalar(
        query.with_for_update().execution_options(populate_existing=True) if lock else query
    )
    if draft is None:
        raise HTTPException(404, "当前工作空间中找不到该草案")
    return draft


def require_current_admin(db: Session, context: PermissionContext) -> User:
    if context.credential_type != "web":
        raise HTTPException(403, "此操作需要使用工作台账号登录")
    user = db.scalar(
        select(User)
        .where(User.id == context.user_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    require_current_web_session(context, user)
    if user is None or not user.is_fde_admin or user.must_change_password:
        raise HTTPException(403, "此操作仅向 FDE 超管开放")
    return user


def require_draft_authority(
    request: Request, db: Session, context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
) -> User:
    user = require_current_admin(db, context)
    require_fde_admin(current_web_authority(request, db, context, credentials))
    return user


def decide(
    request: Request,
    db: Session,
    context: PermissionContext,
    draft_id: int,
    decision: Decision,
    credentials: HTTPAuthorizationCredentials | None,
    warning_revision: str | None = None,
) -> DraftDetail:
    require_fde_admin(current_web_authority(request, db, context, credentials))
    workspace = context.selected_workspace()
    target_status = "CONFIRMED" if decision == "confirm" else "REJECTED"
    draft = find_draft(db, workspace, draft_id)
    if draft.status == target_status:
        require_draft_authority(request, db, context, credentials)
        return detail(db, draft)
    form = DRAFT_SCHEMA[draft.kind].model_validate(draft.arguments)

    def pending_decision() -> tuple[User, GovernanceDraft]:
        user = require_draft_authority(request, db, context, credentials)
        current = find_draft(db, workspace, draft_id, lock=True)
        if current.status != "PENDING":
            raise HTTPException(409, "该草案已经处理")
        return user, current

    def stage_decision() -> None:
        user, current = pending_decision()
        before = {"status": current.status, "kind": current.kind, "draft_id": current.id}
        current.status = target_status
        decided_at = utc_now()
        current.decided_at = decided_at
        current.decided_by = user.id
        audit(
            db, user.id, workspace, f"mcp.fde.draft.{decision}", current.id,
            fde_mcp_token_id=current.token_id,
            before=before,
            after={
                "status": current.status, "kind": current.kind, "draft_id": current.id,
                "decided_by": user.id, "decided_at": decided_at.isoformat(),
            },
        )

    if decision == "confirm" and isinstance(form, ReviewedTransfer):
        def check_transfer() -> None:
            pending_decision()

        checklist = WorkspaceChecklist(
            db, workspace, context.user_id, request.app.state.storage_provider
        )
        settings = TransferInput.model_validate(
            form.model_dump(exclude={"attachment_id", "source_object_id", "filename", "space_name"})
        )
        transfer_archive_attachment(
            checklist,
            context,
            form.attachment_id,
            settings,
            authorize=partial(current_upload_authority, request, db, context, credentials, admin=True),
            check_transfer=check_transfer,
            before_transfer=stage_decision,
            expected_object_id=form.source_object_id,
        )
    else:
        stage_decision()
        if decision == "confirm":
            # 正式入口的空间写锁先于草案审计的外键键锁，避免两个事务同时升级锁。
            with db.no_autoflush:
                apply_proposal(request, db, context, credentials, form, warning_revision)
        db.commit()
    return detail(db, draft)


def apply_proposal(
    request: Request,
    db: Session,
    context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
    form: BaseModel,
    warning_revision: str | None,
) -> None:
    def authorize() -> PermissionContext:
        return require_fde_admin(current_web_authority(request, db, context, credentials))

    # 正式业务入口继续掌握各自的校验、版本规则和审计。它们在同一事务提交草案终态。
    if isinstance(form, ReviewedMapping):
        activate_mapping(
            form.mapping,
            request,
            db,
            context,
            credentials,
            expected_version=form.base_mapping_version_id,
        )
    elif isinstance(form, RulingProposal):
        stage_card(form.card, request, db, context, authorize=authorize)
    elif isinstance(form, SettlementProposal):
        basis = SupplementInput.model_validate(
            form.model_dump(exclude={"record_id"}, exclude_unset=True)
        )
        supplement_service.stage_supplement(form.record_id, request, db, context, basis, credentials)
    elif isinstance(form, AccessProposal):
        stage_document_acl(form.document_id, form.acl, context, db, authorize=authorize)
    elif isinstance(form, PublicationProposal):
        publication = PublicationInput(
            published=form.published,
            confirm_warnings=warning_revision is not None,
            warning_revision=warning_revision,
        )
        stage_publication(publication, request, db, context, credentials)
    else:
        raise HTTPException(409, "该草案不支持确认")
