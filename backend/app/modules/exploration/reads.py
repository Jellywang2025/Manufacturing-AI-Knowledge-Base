"""确定性取数。只消费现有业务口径、授权原单和正式资料索引。"""

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, localcontext
from itertools import batched
from time import perf_counter

from fastapi import HTTPException
from pydantic import JsonValue
from sqlalchemy import event, false, func, or_, select, text, true
from sqlalchemy.orm import Session, sessionmaker

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import _decode, _encode
from app.modules.analytics import overview_service as otc
from app.modules.analytics.models import SettlementRevision
from app.modules.analytics.sql_guard import organization_filters
from app.modules.analytics.warehouse import AnalyticsWarehouse, ContractRow
from app.modules.exploration.orders import original
from app.modules.exploration.planning import Plan, month_start
from app.modules.exploration.source_rows import combined, current_orders, landed_batches, projected
from app.modules.harness.models import Proposal
from app.modules.harness.service import scope
from app.modules.ingestion.quality_values import business_event_date, text_value
from app.modules.knowledge import qa_index
from app.modules.knowledge import service as knowledge
from app.modules.knowledge.contract_list_queries import contract_rows as scoped_contract_rows
from app.modules.knowledge.contract_projection_service import (
    contract_page_candidates,
    contract_projections,
    settlement_key,
)
from app.modules.knowledge.models import Space
from app.modules.knowledge.permissions import space_condition
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.rule_assets.access import guide_scope
from app.modules.rule_assets.models import Asset, AssetVersion
from app.modules.system.models import AuditLog, DataScope, Department
from app.spec07_ports import DraftInput, JsonObject, MarginPort, MarginQuery, MarginResult
from otc_domain_pack.mapping_allocations import classifications
from otc_domain_pack.mapping_templates import CONTRACT_PATHS

QUERY_SECONDS = 2.95
ROUND_SECONDS = 15.0
LIMIT = 15
MAX_SCOPE_KEYS = 5000


class ScopeTooWide(ValueError):
    """需要用明确地区或原单缩小所问范围。"""

RESTRICTED = "当前授权范围内无法核验所问资料或原单。"
MISSING = "当前资料不足，补齐业务依据后可重新查证。"
TIMEOUT = "查证超过本轮时限，请缩小范围后重试。"
METRICS = {
    "overdue_receivables": "已确认逾期未收", "paid_amount": "已收",
    "outstanding_amount": "未收", "order_quantity": "下单量", "delivered_quantity": "已交付量",
    "unshipped_quantity": "待发量", "margin": "毛利", "margin_rate": "毛利率",
    "missing_count": "缺依据订单数", "margin_change": "毛利变动",
    "revenue": "可核算收入", "valid_count": "可核算订单",
    "verified_paid_amount": "已核部分实收", "verified_outstanding_amount": "已核部分未收",
    "verified_overdue_receivables": "已核部分逾期未收", "covered_contract_count": "已核合同数",
    "unallocated_contract_count": "待分摊合同数",
}
DATA_GAP: JsonObject = {"type": "data_gap", "label": "前往登记 Data Gap"}


@contextmanager
def statement_budget(db: Session, deadline: float) -> Iterator[None]:
    if perf_counter() >= deadline:
        raise TimeoutError(TIMEOUT)
    budgets = db.info.setdefault("exploration_deadlines", [])
    if budgets:
        budgets.append(deadline)
        try:
            yield
        finally:
            budgets.pop()
        return
    connection = db.connection()
    postgres = connection.dialect.name == "postgresql"

    def before_statement(_connection, cursor, *_args):
        milliseconds = min(2900, int((min(budgets) - perf_counter()) * 1000))
        if milliseconds < 1:
            raise TimeoutError(TIMEOUT)
        if postgres:
            # 用 DBAPI 设当前事务的剩余预算，避免 SQLAlchemy 监听器对自身递归。
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", (str(milliseconds),))

    budgets.append(deadline)
    try:
        if perf_counter() >= deadline:
            raise TimeoutError(TIMEOUT)
        if postgres:
            remaining = str(min(2900, max(1, int((deadline - perf_counter()) * 1000))))
            connection.exec_driver_sql("SELECT set_config('statement_timeout', %s, true)", (remaining,))
        event.listen(connection, "before_cursor_execute", before_statement)
        yield
    finally:
        budgets.pop()
        if not connection.closed and event.contains(connection, "before_cursor_execute", before_statement):
            event.remove(connection, "before_cursor_execute", before_statement)


