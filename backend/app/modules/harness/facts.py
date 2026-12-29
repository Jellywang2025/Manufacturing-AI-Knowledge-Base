"""双实例只读取现有映射、正式结算口径和对外交付承诺。"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from hashlib import sha256
from json import dumps
from urllib.parse import urlencode

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.decision_ports import Risk, RiskFacts
from app.modules.analytics.overview_service import latest_revisions, payments, receivable_view
from app.modules.analytics.warehouse import AnalyticsWarehouse, ContractRow
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_projection_service import (
    link_number,
    receivables_evidence_condition,
)
from app.modules.knowledge.qa_models import ContractLink
from app.modules.knowledge.review_models import FormalEvidence
from app.modules.knowledge.review_service import formal_evidence_query
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.otc.access import COMMITMENT_READ
from app.modules.otc.facts import open_facts
from app.modules.otc.models import Allocation, BankClaim, BankReceipt, Commitment, Segment
from app.modules.otc.queries import commitment_scope
from otc_domain_pack.commitments import missed_commitment
from otc_domain_pack.mapping_schemas import Draft

RECEIVABLE_READ = "analytics:metric:receivables"
SOURCE_PERMISSIONS: dict[Risk, str] = {"receivable": RECEIVABLE_READ, "commitment": COMMITMENT_READ}


@dataclass(frozen=True)
class Snapshot:
    rule_input: RiskFacts
    label: str
    facts: dict[str, JsonValue]
    impact: dict[str, JsonValue]


def fingerprint(value: object) -> str:
    return sha256(dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


def snapshot(
    context: PermissionContext, risk: Risk, key: str, label: str, facts: dict[str, JsonValue],
    metrics: dict[str, Decimal | bool | str], impact: dict[str, JsonValue], proof: object,
) -> Snapshot:
    stamped = fingerprint([context.workspace_id, risk, key, facts, metrics, impact, proof])
    return Snapshot(RiskFacts(context.selected_workspace(), risk, key, stamped, metrics), label, facts, impact)


def contracts(
    db: Session, context: PermissionContext, day: date, keys: set[str] | None = None,
) -> set[str]:
    """列表和历史按当前映射及组织范围投影源键。"""
    if not context.allows(RECEIVABLE_READ) or keys == set():
        return set()
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        return set()
    draft = Draft.model_validate(mapping.public_draft)
    tables = {item.source.table_name for item in draft.bindings if item.object == "contracts"}
    with read_landed_catalog(db, context, source_tables=tables) as landed:
        warehouse = AnalyticsWarehouse(landed, context, mapping, day=day, draft=draft)
        return {row.id for row in contract_rows(db, warehouse, keys)}


def contract_rows(
    db: Session, warehouse: AnalyticsWarehouse, keys: set[str] | None,
) -> list[ContractRow]:
    if keys is None or len(keys) > 30:
        return [row for row in warehouse.contracts(db) if keys is None or row.id in keys]
    numbers = {number for key in keys if (number := link_number(key)) is not None}
    return [row for number in sorted(numbers) for row in warehouse.contracts(db, number) if row.id in keys]


def cash_claims(
    db: Session, workspace: int, keys: set[str], day: date,
) -> dict[str, list[tuple[int, str, int]]]:
    rows: dict[str, list[tuple[int, str, int]]] = defaultdict(list)
    for key, identifier, number, cents in db.execute(
        select(Allocation.contract_id, Allocation.id, BankReceipt.bank_transaction_no, Allocation.amount_cents)
        .join(BankClaim, BankClaim.id == Allocation.claim_id)
        .join(BankReceipt, BankReceipt.id == BankClaim.receipt_id)
        .where(BankReceipt.workspace_id == workspace, BankReceipt.status == "claimed",
               BankReceipt.received_on <= day, Allocation.contract_id.in_(keys))
        .order_by(Allocation.id)
    ):
        rows[key].append((identifier, number, cents))
    return rows


def formal_revisions(
    db: Session, context: PermissionContext, keys: set[str],
) -> dict[str, list[int]]:
    if not keys or not context.allows("knowledge:read"):
        return {}
    evidence: dict[str, list[int]] = defaultdict(list)
    query = (
        formal_evidence_query(context)
        .join(ContractLink, ContractLink.document_id == FormalEvidence.document_id)
        .where(ContractLink.record_id.in_(keys), receivables_evidence_condition())
        .with_only_columns(ContractLink.record_id, FormalEvidence.id)
        .order_by(FormalEvidence.id)
    )
    for key, identifier in db.execute(query):
        if key is not None:
            evidence[key].append(identifier)
    return evidence


def receivables(
    db: Session, context: PermissionContext, day: date, keys: set[str] | None,
) -> dict[str, Snapshot]:
    workspace = context.selected_workspace()
    if not context.allows(RECEIVABLE_READ) or keys == set():
        return {}
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        return {}
    draft = Draft.model_validate(mapping.public_draft)
    tables = {
        item.source.table_name for item in draft.bindings
        if item.object in ("contracts", "customers", "invoices", "payments")
    }
    with read_landed_catalog(db, context, source_tables=tables) as landed, localcontext(prec=90):
        warehouse = AnalyticsWarehouse(landed, context, mapping, day=day, draft=draft)
        records = contract_rows(db, warehouse, keys)
        revisions = latest_revisions(db, context, {row.settlement_key for row in records}, day)
        identifiers = {row.id for row in records}
        claims = cash_claims(db, workspace, identifiers, day)
        evidence = formal_revisions(db, context, identifiers)
        ledger_ids: dict[str, set[str]] = {}
        paid, _ = payments(warehouse, records, day, payment_ids=ledger_ids)
        result: dict[str, Snapshot] = {}
        for row in records:
            number = text_value(row.values["contract_no"])
            collected = paid.get(number)
            if collected is not None:
                collected += sum((
                    Decimal(cents).scaleb(-2) for _, bank_no, cents in claims.get(row.id, [])
                    if bank_no not in ledger_ids.get(number, set())
                ), Decimal(0))
            revision = revisions.get(row.settlement_key)
            value = receivable_view(row, collected, revision, day, (date.max - day).days, False)
            if value is None or value.missing_items or value.due_date is None or value.outstanding_amount is None:
                continue
            days = (day - value.due_date).days
            facts: dict[str, JsonValue] = {
                "summary": f"合同 {number} 未收 {value.outstanding_amount} 元，约定 {value.due_date} 到期",
                "合同号": number, "到期日": value.due_date.isoformat(),
                "未收金额（元）": str(value.outstanding_amount), "已收金额（元）": str(collected),
                "原单": "/knowledge/contracts?" + urlencode({"contract_no": number, "record_id": row.id}),
            }
            impact: dict[str, JsonValue] = {
                "原单数": 1, "未收金额（元）": str(value.outstanding_amount),
                "客户编号": text_value(row.values.get("customer_no")) or None,
                "部门": text_value(row.values.get("department_id")) or None,
            }
            result[row.id] = snapshot(
                context, "receivable", row.id, number, facts,
                {"amount_due": value.outstanding_amount, "days_overdue": Decimal(days)}, impact,
                (mapping.id, row.settlement_key, revision.id if revision else None, claims.get(row.id),
                 evidence.get(row.id), sorted(ledger_ids.get(number, set()))),
            )
        return result


def commitment_rows(
    db: Session, context: PermissionContext, keys: set[str] | None,
) -> list[Commitment]:
    if not context.allows(COMMITMENT_READ) or keys == set():
        return []
    query = select(Commitment).where(*commitment_scope(context, COMMITMENT_READ))
    if keys is not None:
        query = query.where(Commitment.id.in_([
            int(key) for key in keys if key.isascii() and key.isdecimal() and len(key) <= 10
            and int(key) <= 2_147_483_647
        ]))
    with open_facts(db, context, orders=True) as source:
        if source is None:
            return []
        return [row for row in db.scalars(query.execution_options(populate_existing=True)) if source.delivery(
            row.contract_id, row.sales_order_no, original=(row.order_batch_id, row.order_source_position),
        ) is not None]


def commitments(
    db: Session, context: PermissionContext, day: date, keys: set[str] | None,
) -> dict[str, Snapshot]:
    rows = commitment_rows(db, context, keys)
    if not rows:
        return {}
    grouped: dict[int, list[Segment]] = defaultdict(list)
    for segment in db.scalars(select(Segment).where(
        Segment.commitment_id.in_([row.id for row in rows]),
    ).order_by(Segment.id).execution_options(populate_existing=True)):
        grouped[segment.commitment_id].append(segment)
    result: dict[str, Snapshot] = {}
    for row in rows:
        segments = grouped[row.id]
        if not segments or row.status != "active" or row.priority is None:
            continue
        planned = sum(segment.planned_quantity for segment in segments)
        signed = sum(segment.signed_quantity for segment in segments)
        complete = max((segment.completed_on for segment in segments if segment.completed_on), default=None)
        due = row.customer_promised_receipt_date
        invalid = missed_commitment(due, day, signed < planned, complete) or (
            signed < planned and row.factory_expected_completion_date is not None
            and row.factory_expected_completion_date > due
        )
        days = max(((day if signed < planned else complete or day) - due).days, 0)
        facts: dict[str, JsonValue] = {
            "summary": f"订单 {row.sales_order_no} 承诺 {due} 收货，已签收 {signed}/{planned} 件",
            "合同号": row.contract_no, "订单号": row.sales_order_no, "客户承诺日": due.isoformat(),
            "已发件数": sum(part.shipped_quantity for part in segments), "已签收件数": signed,
            "重点订单": row.priority, "承诺失效": invalid,
            "原单": "/analysis/commitments?" + urlencode({"commitment": row.id}),
            "来源批次": row.order_batch_id, "来源单据": row.order_source_record_no,
        }
        impact: dict[str, JsonValue] = {
            "原单数": 1, "待签收件数": planned - signed,
            "延期天数": days, "客户": row.signing_customer_name,
        }
        result[str(row.id)] = snapshot(
            context, "commitment", str(row.id), row.sales_order_no, facts,
            {"priority": row.priority, "days_late": Decimal(days), "promise_invalid": invalid},
            impact, [(s.id, s.completed_on, s.evidence_reference) for s in segments],
        )
    return result


def read(
    db: Session, context: PermissionContext, risk: Risk, day: date, keys: set[str] | None = None,
) -> dict[str, Snapshot]:
    return receivables(db, context, day, keys) if risk == "receivable" else commitments(db, context, day, keys)


def visible_keys(db: Session, context: PermissionContext, risk: Risk, today: date) -> set[str]:
    if risk == "receivable":
        return contracts(db, context, today)
    return {str(row.id) for row in commitment_rows(db, context, None)}


def visible(db: Session, context: PermissionContext, risk: Risk, key: str, today: date) -> bool:
    if risk == "receivable":
        return key in contracts(db, context, today, {key})
    return bool(commitment_rows(db, context, {key}))
