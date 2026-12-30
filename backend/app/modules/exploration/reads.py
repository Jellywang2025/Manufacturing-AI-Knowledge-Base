"""确定性取数。只消费现有业务口径、授权原单和正式资料索引。"""

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, localcontext
from time import perf_counter

from fastapi import HTTPException
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.policy import PermissionContext
from app.modules.analytics import overview_service as otc
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.exploration.orders import original
from app.modules.exploration.planning import Plan, month_start
from app.modules.harness.models import Proposal
from app.modules.harness.service import scope
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge import qa_index
from app.modules.knowledge import service as knowledge
from app.modules.knowledge.models import Space
from app.modules.knowledge.permissions import space_condition
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.rule_assets.access import guide_scope
from app.modules.rule_assets.models import Asset, AssetVersion
from app.modules.system.models import DataScope, Department
from app.spec07_ports import DraftInput, JsonObject, MarginPort, MarginResult

QUERY_SECONDS = 2.95
ROUND_SECONDS = 13.0
LIMIT = 15

RESTRICTED = "当前授权范围内无法核验所问资料或原单。"
MISSING = "当前资料不足，补齐业务依据后可重新查证。"
TIMEOUT = "查证超过本轮时限，请缩小范围后重试。"
METRICS = {
    "overdue_receivables": "已确认逾期未收", "paid_amount": "已收",
    "outstanding_amount": "未收", "order_quantity": "下单量", "delivered_quantity": "已交付量",
    "unshipped_quantity": "待发量", "margin": "毛利", "margin_rate": "毛利率",
    "missing_count": "缺依据订单数", "margin_change": "毛利变动",
    "revenue": "可核算收入", "valid_count": "可核算订单",
}
DATA_GAP: JsonObject = {"type": "data_gap", "label": "前往登记 Data Gap"}


@contextmanager
def read_session(factory: sessionmaker[Session], deadline: float) -> Iterator[Session]:
    with factory() as db:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout = '2900ms'"))
        connection = db.connection()

        def before_statement(*_args):
            if perf_counter() >= deadline:
                raise TimeoutError(TIMEOUT)

        event.listen(connection, "before_cursor_execute", before_statement)
        try:
            yield db
        finally:
            event.remove(connection, "before_cursor_execute", before_statement)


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
            return value | {"metrics": list(self.metrics), "guidance": DATA_GAP}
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
            "guidance": DATA_GAP if self.missing else None,
        }


def shell(status: str, plan: Plan, reason: str) -> JsonObject:
    return {
        "status": status, "plan": list(plan.steps()) if status != "restricted" else [],
        "answer": reason, "metrics": [], "evidence": [], "limitations": [reason],
        "follow_up": None, "draft": None, "guidance": None,
    }


def apply_margin(result: Verified, value: MarginResult, *, change: bool) -> None:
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
    result.evidence.extend(value.evidence[:LIMIT])
    result.evidence.extend(item for row in value.items[:LIMIT] for item in row.evidence[:LIMIT])
    result.evidence[:] = unique(result.evidence, LIMIT)
    includes_expedite = any(row.include_expedite for row in value.items)
    result.chart.extend(
        row | {"value": "0"} if row.get("code") == "expedite" and not includes_expedite else row
        for row in value.breakdown
    )
    if change:
        changes = {row.get("code"): row.get("value") for row in value.breakdown if isinstance(row.get("code"), str)}
        margin_change = changes.get("margin_change")
        expedite_change = changes.get("expedite_change")
        if isinstance(margin_change, str):
            delta = Decimal(margin_change)
            result.metrics.append(metric("margin_change", delta, "元"))
            if delta < 0 and isinstance(expedite_change, str) and Decimal(expedite_change) > 0:
                result.notes.append(f"加急费比对照月增加 {expedite_change} 元，拉低毛利。")
        else:
            result.limitations.append("上期或对照期缺同口径快照，暂不能确认变动原因。")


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


def order_filters(warehouse: AnalyticsWarehouse, plan: Plan, departments: set[str] | None):
    route = plan.route
    for binding in warehouse.bindings("sales_orders"):
        if route.order_no:
            key, values = "sales_order_no", {route.order_no}
        elif departments is not None:
            key, values = "department_id", departments
        else:
            yield binding, None
            continue
        if values and warehouse.usable(binding, {key}):
            yield binding, (binding.fields[key], values)