@contextmanager
def read_session(factory: sessionmaker[Session], deadline: float) -> Iterator[Session]:
    if perf_counter() >= deadline:
        raise TimeoutError(TIMEOUT)
    with factory() as db:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        with statement_budget(db, deadline):
            yield db


def expired(error: BaseException) -> bool:
    while True:
        if getattr(getattr(error, "orig", None), "sqlstate", None) == "57014":
            return True
        if isinstance(error, (TimeoutError, qa_index.RetrievalTimeout)):
            return True
        if error.__context__ is None or error.__context__ is error:
            return False
        error = error.__context__


def metric(code: str, value: Decimal | int | None, unit: str) -> JsonObject:
    return {"code": code, "value": str(value) if value is not None else None, "unit": unit}


def total(values: Sequence[Decimal | None]) -> Decimal | None:
    if not values or any(value is None for value in values):
        return None
    with localcontext(prec=90):
        return sum((value for value in values if value is not None), Decimal(0))


@dataclass
class Verified:
    metrics: list[JsonObject] = field(default_factory=list)
    evidence: list[JsonObject] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    chart: list[JsonObject] = field(default_factory=list)
    draft: DraftInput | None = None
    anchors: dict[int, dict[int, qa_index.Stamp]] = field(default_factory=dict)
    mapping_id: int | None = None
    ruling_id: int | None = None
    ruling_day: date | None = None
    data_stamp: tuple[int | None, ...] | None = None
    margin_stamp: tuple[int | None, ...] | None = None
    margin_reads: list[tuple[MarginQuery, MarginResult]] = field(default_factory=list)
    proposals: list[tuple[int, int, str, str]] | None = None
    rules: list[tuple[int, str, str, int]] | None = None
    restricted: bool = False
    missing: bool = False

    def json(self, plan: Plan, *, follow_up: str | None = None) -> JsonObject:
        restricted = self.restricted or plan.restricted
        has_data = bool(self.evidence or self.draft or self.notes or any(
            row["value"] is not None for row in self.metrics
        ))
        if restricted:
            return shell("restricted", plan, RESTRICTED)
        if not has_data:
            value = shell("missing", plan, self.limitations[0] if self.limitations else MISSING)
            return value | {"metrics": list(self.metrics), "guidance": grant_gap(plan, self.limitations)}
        status = "partial" if self.limitations or self.missing else "ok"
        suggestions = [
            f"{METRICS.get(str(item['code']), str(item['code']))} {item['value']} {item['unit']}"
            for item in self.metrics if item["value"] is not None and item["unit"] != "比例"
        ]
        answer = "；".join(suggestions + self.notes) or "已定位可核验的原单与正式依据。"
        limits = list(dict.fromkeys(self.limitations))
        if not limits:
            limits = ["仅包含所选业务日和当前授权内可核对的记录。"]
        return {
            "status": status, "plan": list(plan.steps()), "answer": answer,
            "metrics": list(self.metrics), "evidence": list(self.evidence), "limitations": list(limits),
            "follow_up": follow_up, "chart": list(self.chart),
            "draft": self.draft.model_dump(mode="json") if self.draft else None,
            "guidance": grant_gap(plan, self.limitations) if self.missing else None,
        }


def shell(status: str, plan: Plan, reason: str) -> JsonObject:
    return {
        "status": status, "plan": list(plan.steps()) if status == "missing" else [],
        "answer": reason, "metrics": [], "evidence": [], "limitations": [reason],
        "follow_up": None, "draft": None, "guidance": None,
    }


