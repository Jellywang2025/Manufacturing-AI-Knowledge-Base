from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import chain

from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion.cde_catalog import CATALOG
from app.modules.ingestion.data_gap_service import ALLOCATION, RECEIPT
from app.modules.ingestion.quality_schemas import DimensionCode, DimensionResult, IssueDetail
from app.modules.ingestion.quality_values import date_value, decimal_value, text_value

type Row = dict[str, object]
type Tables = dict[str, Iterable[Row]]
type Failure = tuple[str, str]
type CustomTargets = dict[tuple[str, str], dict[str, list[int]]]

DIMENSIONS: dict[DimensionCode, str] = {
    "completeness": "完整性",
    "consistency": "一致性",
    "timeliness": "及时性",
    "accuracy": "准确性",
    "uniqueness": "唯一性",
    "alignment": "关联对齐率",
}
TABLES = {f"raw_{item.table_code}": item for item in CATALOG}
FIELDS = {
    field.field_code: field.field_name
    for table in TABLES.values()
    for field in table.required_fields
}
PRIMARY_KEYS = {name: item.required_fields[0].field_code for name, item in TABLES.items()}
RELATIONS = {
    "raw_contracts": {"customer_no": "raw_customers"},
    "raw_opportunities": {"customer_no": "raw_customers", "contract_no": "raw_contracts"},
    "raw_sales_orders": {
        "contract_no": "raw_contracts",
        "opportunity_no": "raw_opportunities",
        "customer_no": "raw_customers",
    },
    "raw_work_orders": {"sales_order_no": "raw_sales_orders"},
    "raw_production_allocations": {
        "work_order_no": "raw_work_orders",
        "sales_order_no": "raw_sales_orders",
    },
    "raw_shipments": {"sales_order_no": "raw_sales_orders"},
    "raw_invoices": {"contract_no": "raw_contracts", "sales_order_no": "raw_sales_orders"},
    "raw_payments": {"contract_no": "raw_contracts", "invoice_no": "raw_invoices"},
}
COMPARISONS = {
    "raw_opportunities": (("contract_no", ("customer_no",)),),
    "raw_sales_orders": (
        ("contract_no", ("customer_no",)),
        ("opportunity_no", ("customer_no", "contract_no")),
    ),
    "raw_work_orders": (("sales_order_no", ("product_code",)),),
    "raw_invoices": (("sales_order_no", ("contract_no",)),),
    "raw_payments": (("invoice_no", ("contract_no",)),),
}


@dataclass
class Findings:
    totals: dict[DimensionCode, int] = field(default_factory=lambda: dict.fromkeys(DIMENSIONS, 0))
    failures: dict[DimensionCode, int] = field(default_factory=lambda: dict.fromkeys(DIMENSIONS, 0))
    issues: list[IssueDetail] = field(default_factory=list)

    def verify(
        self, dimension: DimensionCode, table: str, row: Row, key: str, failure: Failure | None
    ) -> None:
        self.totals[dimension] += 1
        if failure is None:
            return
        issue_type, summary = failure
        self.failures[dimension] += 1
        doc_no = text_value(row.get("raw_doc_no")) or text_value(row.get(PRIMARY_KEYS.get(table, "")))
        # 原始文件保持原样，单据定位文本兼容 PostgreSQL。
        doc_no = doc_no.replace("\x00", "�")
        self.issues.append(
            IssueDetail(
                dimension=dimension,
                table_name=table,
                raw_doc_no=doc_no or "单号未登记",
                field_name=key,
                issue_type=issue_type,
                plain_summary=summary,
            )
        )

    def dimensions(self) -> list[DimensionResult]:
        return [
            DimensionResult(
                code=code,
                name=label,
                total_count=total,
                issue_count=self.failures[code],
                pass_rate=round((total - self.failures[code]) / total * 100, 2) if total else 0,
            )
            for code, label in DIMENSIONS.items()
            for total in [self.totals[code]]
        ]


@dataclass(frozen=True)
class EvidenceRows:
    raw: RawWorkspace
    table: str
    batch_ids: list[int]
    columns: tuple[str, ...]

    def __iter__(self) -> Iterator[Row]:
        for row in self.raw.rows(self.table, self.columns, self.batch_ids):
            yield dict(zip(self.columns, row, strict=True))


