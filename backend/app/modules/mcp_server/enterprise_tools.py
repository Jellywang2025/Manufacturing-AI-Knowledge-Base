from asyncio import to_thread
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from functools import partial
from importlib import import_module
from itertools import batched
from math import dist
from typing import Any

from fastapi import HTTPException, Request
from mcp.types import Tool, ToolAnnotations
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app.core.policy import DataScope, PermissionContext
from app.infra.db import db_session
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.modules.analytics.overview_service import build_overview, business_event_date
from app.modules.analytics.schemas import READ, Order, Overview
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.knowledge import qa_material
from app.modules.knowledge import service as knowledge
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import READ as KNOWLEDGE_READ
from app.modules.mcp_server.schemas import (
    TOOL_LABELS,
    AnalysisInput,
    SearchInput,
    ToolInput,
    Warning,
)
from app.modules.system.service import effective_model

PLAYBOOK_READ = "analytics:playbook:read"
RECEIVABLE_METRICS = "analytics:metric:receivables"
TOOL_ACCESS: dict[str, tuple[str, type[ToolInput]]] = {
    "query_orders": (READ, ToolInput),
    "query_receivables": (READ, ToolInput),
    "query_metrics": (READ, ToolInput),
    "search_documents": (KNOWLEDGE_READ, SearchInput),
    "analyze_otc": (PLAYBOOK_READ, AnalysisInput),
}


def list_tools(context: PermissionContext) -> list[Tool]:
    return [
        Tool(
            name=name,
            title=TOOL_LABELS[name],
            description=f"按当前企业工作空间和已授权范围查看{TOOL_LABELS[name]}。",
            inputSchema=form.model_json_schema(),
            annotations=ToolAnnotations(
                readOnlyHint=True, destructiveHint=False, openWorldHint=False
            ),
        )
        for name, (permission, form) in TOOL_ACCESS.items()
        if context.allows(permission)
    ]


def amount_total(values: Sequence[Decimal | None], *, partial: bool = False) -> str | None:
    known = [value for value in values if value is not None]
    if (not partial and len(values) != len(known)) or (values and not known):
        return None
    with localcontext(prec=90):
        return str(sum(known, Decimal(0)))


def metrics(overview: Overview, context: PermissionContext) -> list[dict[str, str | None]]:
    shipments = [shipment for row in overview.orders for shipment in row.shipments]
    signed = overview.delivered_quantity_method == "signed_quantity"
    known_unshipped = [
        row.unshipped_quantity for row in overview.orders if row.unshipped_quantity is not None
    ]
    values = {
        "delivered_quantity": amount_total(
            [row.signed_quantity if signed else row.shipped_quantity for row in shipments],
            partial=signed,
        ),
        "unshipped_quantity": amount_total(known_unshipped) if known_unshipped else None,
        "awaiting_receipt_quantity": amount_total(
            [row.shipped_quantity for row in shipments if row.signed_date is None]
        ),
        "shipment_difference": amount_total(
            [row.difference_quantity for row in shipments if row.signed_date is not None]
        ),
        "unallocated_quantity": (
            amount_total([row.unallocated_quantity for row in overview.work_orders])
            if overview.work_orders
            else None
        ),
    }
    if context.allows(RECEIVABLE_METRICS):
        for code, status in (
            ("overdue_receivables", "已确认逾期"),
            ("upcoming_receivables", "即将到期"),
            ("insufficient_receivables", "资料不足·待补依据"),
        ):
            values[code] = amount_total(
                [row.outstanding_amount for row in overview.receivables if row.status == status],
                partial=code == "insufficient_receivables",
            )
    return [{"code": code, "value": value} for code, value in values.items()]


