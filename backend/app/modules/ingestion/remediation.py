"""按体检批次证据生成只读源头整改建议单。"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from decimal import Decimal, localcontext

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.infra.raw_warehouse import RawFilter, RawWorkspace
from app.modules.ingestion.data_gap_service import ALLOCATION, RECEIPT
from app.modules.ingestion.quality_engine import PRIMARY_KEYS
from app.modules.ingestion.quality_models import QualityIssue
from app.modules.ingestion.quality_results import get_run
from app.modules.ingestion.quality_schemas import GapAtCheck
from app.modules.ingestion.quality_values import decimal_value, text_value
from app.modules.system.models import Department, User


class RemediationBasis(BaseModel):
    issue_id: int
    table_name: str
    raw_doc_no: str
    field_name: str
    sales_order_nos: list[str]
    batch_ids: list[int]


class RemediationItem(BaseModel):
    gap_id: int
    title: str
    owner_name: str
    department_name: str | None
    undecidable_order_count: int
    order_count_complete: bool
    risk_amount: Decimal | None
    known_risk_amount: Decimal | None
    unknown_amount_order_nos: list[str]
    reasons: list[str]
    evidence: list[RemediationBasis]


class RemediationOrderPayload(BaseModel):
    workspace_id: int
    check_id: int
    undecidable_order_count: int
    order_count_complete: bool
    risk_amount: Decimal | None
    known_risk_amount: Decimal | None
    unknown_amount_order_nos: list[str]
    reasons: list[str]
    items: list[RemediationItem]


type EvidenceRow = tuple[object, ...]


class Evidence:
    def __init__(
        self,
        raw: RawWorkspace,
        batches: dict[str, list[int]],
        issues: Sequence[QualityIssue],
    ):
        self.raw = raw
        self.batches = batches
        targets: dict[str, set[str]] = defaultdict(set)
        for issue in issues:
            targets[issue.table_name].add(issue.raw_doc_no)
        self.records = {
            table: self._documents(table, identifiers) for table, identifiers in targets.items()
        }

    def rows(
        self,
        table: str,
        filters: dict[str, set[str]],
        columns: tuple[str, ...],
    ) -> list[EvidenceRow]:
        batches = self.batches.get(table, [])
        if not batches:
            return []
        known = {name.casefold() for name in self.raw.columns(table)} | {
            "raw_doc_no",
            "ingest_batch_id",
        }
        relation = tuple(
            RawFilter(name, choices)
            for name, choices in filters.items()
            if name in known and choices
        )
        if not relation:
            return []
        return list(self.raw.rows(table, columns, batches, organization=relation))

    def _documents(self, table: str, identifiers: set[str]) -> dict[str, list[EvidenceRow]]:
        key = PRIMARY_KEYS.get(table, "raw_doc_no")
        records = self.rows(
            table,
            {key: identifiers, "raw_doc_no": identifiers},
            ("raw_doc_no", key, "sales_order_no", "ingest_batch_id"),
        )
        found: dict[str, list[EvidenceRow]] = defaultdict(list)
        for record in records:
            doc, business_key = map(text_value, record[:2])
            for number in {doc, business_key} & identifiers:
                found[number].append(record)
        return found

    def order_links(self, issues: Sequence[QualityIssue]) -> list[RemediationBasis]:
        work_nos = {
            text_value(entry[1])
            for issue in issues
            if issue.table_name == "raw_work_orders"
            for entry in self.records[issue.table_name].get(issue.raw_doc_no, [])
            if text_value(entry[1])
        }
        allocations: dict[str, set[tuple[str, int]]] = defaultdict(set)
        for work, order, quantity, batch_id in self.rows(
            "raw_production_allocations",
            {"work_order_no": work_nos},
            ("work_order_no", "sales_order_no", "allocated_quantity", "ingest_batch_id"),
        ):
            amount = decimal_value(quantity)
            if (
                text_value(order)
                and amount is not None
                and amount > 0
                and isinstance(batch_id, int)
            ):
                allocations[text_value(work)].add((text_value(order), batch_id))

        result = []
        for issue in issues:
            entries = self.records[issue.table_name].get(issue.raw_doc_no, [])
            found = {text_value(entry[2]) for entry in entries} - {""}
            batches = {entry[3] for entry in entries if isinstance(entry[3], int)}
            if issue.table_name == "raw_work_orders":
                for entry in entries:
                    for order, batch in allocations.get(text_value(entry[1]), set()):
                        found.add(order)
                        batches.add(batch)
            result.append(
                RemediationBasis(
                    issue_id=issue.id,
                    table_name=issue.table_name,
                    raw_doc_no=issue.raw_doc_no,
                    field_name=issue.field_name,
                    sales_order_nos=sorted(found),
                    batch_ids=sorted(batches),
                )
            )
        return result

    def amounts(self, orders: set[str]) -> dict[str, Decimal | None]:
        values: dict[str, set[Decimal | None]] = defaultdict(set)
        for number, amount in self.rows(
            "raw_sales_orders",
            {"sales_order_no": orders},
            ("sales_order_no", "order_amount"),
        ):
            money = decimal_value(amount)
            values[text_value(number)].add(money if money is not None and money >= 0 else None)
        return {
            order: next(iter(values[order])) if len(values[order]) == 1 else None
            for order in orders
        }


def _match(gap: GapAtCheck, issue: QualityIssue) -> bool:
    if gap.gap_type == RECEIPT:
        return issue.table_name == "raw_shipments" and issue.issue_type == RECEIPT
    if gap.gap_type == ALLOCATION:
        return issue.table_name == "raw_work_orders" and issue.issue_type == ALLOCATION
    return (
        issue.table_name == gap.target_table
        and issue.field_name == gap.target_field
        and issue.dimension in {"completeness", "accuracy", "alignment", "consistency"}
    )


def _target(gap: GapAtCheck) -> str | None:
    if gap.gap_type == RECEIPT:
        return "raw_shipments"
    if gap.gap_type == ALLOCATION:
        return "raw_work_orders"
    return gap.target_table if gap.target_field else None


def _departments(db: Session, workspace_id: int, names: Iterable[str]) -> dict[str, str]:
    owners = set(names)
    if not owners:
        return {}
    matches: dict[str, set[str]] = defaultdict(set)
    statement = (
        select(User.username, User.display_name, Department.name)
        .join(
            Department,
            and_(Department.id == User.dept_id, Department.workspace_id == User.workspace_id),
        )
        .where(
            User.workspace_id == workspace_id,
            User.is_active,
            User.deleted_at.is_(None),
            Department.is_active,
            Department.deleted_at.is_(None),
            or_(User.username.in_(owners), User.display_name.in_(owners)),
        )
    )
    for username, display, department in db.execute(statement):
        for label in owners & {username, display}:
            matches[label].add(department)
    return {name: next(iter(depts)) for name, depts in matches.items() if len(depts) == 1}


def _sum(orders: set[str], amounts: dict[str, Decimal | None]) -> tuple[Decimal | None, list[str]]:
    known = [amount for key in orders if (amount := amounts.get(key)) is not None]
    unknown = sorted(orders - {key for key, amount in amounts.items() if amount is not None})
    with localcontext() as ctx:
        ctx.prec = 80
        return sum(known, Decimal(0)) if known else None, unknown


def build_remediation_order_payload(
    db: Session,
    workspace_id: int,
    check_id: int | None = None,
) -> RemediationOrderPayload:
    run = get_run(db, workspace_id, check_id)
    if run is None:
        raise HTTPException(404, "质量体检记录不存在")
    gaps = [GapAtCheck.model_validate(item) for item in run.gap_snapshot or []]
    issues = list(
        db.scalars(
            select(QualityIssue)
            .where(
                QualityIssue.workspace_id == workspace_id,
                QualityIssue.run_id == run.id,
            )
            .order_by(QualityIssue.id)
        )
    )
    batches = run.raw_batches or {}
    by_gap = {gap.id: [issue for issue in issues if _match(gap, issue)] for gap in gaps}
    matched_ids = {issue.id for matched in by_gap.values() for issue in matched}
    evidence = Evidence(
        RawWorkspace(db.connection(), workspace_id),
        batches,
        [issue for issue in issues if issue.id in matched_ids],
    )
    mapped = {
        entry.issue_id: entry
        for entry in evidence.order_links(
            [issue for issue in issues if issue.id in matched_ids],
        )
    }
    total_orders = {order for entry in mapped.values() for order in entry.sales_order_nos}
    amounts = evidence.amounts(total_orders)
    departments = _departments(db, workspace_id, (gap.owner_name for gap in gaps))

    items = []
    all_reasons: set[str] = set()
    for gap in gaps:
        traces = [mapped[issue.id] for issue in by_gap[gap.id]]
        orders = {number for trace in traces for number in trace.sales_order_nos}
        known, unknown = _sum(orders, amounts)
        reasons = []
        target = _target(gap)
        if not target:
            reasons.append("缺口未绑定体检字段")
        elif not batches.get(target):
            reasons.append("体检未保存该目标的落仓证据")
        if any(not trace.sales_order_nos for trace in traces):
            reasons.append("部分异常单据没有可核验的销售订单关联")
        if gap.gap_type == ALLOCATION and traces:
            reasons.append("已关联订单可计，合产未分配部分涉及的订单仍待确认")
        complete = not reasons
        if unknown:
            reasons.append("部分订单金额缺失、无效或存在冲突")
        all_reasons.update(reasons)
        items.append(
            RemediationItem(
                gap_id=gap.id,
                title=gap.title,
                owner_name=gap.owner_name,
                department_name=departments.get(gap.owner_name),
                undecidable_order_count=len(orders),
                order_count_complete=complete,
                risk_amount=(known if orders else Decimal(0)) if complete and not unknown else None,
                known_risk_amount=known,
                unknown_amount_order_nos=unknown,
                reasons=reasons,
                evidence=traces,
            )
        )

    known, unknown = _sum(total_orders, amounts)
    complete = (
        all(item.order_count_complete for item in items)
        and run.raw_batches is not None
        and run.gap_snapshot is not None
    )
    if run.raw_batches is None:
        all_reasons.add("历史体检未保存落仓批次，无法核验订单或金额")
    if run.gap_snapshot is None:
        all_reasons.add("历史体检未保存缺口清单")
    return RemediationOrderPayload(
        workspace_id=workspace_id,
        check_id=run.id,
        undecidable_order_count=len(total_orders),
        order_count_complete=complete,
        risk_amount=(known if total_orders else Decimal(0)) if complete and not unknown else None,
        known_risk_amount=known,
        unknown_amount_order_nos=unknown,
        reasons=sorted(all_reasons),
        items=items,
    )
