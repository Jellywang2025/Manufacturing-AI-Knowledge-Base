"""PostgreSQL 原始层关系、质量规则及计数下推。"""

from collections import defaultdict
from decimal import Decimal
from typing import Any, cast
from unicodedata import decimal

import sqlalchemy as sa
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import CTE, FromClause

from app.infra.raw_warehouse import ROW_NUMBER, RawWorkspace
from app.modules.ingestion.data_gap_service import ALLOCATION, RECEIPT
from app.modules.ingestion.quality_engine import (
    COMPARISONS,
    FIELDS,
    PRIMARY_KEYS,
    RELATIONS,
    TABLES,
    CustomTargets,
    Findings,
    _missing,
    quality_fields,
)
from app.modules.ingestion.quality_schemas import DimensionCode, IssueDetail

type Expr = ColumnElement[Any]
_STRIP = "".join(
    chr(number)
    for number in (
        *range(9, 14),
        *range(28, 33),
        133,
        160,
        5760,
        *range(8192, 8203),
        8232,
        8233,
        8239,
        8287,
        12288,
    )
)
# Decimal 接受 Unicode 十进制数字；先转为 PostgreSQL numeric 可识别的字符。
_NON_ASCII_DIGITS = "".join(
    char for code in range(128, 0x110000) if (char := chr(code)).isdecimal()
)
_ASCII_DIGITS = "".join(str(decimal(char)) for char in _NON_ASCII_DIGITS)
_CLOCK = r"(?:[01][0-9]|2[0-3])(?:[0-5][0-9](?:[0-5][0-9])?|:[0-5][0-9](?::[0-5][0-9])?)?"
_ISO_TIME = rf"^{_CLOCK}(?:[.,][0-9]+)?(?:Z|[+-]{_CLOCK}(?:[.,][0-9]+)?)?$"


def _value(field: Expr) -> Expr:
    return sa.func.nullif(sa.func.btrim(field, _STRIP), "")


def _number(field: Expr) -> Expr:
    number = sa.func.translate(field, _NON_ASCII_DIGITS + "_", _ASCII_DIGITS)
    parts = sa.func.lower(number)
    exponent_text = sa.func.split_part(parts, "e", 2)
    exponent = sa.case(
        (sa.func.pg_input_is_valid(exponent_text, "integer"), sa.cast(exponent_text, sa.Integer)),
        else_=0,
    )
    decimals = sa.func.length(sa.func.split_part(sa.func.split_part(parts, "e", 1), ".", 2))
    numeric = sa.case(
        (
            sa.and_(
                number.op("~")(r"^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([Ee][+-]?[0-9]+)?$"),
                sa.func.pg_input_is_valid(number, "numeric"),
            ),
            sa.cast(number, sa.Numeric()),
        ),
    )
    return sa.case(
        (
            sa.or_(
                sa.and_(numeric == 0, (sa.cast(exponent, sa.BigInteger) - decimals).between(-28, 28)),
                sa.and_(
                    sa.func.abs(numeric) >= Decimal("1e-28"), sa.func.abs(numeric) < Decimal("1e29")
                ),
            ),
            numeric,
        ),
    )


def _date(field: Expr) -> Expr:
    week = sa.func.regexp_substr(
        field,
        r"^(?:[0-9]{4}-W(0[1-9]|[1-4][0-9]|5[0-3])(-[1-7])?"
        r"|[0-9]{4}W(0[1-9]|[1-4][0-9]|5[0-3])[1-7]?)",
    )
    week_parts = sa.func.regexp_replace(week, r"^([0-9]{4})-?W([0-9]{2})-?([1-7]?)$", r"\1-\2-\3")
    iso_week = sa.case((sa.func.length(week_parts) == 8, week_parts.concat("1")), else_=week_parts)
    week_format = "IYYY-IW-ID"
    week_date = sa.case(
        (
            sa.and_(iso_week.is_not(None), ~iso_week.startswith("0000")),
            sa.func.to_date(iso_week, week_format),
        ),
    )
    # 用回读剔除没有第 53 周的年份，并保留普通 ISO 与 ISO 周日期的旧口径。
    prefix = sa.func.coalesce(
        week,
        sa.func.regexp_substr(field, r"^(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{8})"),
    )
    day = sa.case(
        (sa.func.to_char(week_date, week_format) == iso_week, week_date),
        (sa.func.pg_input_is_valid(prefix, "date") & week.is_(None), sa.cast(prefix, sa.Date())),
    )
    suffix = sa.func.substr(field, sa.func.length(prefix) + 2)
    return sa.case((sa.or_(field == prefix, suffix.op("~")(_ISO_TIME)), day))