def read_evidence(
    raw: RawWorkspace,
    raw_batches: dict[str, list[int]],
    supplements: dict[int, tuple[str, str]],
    custom: CustomTargets | None = None,
) -> tuple[Tables, Tables]:
    grouped: dict[tuple[str, str], list[int]] = defaultdict(list)
    for batch_id, target in supplements.items():
        grouped[target].append(batch_id)
    tables: Tables = {}
    for name, ids in raw_batches.items():
        raw.require_batches(name, ids)
        fields = quality_fields(name, custom or {})
        columns = ("ingest_batch_id", "raw_doc_no", *fields)
        # 只读取白话体检所需字段；审计原始表可以含其他大型业务列。
        tables[name] = EvidenceRows(raw, name, ids, columns)
    for (name, field_name), batches in (custom or {}).items():
        if name not in tables or not batches:
            continue
        tables[name] = _CustomRows(tables[name], name, field_name, custom_values(raw, batches))
    supplied: dict[str, list[EvidenceRows]] = defaultdict(list)
    for (gap_type, name), ids in grouped.items():
        raw.require_batches(name, ids)
        fields = ("shipment_no", "signed_date") if gap_type == RECEIPT else (
            "work_order_no", "sales_order_no", "allocated_qty",
        )
        supplied[gap_type].append(EvidenceRows(raw, name, ids, ("ingest_batch_id", *fields)))
    return tables, {gap_type: chain.from_iterable(rows) for gap_type, rows in supplied.items()}


def quality_fields(table: str, custom: CustomTargets) -> tuple[str, ...]:
    base = [field.field_code for field in TABLES[table].required_fields] if table in TABLES else []
    return tuple(dict.fromkeys([*base, *(field for name, field in custom if name == table)]))


def custom_values(
    raw: RawWorkspace, batches: dict[str, list[int]],
) -> dict[str, tuple[object, str, int]]:
    values: dict[str, tuple[object, str, int]] = {}
    for table, ids in batches.items():
        raw.require_batches(table, ids)
        for batch, key, value in raw.rows(
            table, ("ingest_batch_id", "document_no", "supplement_value"), ids,
        ):
            name = text_value(key)
            prior = values.get(name)
            if name and isinstance(batch, int) and (prior is None or batch >= prior[2]):
                values[name] = (value, table, batch)
    return values


@dataclass(frozen=True)
class _CustomRows:
    rows: Iterable[Row]
    table: str
    field: str
    values: dict[str, tuple[object, str, int]]

    def __iter__(self) -> Iterator[Row]:
        key = PRIMARY_KEYS.get(self.table, "raw_doc_no")
        for row in self.rows:
            number = text_value(row.get("raw_doc_no")) or text_value(row.get(key))
            supplied = self.values.get(number)
            if supplied is not None and not text_value(row.get(self.field)):
                yield {**row, self.field: supplied[0]}
            else:
                yield row


def _latest(rows: Iterable[Row], *keys: str) -> dict[tuple[str, ...], Row]:
    ordered = sorted(rows, key=lambda row: int(text_value(row.get("ingest_batch_id")) or "0"))
    return {tuple(text_value(row.get(key)) for key in keys): row for row in ordered}


def _required(table: str, column: str, row: Row) -> bool:
    if table == "raw_work_orders" and column == "sales_order_no":
        return text_value(row.get("production_mode")) != "merged"
    if table == "raw_opportunities" and column == "contract_no":
        return text_value(row.get("opportunity_status")) == "已转项目"
    return True


def _missing(column: str) -> Failure:
    if column == "customer_signed_at":
        return "missing_receipt_date", "发货单缺少客户签收日期，请核对客户回单。"
    if column == "promised_date":
        return "missing_promised_date", "订单尚未登记承诺交期，请核对客户确认的日期。"
    return "missing_value", f"这张单据缺少{FIELDS[column]}，请核对源单。"


def _key_pair(row: Row) -> tuple[str, str]:
    return text_value(row.get("work_order_no")), text_value(row.get("sales_order_no"))


def valid_allocation(
    work: Row | None, sales: Row | None, value: object,
) -> Decimal | None:
    quantity = decimal_value(value)
    if (
        work is None or sales is None or quantity is None or quantity <= 0
        or text_value(work.get("product_code")) != text_value(sales.get("product_code"))
    ):
        return None
    return quantity


