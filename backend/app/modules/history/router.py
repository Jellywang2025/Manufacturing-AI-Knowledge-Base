from dataclasses import replace
from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, JsonValue
from sqlalchemy import Integer, String, case, cast, func, literal, null, select, union_all
from sqlalchemy.orm import Session, aliased

from app.core.pagination import Filters, ListPage, counted_page
from app.core.policy import (
    PermissionContext,
    WebContext,
    current_web_credential_condition,
    current_web_operation_condition,
)
from app.infra.db import Database
from app.modules.analytics.models import SettlementRevision
from app.modules.analytics.overview_service import business_date
from app.modules.analytics.report_models import AnalysisReport, AnalysisRun
from app.modules.analytics.report_service import REPORT_READ, visible_reports
from app.modules.analytics.schemas import READ as OVERVIEW_READ
from app.modules.analytics.schemas import SupplementView
from app.modules.analytics.supplement_service import history_views
from app.modules.exploration import history_projection as exploration_history
from app.modules.external_actions import history_projection as actions_history
from app.modules.external_actions.access import READ as ACTION_READ
from app.modules.external_actions.access import open_snapshot
from app.modules.external_actions.ledger_read import LedgerScope, verified_read
from app.modules.harness import history_projection as harness_history
from app.modules.im import history_projection as im_history
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_models import DataGap, DataGapSupplement, QualityRun
from app.modules.knowledge.contract_list_queries import (
    contract_rows,
    contract_warehouse,
    logical_contract_number,
)
from app.modules.knowledge.contract_projection_service import (
    BATCH_COMPLETED,
    contract_page_candidates,
    contract_projections,
    lock_mapping,
    require_contract_access,
    verify_mapping,
)
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import READ as KNOWLEDGE_READ
from app.modules.knowledge.permissions import current_operation_condition, readable_documents
from app.modules.knowledge.qa_history import visible_questions
from app.modules.knowledge.qa_models import Question
from app.modules.knowledge.review_models import CalibrationLog
from app.modules.margin import history_projection as margin_history
from app.modules.mcp_server.draft_service import PROPOSALS
from app.modules.mcp_server.models import GovernanceDraft
from app.modules.ontology.access import MAPPING_READ
from app.modules.ontology.facade import ontology_queries
from app.modules.ontology.mapping_sources import CatalogView
from app.modules.otc.history_projection import OTC_HISTORY_DETAILS, add_otc_history
from app.modules.rule_assets import history_projection as rule_history
from app.modules.system.audit_history import HistoryTimeSort, visible_audit
from app.modules.system.models import AuditLog, DataScope, as_utc
from app.modules.system.schemas import Id
from app.modules.transfer_pack import history_projection as transfer_history
from otc_domain_pack.mapping_schemas import Draft

router = APIRouter(tags=["变更与追溯总览"])

type Category = Literal[
    "quality", "batches", "mappings", "rulings", "governance_drafts",
    "supplements", "business", "audit",
]
BASE = "/api/v1"


class HistoryItem(BaseModel):
    category: Category
    kind: str
    id: int | str
    title: str
    status: str
    created_at: datetime
    actor_id: int | None
    parent_id: int | None
    detail_url: str


class HistoryPage(BaseModel):
    items: list[HistoryItem]
    total: int
    limit: int
    offset: int


