"""统一收件箱保留各人工闸门的原权限、责任人和办理入口。"""

from collections.abc import Iterable
from datetime import datetime
from typing import Literal
from urllib.parse import urlencode

from pydantic import JsonValue
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.pagination import HistoryFilters, Page, counted_page
from app.core.policy import (
    PermissionContext,
    current_web_credential_condition,
    current_web_operation_condition,
)
from app.decision_ports import Risk
from app.modules.harness import followups
from app.modules.harness.events import utc
from app.modules.harness.models import Proposal
from app.modules.harness.service import READ, Decisions, card, scope
from app.modules.ingestion.quality_models import DataGap
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import readable_documents
from app.modules.knowledge.review_models import ReviewFact
from app.modules.mcp_server import draft_service
from app.modules.mcp_server.models import GovernanceDraft
from app.modules.ontology.access import RULING_CONFIRM, RULING_READ
from app.modules.ontology.metric_access import metric_definition_scope
from app.modules.ontology.metric_models import MetricCard, MetricDefinition, MetricVersion
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.system.models import AuditLog

type Kind = Literal["proposal", "asset", "fde", "ruling", "supplement", "ocr", "followup"]

GAP = "ingestion:gap:read"
OCR = "knowledge:manage"
ACTIVATE = "rules:activate"
LEGACY = (RULING_CONFIRM, GAP, OCR, ACTIVATE)


def legacy_item(
    kind: Kind, key: int, title: str, status: str, created: datetime, url: str,
) -> dict[str, JsonValue]:
    return {
        "kind": kind, "id": key, "title": title, "status": status,
        "created_at": utc(created).isoformat(), "url": url,
    }


def legacy_rows(db: Session, context: PermissionContext, kind: Kind | None) -> Iterable[dict[str, JsonValue]]:
    workspace = context.selected_workspace()
    if kind in (None, "fde") and context.is_fde_admin:
        draft_service.require_current_admin(db, context)
        for row in db.scalars(select(GovernanceDraft).where(
            GovernanceDraft.workspace_id == workspace, GovernanceDraft.status == "PENDING",
            current_web_credential_condition(context),
        )):
            data = draft_service.summary(row)
            yield legacy_item("fde", row.id, data.title, "pending", data.created_at, data.review_url)
    if kind in (None, "ruling") and context.allows(RULING_CONFIRM):
        current = select(MetricCard).join(
            MetricDefinition, MetricDefinition.id == MetricCard.spec_id,
        ).where(
            MetricCard.workspace_id == workspace, MetricCard.active, MetricCard.owner_user_id == context.user_id,
            ~select(MetricVersion.id).where(MetricVersion.card_id == MetricCard.id).exists(),
            metric_definition_scope(context), current_web_operation_condition(context, RULING_CONFIRM, all_company=True),
        )
        for metric in db.scalars(current):
            yield legacy_item("ruling", metric.id, metric.name, "pending", metric.created_at,
                              f"/data/metrics?workspace={workspace}&metric={metric.id}")
        stamp = select(AuditLog.resource_id.label("card_id"), func.min(AuditLog.created_at).label("created")).where(
            AuditLog.action == "ontology.ruling.create", AuditLog.workspace_id == workspace,
        ).group_by(AuditLog.resource_id).subquery()
        query = select(RulingCard, stamp.c.created).join(stamp, stamp.c.card_id == RulingCard.id).where(
            RulingCard.workspace_id == workspace, RulingCard.owner_user_id == context.user_id,
            ~select(RulingVersion.id).where(RulingVersion.card_id == RulingCard.id).exists(),
            current_web_operation_condition(context, RULING_READ, all_company=True),
            current_web_operation_condition(context, RULING_CONFIRM, all_company=True),
        )
        for ruling, created in db.execute(query):
            yield legacy_item("ruling", ruling.id, ruling.name, "pending", created,
                              f"/data/metrics?workspace={workspace}&ruling={ruling.id}")
    if kind in (None, "supplement") and context.allows(GAP):
        for gap in db.scalars(select(DataGap).where(
            DataGap.workspace_id == workspace, DataGap.status != "RESOLVED",
            DataGap.deleted_at.is_(None), current_web_operation_condition(context, GAP),
        )):
            url = "/data/quality?" + urlencode({
                "section": "gaps", "workspace": workspace, "inboxGap": gap.id,
            })
            yield legacy_item("supplement", gap.id, gap.title, "pending", gap.created_at, url)
    if kind in (None, "ocr") and context.allows(OCR):
        permitted = readable_documents(context).subquery()
        query = select(ReviewFact.id, Document.filename, Document.created_at, Document.space_id, Document.id).join(
            Document, Document.id == ReviewFact.document_id,
        ).join(permitted, permitted.c.id == Document.id).where(
            ReviewFact.active, ReviewFact.data["status"].as_string() == "PENDING",
            current_web_operation_condition(context, OCR),
        )
        for key, name, created, space, document in db.execute(query):
            yield legacy_item(
                "ocr", key, name, "pending", created,
                f"/knowledge/library/{document}?workspace={workspace}&space={space}",
            )