def _latest(rows: CTE, *keys: str) -> CTE:
    columns = [rows.c[key] for key in keys]
    ranked = (
        sa.select(
            *rows.c,
            sa.func.row_number()
            .over(
                partition_by=columns,
                order_by=(rows.c.ingest_batch_id.desc(), rows.c[ROW_NUMBER.value].desc()),
            )
            .label("__raw_latest_rank"),
        )
        .where(*(col.is_not(None) for col in columns))
        .cte()
    )
    return (
        sa.select(*(ranked.c[col.key] for col in rows.c))
        .where(ranked.c.__raw_latest_rank == 1)
        .cte()
    )


def _supplied(raw: RawWorkspace, batches: dict[str, list[int]], fields: tuple[str, ...]) -> CTE:
    projections = []
    for table, ids in batches.items() or [("", [])]:
        if ids:
            raw.require_batches(table, ids)
        source = raw.quality_projection(table, fields, ids)
        projections.append(
            sa.select(
                source.c.ingest_batch_id,
                source.c[ROW_NUMBER.value],
                *(_value(source.c[name]).label(name) for name in fields),
            )
        )
    return (projections[0] if len(projections) == 1 else sa.union_all(*projections)).cte()


def _with_effective_values(
    raw: RawWorkspace,
    table: str,
    batch_ids: list[int],
    receipts: CTE,
    custom: CustomTargets,
) -> CTE:
    fields = quality_fields(table, custom)
    if batch_ids:
        raw.require_batches(table, batch_ids)
    base = raw.quality_projection(table, fields, batch_ids)
    origin: FromClause = base
    effective = {field: _value(base.c[raw.quality_field(field)]) for field in fields}
    doc = _value(base.c.raw_doc_no)
    if table == "raw_shipments":
        origin = origin.outerjoin(receipts, effective["shipment_no"] == receipts.c.shipment_no)
        effective["customer_signed_at"] = sa.func.coalesce(
            effective["customer_signed_at"],
            receipts.c.signed_date,
        )
    for (name, field), batches in custom.items():
        if name != table or not batches:
            continue
        additions = _latest(
            _supplied(raw, batches, ("document_no", "supplement_value")),
            "document_no",
        )
        key = effective.get(PRIMARY_KEYS.get(table, ""), doc)
        origin = origin.outerjoin(additions, sa.func.coalesce(doc, key) == additions.c.document_no)
        effective[field] = sa.func.coalesce(effective[field], additions.c.supplement_value)
    return (
        sa.select(
            base.c.ingest_batch_id,
            base.c[ROW_NUMBER.value],
            sa.func.coalesce(
                doc, effective.get(PRIMARY_KEYS.get(table, ""), doc), "单号未登记"
            ).label("raw_doc_no"),
            *(expr.label(raw.quality_field(field)) for field, expr in effective.items()),
        )
        .select_from(origin)
        .cte()
    )


def _valid_allocations(
    rows: CTE,
    quantity: str,
    work: CTE,
    orders: CTE,
) -> CTE:
    qty = _number(rows.c[quantity])
    return (
        sa.select(rows.c.work_order_no, rows.c.sales_order_no, qty.label("qty"))
        .select_from(
            rows.join(work, work.c.work_order_no == rows.c.work_order_no).join(
                orders, orders.c.sales_order_no == rows.c.sales_order_no
            ),
        )
        .where(qty > 0, work.c.product_code.is_not_distinct_from(orders.c.product_code))
        .cte()
    )


