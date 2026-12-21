from datetime import datetime

from fastapi import HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import and_, insert, literal, or_, select
from sqlalchemy.orm import Session

from app.core.pagination import HistoryFilters, Page
from app.core.policy import (
    PermissionContext,
    active_department_condition,
    active_user_condition,
    current_web_credential_condition,
)
from app.modules.analytics.playbook_access import ScopeEnvelope, verify_scope
from app.modules.analytics.playbook_evidence import (
    DocumentEvidence,
    current_document_ids,
    lock_documents,
    share_has_restrictions,
)
from app.modules.analytics.playbook_service import (
    ADVICE,
    RECEIVABLES_DOMAIN,
    RESTRICTED_NOTICE,
    AnalysisResult,
)
from app.modules.analytics.report_models import (
    AnalysisReport,
    AnalysisRun,
    ReportGrant,
    RevokedReportRecipient,
)
from app.modules.knowledge.permissions import current_operation_condition
from app.modules.system.models import (
    AuditLog,
    Department,
    Role,
    RolePermission,
    User,
    UserRole,
    as_utc,
    utc_now,
)
from app.modules.system.service import audit, lock_organization

REPORT_READ = "analytics:report:read"
SHARE_ACTION = "analytics.report.share"
REVOKE_ACTION = "analytics.report.revoke"
DELETE_ACTION = "analytics.report.delete"
REPORT_UNAVAILABLE = "当前可查范围没有此报告"
DATA_SCOPE_NOTICE = "报告包含超出当前可查范围的经营数据，本次仅显示报告信息。"
SHARE_RISK = "报告引用了受限合同条款。请核对分享对象并确认风险。报告分享不授予合同原件查阅权限。"


class ReportSummary(BaseModel):
    id: int
    title: str
    scene: str
    generated_at: datetime
    saved_at: datetime
    can_share: bool


class ReportDetail(ReportSummary):
    snapshot: AnalysisResult | None
    data_notice: str | None = None


class ShareOption(BaseModel):
    id: int
    name: str


class ShareOptions(BaseModel):
    users: list[ShareOption]
    departments: list[ShareOption]


def actor(context: PermissionContext) -> int:
    if context.user_id is None:
        raise HTTPException(403, "请使用工作台账号")
    return context.user_id


def record_run(db: Session, context: PermissionContext, result: AnalysisResult) -> int:
    run = AnalysisRun(
        workspace_id=context.selected_workspace(),
        user_id=actor(context),
        scene=result.scene,
        generated_at=result.generated_at,
        snapshot=result.model_dump(mode="json"),
        data_scope=ScopeEnvelope.from_context(context).model_dump(mode="json"),
    )
    db.add(run)
    db.flush()
    return run.id


def eligible_scene(context: PermissionContext):
    return or_(
        AnalysisRun.scene != "receivables", current_operation_condition(context, RECEIVABLES_DOMAIN)
    )


def recipient_grant(context: PermissionContext):
    workspace_id, user_id = context.selected_workspace(), actor(context)
    current_department = (
        select(User.dept_id)
        .where(User.id == user_id, User.workspace_id == workspace_id, ~User.must_change_password)
        .scalar_subquery()
    )
    return select(ReportGrant.report_id).where(
        ReportGrant.report_id == AnalysisReport.id,
        or_(
            and_(ReportGrant.target_type == "user", ReportGrant.target_id == user_id),
            and_(
                ReportGrant.target_type == "department", ReportGrant.target_id == current_department
            ),
        ),
    )


def scoped_reports(context: PermissionContext):
    return (
        select(AnalysisReport)
        .join(
            AnalysisRun,
            and_(
                AnalysisRun.id == AnalysisReport.run_id,
                AnalysisRun.workspace_id == AnalysisReport.workspace_id,
                AnalysisRun.user_id == AnalysisReport.user_id,
            ),
        )
        .where(
            AnalysisReport.workspace_id == context.selected_workspace(),
            current_operation_condition(context, REPORT_READ),
            current_web_credential_condition(context),
            eligible_scene(context),
        )
    )


def visible_reports(context: PermissionContext):
    shared = recipient_grant(context).where(ReportGrant.revoked_at.is_(None)).exists()
    return scoped_reports(context).where(
        AnalysisReport.deleted_at.is_(None),
        or_(AnalysisReport.user_id == actor(context), shared),
    )