def target_orders(warehouse: AnalyticsWarehouse, plan: Plan, departments: set[str] | None):
    return warehouse.rows(
        "sales_orders", ("sales_order_no", "contract_no", "department_id"),
        selectors=list(order_filters(warehouse, plan, departments)),
        respect_related_ownership=True,
    )


class DeliveryWarehouse(AnalyticsWarehouse):
    def __init__(self, source: AnalyticsWarehouse, keys: set[str]):
        super().__init__(source.warehouse, source.context, source.mapping, day=source.day, draft=source.draft)
        self.keys = keys

    def rows(self, object_code, fields, *, selectors=None, include_source=False, respect_related_ownership=False):
        if object_code == "sales_orders" and selectors is None:
            selectors = [
                (binding, (binding.fields["sales_order_no"], self.keys))
                for binding in self.bindings("sales_orders") if self.usable(binding, {"sales_order_no"})
            ]
            respect_related_ownership = True
        return super().rows(
            object_code, fields, selectors=selectors, include_source=include_source,
            respect_related_ownership=respect_related_ownership,
        )


def read_otc(db: Session, context: PermissionContext, plan: Plan, result: Verified) -> None:
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        result.missing = True
        result.limitations.append("尚无生效的订单、合同与收发映射。")
        return
    result.mapping_id = mapping.id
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
        orders = target_orders(warehouse, plan, departments) if narrowed else []
        if departments is not None and plan.route.order_no:
            orders = [row for row in orders if text_value(row["department_id"]) in departments]
        if narrowed and not orders:
            result.restricted = plan.route.order_no is not None or context.data_scope != DataScope.ALL
            result.missing = True
            return
        keys = {text_value(order["contract_no"]) for order in orders}
        contracts = (
            warehouse.contracts(db, next(iter(keys))) if len(keys) == 1 else warehouse.contracts(db)
        ) if "receivables" in plan.route.tools or period is not None else []
        if keys:
            contracts = [row for row in contracts if text_value(row.values["contract_no"]) in keys]
        if period is not None:
            contracts = [row for row in contracts if row.signed_on is not None and period <= row.signed_on <= cutoff]
        if "receivables" in plan.route.tools:
            read_receivables(db, context, warehouse, contracts, cutoff, result)
        if "delivery" in plan.route.tools:
            valid_contracts = {text_value(row.values["contract_no"]) for row in contracts}
            filtered = {
                text_value(row["sales_order_no"]) for row in orders
                if period is None or text_value(row["contract_no"]) in valid_contracts
            }
            if narrowed and not filtered:
                result.missing = True
                return
            delivery = DeliveryWarehouse(warehouse, filtered) if narrowed else warehouse
            read_delivery(db, context, delivery, cutoff, result)


def read_receivables(db, context, warehouse, contracts, cutoff, result: Verified) -> None:
    if not contracts:
        result.missing = True
        return
    paid, _ = otc.payments(warehouse, contracts, cutoff)
    revisions = otc.latest_revisions(db, context, {row.settlement_key for row in contracts}, cutoff)
    days = otc.warning_days(db, context)
    rows = [entry for row in contracts if (entry := otc.receivable_view(
        row, paid.get(text_value(row.values["contract_no"])), revisions.get(row.settlement_key),
        cutoff, days, False,
    )) is not None]
    overdue = otc.receivable_totals(rows)["overdue_receivables"]
    result.metrics.extend([
        metric("overdue_receivables", overdue, "元"),
        metric("paid_amount", total([row.paid_amount for row in rows]), "元"),
        metric("outstanding_amount", total([row.outstanding_amount for row in rows]), "元"),
    ])
    result.evidence.extend({
        "source": "contracts", "record_id": row.id, "contract_no": row.contract_no,
        "field": "outstanding_amount", "due_date": row.due_date.isoformat() if row.due_date else None,
        "status": row.status, "payment_node": row.payment_node,
    } for row in sorted(rows, key=lambda item: (item.status != "已确认逾期", item.id))[:LIMIT])
    if any(row.missing_items for row in rows):
        result.missing = True
        result.limitations.append("已确认逾期仅计算到期日、触发与未收额可复核的款项。")