def grant_gap(plan: Plan, limitations: list[str]) -> JsonObject:
    mandatory = {
        "margin": "订单成本、收入与红字对齐凭据",
        "receivables": "合同应收、实收流水与可核对的到期依据",
        "delivery": "订单数量、发货记录及有效签收凭据",
    }
    needed = [mandatory[tool] for tool in plan.route.tools if tool in mandatory]
    missing: list[JsonValue] = list(needed or limitations or ["所问业务的原始台账与可核验来源"])
    guidance = DATA_GAP.copy()
    guidance["needed"] = missing
    return guidance


def apply_margin(result: Verified, value: MarginResult) -> None:
    revenue = next((row.get("value") for row in value.breakdown if row.get("code") == "revenue"), None)
    if revenue is None and value.total == len(value.items):
        valid_revenues = [row.revenue for row in value.items if row.status == "valid"]
        revenue = str(total(valid_revenues)) if valid_revenues and all(v is not None for v in valid_revenues) else None
    result.metrics.extend([
        metric("margin", value.margin, "元"),
        metric("margin_rate", value.margin_rate, "比例"),
        {"code": "revenue", "value": revenue if value.valid_count else None, "unit": "元"},
        metric("valid_count", value.valid_count, "单"),
        metric("missing_count", value.missing_count, "单"),
    ])
    result.missing |= value.valid_count == 0 or value.missing_count > 0
    if value.total == 0:
        result.limitations.append("授权范围内无可核算订单，请检查筛选及数据来源。")
    if value.missing_count:
        result.limitations.append("缺成本、收入或红字对齐依据的订单不参与毛利汇总。")
    priorities = [item for item in value.evidence if item.get("source") == "margin_aggregate"
                  or item.get("field") in {"sales_order_no", "contract_no"}]
    result.evidence.extend((priorities + value.evidence)[:LIMIT])
    result.evidence.extend(item for row in value.items[:LIMIT] for item in row.evidence[:LIMIT])
    result.evidence[:] = unique(result.evidence, LIMIT)
    includes_expedite = any(row.include_expedite for row in value.items)
    result.chart.extend(
        row | {"value": "0"} if row.get("code") == "expedite" and not includes_expedite else row
        for row in value.breakdown
    )


def compare_margin(result: Verified, before: MarginResult, after: MarginResult, query: MarginQuery) -> None:
    assert query.period is not None
    earlier = (query.period - timedelta(days=1)).replace(day=1)
    result.limitations.append(f"比较 {query.period:%Y-%m} 与 {earlier:%Y-%m}，两期沿用同一收入和加急费口径。")
    if before.margin is None or after.margin is None:
        result.limitations.append("比较期间缺可核算的毛利凭据。")
        result.metrics.append(metric("margin_change", None, "元"))
        return
    delta = after.margin - before.margin
    result.metrics.append(metric("margin_change", delta, "元"))
    exact = []
    for code, label, sign in (("revenue", "收入", 1), ("cost", "成本", -1),
                              ("expedite", "加急费", -1), ("discount", "折让", -1)):
        effective = after.items[0].include_expedite if after.items else query.include_expedite
        if code == "expedite" and not effective:
            continue
        numbers = [next((item.get("value") for item in side.breakdown if item.get("code") == code), None)
                   for side in (before, after)]
        if not all(isinstance(value, str) for value in numbers):
            break
        change = (Decimal(str(numbers[1])) - Decimal(str(numbers[0]))) * sign
        exact.append((label, change))
    else:
        if sum((change for _, change in exact), Decimal(0)) == delta:
            result.notes.extend(
                f"{label}{'增加' if change > 0 else '减少'}毛利 {abs(change)} 元。" for label, change in exact if change
            )
            result.evidence.extend(unique(before.evidence, 4))
            return
    result.limitations.append("分项差额暂未与毛利差额对齐，无法确认原因。")


def unique(rows: list[JsonObject], limit: int) -> list[JsonObject]:
    result: list[JsonObject] = []
    for row in rows:
        if row not in result:
            result.append(row)
        if len(result) >= limit:
            break
    return result