def summary(
    report: AnalysisReport, scene: str, generated_at: datetime, context: PermissionContext
) -> ReportSummary:
    return ReportSummary(
        id=report.id,
        title=report.title,
        scene=scene,
        generated_at=as_utc(generated_at),
        saved_at=as_utc(report.saved_at),
        can_share=report.user_id == context.user_id,
    )


def list_reports(
    db: Session, context: PermissionContext, filters: HistoryFilters, page: Page, response: Response,
) -> list[ReportSummary]:
    verify_scope(db, context)
    query = filters.apply(
        visible_reports(context).add_columns(AnalysisRun.scene, AnalysisRun.generated_at),
        at=AnalysisReport.saved_at, status=AnalysisRun.scene, actor=AnalysisReport.user_id,
        text=(AnalysisReport.title,),
    )
    return [
        summary(report, scene, generated_at, context)
        for report, scene, generated_at in page.rows(db, query, response, AnalysisReport.id.desc())
    ]


def save_report(
    db: Session, context: PermissionContext, analysis_id: int, title: str
) -> ReportSummary:
    workspace_id, user_id = context.selected_workspace(), actor(context)
    verify_scope(db, context)
    run = db.scalar(
        select(AnalysisRun).where(
            AnalysisRun.id == analysis_id,
            AnalysisRun.workspace_id == workspace_id,
            AnalysisRun.user_id == user_id,
            current_operation_condition(context, REPORT_READ),
            eligible_scene(context),
        )
    )
    if run is None:
        raise HTTPException(404, "当前可查范围没有这次分析")
    require_snapshot_scope(context, run)
    report = AnalysisReport(workspace_id=workspace_id, user_id=user_id, run_id=run.id, title=title)
    db.add(report)
    db.flush()
    return summary(report, run.scene, run.generated_at, context)


def require_report(
    db: Session,
    context: PermissionContext,
    report_id: int,
    *,
    owner: bool = False,
    lock: bool = False,
    for_read: bool = False,
) -> tuple[AnalysisReport, AnalysisRun]:
    query = visible_reports(context).where(AnalysisReport.id == report_id)
    if owner:
        query = query.where(AnalysisReport.user_id == actor(context))
    if lock or for_read:
        query = query.with_for_update(of=AnalysisReport, read=for_read)
    row = db.execute(query.add_columns(AnalysisRun)).one_or_none()
    if row is None:
        if not owner and db.scalar(
            scoped_reports(context).join(RevokedReportRecipient).with_only_columns(AnalysisReport.id)
            .where(AnalysisReport.id == report_id, RevokedReportRecipient.user_id == actor(context))
        ) is not None:
            raise HTTPException(403, REPORT_UNAVAILABLE)
        raise HTTPException(404, REPORT_UNAVAILABLE)
    return row[0], row[1]


def read_report(db: Session, context: PermissionContext, report_id: int) -> ReportDetail:
    report, run = require_report(db, context, report_id, for_read=True)
    # 行锁等待之后，重新读取独立授权行及当前岗位条件。
    report, run = require_report(db, context, report_id)
    metadata = summary(report, run.scene, run.generated_at, context).model_dump()
    if not can_read_snapshot(context, run):
        verify_scope(db, context)
        require_report(db, context, report_id)
        return ReportDetail(**metadata, snapshot=None, data_notice=DATA_SCOPE_NOTICE)
    result = AnalysisResult.model_validate(run.snapshot)
    ids = {row.document_id for row in result.evidence if isinstance(row, DocumentEvidence)}
    lock_documents(db, context.selected_workspace(), ids)
    verify_scope(db, context)
    require_report(db, context, report_id)
    allowed = current_document_ids(db, context, ids)
    if ids - allowed:
        retained = [
            (index, row)
            for index, row in enumerate(result.evidence)
            if not isinstance(row, DocumentEvidence) or row.document_id in allowed
        ]
        result.evidence = [row for _, row in retained]
        if result.attribution is not None:
            indices = {old: new for new, (old, _) in enumerate(retained)}
            result.attribution.evidence_indices = [
                indices[index] for index in result.attribution.evidence_indices if index in indices
            ]
        result.evidence_notice = RESTRICTED_NOTICE
        # 历史归因可能关联已无权阅读的文档，统一回落到公开的场景跟进动作。
        result.narrative = ADVICE[result.scene]
    return ReportDetail(**metadata, snapshot=result)