def _allocations(
    latest: dict[str, CTE],
    raw: RawWorkspace,
    batches: dict[str, list[int]],
) -> CTE:
    work = latest["raw_work_orders"]
    orders = latest["raw_sales_orders"]
    original = _valid_allocations(
        latest["raw_production_allocations"], "allocated_quantity", work, orders
    )
    pairs = (
        sa.select(
            original.c.work_order_no,
            original.c.sales_order_no,
            sa.func.sum(original.c.qty).label("qty"),
        )
        .group_by(original.c.work_order_no, original.c.sales_order_no)
        .cte()
    )
    totals = (
        sa.select(
            pairs.c.work_order_no,
            sa.func.sum(pairs.c.qty).label("qty"),
        )
        .group_by(pairs.c.work_order_no)
        .cte()
    )
    supplements = _valid_allocations(
        _latest(
            _supplied(raw, batches, ("work_order_no", "sales_order_no", "allocated_qty")),
            "work_order_no",
            "sales_order_no",
        ),
        "allocated_qty",
        work,
        orders,
    )
    delta = (
        sa.select(
            supplements.c.work_order_no,
            sa.func.sum(supplements.c.qty - sa.func.coalesce(pairs.c.qty, 0)).label("qty"),
        )
        .select_from(
            supplements.outerjoin(
                pairs,
                sa.and_(
                    supplements.c.work_order_no == pairs.c.work_order_no,
                    supplements.c.sales_order_no == pairs.c.sales_order_no,
                ),
            )
        )
        .group_by(supplements.c.work_order_no)
        .cte()
    )
    qty = sa.func.coalesce(totals.c.qty, 0)
    return (
        sa.select(
            work.c.work_order_no,
            sa.case(
                (qty == _number(work.c.completed_quantity), qty),
                else_=qty + sa.func.coalesce(delta.c.qty, 0),
            ).label("qty"),
        )
        .select_from(
            work.outerjoin(totals, totals.c.work_order_no == work.c.work_order_no).outerjoin(
                delta, delta.c.work_order_no == work.c.work_order_no
            )
        )
        .cte()
    )


def _required(table: str, name: str, row: CTE) -> Expr:
    if table == "raw_work_orders" and name == "sales_order_no":
        return row.c.production_mode.is_distinct_from("merged")
    if table == "raw_opportunities" and name == "contract_no":
        return row.c.opportunity_status == "已转项目"
    return sa.true()


def _invalid_reasons(field: str, value: Expr) -> list[tuple[Expr, str, str]]:
    label = FIELDS.get(field, field)
    if field.endswith(("_amount", "_quantity")):
        number = _number(value)
        return [
            (number.is_(None), "invalid_number", f"{label}无法识别为数字，请核对填报。"),
            (
                number < 0,
                "negative_amount" if field.endswith("_amount") else "negative_quantity",
                f"{label}为负数，请核对是否属于冲销、退回或填报差错。",
            ),
        ]
    if field.endswith("_date") or field == "customer_signed_at":
        return [(_date(value).is_(None), "invalid_date", f"{label}不是可识别的日期，请核对填报。")]
    if field == "production_mode":
        return [
            (
                value.not_in(["make_to_order", "merged"]),
                "invalid_production_mode",
                "生产方式无法识别，请确认是按单生产还是合并生产。",
            )
        ]
    if field == "contract_type":
        return [
            (
                value.not_in(["framework", "direct"]),
                "invalid_contract_type",
                "合同类型无法识别，请确认是框架合同还是直接合同。",
            )
        ]
    return []


