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
from app.modules.ingestion.quality_engine import PRIMARY_KEYS, custom_values, valid_allocation
from app.modules.ingestion.quality_models import QualityIssue
from app.modules.ingestion.quality_results import get_run
from app.modules.ingestion.quality_schemas import CustomAtCheck, GapAtCheck
from app.modules.ingestion.quality_values import decimal_value, text_value
from app.modules.system.models import Department, User


class RemediationSource(BaseModel):
    sales_order_no: str
    table_name: str
    batch_id: int


class RemediationBasis(BaseModel):
    issue_id: int
    table_name: str
    raw_doc_no: str
    field_name: str
    sales_order_nos: list[str]
    unverified_order_nos: list[str]
    batch_ids: list[int]
    related_sources: list[RemediationSource]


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
        allocation_batches: dict[str, list[int]],
        custom_snapshot: Sequence[CustomAtCheck],
        issues: Sequence[QualityIssue],
    ):
        self.raw = raw
        self.batches = batches
        self.allocation_batches = allocation_batches
        self.custom = {
            (entry.table_name, entry.field_name): entry.batches for entry in custom_snapshot
        }
        self.corrections: dict[tuple[str, str], dict[str, tuple[object, str, int]]] = {}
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
        fields = set(columns) | set(filters)
        replacements = {}
        for name in fields:
            key = (table, name)
            if key not in self.custom:
                continue
            if key not in self.corrections:
                self.corrections[key] = custom_values(self.raw, self.custom[key])
            if self.corrections[key]:
                replacements[name] = self.corrections[key]
        known = {name.casefold() for name in self.raw.columns(table)} | {
            "raw_doc_no",
            "ingest_batch_id",
        }
        relation = [
            RawFilter(name, choices)
            for name, choices in filters.items()
            if name in known and choices
        ]
        for name, choices in filters.items():
            documents = {
                key
                for key, (value, _, _) in replacements.get(name, {}).items()
                if text_value(value) in choices
            }
            if documents:
                relation.append(RawFilter("raw_doc_no", documents))
        if not relation:
            return []
        if not replacements:
            return list(
                self.raw.rows(
                    table,
                    columns,
                    batches,
                    organization=relation,
                    quality_text=True,
                )
            )

        key = PRIMARY_KEYS.get(table, "raw_doc_no")
        selected = tuple(dict.fromkeys((*columns, *filters, "raw_doc_no", key)))
        rows = []
        for cells in self.raw.rows(
            table,
            selected,
            batches,
            organization=relation,
            quality_text=True,
        ):
            record = dict(zip(selected, cells, strict=True))
            doc = text_value(record["raw_doc_no"]) or text_value(record[key])
            for name, corrections in replacements.items():
                if doc in corrections and not text_value(record[name]):
                    record[name] = corrections[doc][0]
            if any(text_value(record[name]) in choices for name, choices in filters.items()):
                rows.append(tuple(record[name] for name in columns))
        return rows

    def _documents(self, table: str, identifiers: set[str]) -> dict[str, list[EvidenceRow]]:
        key = PRIMARY_KEYS.get(table, "raw_doc_no")
        records = self.rows(
            table,
            {key: identifiers, "raw_doc_no": identifiers},
            ("raw_doc_no", key, "sales_order_no", "ingest_batch_id", "invoice_no"),
        )
        found: dict[str, list[EvidenceRow]] = defaultdict(list)
        for record in records:
            doc, business_key = map(text_value, record[:2])
            for number in {doc, business_key} & identifiers:
                found[number].append(record)
        return found

    def _order_index(self, order_nos: set[str]) -> dict[str, tuple[object, object]]:
        return {
            text_value(number): (product, batch_id)
            for number, product, batch_id in self.rows(
                "raw_sales_orders",
                {"sales_order_no": order_nos},
                ("sales_order_no", "product_code", "ingest_batch_id"),
            )
        }

    def _allocations(self, work_nos: set[str]) -> dict[str, set[tuple[str, str, int]]]:
        work = {
            text_value(key): (product, completed)
            for key, product, completed in self.rows(
                "raw_work_orders",
                {"work_order_no": work_nos},
                ("work_order_no", "product_code", "completed_quantity"),
            )
        }
        raw_table = "raw_production_allocations"
        original_keys = self.rows(raw_table, {"work_order_no": work_nos}, ("allocation_no",))
        original = {
            text_value(entry[0]): entry[1:]
            for entry in self.rows(
                raw_table,
                {"allocation_no": {text_value(key[0]) for key in original_keys} - {""}},
                (
                    "allocation_no",
                    "work_order_no",
                    "sales_order_no",
                    "allocated_quantity",
                    "ingest_batch_id",
                ),
            )
        }
        supplements = {}
        for table, ids in self.allocation_batches.items():
            for work_no, order, qty, batch_id in self.raw.rows(
                table,
                ("work_order_no", "sales_order_no", "allocated_qty", "ingest_batch_id"),
                ids,
                relation=RawFilter("work_order_no", work_nos),
                quality_text=True,
            ):
                pair = text_value(work_no), text_value(order)
                earlier = supplements.get(pair)
                if isinstance(batch_id, int) and (earlier is None or batch_id > earlier[2]):
                    supplements[pair] = qty, table, batch_id
        orders = self._order_index(
            {text_value(entry[1]) for entry in original.values()} | {key[1] for key in supplements}
        )

        def valid(work_no: str, order_no: str, qty: object) -> Decimal | None:
            left, right = work.get(work_no), orders.get(order_no)
            return valid_allocation(
                {"product_code": left[0]} if left is not None else None,
                {"product_code": right[0]} if right is not None else None,
                qty,
            )

        totals: dict[str, Decimal] = defaultdict(Decimal)
        original_links: dict[tuple[str, str], set[tuple[str, int]]] = defaultdict(set)
        with localcontext() as ctx:
            ctx.prec = 80
            for work_value, order_value, quantity, batch_id in original.values():
                work_no, order_no = text_value(work_value), text_value(order_value)
                qty = valid(work_no, order_no, quantity)
                if qty is not None and isinstance(batch_id, int):
                    totals[work_no] += qty
                    original_links[work_no, order_no].add((raw_table, batch_id))

        for (work_no, order_no), (quantity, table, batch_id) in supplements.items():
            qty = valid(work_no, order_no, quantity)
            if qty is not None and decimal_value(work[work_no][1]) != totals.get(
                work_no, Decimal(0)
            ):
                original_links[work_no, order_no] = {(table, batch_id)}

        links: dict[str, set[tuple[str, str, int]]] = defaultdict(set)
        for (work_no, order_no), entries in original_links.items():
            links[work_no].update((order_no, table, batch_id) for table, batch_id in entries)
        return links

    def _referenced_orders(
        self,
        target: str,
        field: str,
    ) -> dict[str, set[tuple[str, str, int]]]:
        identifiers = {
            text_value(row[1]) for rows in self.records.get(target, {}).values() for row in rows
        } - {""}
        table = "raw_sales_orders"
        matched = self.rows(table, {field: identifiers}, ("sales_order_no",))
        orders = {text_value(number) for (number,) in matched} - {""}
        latest = {
            text_value(number): (text_value(reference), batch)
            for number, reference, batch in self.rows(
                table, {"sales_order_no": orders}, ("sales_order_no", field, "ingest_batch_id")
            )
        }
        result: dict[str, set[tuple[str, str, int]]] = defaultdict(set)
        for number, (reference, batch) in latest.items():
            if reference in identifiers and isinstance(batch, int):
                result[reference].add((number, table, batch))
        return result

    def order_links(self, issues: Sequence[QualityIssue]) -> list[RemediationBasis]:
        work_nos = {
            text_value(row[1])
            for rows in self.records.get("raw_work_orders", {}).values()
            for row in rows
        } - {""}
        links = {
            table: self._referenced_orders(table, field)
            for table, field in (
                ("raw_contracts", "contract_no"),
                ("raw_customers", "customer_no"),
                ("raw_opportunities", "opportunity_no"),
            )
            if table in self.records
        }
        if work_nos:
            links["raw_work_orders"] = self._allocations(work_nos)
        invoices = {
            text_value(row[4])
            for rows in self.records.get("raw_payments", {}).values()
            for row in rows
        } - {""}
        payments = {
            text_value(invoice): (text_value(order), batch)
            for invoice, order, batch in self.rows(
                "raw_invoices",
                {"invoice_no": invoices},
                ("invoice_no", "sales_order_no", "ingest_batch_id"),
            )
        }

        result = []
        for issue in issues:
            entries = self.records[issue.table_name].get(issue.raw_doc_no, [])
            found = {text_value(entry[2]) for entry in entries} - {""}
            batches = {entry[3] for entry in entries if isinstance(entry[3], int)}
            related = set()
            for entry in entries:
                related.update(links.get(issue.table_name, {}).get(text_value(entry[1]), ()))
                if issue.table_name == "raw_payments":
                    order, batch = payments.get(text_value(entry[4]), ("", None))
                    if order and isinstance(batch, int):
                        related.add((order, "raw_invoices", batch))
            found.update(order for order, _, _ in related)
            result.append(
                RemediationBasis(
                    issue_id=issue.id,
                    table_name=issue.table_name,
                    raw_doc_no=issue.raw_doc_no,
                    field_name=issue.field_name,
                    sales_order_nos=sorted(found),
                    unverified_order_nos=[],
                    batch_ids=sorted(batches),
                    related_sources=[
                        RemediationSource(sales_order_no=order, table_name=table, batch_id=batch)
                        for order, table, batch in sorted(related)
                    ],
                )
            )
        candidates = {number for entry in result for number in entry.sales_order_nos}
        ledger = self._order_index(candidates)
        for entry in result:
            entry.unverified_order_nos = sorted(set(entry.sales_order_nos) - ledger.keys())
            entry.sales_order_nos = [number for number in entry.sales_order_nos if number in ledger]
            confirmed = set(entry.sales_order_nos)
            related = {
                (source.sales_order_no, source.table_name, source.batch_id)
                for source in entry.related_sources
                if source.sales_order_no in confirmed
            }
            for number in confirmed:
                batch_id = ledger[number][1]
                if isinstance(batch_id, int):
                    related.add((number, "raw_sales_orders", batch_id))
            entry.related_sources = [
                RemediationSource(sales_order_no=number, table_name=table, batch_id=batch)
                for number, table, batch in sorted(related)
            ]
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
        run.allocation_batches or {},
        [CustomAtCheck.model_validate(item) for item in run.custom_batch_snapshot or []],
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
        if any(not trace.sales_order_nos or trace.unverified_order_nos for trace in traces):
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