DETAILS = {
    "quality_check": "/ingestion/quality/checks/{id}",
    "batch": "/ingestion/batches/{id}",
    "mapping_version": "/ontology/mappings/versions/{id}",
    "object_version": "/ontology/objects/{parent_id}/versions?version_id={id}",
    "form_entry": "/ontology/forms/{parent_id}/entries/{id}",
    "ruling_card": "/ontology/rulings/{id}",
    "ruling_version": "/ontology/rulings/{parent_id}/versions?version_id={id}",
    "metric_card": "/ontology/metrics/{id}",
    "metric_spec": "/ontology/metrics/specs/{id}",
    "metric_version": "/ontology/metrics/{parent_id}/versions?version_id={id}",
    "metric_snapshot": "/ontology/metrics/{parent_id}/snapshots?snapshot_id={id}",
    "governance_draft": "/services/mcp/fde/drafts/{id}",
    "data_gap_supplement": "/ingestion/data-gaps/{parent_id}/supplements?supplement_id={id}",
    "settlement_revision": "/workspaces/{workspace_id}/history/settlement-revisions/{id}",
    "ocr_calibration": "/knowledge/documents/{parent_id}/calibration-logs?log_id={id}",
    "report": "/analysis/reports/{id}",
    "report_share": "/analysis/reports/{parent_id}/share-history?event_id={id}",
    "question": "/knowledge/spaces/{parent_id}/questions/{id}",
    "audit": "/system/audit-logs/{id}",
    **OTC_HISTORY_DETAILS,
    **rule_history.HISTORY_DETAILS,
    **harness_history.HISTORY_DETAILS,
    **im_history.HISTORY_DETAILS,
    **actions_history.HISTORY_DETAILS,
    **margin_history.HISTORY_DETAILS,
    **transfer_history.HISTORY_DETAILS,
    **exploration_history.HISTORY_DETAILS,
}


def supplement_actors(workspace_id: int, *, postgres: bool):
    """每条终态补录最多联出一个可信操作人。"""
    record = AuditLog.diff["after"]["record_id"]
    numeric = (
        func.json_typeof(record) == "number"
        if postgres else func.json_type(AuditLog.diff, "$.after.record_id") == "integer"
    )
    # 转文本比较，旧审计中的缺失值或异常值不会触发整数转换错误。
    record_id = cast(record.as_string(), String).label("record_id")
    actor = func.min(AuditLog.user_id)
    return (
        select(
            AuditLog.resource_id.label("gap_id"),
            AuditLog.action,
            record_id,
            case((actor == func.max(AuditLog.user_id), actor)).label("actor_id"),
        )
        .where(
            AuditLog.workspace_id == workspace_id,
            AuditLog.action.in_(("ingestion.gap.supplement", "ingestion.gap.supplement_failed")),
            AuditLog.user_id.is_not(None),
            numeric,
        )
        .group_by(AuditLog.resource_id, AuditLog.action, record_id)
        .subquery()
    )


def history_db(db: Database, request: Request) -> Session:
    # 只在可能合查动作历史时，先于 WebContext 固定读取快照。
    params = request.query_params
    if params.get("category") in (None, "business") and params.get("kind") in (None, *actions_history.RUN_KINDS):
        open_snapshot(db)
    return db