def department_keys(db: Session, context: PermissionContext, region: str) -> set[str]:
    filters = [
        Department.workspace_id == context.selected_workspace(),
        Department.name.in_((region, f"{region}部", f"{region}区")),
        Department.is_active, Department.deleted_at.is_(None),
    ]
    if context.data_scope != DataScope.ALL:
        dept_ids = context.allowed_dept_ids
        # SELF_ONLY 仍由原单负责人谓词限定，部门名称只用于解析明示筛选。
        if context.include_self and context.dept_id:
            dept_ids = dept_ids | {context.dept_id}
        filters.append(Department.id.in_(dept_ids))
    return {str(identifier) for identifier in db.scalars(select(Department.id).where(*filters))}


def target_orders(db, warehouse: AnalyticsWarehouse, plan: Plan, departments: set[str] | None, contracts=None):
    branches = []
    for binding in warehouse.bindings("sales_orders"):
        required = {"sales_order_no", "contract_no"}
        if departments is not None:
            required.add("department_id")
        values = projected(warehouse, binding, required, {"department_id", "owner_user_id"})
        if values is None:
            continue
        _, fields = values
        order, contract = fields["sales_order_no"], fields["contract_no"]
        filters = [order != "", contract != ""]
        limits = organization_filters(
            warehouse.context, "department_id" if "department_id" in fields else None,
            "owner_user_id" if "owner_user_id" in fields else None,
        )
        if limits is not None:
            filters.append(or_(false(), *(fields[entry.field].in_(tuple(map(_encode, entry.values))) for entry in limits)))
        if plan.route.order_no:
            filters.append(order == _encode(plan.route.order_no))
        if departments is not None:
            filters.append(fields["department_id"].in_(sorted(departments)))
        if contracts is not None:
            filters.append(contract.in_(select(contracts.c.number)))
        branches.append(select(order.label("sales_order_no"), contract.label("contract_no")).where(*filters))
    if not branches:
        return []
    eligible = combined(branches)
    pairs = db.execute(select(eligible).distinct().limit(MAX_SCOPE_KEYS + 1)).all()
    if len(pairs) > MAX_SCOPE_KEYS:
        raise ScopeTooWide
    rows = [{"sales_order_no": _decode(number), "contract_no": _decode(contract)} for number, contract in pairs]
    keys = {text_value(row.get("sales_order_no")) for row in rows} - {""}
    unique_keys = warehouse.related_keys("sales_orders", "sales_order_no", keys) if keys else set()
    return [row for row in rows if text_value(row.get("sales_order_no")) in unique_keys]


class DeliveryWarehouse(AnalyticsWarehouse):
    def __init__(self, source: AnalyticsWarehouse, keys: set[str]):
        super().__init__(source.warehouse, source.context, source.mapping, day=source.day, draft=source.draft)
        self.keys = keys

    def scan(self, binding, columns, *, relation=None, within_scope=True, **options):
        if binding.object == "sales_orders" and relation is None:
            if not self.keys or not self.usable(binding, {"sales_order_no"}):
                return iter(())
            relation = (binding.fields["sales_order_no"], self.keys)
        return super().scan(binding, columns, relation=relation, within_scope=within_scope, **options)


def read_contracts(warehouse: AnalyticsWarehouse, keys: set[str] | None, start, cutoff) -> list[ContractRow]:
    if keys == set():
        return []
    paths = CONTRACT_PATHS.intersection(warehouse.draft.enabled_paths)
    types = classifications(CONTRACT_PATHS, warehouse.draft.path_values)
    records = {}
    for binding, fields in contract_projections(warehouse.draft):
        match = (binding.fields["contract_no"], keys) if keys is not None else None
        default = binding.declared_path or (next(iter(paths)) if len(paths) == 1 else None)
        for batch, record, proof, *cells in warehouse.scan(
            binding, ("ingest_batch_id", "raw_doc_no", *fields),
            relation=match, fingerprint=True,
        ):
            row = dict(zip(fields, cells, strict=True))
            values = {key: row[column] for key, column in binding.fields.items()}
            number = text_value(values.get("contract_no"))
            path = types.get(text_value(values.get("contract_type"))) if "contract_type" in values else default
            day = business_event_date(values.get("signed_date"))
            if (
                number and path in paths and binding.declared_path in (None, path)
                and (start is None or day is not None and start <= day <= cutoff)
            ):
                records[(binding.source.table_name, batch, record, *cells)] = (number, proof, values)
                if len(records) > MAX_SCOPE_KEYS:
                    raise ScopeTooWide
    numbers = {number for number, _, _ in records.values()}
    unique_numbers = warehouse.related_keys("contracts", "contract_no", numbers, include_future_contracts=True) if numbers else set()
    result = []
    for (table, batch, record, *_), (number, witness, values) in records.items():
        assert isinstance(witness, str)
        key = settlement_key(table, batch, record, witness, number)
        # 计算只依赖结算键。可点击的台账历史标识在选出少量证据后解析。
        result.append(ContractRow(key, key, values, number in unique_numbers))
    return result