class RuleChecks:
    def __init__(self) -> None:
        self.values: list[tuple[Any, ...]] = []

    def add(
        self,
        dim: DimensionCode,
        field: str,
        when: Expr,
        reasons: list[tuple[Expr, str, str]],
    ) -> None:
        self.values.append(
            (
                sa.literal(len(self.values)),
                sa.literal(dim),
                sa.literal(field),
                when,
                sa.case(*((condition, sa.literal(code)) for condition, code, _ in reasons)),
                sa.case(*((condition, sa.literal(label)) for condition, _, label in reasons)),
            )
        )

    def compare(self, field: str, left: Expr, right: Expr) -> None:
        self.add(
            "consistency",
            field,
            sa.and_(left.is_not(None), right.is_not(None)),
            [
                (
                    left != right,
                    "conflicting_value",
                    f"这张单据与关联单据的{FIELDS[field]}不同，请核对。",
                ),
            ],
        )

    def timing(self, field: str, left: Expr, right: Expr, prior: str) -> None:
        later, earlier = _date(left), _date(right)
        self.add(
            "timeliness",
            field,
            sa.and_(later.is_not(None), earlier.is_not(None)),
            [
                (
                    later < earlier,
                    "date_out_of_order",
                    f"{FIELDS[field]}早于{FIELDS[prior]}，请核对实际发生日期。",
                ),
            ],
        )

    def results(self, origin: FromClause, row: CTE) -> CTE:
        rules = (
            sa.values(
                sa.column("ordinal", sa.Integer),
                sa.column("dimension", sa.Text),
                sa.column("field", sa.Text),
                sa.column("applies", sa.Boolean),
                sa.column("code", sa.Text),
                sa.column("message", sa.Text),
                name="quality_rules",
            )
            .data(self.values)
            .lateral("quality_rules")
        )
        return (
            sa.select(
                row.c.ingest_batch_id,
                row.c[ROW_NUMBER.value],
                row.c.raw_doc_no,
                rules.c.ordinal,
                rules.c.dimension,
                rules.c.field,
                rules.c.code,
                rules.c.message,
            )
            .select_from(origin.join(rules, sa.true()))
            .where(rules.c.applies)
            .cte()
        )


def _checks(
    table: str,
    base: CTE,
    latest: dict[str, CTE],
    allocations: CTE,
    custom: CustomTargets,
) -> CTE:
    checks = RuleChecks()
    key = PRIMARY_KEYS.get(table)
    row, origin = base, base
    if key is not None:
        row = sa.select(
            *base.c,
            sa.func.row_number()
            .over(
                partition_by=base.c[key],
                order_by=(base.c.ingest_batch_id, base.c[ROW_NUMBER.value]),
            )
            .label("__raw_duplicate_rank"),
        ).cte()
        origin = row
    for field in quality_fields(table, custom):
        value = row.c[RawWorkspace.quality_field(field)]
        code, message = (
            _missing(field)
            if field in FIELDS
            else (
                "missing_value",
                f"这张单据缺少{field}，请核对源单。",
            )
        )
        checks.add(
            "completeness",
            field,
            _required(table, field, row),
            [
                (value.is_(None), code, message),
            ],
        )
        reasons = _invalid_reasons(field, value)
        if reasons and field in quality_fields(table, {}):
            checks.add("accuracy", field, value.is_not(None), reasons)
    if key is not None:
        checks.add(
            "uniqueness",
            key,
            row.c[key].is_not(None),
            [
                (
                    row.c.__raw_duplicate_rank > 1,
                    "duplicate_document",
                    f"{FIELDS[key]}在本台账重复，请核对源单。",
                ),
            ],
        )

    linked = {}
    for field, target in RELATIONS.get(table, {}).items():
        other = latest[target].alias()
        linked[field] = other
        target_key = other.c[PRIMARY_KEYS[target]]
        origin = origin.outerjoin(other, row.c[field] == target_key)
        checks.add(
            "alignment",
            field,
            sa.or_(row.c[field].is_not(None), _required(table, field, row)),
            [
                (
                    target_key.is_(None),
                    "unmatched_reference",
                    f"找不到对应的{TABLES[target].table_name}，请核对{FIELDS[field]}。",
                ),
            ],
        )
    for ref, fields in COMPARISONS.get(table, ()):
        for field in fields:
            checks.compare(field, row.c[field], linked[ref].c[field])
    if table == "raw_production_allocations":
        checks.compare(
            "product_code",
            linked["work_order_no"].c.product_code,
            linked["sales_order_no"].c.product_code,
        )
    elif table == "raw_work_orders":
        origin = origin.outerjoin(allocations, row.c.work_order_no == allocations.c.work_order_no)
        completed = _number(row.c.completed_quantity)
        checks.add(
            "alignment",
            "allocated_quantity",
            sa.and_(row.c.production_mode == "merged", completed > 0),
            [
                (
                    completed != sa.func.coalesce(allocations.c.qty, 0),
                    "missing_production_allocation",
                    "合产工单的分货数量与完工量尚未对齐，请核对实际分货。",
                ),
            ],
        )
        contract = latest["raw_contracts"].alias()
        origin = origin.outerjoin(
            contract, linked["sales_order_no"].c.contract_no == contract.c.contract_no
        )
        checks.timing("completed_date", row.c.completed_date, contract.c.signed_date, "signed_date")
    elif table == "raw_shipments":
        checks.timing(
            "customer_signed_at", row.c.customer_signed_at, row.c.shipped_date, "shipped_date"
        )
        signed = _date(row.c.customer_signed_at)
        promised = _date(linked["sales_order_no"].c.promised_date)
        checks.add(
            "timeliness",
            "customer_signed_at",
            sa.and_(signed.is_not(None), promised.is_not(None)),
            [
                (
                    signed > promised,
                    "late_delivery",
                    "客户签收晚于订单承诺交期，请核对实际履约情况。",
                ),
            ],
        )
    elif table == "raw_payments":
        checks.timing(
            "payment_date", row.c.payment_date, linked["invoice_no"].c.invoice_date, "invoice_date"
        )
    elif table == "raw_sales_orders":
        checks.timing(
            "promised_date", row.c.promised_date, linked["contract_no"].c.signed_date, "signed_date"
        )
    return checks.results(origin, row)