@router.get("/workspaces/{workspace_id}/history")
def history(
    workspace_id: Id,
    request: Request,
    db: Annotated[Session, Depends(history_db)],
    context: WebContext,
    filters: Filters,
    response: Response,
    category: Category | None = None,
    kind: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    sort: Annotated[list[HistoryTimeSort] | None, Query(max_length=1)] = None,
) -> HistoryPage:
    response.headers["Cache-Control"] = "no-store"
    branches = []
    query_has_nul = filters.q is not None and "\x00" in filters.q

    def include(group: Category, permission: str, *, all_company: bool = False) -> bool:
        return (
            (category is None or group == category)
            and context.allows(permission)
            and (not all_company or context.data_scope == DataScope.ALL)
        )

    def add(
        group: Category,
        row_kind: str,
        statement: Any,
        record_id: Any,
        at: Any,
        title: Any,
        status: Any,
        *,
        actor: Any = None,
        parent: Any = None,
        permission: str,
        extra_text: tuple[Any, ...] = (),
        page_binding: Any = None,
        search_already_applied: bool = False,
        all_company: bool = False,
    ) -> None:
        if kind is not None and kind != row_kind:
            return
        # 合同分支已在原始层按编码匹配。普通文本没有零字符，也不能把它绑定到 PostgreSQL。
        if query_has_nul and not search_already_applied:
            return
        row = statement.with_only_columns(
            literal(group).label("category"),
            literal(row_kind).label("kind"),
            record_id.label("id"),
            title.label("title"),
            status.label("status"),
            at.label("created_at"),
            (actor if actor is not None else cast(null(), Integer)).label("actor_id"),
            (parent if parent is not None else cast(null(), Integer)).label("parent_id"),
            (page_binding if page_binding is not None else cast(null(), Integer)).label("binding"),
            maintain_column_froms=True,
        ).where(current_web_operation_condition(context, permission, all_company=all_company))
        criterion = replace(filters, q=None) if search_already_applied else filters
        branches.append(
            criterion.apply(row, at=at, status=status, actor=actor, text=(title, *extra_text))
        )

    def last_recorded_actions(action: str, resources: set[int] | None = None):
        query = (
            select(AuditLog.resource_id, func.max(AuditLog.id).label("audit_id"))
            .where(AuditLog.workspace_id == workspace_id, AuditLog.action == action)
            .group_by(AuditLog.resource_id)
        )
        if resources is not None:
            query = query.where(AuditLog.resource_id.in_(resources))
        return query.subquery()

    def with_recorded_actor(statement: Any, action: str, resource: Any):
        # 同一工作空间和动作下按资源一次计算末条审计，再保留没有审计的历史行。
        latest = last_recorded_actions(action)
        entry = aliased(AuditLog)
        return (
            statement.outerjoin(latest, latest.c.resource_id == resource)
            .outerjoin(entry, entry.id == latest.c.audit_id),
            entry.user_id,
        )

    if include("quality", "ingestion:quality:read") and kind in (None, "quality_check"):
        runs, actor = with_recorded_actor(
            select(QualityRun).where(QualityRun.workspace_id == workspace_id),
            "ingestion.quality.run", QualityRun.id,
        )
        add(
            "quality", "quality_check", runs,
            QualityRun.id, QualityRun.created_at, literal("数据质量体检"),
            literal("completed"), actor=actor, permission="ingestion:quality:read",
        )
    if include("batches", "ingestion:read") and kind in (None, "batch"):
        batches, actor = with_recorded_actor(
            select(IngestionBatch).where(IngestionBatch.workspace_id == workspace_id),
            BATCH_COMPLETED, IngestionBatch.id,
        )
        add(
            "batches", "batch", batches,
            IngestionBatch.id, IngestionBatch.created_at,
            func.coalesce(IngestionBatch.filename, literal("落仓台账")),
            IngestionBatch.status, actor=actor, permission="ingestion:read",
            extra_text=(IngestionBatch.source_system, IngestionBatch.target_table),
        )
    ontology_queries(db, context).history_projection().add_to(include, add)
    if kind is None or kind in OTC_HISTORY_DETAILS:
        add_otc_history(db, context, include, add)
    for source in (
        rule_history, harness_history, im_history, actions_history,
        margin_history, transfer_history, exploration_history,
    ):
        if kind is None or kind in source.HISTORY_DETAILS:
            source.add_history(db, context, include, add)
    if context.is_fde_admin and include("governance_drafts", "fde"):
        proposal_title = case(
            {kind_code: label for kind_code, (_, label) in PROPOSALS.items()},
            value=GovernanceDraft.kind,
            else_=GovernanceDraft.kind,
        )
        add(
            "governance_drafts", "governance_draft",
            select(GovernanceDraft).where(GovernanceDraft.workspace_id == workspace_id),
            GovernanceDraft.id, GovernanceDraft.created_at, GovernanceDraft.kind,
            GovernanceDraft.status, actor=GovernanceDraft.decided_by, permission="fde",
            extra_text=(proposal_title,),
        )
    if include("supplements", "ingestion:gap:read") and kind in (None, "data_gap_supplement"):
        actors = supplement_actors(workspace_id, postgres=db.get_bind().dialect.name == "postgresql")
        operation = case(
            (DataGapSupplement.status == "completed", "ingestion.gap.supplement"),
            (DataGapSupplement.status == "failed", "ingestion.gap.supplement_failed"),
        )
        supplements = (
            select(DataGapSupplement).join(DataGap)
            .outerjoin(
                actors,
                (actors.c.gap_id == DataGapSupplement.gap_id)
                & (actors.c.record_id == cast(DataGapSupplement.id, String))
                & (actors.c.action == operation),
            )
            .where(DataGap.workspace_id == workspace_id, DataGap.deleted_at.is_(None))
        )
        add(
            "supplements", "data_gap_supplement", supplements,
            DataGapSupplement.id, DataGapSupplement.created_at, DataGapSupplement.filename,
            DataGapSupplement.status, parent=DataGap.id, actor=actors.c.actor_id,
            permission="ingestion:gap:read",
            extra_text=(DataGap.title,),
        )
    if include("supplements", KNOWLEDGE_READ):
        visible = readable_documents(context).with_only_columns(Document.id)
        add(
            "supplements", "ocr_calibration",
            select(CalibrationLog).join(Document).where(Document.id.in_(visible)),
            CalibrationLog.id, CalibrationLog.created_at, Document.filename,
            literal("recorded"), actor=CalibrationLog.actor_id, parent=Document.id,
            permission=KNOWLEDGE_READ, extra_text=(CalibrationLog.field,),
        )
    if include("business", REPORT_READ):
        reports = visible_reports(context)
        add(
            "business", "report", reports,
            AnalysisReport.id, AnalysisReport.saved_at, AnalysisReport.title,
            AnalysisRun.scene, actor=AnalysisReport.user_id, permission=REPORT_READ,
        )
        report_title = reports.with_only_columns(AnalysisReport.title).where(
            AnalysisReport.id == AuditLog.resource_id,
            AnalysisReport.user_id == context.user_id,
        ).correlate(AuditLog).scalar_subquery()
        add(
            "business", "report_share",
            select(AuditLog).where(
                AuditLog.workspace_id == workspace_id,
                AuditLog.action.in_(REPORT_SHARING_ACTIONS),
                report_title.is_not(None),
            ),
            AuditLog.id, AuditLog.created_at, report_title, AuditLog.action,
            actor=AuditLog.user_id, parent=AuditLog.resource_id, permission=REPORT_READ,
        )
    if include("business", KNOWLEDGE_READ):
        add(
            "business", "question", visible_questions(context),
            Question.id, Question.created_at, Question.question, literal("answered"),
            actor=Question.asked_by, parent=Question.space_id, permission=KNOWLEDGE_READ,
        )
    if include("audit", "system:audit:read"):
        add(
            "audit", "audit", visible_audit(context),
            AuditLog.id, AuditLog.created_at, AuditLog.action, AuditLog.action,
            actor=AuditLog.user_id, permission="system:audit:read",
            extra_text=(AuditLog.actor_name, cast(AuditLog.resource_id, String)),
        )

    contracts_enabled = include("business", MAPPING_READ, all_company=True) and kind in (None, "contract")
    settlements_enabled = include("supplements", OVERVIEW_READ) and kind in (None, "settlement_revision")
    mapping = None
    draft = None
    if contracts_enabled:
        require_contract_access(db, context)
    if contracts_enabled or settlements_enabled:
        lock_mapping(db, workspace_id)
        if settlements_enabled and contracts_enabled and category is None and kind is None:
            # 补录写入也持有映射锁。合查没有结算版本时无需重复构建结算投影。
            settlements_enabled = db.scalar(
                select(SettlementRevision.id).where(
                    SettlementRevision.workspace_id == workspace_id,
                    current_web_operation_condition(context, OVERVIEW_READ),
                ).limit(1)
            ) is not None
        mapping = ontology_queries(db, context).active_mapping()
        if mapping is not None:
            draft = Draft.model_validate(mapping.public_draft)
            with contract_warehouse(db, context, draft) as warehouse:
                if settlements_enabled:
                    revisions = settlement_revisions_query(warehouse, draft, context)
                    if revisions is not None:
                        add(
                            "supplements", "settlement_revision", revisions,
                            SettlementRevision.id, SettlementRevision.created_at, literal("结算依据补录"),
                            literal("recorded"), actor=SettlementRevision.user_id, permission=OVERVIEW_READ,
                            extra_text=(SettlementRevision.explanation, SettlementRevision.username),
                        )
                if contracts_enabled:
                    projected = contract_rows(warehouse, draft, number_search=filters.q)
                    if projected is not None:
                        contracts = select(projected).join(IngestionBatch, IngestionBatch.id == projected.c.batch)
                        actor = None
                        if filters.actor_id is not None:
                            latest = last_recorded_actions(BATCH_COMPLETED)
                            batches_by_actor = (
                                select(latest.c.resource_id).join(AuditLog, AuditLog.id == latest.c.audit_id)
                                .where(AuditLog.user_id == filters.actor_id)
                            )
                            contracts = contracts.where(IngestionBatch.id.in_(batches_by_actor))
                            actor = literal(filters.actor_id)
                        add(
                            "business", "contract", contracts,
                            projected.c.position, IngestionBatch.created_at, projected.c.number,
                            literal("registered"), actor=actor, parent=projected.c.batch, permission=MAPPING_READ,
                            page_binding=projected.c.binding, search_already_applied=True, all_company=True,
                        )

    def page(scope: LedgerScope | None = None):
        if scope is not None:
            actions_history.add_runs(scope, add)
        if not branches:
            return [], 0
        data = (branches[0] if len(branches) == 1 else union_all(*branches)).subquery()
        kind_order = (("kind", False),) if len(branches) > 1 else ()
        newest_first = sort != ["created_at:asc"]
        rows, total = counted_page(
            db, data, (("created_at", newest_first), *kind_order, ("id", True),
                       ("parent_id", False), ("binding", False)),
            limit=limit, offset=offset, reuse_rows=len(branches) > 1 or kind in {"contract", "harness_proposal"},
        )
        if scope is not None:
            actions_history.verify_event_page(
                db, context.selected_workspace(), {row["id"] for row in rows if row["kind"] == "external_run_event"},
            )
        return rows, total

    if (kind in (None, *actions_history.RUN_KINDS) and include("business", ACTION_READ)
            and not query_has_nul):
        rows, total = verified_read(request, db, context, page)
    else:
        rows, total = page()
    records = {}
    contract_actors = {}
    if contracts_enabled and mapping is not None and draft is not None:
        numbers = {logical_contract_number(row["title"]) for row in rows if row["kind"] == "contract"}
        if numbers:
            with contract_warehouse(db, context, draft) as warehouse:
                candidates = contract_page_candidates(db, warehouse, mapping, draft, numbers)
            records = {
                (number, raw.table, raw.columns, raw.batch, raw.row_witness): record
                for number, entries in candidates.items() for raw, record in entries
            }
            if filters.actor_id is None:
                # 只补当前页可见批次的操作者，保留合同计数与分页查询的原有范围。
                batch_ids = {row["parent_id"] for row in rows if row["kind"] == "contract"}
                latest = last_recorded_actions(BATCH_COMPLETED, batch_ids)
                contract_actors = dict(db.execute(
                    select(latest.c.resource_id, AuditLog.user_id).join(AuditLog, AuditLog.id == latest.c.audit_id)
                ).tuples().all())
        require_contract_access(db, context)
        verify_mapping(db, context, mapping.id)
    projections = contract_projections(draft) if draft is not None else []
    items = []
    for row in rows:
        title = row["title"]
        actor_id = row["actor_id"]
        if row["kind"] == "contract":
            title = logical_contract_number(title)
            binding, columns = projections[row["binding"]]
            record = records[(title, binding.source.table_name, columns, row["parent_id"], row["id"])]
            identifier = record.id
            detail = "/knowledge/contracts?" + urlencode({"record_id": identifier})
            actor_id = contract_actors.get(row["parent_id"], actor_id)
        else:
            identifier = row["id"]
            detail = DETAILS[row["kind"]].format(
                id=row["id"], parent_id=row["parent_id"], workspace_id=workspace_id,
            )
        items.append(HistoryItem(
            category=row["category"], kind=row["kind"], id=identifier, title=title,
            status=row["status"], created_at=as_utc(row["created_at"]),
            actor_id=actor_id, parent_id=row["parent_id"],
            detail_url=BASE + detail,
        ))
    return HistoryPage(items=items, total=total, limit=limit, offset=offset)