def _allocation_totals(
    tables: Tables, supplements: Tables, index: dict[str, dict[str, Row]]
) -> dict[str, Decimal]:
    original_by_work: dict[str, Decimal] = defaultdict(Decimal)
    original_by_pair: dict[tuple[str, str], Decimal] = defaultdict(Decimal)

    def valid_quantity(row: Row, quantity_field: str) -> Decimal | None:
        work_no, sales_no = _key_pair(row)
        return valid_allocation(
            index["raw_work_orders"].get(work_no), index["raw_sales_orders"].get(sales_no),
            row.get(quantity_field),
        )

    source = {
        text_value(row.get("allocation_no")): row
        for row in tables.get("raw_production_allocations", [])
        if text_value(row.get("allocation_no"))
    }
    for row in source.values():
        qty = valid_quantity(row, "allocated_quantity")
        if qty is not None:
            pair = _key_pair(row)
            original_by_pair[pair] += qty
            original_by_work[pair[0]] += qty

    assigned = original_by_work.copy()
    for key, row in _latest(
        supplements.get(ALLOCATION, []), "work_order_no", "sales_order_no"
    ).items():
        qty = valid_quantity(row, "allocated_qty")
        if qty is None:
            continue
        work_no, sales_no = key
        completed = decimal_value(index["raw_work_orders"][work_no].get("completed_quantity"))
        # 原始分货已齐时沿用原单，缺口补录按工单与销售订单填写累计数量。
        if completed is not None and original_by_work.get(work_no, Decimal(0)) == completed:
            continue
        assigned[work_no] += qty - original_by_pair.get((work_no, sales_no), Decimal(0))
    return assigned


def _compare_fields(
    row: Row,
    other: Row | None,
    fields: Iterable[str],
) -> Iterable[tuple[str, Failure | None]]:
    if other is None:
        return
    for key in fields:
        value = text_value(row.get(key))
        linked = text_value(other.get(key))
        if value and linked:
            yield (
                key,
                (
                    ("conflicting_value", f"这张单据与关联单据的{FIELDS[key]}不同，请核对。")
                    if value != linked
                    else None
                ),
            )


def _sequence(row: Row, field: str, other: Row | None, prior: str) -> Failure | None:
    current_date = date_value(row.get(field))
    prior_date = date_value(other.get(prior)) if other else None
    if current_date is not None and prior_date is not None and current_date < prior_date:
        return "date_out_of_order", f"{FIELDS[field]}早于{FIELDS[prior]}，请核对实际发生日期。"
    return None


def assess(
    tables: Tables, supplements: Tables, custom: CustomTargets | None = None,
) -> Findings:
    findings = Findings()
    index: dict[str, dict[str, Row]] = {}
    for table, key in PRIMARY_KEYS.items():
        index[table] = {
            number: row for row in tables.get(table, []) if (number := text_value(row.get(key)))
        }
    receipts = _latest(supplements.get(RECEIPT, []), "shipment_no")
    allocations = _allocation_totals(tables, supplements, index)

    for table, catalog in TABLES.items():
        key = PRIMARY_KEYS[table]
        seen: set[str] = set()
        for raw in tables.get(table, []):
            row = raw
            doc = text_value(row.get(key))
            if table == "raw_shipments" and not text_value(row.get("customer_signed_at")):
                receipt = receipts.get((doc,))
                if receipt is not None:
                    row = {**row, "customer_signed_at": receipt["signed_date"]}
            for item in catalog.required_fields:
                column = item.field_code
                value = text_value(row.get(column))
                if _required(table, column, row):
                    findings.verify(
                        "completeness", table, row, column, None if value else _missing(column)
                    )
                if value:
                    _check_value(findings, table, row, column, value)

            if doc:
                duplicate = ("duplicate_document", f"{FIELDS[key]}在本台账重复，请核对源单。")
                findings.verify("uniqueness", table, row, key, duplicate if doc in seen else None)
                seen.add(doc)

            linked: dict[str, Row | None] = {}
            for column, target in RELATIONS.get(table, {}).items():
                reference = text_value(row.get(column))
                if reference or _required(table, column, row):
                    other = index[target].get(reference)
                    linked[column] = other
                    mismatch = (
                        "unmatched_reference",
                        f"找不到对应的{TABLES[target].table_name}，请核对{FIELDS[column]}。",
                    )
                    findings.verify("alignment", table, row, column, None if other else mismatch)
            _check_relationships(findings, table, row, linked, index, allocations)
    for table, field_name in custom or {}:
        if field_name in quality_fields(table, {}):
            continue
        for row in tables.get(table, []):
            findings.verify(
                "completeness", table, row, field_name, None if text_value(row.get(field_name)) else (
                    "missing_value", f"这张单据缺少{field_name}，请核对源单。",
                ),
            )
    return findings