def assess(
    raw: RawWorkspace,
    batches: dict[str, list[int]],
    supplements: dict[int, tuple[str, str]],
    custom: CustomTargets,
) -> Findings:
    supplied: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for batch_id, (kind, table) in supplements.items():
        supplied[kind][table].append(batch_id)
    receipts = _latest(
        _supplied(raw, supplied[RECEIPT], ("shipment_no", "signed_date")), "shipment_no"
    )
    effective = {
        name: _with_effective_values(raw, name, batches.get(name, []), receipts, custom)
        for name in dict.fromkeys((*TABLES, *(table for table, _ in custom)))
    }
    latest = {name: _latest(effective[name], key) for name, key in PRIMARY_KEYS.items()}
    allocations = _allocations(latest, raw, supplied[ALLOCATION])
    findings = Findings()
    for table, ids in batches.items():
        if not ids or table not in effective:
            continue
        checked = _checks(table, effective[table], latest, allocations, custom)
        group = sa.select(
            checked.c.dimension,
            sa.func.count().label("total"),
            sa.func.count(checked.c.code).label("failed"),
        ).group_by(checked.c.dimension)
        # 只回传各维度计数和失败明细，成功原始行留在 PostgreSQL。
        issue = (
            sa.select(
                checked.c.dimension,
                checked.c.raw_doc_no,
                checked.c.field,
                checked.c.code,
                checked.c.message,
            )
            .where(checked.c.code.is_not(None))
            .order_by(
                checked.c.ingest_batch_id,
                checked.c[ROW_NUMBER.value],
                checked.c.ordinal,
            )
        )
        for dim, total, failed in raw.connection.execute(group):
            key = cast(DimensionCode, dim)
            findings.totals[key] += total
            findings.failures[key] += failed
        findings.issues.extend(
            IssueDetail(
                dimension=dim,
                table_name=table,
                raw_doc_no=number.replace("\ue0000", "�").replace("\ue0001", "\ue000"),
                field_name=field,
                issue_type=code,
                plain_summary=message,
            )
            for dim, number, field, code, message in raw.connection.execute(issue)
        )
    return findings