def visible_settlement_revisions(db: Database, context: PermissionContext):
    workspace_id = context.selected_workspace()
    lock_mapping(db, workspace_id)
    current = ontology_queries(db, context).active_mapping()
    if current is None:
        return None
    draft = Draft.model_validate(current.public_draft)
    with contract_warehouse(db, context, draft) as warehouse:
        return settlement_revisions_query(warehouse, draft, context)


def settlement_revisions_query(warehouse: CatalogView, draft: Draft, context: PermissionContext):
    rows = contract_rows(warehouse, draft, settlement_scope=context, settlement_day=business_date())
    if rows is None:
        return None
    return select(SettlementRevision).where(
        SettlementRevision.workspace_id == context.selected_workspace(),
        SettlementRevision.record_key.in_(select(rows.c.settlement_key)),
        current_web_credential_condition(context), current_operation_condition(context, OVERVIEW_READ),
    )


@router.get("/workspaces/{workspace_id}/history/settlement-revisions/{revision_id}")
def settlement_revision(
    workspace_id: Id, revision_id: Id, db: Database,
    response: Response, context: WebContext,
) -> SupplementView:
    response.headers["Cache-Control"] = "no-store"
    if not context.allows(OVERVIEW_READ):
        raise HTTPException(403, "当前账号缺少操作权限")
    revisions = visible_settlement_revisions(db, context)
    revision = db.scalar(revisions.where(SettlementRevision.id == revision_id)) if revisions is not None else None
    if revision is None or revision.workspace_id != workspace_id:
        raise HTTPException(404, "当前可查范围内没有这份结算依据")
    return history_views(db, context, [revision])[0]