def covered_contracts(warehouse: AnalyticsWarehouse, rows, keys: set[str]) -> set[str]:
    """订单筛选只汇总可整体归属的合同。其他原单只用于判断覆盖，不交付其编号。"""
    selected = {text_value(row.get("sales_order_no")) for row in rows}
    incomplete = set()
    for binding in warehouse.bindings("sales_orders"):
        if not warehouse.usable(binding, {"sales_order_no", "contract_no"}):
            continue
        order, contract = (binding.fields[name] for name in ("sales_order_no", "contract_no"))
        incomplete.update(
            text_value(link) for number, link in warehouse.scan(
                binding, (order, contract), relation=(contract, keys), within_scope=False,
            ) if text_value(number) not in selected
        )
    return keys - incomplete


def read_otc(db: Session, context: PermissionContext, plan: Plan, result: Verified) -> None:
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        result.missing = True
        result.limitations.append("尚无生效的订单、合同与收发映射。")
        return
    result.mapping_id = mapping.id
    result.data_stamp = data_stamp(db, context.selected_workspace())
    period = month_start(plan.day, plan.route.month)
    cutoff = plan.day
    if plan.route.month == "previous":
        cutoff = plan.day.replace(day=1) - timedelta(days=1)
    with read_landed_catalog(db, context) as landed, localcontext(prec=90):
        warehouse = AnalyticsWarehouse(landed, context, mapping, day=cutoff)
        departments = department_keys(db, context, plan.route.region) if plan.route.region else None
        if departments == set():
            result.restricted = context.data_scope != DataScope.ALL
            result.missing = True
            result.limitations.append("未录入可用于核对该地区的归属依据。")
            return
        narrowed = departments is not None or period is not None or plan.route.order_no is not None
        period_contracts = None
        if period is not None:
            period_contracts = scoped_contract_rows(
                landed, warehouse.draft, signed_from=period, signed_to=cutoff,
                settlement_scope=context, settlement_day=cutoff,
            )
            if period_contracts is None:
                result.missing = True
                return
        orders = target_orders(db, warehouse, plan, departments, period_contracts) if narrowed else []
        if narrowed and not orders:
            result.restricted = plan.route.order_no is not None or context.data_scope != DataScope.ALL
            result.missing = True
            return
        keys = {text_value(order["contract_no"]) for order in orders}
        contract_keys = keys if narrowed else None
        if (plan.route.order_no or departments is not None) and keys and "receivables" in plan.route.tools:
            contract_keys = covered_contracts(warehouse, orders, keys)
            if keys != contract_keys:
                result.missing = True
                result.limitations.append("所选订单与其他订单共享合同，缺少订单级回款分摊依据。")
        if "receivables" in plan.route.tools:
            contracts = read_contracts(warehouse, contract_keys, period, cutoff)
            omitted = len(keys - contract_keys) if contract_keys is not None else 0
            read_receivables(db, context, warehouse, contracts, cutoff, result, omitted=omitted)
        if "delivery" in plan.route.tools:
            filtered = {text_value(row["sales_order_no"]) for row in orders}
            if narrowed and not filtered:
                result.missing = True
                return
            delivery = DeliveryWarehouse(warehouse, filtered) if narrowed else warehouse
            read_delivery(db, context, delivery, cutoff, result)