def _check_value(findings: Findings, table: str, row: Row, key: str, value: str) -> None:
    issue: Failure | None = None
    if key.endswith(("_amount", "_quantity")):
        number = decimal_value(value)
        if number is None:
            issue = "invalid_number", f"{FIELDS[key]}无法识别为数字，请核对填报。"
        elif number < 0:
            issue = (
                "negative_amount" if key.endswith("_amount") else "negative_quantity",
                (f"{FIELDS[key]}为负数，请核对是否属于冲销、退回或填报差错。"),
            )
    elif key.endswith("_date") or key == "customer_signed_at":
        if date_value(value) is None:
            issue = "invalid_date", f"{FIELDS[key]}不是可识别的日期，请核对填报。"
    elif key == "production_mode":
        if value not in {"make_to_order", "merged"}:
            issue = "invalid_production_mode", "生产方式无法识别，请确认是按单生产还是合并生产。"
    elif key == "contract_type":
        if value not in {"framework", "direct"}:
            issue = "invalid_contract_type", "合同类型无法识别，请确认是框架合同还是直接合同。"
    else:
        return
    findings.verify("accuracy", table, row, key, issue)


def _check_relationships(
    findings: Findings,
    table: str,
    row: Row,
    linked: dict[str, Row | None],
    index: dict[str, dict[str, Row]],
    allocations: dict[str, Decimal],
) -> None:
    for ref, fields in COMPARISONS.get(table, ()):
        for key, issue in _compare_fields(row, linked.get(ref), fields):
            findings.verify("consistency", table, row, key, issue)

    if table == "raw_production_allocations":
        sales = linked.get("sales_order_no")
        work = linked.get("work_order_no")
        if sales and work:
            for key, issue in _compare_fields(work, sales, ("product_code",)):
                findings.verify("consistency", table, row, key, issue)
    if table == "raw_work_orders" and text_value(row.get("production_mode")) == "merged":
        total = decimal_value(row.get("completed_quantity"))
        assigned = allocations.get(text_value(row.get("work_order_no")), Decimal(0))
        if total is not None and total > 0:
            issue = (
                None
                if total == assigned
                else (
                    "missing_production_allocation",
                    "合产工单的分货数量与完工量尚未对齐，请核对实际分货。",
                )
            )
            findings.verify("alignment", table, row, "allocated_quantity", issue)
    if table == "raw_shipments":
        _check_timing(findings, table, row, "customer_signed_at", row, "shipped_date")
        sales = linked.get("sales_order_no")
        signed = date_value(row.get("customer_signed_at"))
        promised = date_value(sales.get("promised_date")) if sales else None
        if signed is not None and promised is not None:
            issue = ("late_delivery", "客户签收晚于订单承诺交期，请核对实际履约情况。")
            findings.verify(
                "timeliness", table, row, "customer_signed_at", issue if signed > promised else None
            )
    elif table == "raw_payments":
        _check_timing(
            findings, table, row, "payment_date", linked.get("invoice_no"), "invoice_date"
        )
    elif table == "raw_sales_orders":
        _check_timing(
            findings, table, row, "promised_date", linked.get("contract_no"), "signed_date"
        )
    elif table == "raw_work_orders":
        sales = linked.get("sales_order_no")
        contract = (
            index["raw_contracts"].get(text_value(sales.get("contract_no"))) if sales else None
        )
        _check_timing(findings, table, row, "completed_date", contract, "signed_date")


def _check_timing(
    findings: Findings, table: str, row: Row, field: str, other: Row | None, prior: str
) -> None:
    if other is not None and date_value(row.get(field)) and date_value(other.get(prior)):
        findings.verify("timeliness", table, row, field, _sequence(row, field, other, prior))