class ShareEvent(BaseModel):
    id: int
    action: str
    actor_id: int | None
    created_at: datetime
    diff: dict[str, dict[str, JsonValue]] | None



REPORT_SHARING_ACTIONS = ("analytics.report.share", "analytics.report.revoke")


@router.get("/analysis/reports/{report_id}/share-history")
def report_share_history(
    report_id: Id, db: Database, context: WebContext, response: Response,
    filters: Filters, page: ListPage,
    event_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
) -> list[ShareEvent]:
    response.headers["Cache-Control"] = "no-store"
    if not context.allows(REPORT_READ):
        raise HTTPException(403, "当前账号缺少操作权限")
    workspace_id = context.selected_workspace()
    visible = visible_reports(context).with_only_columns(AnalysisReport.id).where(
        AnalysisReport.id == report_id, AnalysisReport.user_id == context.user_id,
    )
    if db.scalar(visible) is None:
        raise HTTPException(404, "当前可查范围没有此报告的分享历史")
    query = select(AuditLog).where(
        AuditLog.workspace_id == workspace_id, AuditLog.resource_id.in_(visible),
        AuditLog.action.in_(REPORT_SHARING_ACTIONS), current_web_credential_condition(context),
    )
    if event_id is not None:
        query = query.where(AuditLog.id == event_id)
    query = filters.apply(
        query, at=AuditLog.created_at, status=AuditLog.action, actor=AuditLog.user_id,
        text=(AuditLog.actor_name, AuditLog.action),
    )
    return [
        ShareEvent(
            id=row.id, action=row.action, actor_id=row.user_id,
            created_at=as_utc(row.created_at), diff=row.diff,
        )
        for row in page.scalars(db, query, response, AuditLog.created_at.desc(), AuditLog.id.desc())
    ]