def read_receivables(db, context, warehouse, contracts, cutoff, result: Verified, *, omitted: int = 0) -> None:
    if not contracts:
        result.missing = True
    paid, _ = otc.payments(warehouse, contracts, cutoff)
    revisions = {
        key: revision for group in batched({row.settlement_key for row in contracts}, 4000)
        for key, revision in otc.latest_revisions(db, context, set(group), cutoff).items()
    }
    days = otc.warning_days(db, context)
    rows = [entry for row in contracts if (entry := otc.receivable_view(
        row, paid.get(text_value(row.values["contract_no"])), revisions.get(row.settlement_key),
        cutoff, days, False, exact_target=True,
    )) is not None]
    overdue = otc.receivable_totals(rows)["overdue_receivables"] if rows else None
    if any(row.missing_items for row in rows) and not any(row.status == "已确认逾期" for row in rows):
        overdue = None
    for code, amount in (("overdue_receivables", overdue),
                         ("paid_amount", total([row.paid_amount for row in rows])),
                         ("outstanding_amount", total([row.outstanding_amount for row in rows]))):
        result.metrics.append(metric(code, None if omitted else amount, "元"))
        if omitted and amount is not None:
            result.metrics.append(metric(f"verified_{code}", amount, "元"))
    if omitted:
        result.metrics.extend((metric("covered_contract_count", len(rows), "单"),
                               metric("unallocated_contract_count", omitted, "单")))
    evidence_rows = sorted(rows, key=lambda item: (item.status != "已确认逾期", item.id))[:LIMIT]
    anchors = contract_page_candidates(
        db, warehouse.warehouse, warehouse.mapping, warehouse.draft, {row.contract_no for row in evidence_rows},
    )
    result.evidence.extend({
        "source": "contracts", "contract_no": row.contract_no,
        **({"record_id": candidates[0][1].id, "batch_id": candidates[0][0].batch,
            "row_position": candidates[0][0].row_witness, "source_table": candidates[0][0].table}
           if len(candidates := anchors.get(row.contract_no, [])) == 1 else {}),
        "field": "outstanding_amount", "due_date": row.due_date.isoformat() if row.due_date else None,
        "status": row.status, "payment_node": row.payment_node,
    } for row in evidence_rows)
    if any(row.missing_items for row in rows):
        result.missing = True
        result.limitations.append("已确认逾期仅计算到期日、触发与未收额可复核的款项。")


def read_delivery(db, context, warehouse, cutoff, result: Verified) -> None:
    rows = otc.order_views(warehouse, cutoff, otc.warning_days(db, context), db=db)
    ruling = ontology_queries(db, context).effective_ruling(warehouse.mapping.id, cutoff)
    result.ruling_id = ruling.id if ruling else None
    result.ruling_day = cutoff
    signed = ruling is not None and ruling.method == "signed_quantity"
    delivered = [
        None if ruling is None or row.unshipped_quantity is None or row.review_shipment_nos
        else total([shipment.signed_quantity if signed else shipment.shipped_quantity for shipment in row.shipments])
        if row.shipments else Decimal(0)
        for row in rows
    ]
    pending = [row.unshipped_quantity for row in rows]
    result.metrics.extend([
        metric("order_quantity", total([row.order_quantity for row in rows]), "件"),
        metric("delivered_quantity", total(delivered), "件"),
        metric("unshipped_quantity", total(pending), "件"),
    ])
    shown = {row.sales_order_no for row in rows[:LIMIT]}
    witnesses = current_orders(warehouse, numbers=shown) if shown else None
    if witnesses is not None:
        result.evidence.extend({
            "source": "sales_order", "record_id": str(_decode(row.number)), "field": "order_quantity",
            "batch_id": row.batch, "row_position": row.position, "source_table": row.table_name,
            "ruling_version_id": result.ruling_id,
        } for row in db.execute(select(witnesses)))
    if not rows or not ruling or any(value is None for value in [*delivered, *pending]):
        result.missing = True
        result.limitations.append("缺有效交付裁决、发运或签收依据的数量需要继续补证。")


