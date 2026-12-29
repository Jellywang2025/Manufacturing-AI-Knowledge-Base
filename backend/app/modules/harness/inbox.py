"""统一收件箱保留各人工闸门的原权限、责任人和办理入口。"""

from collections.abc import Iterable
from datetime import datetime
from typing import Literal
from urllib.parse import urlencode

from fastapi import Response
from pydantic import JsonValue
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.pagination import HistoryFilters, Page
from app.core.policy import (
    PermissionContext,
    current_web_credential_condition,
    current_web_operation_condition,
)
from app.decision_ports import Risk
from app.modules.harness import facts
from app.modules.harness.events import utc
from app.modules.harness.models import Proposal
from app.modules.harness.service import READ, Decisions, card, scope
from app.modules.ingestion.quality_models import DataGap
from app.modules.ingestion.quality_values import BUSINESS_TZ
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

type Kind = Literal["proposal", "asset", "fde", "ruling", "supplement", "ocr"]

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
                              f"/data/metrics?metric={metric.id}")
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
                              f"/data/metrics?ruling={ruling.id}")
    if kind in (None, "supplement") and context.allows(GAP):
        for gap in db.scalars(select(DataGap).where(
            DataGap.workspace_id == workspace, DataGap.status != "RESOLVED",
            DataGap.deleted_at.is_(None), current_web_operation_condition(context, GAP),
        )):
            url = "/data/quality?" + urlencode({
                "section": "gaps", "gapStatus": "open", "workspace": workspace,
                "repairCode": gap.gap_type, "gapId": gap.id,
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
            yield legacy_item("ocr", key, name, "pending", created, f"/knowledge/library/{document}?space={space}")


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
                "url": "/knowledge/rule-assets",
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


def source_filter(db: Session, context: PermissionContext, now: datetime, risk: Risk | None = None):
    day = now.astimezone(BUSINESS_TZ).date()
    return or_(False, *(
        (Proposal.risk == code) & Proposal.object_id.in_(facts.visible_keys(db, context, code, day))
        for code in facts.SOURCE_PERMISSIONS if risk is None or code == risk
    ))


def inbox(
    db: Session, service: Decisions, context: PermissionContext, filters: HistoryFilters, page: Page,
    kind: Kind | None, risk: Risk | None, level: str | None = None,
) -> dict[str, JsonValue]:
    size = page.limit or 20
    total = 0
    items: list[dict[str, JsonValue]] = []
    if context.allows(READ) and not context.is_fde_admin and kind in (None, "proposal"):
        query = filters.apply(
            scope(db, context).where(source_filter(db, context, service.clock(), risk)),
            at=Proposal.updated_at, status=Proposal.status, text=(Proposal.source_label,),
        )
        if filters.status is None:
            query = query.where(Proposal.status.in_(("pending", "snoozed")))
        if level is not None:
            query = query.where(Proposal.level == level)
        counted = Response()
        rows = page.scalars(db, query, counted, Proposal.updated_at.desc(), Proposal.id.desc(), default_limit=size)
        total = int(counted.headers["X-Total-Count"])
        for proposal in rows:
            items.append({
                **card(proposal, context).model_dump(mode="json"), "kind": "proposal",
                "updated_at": utc(proposal.updated_at).isoformat(),
            })
    if risk is None and level is None and kind != "proposal":
        additional = list(legacy_rows(db, context, kind))
        if kind in (None, "asset"):
            additional.extend(asset_rows(db, service, context))
        additional = sorted(
            (row for row in additional if search_legacy(row, filters)),
            key=lambda item: (str(item["created_at"]), str(item["kind"]), int(str(item["id"])), str(item["url"])),
            reverse=True,
        )
        start = max(page.offset - total, 0)
        items.extend(additional[start:start + size - len(items)])
        total += len(additional)
    result: list[JsonValue] = list(items)
    return {"items": result, "total": total, "limit": size, "offset": page.offset}