def asset_rows(
    db: Session, service: Decisions, context: PermissionContext,
) -> Iterable[dict[str, JsonValue]]:
    rules = service.rules
    if rules is None or context.is_fde_admin or not context.allows(ACTIVATE):
        return
    offset = 0
    while True:
        entries, total = rules.pending(db, context, limit=200, offset=offset)
        for entry in entries:
            yield {
                **entry.model_dump(mode="json"),
                "asset_kind": entry.kind, "kind": "asset", "id": entry.asset_id,
                "url": f"/knowledge/rule-assets?workspace={entry.workspace_id}",
            }
        offset += len(entries)
        if not entries or offset >= total:
            break


def search_legacy(row: dict[str, JsonValue], filters: HistoryFilters) -> bool:
    title = str(row["title"])
    created = datetime.fromisoformat(str(row["created_at"]))
    return (
        (filters.q is None or filters.q.strip().casefold() in title.casefold())
        and (filters.start_at is None or created >= filters.start_at)
        and (filters.end_at is None or created <= filters.end_at)
        and (filters.status is None or str(row["status"]).casefold() == filters.status.casefold())
    )


def inbox(
    db: Session, service: Decisions, context: PermissionContext, filters: HistoryFilters, page: Page,
    kind: Kind | None, risk: Risk | None, level: str | None = None,
) -> dict[str, JsonValue]:
    size = page.limit or 20
    total = 0
    items: list[dict[str, JsonValue]] = []
    if context.allows(READ) and not context.is_fde_admin and kind in (None, "proposal"):
        query = filters.apply(
            scope(db, context),
            at=Proposal.updated_at, status=Proposal.status, text=(Proposal.source_label,),
        )
        if filters.status is None:
            query = query.where(Proposal.status.in_(("pending", "snoozed")))
        if level is not None:
            query = query.where(Proposal.level == level)
        if risk is not None:
            query = query.where(Proposal.risk == risk)
        # 先在权限范围内对窄索引列计数取页，只装配这一页的业务快照。
        relation = query.with_only_columns(Proposal.id, Proposal.updated_at).subquery()
        rows, total = counted_page(db, relation, (("updated_at", True), ("id", True)),
                                   limit=size, offset=page.offset, reuse_rows=False)
        ordered = [row["id"] for row in rows]
        if ordered:
            visible = {row.id: row for row in db.scalars(query.where(Proposal.id.in_(ordered)))}
            for identifier in ordered:
                if (proposal := visible.get(identifier)) is not None:
                    items.append({
                        **card(proposal, context).model_dump(mode="json"), "kind": "proposal",
                        "updated_at": utc(proposal.updated_at).isoformat(),
                    })
    if level is None and kind != "proposal":
        additional = list(legacy_rows(db, context, kind))
        if kind in (None, "asset"):
            additional.extend(asset_rows(db, service, context))
        if kind in (None, "followup") and not context.is_fde_admin:
            additional.extend(
                followups.view(task, proposal)
                for task, proposal in followups.rows(db, context, service.clock())
                if (risk is None or risk == proposal.risk)
                and (filters.status is not None or task.completed_at is None)
            )
        additional = sorted(
            (row for row in additional if (risk is None or row["kind"] == "followup") and search_legacy(row, filters)),
            key=lambda item: (str(item["created_at"]), str(item["kind"]), int(str(item["id"])), str(item["url"])),
            reverse=True,
        )
        start = max(page.offset - total, 0)
        items.extend(additional[start:start + size - len(items)])
        total += len(additional)
    result: list[JsonValue] = list(items)
    return {"items": result, "total": total, "limit": size, "offset": page.offset}