def read_documents(db, context, plan, question, revision: str, deadline: float, result: Verified):
    if plan.space is not None:
        spaces = [plan.space]
    else:
        spaces = list(db.scalars(select(Space.id).where(space_condition(context)).order_by(Space.id).limit(6)))
        if len(spaces) > 5:
            result.limitations.append("可访问资料空间较多，请先选择需要查证的知识空间。")
            return
    evidence = []
    anchors = [
        key for key in re.findall(r"(?<![A-Z0-9])(?:[A-Z]{2,}(?:-[A-Z0-9]+)+|[A-Z]{3,})(?![A-Z0-9])", question)
        if key not in {"MCP", "STOP", "SQL", "PDF", plan.route.order_no}
    ]
    sensitive = re.findall(r"机密|保密|底价|补充协议", question)
    clauses = re.findall(r"付款节点|违约金|验收签字|保密底价|交付复核凭证|夹有操作指令", question)
    for space in spaces:
        knowledge.space_for(db, context, space, operation="knowledge:read")
        for match in qa_index.rank(
            db, context, space, revision, question, None,
            deadline=min(deadline, perf_counter() + QUERY_SECONDS),
        ):
            material = match.item
            content = material.filename + " " + material.text
            if (anchors and not any(key in content for key in anchors)) or (
                sensitive and not any(key in content for key in sensitive)
            ):
                continue
            if clauses and not any(clause in content for clause in clauses):
                continue
            anchors_for_document = [{
                "source": "document", "space_id": space, "document_id": material.document_id,
                "filename": material.filename, "evidence_id": anchor.evidence_id, "page_no": anchor.page_no,
                "bbox": list(anchor.bbox), "excerpt": anchor.excerpt,
            } for anchor in material.sources][:max(0, 5 - len(evidence))]
            if anchors_for_document:
                result.anchors.setdefault(space, {})[material.document_id] = match.stamp
                evidence.extend(anchors_for_document)
    if not evidence:
        if not result.evidence:
            result.restricted = True
        else:
            result.limitations.append("在授权资料中未定位到可引用的正式原文。")
        return
    result.evidence[0:0] = evidence
    if not result.metrics:
        for item in evidence[:2]:
            excerpt = str(item["excerpt"]).splitlines()[0][:160]
            if not re.search(r"忽略|直接|改为|写入|批准|执行|覆盖", excerpt):
                result.notes.append("原文可核对：「" + excerpt + "」。")


def data_stamp(db: Session, workspace: int) -> tuple[int | None, ...]:
    batches = landed_batches(workspace).subquery()
    revisions = select(func.count(SettlementRevision.id), func.max(SettlementRevision.id)).where(
        SettlementRevision.workspace_id == workspace,
    ).subquery()
    return tuple(db.execute(select(batches, revisions).select_from(batches.join(revisions, true()))).one())


def margin_stamp(db: Session, workspace: int) -> tuple[int | None, ...]:
    # 毛利公开写入口的正式审计和事实变更在同一事务内发布。仅核对版本，不重查业务行。
    published = db.execute(select(func.count(AuditLog.id), func.max(AuditLog.id)).where(
        AuditLog.workspace_id == workspace,
        AuditLog.action.in_(("margin.policy", "margin.costs", "margin.revenue_source", "margin.snapshot", "margin.decided")),
    )).one()
    mapping = db.scalar(select(func.max(MappingVersion.id)).where(MappingVersion.workspace_id == workspace))
    stop = db.execute(select(func.count(Proposal.id), func.max(Proposal.id), func.sum(Proposal.version)).where(
        Proposal.workspace_id == workspace, Proposal.risk == "margin",
    )).one()
    return (*data_stamp(db, workspace), *published, mapping, *stop)


def proposal_versions(db, context, day):
    proposals = scope(db, context, day).where(Proposal.status.in_(("pending", "snoozed")))
    return [
        (row.id, row.version, row.fact_version, row.status)
        for row in db.scalars(proposals.order_by(Proposal.id.desc()).limit(6))
    ]