def framework_metric(
    facts: AnalyticsWarehouse, overview: Overview, today: date
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    traces = import_module("app.modules.analytics.playbook_traces")
    calculation = import_module("app.modules.analytics.playbook_framework")
    warehouse = traces.FulfillmentWarehouse(facts.warehouse, facts.context, facts.mapping, today)
    with localcontext(prec=90):
        execution, evidence = calculation.framework_execution(
            warehouse,
            overview.orders,
            today,
            signed=overview.delivered_quantity_method == "signed_quantity",
        )
    return execution.model_dump(mode="json"), [row.model_dump(mode="json") for row in evidence]


def operating_data(
    db: Session, context: PermissionContext, facts: AnalyticsWarehouse, today: date, tool: str
) -> tuple[dict[str, Any], list[Order]]:
    overview = build_overview(db, context, facts, today=today, writable=False)
    result: dict[str, Any] = {
        "business_date": today.isoformat(),
        "mapping_version_id": overview.mapping_version_id,
        "ruling_version_id": overview.ruling_version_id,
        "batch_ids": sorted(
            {
                batch
                for binding in facts.draft.bindings
                if (table := facts.warehouse.tables.get(binding.source.table_name)) is not None
                for batch in table.batches
                if binding.source.batch_id in (None, batch)
            }
        )
        if context.data_scope.value == "ALL"
        else [],
    }
    if tool == "query_orders":
        result["rows"] = [row.model_dump(mode="json") for row in overview.orders]
    elif tool == "query_receivables":
        result["rows"] = [
            row.model_dump(mode="json", exclude={"can_supplement"})
            for row in (*overview.receivables, *overview.monitored_receivables)
        ]
    else:
        execution, evidence = framework_metric(facts, overview, today)
        result["metrics"] = [
            *metrics(overview, context),
            {
                "code": "framework_execution_rate",
                "value": execution["rate"],
                "unit": execution["unit"],
            },
        ]
        result["framework_execution"] = execution
        result["evidence"] = evidence
        result["batch_ids"] = sorted({*result["batch_ids"], *(row["batch_id"] for row in evidence)})
        result["limitations"] = list(execution["reasons"])
        if any(row.unshipped_quantity is None for row in overview.orders):
            result["limitations"].append("待发量仅汇总数量可以核实的订单，缺少依据的订单未计入。")
        if context.data_scope != DataScope.ALL:
            result["limitations"].append("合产分配涉及跨部门订单，当前范围不展示整张工单余量。")
        if context.allows(RECEIVABLE_METRICS) and any(
            row.status == "资料不足·待补依据" and row.outstanding_amount is None
            for row in overview.receivables
        ):
            result["limitations"].append("资料不足金额仅汇总已明确的未收金额，未知金额不纳入。")
    return result, overview.orders


def citations(sources: Sequence[qa_material.Material]) -> dict[str, Any]:
    return {
        "citations": [
            {
                "document_id": item.document_id,
                "filename": item.filename,
                "evidence_id": source.evidence_id,
                "page_no": source.page_no,
                "bbox": list(source.bbox),
                "excerpt": source.excerpt,
            }
            for item in sources
            for source in item.sources
        ]
    }


def analysis_documents(result: Any) -> dict[int, Any]:
    return {index: row for index, row in enumerate(result.evidence) if row.kind == "document"}


def analysis_records(documents: dict[int, Any]) -> dict[int, str | None]:
    return {row.evidence_id: row.contract_record_id for row in documents.values()}


def recheck_analysis_evidence(
    db: Session,
    facts: AnalyticsWarehouse,
    business_day: date,
    result: dict[str, Any],
    records: dict[int, str | None],
) -> None:
    returned = [row for row in result["evidence"] if row["kind"] == "document"]
    spaces: dict[int, set[int]] = {}
    if returned:
        for space_id, document_id in db.execute(
            select(Document.space_id, Document.id).where(
                Document.id.in_({row["document_id"] for row in returned})
            )
        ):
            spaces.setdefault(space_id, set()).add(document_id)
    for space_id, document_ids in sorted(spaces.items()):
        qa_material.lock_material(db, facts.context.selected_workspace(), space_id, document_ids)
    if not returned:
        return
    numbers = {row["contract_no"] for row in returned}
    scene = result["scene"]
    traces = import_module("app.modules.analytics.playbook_traces")
    warehouse_type = (
        traces.ReceivablesWarehouse if scene == "receivables" else traces.FulfillmentWarehouse
    )
    warehouse = warehouse_type(facts.warehouse, facts.context, facts.mapping, business_day)
    allowed_records = None
    if scene == "receivables":
        allowed_records = {
            row.id for row in warehouse.contracts(db) if business_event_date(row.values.get("signed_date"))
        }
    evidence = import_module("app.modules.analytics.playbook_evidence")
    current, _, fulfillment_records = evidence.linked_evidence(
        db,
        facts.context,
        warehouse,
        numbers,
        scene,
        allowed_records,
        business_day,
    )
    service = import_module("app.modules.analytics.playbook_service")
    # 沿用分析域的当前正式关联、可见权限和原文框，确认同一证据仍对应该合同。
    confirmed = {
        row["evidence_id"]: service.DocumentEvidence.model_validate(row) for row in current
    }
    for row in returned:
        current_row = confirmed.get(row["evidence_id"])
        if current_row is None or current_row.model_dump(mode="json") != row:
            raise HTTPException(409, "关联资料或原文定位已变化，请重新分析")
        original_record = records.get(row["evidence_id"])
        if current_row.contract_record_id != original_record or (
            scene == "fulfillment" and fulfillment_records.get(row["contract_no"]) != original_record
        ):
            raise HTTPException(409, "关联资料的合同归属已变化，请重新分析")


@dataclass(frozen=True)
class RankedDocuments:
    config: ModelConfig
    sources: tuple[qa_material.Material, ...]


class DocumentSearch:
    def __init__(
        self,
        request: Request,
        form: SearchInput,
        authorize: Callable[[Session], PermissionContext],
        confirmed_source: Callable[[Session], AbstractContextManager[AnalyticsWarehouse]],
        check_lifetime: Callable[[Session], None],
    ) -> None:
        self.request = request
        self.form = form
        self.authorize = authorize
        self.confirmed_source = confirmed_source
        self.check_lifetime = check_lifetime
        self.gateway: ModelGateway = request.app.state.model_gateway
        self.factory: sessionmaker[Session] = request.app.state.session_factory

    def snapshot(
        self, db: Session
    ) -> tuple[PermissionContext, ModelConfig, dict[str, qa_material.Material]]:
        context = self.authorize(db)
        return self.current(db, context)

    def current(
        self, db: Session, context: PermissionContext, ids: set[int] | None = None
    ) -> tuple[PermissionContext, ModelConfig, dict[str, qa_material.Material]]:
        knowledge.space_for(db, context, self.form.space_id, operation=KNOWLEDGE_READ)
        items = qa_material.materials(db, context, self.form.space_id, ids)
        config = self.gateway.default
        if items:
            config = effective_model(
                db,
                context.selected_workspace(),
                self.request.app.state.credential_cipher,
                self.gateway,
            )[0]
        revision = self.gateway.embedding_revision(config)
        return context, config, {item.digest(revision): item for item in items}

    @contextmanager
    def outbound(
        self,
        context: PermissionContext,
        config: ModelConfig,
        expected: dict[str, qa_material.Material],
    ) -> Iterator[None]:
        with self.factory() as db, self.confirmed_source(db) as facts:
            # 模型网关在请求正文传完时释放本作用域，响应等待期间允许令牌吊销。
            identity = facts.context
            if identity != context:
                raise HTTPException(409, "服务授权或就绪状态已变化，请重新调用")
            workspace = identity.selected_workspace()
            qa_material.lock_material(
                db, workspace, self.form.space_id, {row.document_id for row in expected.values()}
            )
            _, current, items = self.current(db, identity)
            if current != config or not expected.keys() <= items.keys():
                raise HTTPException(409, "可用资料或模型设置已变化，请重新检索")
            self.check_lifetime(db)
            yield

    def confirm(
        self, db: Session, context: PermissionContext, ranked: RankedDocuments
    ) -> dict[str, Any]:
        if not ranked.sources:
            return citations([])
        ids = {item.document_id for item in ranked.sources}
        workspace = context.selected_workspace()
        qa_material.lock_material(db, workspace, self.form.space_id, ids)
        _, config, current = self.current(db, context, ids)
        revision = self.gateway.embedding_revision(config)
        if config != ranked.config or any(
            item.digest(revision) not in current for item in ranked.sources
        ):
            raise HTTPException(409, "可用资料或模型设置已变化，请重新检索")
        return citations(ranked.sources)

    async def run(self) -> RankedDocuments:
        async with db_session(self.request) as db:
            context, config, items = await run_in_threadpool(self.snapshot, db)
        if not items:
            return RankedDocuments(config, ())
        (query,) = await to_thread(
            self.gateway.embeddings,
            config,
            [self.form.query],
            authorize=partial(self.outbound, context, config, {}),
        )
        async with db_session(self.request) as db:
            latest, current, candidates = await run_in_threadpool(self.snapshot, db)
            if latest != context or current != config or candidates.keys() != items.keys():
                raise HTTPException(409, "可用资料或模型设置已变化，请重新检索")
            cached = await run_in_threadpool(qa_material.cached_digests, db, items, len(query))
            if cached == items.keys():
                ranked = await run_in_threadpool(
                    qa_material.rank, db, context, self.form.space_id, items, query
                )
                return RankedDocuments(config, tuple(ranked))

        # 企业消费只读共用索引。未缓存的当前语料可临时排序，结果不写回索引或提问记录。
        scores: list[tuple[float, str]] = []
        for keys in batched(items, qa_material.MODEL_BATCH):
            window = {key: items[key] for key in keys}
            vectors = await to_thread(
                self.gateway.embeddings,
                config,
                [item.text for item in window.values()],
                authorize=partial(self.outbound, context, config, window),
            )
            if any(len(vector) != len(query) for vector in vectors):
                raise ModelUnavailable()
            scores.extend(
                (dist(query, vector), key) for key, vector in zip(keys, vectors, strict=True)
            )
        return RankedDocuments(
            config, tuple(items[key] for _, key in sorted(scores)[: qa_material.RESULT_LIMIT])
        )


def unlocated_gap_limit(tool: str, result: dict[str, Any]) -> str:
    if tool == "query_orders":
        orders = result["rows"]
        verified = sum(row["unshipped_quantity"] is not None for row in orders)
        return (
            f"本次列出 {len(orders)} 笔授权订单，其中 {verified} 笔待发量可核对。"
            "缺正式发收依据的订单不能确认是否已交齐。"
        )
    if tool == "query_receivables":
        rows = result["rows"]
        verified = sum(
            not row["missing_items"]
            and row["due_date"] is not None
            and row["outstanding_amount"] is not None
            for row in rows
        )
        return (
            f"本次有 {verified} 笔可同时核对到期依据和未收额，余下 {len(rows) - verified} 笔"
            "未纳入按期催收判断，无法确认其是否逾期。"
        )
    if tool == "query_metrics":
        metrics = result["metrics"]
        verified = sum(row["value"] is not None for row in metrics)
        return (
            f"本次按生效口径返回 {verified} 项有值指标，其余 {len(metrics) - verified} 项暂无法出数。"
            "缺少可归属依据的贡献量无法计入，不能用已有小计确认全量结果。"
        )
    if tool == "search_documents":
        anchors = len(result["citations"])
        return (
            f"本次返回 {anchors} 处可读正式原文锚点。"
            "仅能核对这些引用，无法确认未命中的条款或该缺口对应的原件。"
        )
    if result["scene"] == "receivables":
        return (
            "回款归因采用已核对的收款流水、到期依据和可读正式条款。"
            "缺少正式到期或金额依据的款项不能确认逾期，也不能据此归入具体成因。"
        )
    return (
        "履约归因采用所选业务日内可对齐的订单与已核实发收记录。"
        "缺签收依据的订单无法据此判定交付延期，也不能归入具体成因。"
    )


def response_with_warnings(
    tool: str, result: dict[str, Any], warnings: Sequence[Warning]
) -> dict[str, Any]:
    serialized = [
        warning.model_copy(update={"limitation": unlocated_gap_limit(tool, result)}).model_dump(
            mode="json"
        )
        if warning.code == "custom"
        else warning.model_dump(mode="json")
        for warning in warnings
    ]
    return result | {
        "warnings": [*result.get("warnings", []), *serialized],
        "limitations": list(
            dict.fromkeys(
                [
                    *result.get("limitations", []),
                    *(warning["limitation"] for warning in serialized),
                ]
            )
        ),
    }