def can_read_snapshot(context: PermissionContext, run: AnalysisRun) -> bool:
    return ScopeEnvelope.from_context(context).covers(ScopeEnvelope.model_validate(run.data_scope))


def require_snapshot_scope(context: PermissionContext, run: AnalysisRun) -> None:
    if not can_read_snapshot(context, run):
        raise HTTPException(403, "当前经营数据范围无法覆盖该分析")


def recipient_permission(workspace_id: int, permission: str):
    return (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .join(RolePermission, RolePermission.role_id == Role.id)
        .where(
            UserRole.user_id == User.id,
            Role.workspace_id == workspace_id,
            Role.is_active,
            Role.deleted_at.is_(None),
            RolePermission.permission_code == permission,
        )
        .exists()
    )


def report_recipient_condition(workspace_id: int):
    return and_(active_user_condition(), recipient_permission(workspace_id, REPORT_READ))


def share_options(db: Session, context: PermissionContext, report_id: int) -> ShareOptions:
    verify_scope(db, context)
    _, run = require_report(db, context, report_id, owner=True)
    require_snapshot_scope(context, run)
    workspace_id = context.selected_workspace()
    users = db.execute(
        select(User.id, User.username)
        .where(
            User.workspace_id == workspace_id,
            User.id != actor(context),
            report_recipient_condition(workspace_id),
        )
        .order_by(User.username)
    )
    departments = db.execute(
        select(Department.id, Department.name)
        .where(
            Department.workspace_id == workspace_id,
            active_department_condition(workspace_id, Department.id),
        )
        .order_by(Department.name, Department.id)
    )
    return ShareOptions(
        users=[ShareOption(id=key, name=name) for key, name in users],
        departments=[ShareOption(id=key, name=name) for key, name in departments],
    )


def share(
    db: Session,
    context: PermissionContext,
    report_id: int,
    user_ids: set[int],
    department_ids: set[int],
    acknowledged: bool,
) -> None:
    report, run = require_report(db, context, report_id, owner=True, lock=True)
    require_snapshot_scope(context, run)
    workspace_id = context.selected_workspace()
    if not (user_ids or department_ids):
        raise HTTPException(422, "请选择分享人员或部门")
    result = AnalysisResult.model_validate(run.snapshot)
    docs = [row for row in result.evidence if isinstance(row, DocumentEvidence)]
    ids = {row.document_id for row in docs}
    # 等待组织事务时不占用工作空间行，再按资料和用户的固定顺序取锁。
    lock_organization(db, workspace_id)
    lock_documents(db, workspace_id, ids)
    context = verify_scope(db, context, recipient_ids=user_ids)
    report, run = require_report(db, context, report_id, owner=True)
    require_snapshot_scope(context, run)
    users = set(
        db.scalars(
            select(User.id).where(
                User.workspace_id == workspace_id,
                User.id.in_(user_ids),
                User.id != actor(context),
                report_recipient_condition(workspace_id),
            )
        )
    )
    departments = set(
        db.scalars(
            select(Department.id).where(
                Department.workspace_id == workspace_id,
                Department.id.in_(department_ids),
                active_department_condition(workspace_id, Department.id),
            )
        )
    )
    if users != user_ids or departments != department_ids:
        raise HTTPException(422, "部分分享对象不可用，请重新选择")
    # 当时的保护标记保留，权限后来收紧仍然重新要求确认。
    restricted = any(row.restricted for row in docs) or share_has_restrictions(
        db,
        context,
        ids,
        users,
        department=bool(departments),
    )
    if restricted and not acknowledged:
        raise HTTPException(409, SHARE_RISK)
    grants = {(row.target_type, row.target_id): row for row in report_grants(db, report.id)}
    existing = {key for key, row in grants.items() if row.revoked_at is None}
    selected = {("user", key) for key in users} | {("department", key) for key in departments}
    new = selected - existing
    for target_type, target_id in sorted(new):
        row = grants.get((target_type, target_id))
        if row is None:
            db.add(
                ReportGrant(
                    report_id=report.id,
                    target_type=target_type,
                    target_id=target_id,
                    acknowledged=acknowledged,
                )
            )
        else:
            row.revoked_at = None
            row.granted_at = utc_now()
            row.acknowledged = acknowledged
    if new:
        audit(
            db,
            context.user_id,
            workspace_id,
            SHARE_ACTION,
            report.id,
            before={key: list(ids) for key, ids in grant_ids(existing).items()},
            after={key: list(ids) for key, ids in grant_ids(existing | new).items()},
        )