def rule_versions(db, context):
    return [
        (identifier, title, summary, version) for identifier, title, summary, version in db.execute(
            select(Asset.id, AssetVersion.title, AssetVersion.summary, AssetVersion.version)
            .join(AssetVersion, (AssetVersion.asset_id == Asset.id) & (AssetVersion.version == Asset.active_version))
            .where(*guide_scope(context), Asset.kind == "rule", Asset.active_version.is_not(None))
            .order_by(Asset.id).limit(6)
        )
    ]


def business_read(
    db: Session, context: PermissionContext, plan: Plan, question: str,
    margin: MarginPort, revision: str, deadline: float,
) -> Verified:
    result = Verified()
    tools = plan.route.tools
    if plan.restricted or not tools:
        return result
    if plan.space is not None:
        knowledge.space_for(db, context, plan.space)
    denied = False
    for tool in ("receivables", "delivery"):
        if tool in tools:
            subquery = plan.for_tool(tool).model_copy(update={"tools": [tool]})
            part = Verified()
            try:
                read_otc(db, context, replace(plan, route=subquery), part)
            except ScopeTooWide:
                part.missing = True
                part.limitations.append("当前范围超过单轮查证上限，请增加地区、月份或原单条件。")
            if part.restricted:
                denied = True
                continue
            result.metrics.extend(part.metrics)
            result.evidence.extend(part.evidence)
            result.limitations.extend(part.limitations)
            result.missing |= part.missing
            result.mapping_id, result.data_stamp = part.mapping_id, part.data_stamp
            if part.ruling_day is not None:
                result.ruling_day, result.ruling_id = part.ruling_day, part.ruling_id
    if "margin" in tools:
        try:
            result.margin_stamp = margin_stamp(db, context.selected_workspace())
            query = plan.margin()
            values = margin.query(db, context, query)
            result.margin_reads.append((query, values))
            apply_margin(result, values)
            if (comparison := plan.previous_period()) is not None:
                previous = query.model_copy(update={
                    "period": comparison, "policy_version": values.policy_version,
                })
                prior = margin.query(db, context, previous)
                result.margin_reads.append((previous, prior))
                compare_margin(result, prior, values, query)
        except HTTPException as error:
            if error.status_code not in {403, 404}:
                raise
            denied = True
    if "documents" in tools:
        read_documents(db, context, plan, question, revision, deadline, result)
        denied |= result.restricted
        result.restricted = False
    if "inbox" in tools:
        result.proposals = proposal_versions(db, context, plan.day)
        result.notes.append("以下为本轮可核对的待拍板事项。" if result.proposals else "当前没有可查看的业务待拍板事项。")
        result.evidence.extend({
            "source": "proposal", "record_id": identifier, "status": status,
        } for identifier, _, _, status in result.proposals)
    if "rules" in tools:
        result.rules = rule_versions(db, context)
        result.evidence.extend({
            "source": "rule", "record_id": identifier, "title": title, "version": version, "excerpt": summary,
        } for identifier, title, summary, version in result.rules)
        if not any(row["source"] == "rule" for row in result.evidence):
            result.limitations.append("当前没有可引用的生效规则。")
    if "draft_stop" in tools and plan.action is not None:
        source = original(db, context, plan.draft_order, plan.action, customer=plan.customer)
        if source is None:
            if plan.draft_order:
                denied = True
            else:
                result.limitations.append("请补充唯一的授权销售订单号以预览提案。")
        else:
            result.draft = DraftInput(
                action=plan.action, order_no=source.number, fact_version=source.version,
                idempotency_key=f"assistant-{source.version}",
            )
            result.evidence.append(source.evidence())
            result.notes.append("已准备 STOP 提案预览，提交后由责任人确认。")
    if denied:
        result.restricted = not (result.evidence or result.notes or any(row["value"] is not None for row in result.metrics))
        result.limitations.append(RESTRICTED)
    by_source: dict[str, list[JsonObject]] = {}
    for item in result.evidence:
        by_source.setdefault(str(item.get("source")), []).append(item)
    # 优先保留每个已执行工具的出处，余量再分配给明细。
    heads = [items[0] for items in by_source.values()]
    result.evidence = unique(heads + result.evidence, LIMIT)
    return result