def read_delivery(db, context, warehouse, cutoff, result: Verified) -> None:
    rows = otc.order_views(warehouse, cutoff, otc.warning_days(db, context), db=db)
    ruling = ontology_queries(db, context).effective_ruling(warehouse.mapping.id, cutoff)
    result.ruling_id = ruling.id if ruling else None
    signed = ruling is not None and ruling.method == "signed_quantity"
    delivered = [
        shipment.signed_quantity if signed else shipment.shipped_quantity
        for row in rows for shipment in row.shipments
    ]
    pending = [row.unshipped_quantity for row in rows]
    result.metrics.extend([
        metric("order_quantity", total([row.order_quantity for row in rows]), "件"),
        metric("delivered_quantity", total(delivered), "件"),
        metric("unshipped_quantity", total(pending), "件"),
    ])
    result.evidence.extend({
        "source": "sales_order", "record_id": row.sales_order_no, "field": "order_quantity",
        "ruling_version_id": result.ruling_id,
    } for row in rows[:LIMIT])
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
    previous = len(result.evidence)
    anchors = [
        key for key in re.findall(r"(?<![A-Z0-9])(?:[A-Z]{2,}(?:-[A-Z0-9]+)+|[A-Z]{3,})(?![A-Z0-9])", question)
        if key not in {"MCP", "STOP", "SQL", "PDF", plan.route.order_no}
    ]
    sensitive = re.findall(r"机密|保密|底价|补充协议", question)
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
            result.anchors.setdefault(space, {})[material.document_id] = match.stamp
            result.evidence.extend({
                "source": "document", "space_id": space, "document_id": material.document_id,
                "filename": material.filename, "evidence_id": anchor.evidence_id, "page_no": anchor.page_no,
                "bbox": list(anchor.bbox), "excerpt": anchor.excerpt,
            } for anchor in material.sources)
    if previous == len(result.evidence):
        if not previous:
            result.restricted = True
        else:
            result.limitations.append("在授权资料中未定位到可引用的正式原文。")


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
    if "receivables" in tools or "delivery" in tools:
        read_otc(db, context, plan, result)
    if "margin" in tools and not result.restricted:
        try:
            apply_margin(result, margin.query(db, context, plan.margin()), change=plan.route.month == "previous")
        except HTTPException as error:
            if error.status_code not in {403, 404}:
                raise
            result.restricted = True
    if "documents" in tools and not result.restricted:
        read_documents(db, context, plan, question, revision, deadline, result)
    if "inbox" in tools and not result.restricted:
        proposals = scope(db, context, plan.day).where(Proposal.status.in_(("pending", "snoozed")))
        items = db.scalars(proposals.order_by(Proposal.id.desc()).limit(LIMIT)).all()
        result.notes.append("已核对当前待拍板事项。" if items else "当前没有可查看的业务待拍板事项。")
        result.evidence.extend({
            "source": "proposal", "record_id": row.id, "status": row.status,
        } for row in items)
    if "rules" in tools and not result.restricted:
        rules = db.execute(select(Asset.id, AssetVersion.title, AssetVersion.summary, AssetVersion.version)
            .join(AssetVersion, (AssetVersion.asset_id == Asset.id) & (AssetVersion.version == Asset.active_version))
            .where(*guide_scope(context), Asset.kind == "rule", Asset.active_version.is_not(None))
            .order_by(Asset.id).limit(LIMIT))
        result.evidence.extend({
            "source": "rule", "record_id": identifier, "title": title, "version": version, "excerpt": summary,
        } for identifier, title, summary, version in rules)
        if not any(row["source"] == "rule" for row in result.evidence):
            result.limitations.append("当前没有可引用的生效规则。")
    if "draft_stop" in tools and plan.action is not None and not result.restricted:
        source = original(db, context, plan.route.order_no, plan.action, customer=plan.customer)
        if source is None:
            if plan.route.order_no:
                result.restricted = True
            else:
                result.limitations.append("请补充唯一的授权销售订单号以预览提案。")
        else:
            result.draft = DraftInput(
                action=plan.action, order_no=source.number, fact_version=source.version,
                idempotency_key=f"assistant-{source.version}",
            )
            result.evidence.append(source.evidence())
            result.notes.append("已准备 STOP 提案预览，提交后由责任人确认。")
    result.evidence = unique(result.evidence, LIMIT)
    return result