def report_grants(db: Session, report_id: int, *, active: bool = False) -> list[ReportGrant]:
    query = select(ReportGrant).where(ReportGrant.report_id == report_id)
    if active:
        query = query.where(ReportGrant.revoked_at.is_(None))
    return list(db.scalars(query))


def grant_ids(grants: set[tuple[str, int]]) -> dict[str, list[int]]:
    return {
        "user_ids": sorted(key for kind, key in grants if kind == "user"),
        "department_ids": sorted(key for kind, key in grants if kind == "department"),
    }


def shared_with(db: Session, context: PermissionContext, report_id: int) -> ShareOptions:
    report, _ = require_report(db, context, report_id, owner=True, for_read=True)
    context = verify_scope(db, context)
    require_report(db, context, report_id, owner=True)
    ids = grant_ids(
        {(row.target_type, row.target_id) for row in report_grants(db, report.id, active=True)}
    )
    workspace = context.selected_workspace()
    # 列出仍登记的授权对象，包括转岗或停用但尚未被撤回的对象。
    users = db.execute(
        select(User.id, User.username)
        .where(User.workspace_id == workspace, User.id.in_(ids["user_ids"]))
        .order_by(User.username, User.id)
    )
    departments = db.execute(
        select(Department.id, Department.name)
        .where(Department.workspace_id == workspace, Department.id.in_(ids["department_ids"]))
        .order_by(Department.name, Department.id)
    )
    return ShareOptions(
        users=[ShareOption(id=key, name=name) for key, name in users],
        departments=[ShareOption(id=key, name=name) for key, name in departments],
    )


def record_revoked_recipients(
    db: Session, report: AnalysisReport, scene: str, ids: dict[str, list[int]],
) -> None:
    # 撤回后只对当时确实可见的个人保留中性拒绝，部门后来加入的人不应看到差异。
    recorded = select(RevokedReportRecipient.user_id).where(
        RevokedReportRecipient.report_id == report.id,
        RevokedReportRecipient.user_id == User.id,
    ).exists()
    recipients = select(literal(report.id), User.id).where(
        User.workspace_id == report.workspace_id,
        User.id != report.user_id,
        or_(User.id.in_(ids["user_ids"]), User.dept_id.in_(ids["department_ids"])),
        report_recipient_condition(report.workspace_id),
        ~recorded,
    )
    if scene == "receivables":
        recipients = recipients.where(recipient_permission(report.workspace_id, RECEIVABLES_DOMAIN))
    db.execute(insert(RevokedReportRecipient).from_select(["report_id", "user_id"], recipients))


def change_report_access(
    db: Session, context: PermissionContext, report_id: int, *, delete: bool
) -> None:
    require_report(db, context, report_id, owner=True, lock=True)
    lock_organization(db, context.selected_workspace())
    context = verify_scope(db, context)
    report, run = require_report(db, context, report_id, owner=True)
    active = report_grants(db, report.id, active=True)
    if not (active or delete):
        return
    before = grant_ids({(row.target_type, row.target_id) for row in active})
    if active:
        record_revoked_recipients(db, report, run.scene, before)
    now = utc_now()
    for grant in active:
        grant.revoked_at = now
    if delete:
        report.deleted_at = now
    # 这两类审计只记录授权目标编号，保留清单供全局历史按事件读取。
    db.add(
        AuditLog(
            user_id=context.user_id,
            workspace_id=context.selected_workspace(),
            action=DELETE_ACTION if delete else REVOKE_ACTION,
            resource_id=report.id,
            diff={
                "before": before,
                "after": grant_ids(set()),
            },
        )
    )
