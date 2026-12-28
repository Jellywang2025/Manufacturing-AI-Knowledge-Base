from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, localcontext
from functools import partial
from json import dumps
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.crypto import CredentialCipher
from app.core.policy import PermissionContext, current_web_operation_condition
from app.infra.minio_client import StorageProvider
from app.infra.model_gateway import AuthorizeBody, ModelConfig, ModelGateway, ModelUnavailable
from app.modules.analytics import playbook_evidence
from app.modules.analytics.overview_service import (
    OTC_METRICS,
    ZERO,
    business_event_date,
    effective_ruling,
    latest_revisions,
    order_views,
    payments,
    receivable_totals,
    receivable_view,
    warning_days,
    work_order_views,
)
from app.modules.analytics.playbook_access import verify_scope
from app.modules.analytics.playbook_evidence import DocumentEvidence, Scene
from app.modules.analytics.playbook_framework import FrameworkExecution, framework_execution
from app.modules.analytics.playbook_traces import (
    FulfillmentWarehouse,
    RawEvidence,
    ReceivablesWarehouse,
)
from app.modules.analytics.schemas import Receivable
from app.modules.analytics.warehouse import OWNERSHIP, AnalyticsWarehouse, ContractRow
from app.modules.ingestion.quality_values import BUSINESS_TZ, text_value
from app.modules.knowledge.contract_projection_service import (
    ContractEvidenceBinding,
    contract_evidence_binding,
    lock_mapping,
)
from app.modules.knowledge.permissions import current_operation_condition
from app.modules.ontology.mapping_allocations import quantity
from app.modules.ontology.mapping_service import READ as MAPPING_READ
from app.modules.ontology.mapping_sources import open_warehouse
from app.modules.ontology.ruling_sources import active_mapping
from app.modules.system.models import DataScope, Role, RolePermission, as_utc, utc_now
from app.modules.system.service import effective_model

PLAYBOOK_READ = "analytics:playbook:read"
RECEIVABLES_DOMAIN = "analytics:metric:receivables"
RESTRICTED_NOTICE = "另有受限关联文件，您当前无查阅权限，本次分析未纳入其条款"
ADVICE: dict[Scene, str] = {
    "fulfillment": "建议先核对已确认延期订单，再跟进临期未发齐、发收差异与缺失签收凭据。",
    "receivables": "建议优先跟进已确认逾期合同，再核实冲突金额及缺失的结算依据。",
}
RECOMMENDATIONS: dict[Scene, tuple[str, ...]] = {
    "fulfillment": (
        ADVICE["fulfillment"],
        "建议按合同核对责任人和下次跟进日期。",
        "建议请仓库与销售核对出库及签收记录，补齐缺失凭据。",
    ),
    "receivables": (
        ADVICE["receivables"],
        "建议按合同核对责任人和下次跟进日期。",
        "建议请财务与销售核对实际付款触发日，并确认最新到账情况。",
    ),
}
GUIDES: dict[Scene, str] = {
    "fulfillment": (
        "问数由应用按生效口径给出。问因依次区分已确认延期、临期未发齐、"
        "发收差异、缺签收凭据和合产待分配。缺签收不能推定延期，未生效函件不能改交期。"
    ),
    "receivables": (
        "问数由应用按生效口径给出。问因先核对逾期的金额、到期日、触发日期与到账，"
        "再区分即将到期、已结清及待补依据。原文及人工补录均不可改写已算定金额。"
    ),
}
MISSING = {
    "contract_signed_date": "合同生效日期待核，当前无法确认应收状态",
    "payment_term": "缺付款节点或有效到期日",
    "amount_conflict": "金额冲突",
    "trigger_date": "缺有效付款触发日期",
    "receivable_amount": "缺明确应收金额",
    "payment_amount": "到账流水待核",
}


class Check(BaseModel):
    label: str
    passed: bool
    detail: str


class SettlementEvidence(BaseModel):
    kind: Literal["settlement"] = "settlement"
    revision_id: int
    record_id: str
    contract_no: str
    version: int
    username: str
    created_at: datetime
    explanation: str


class Series(BaseModel):
    name: str
    data: list[Decimal | None]


class Chart(BaseModel):
    title: str
    unit: str
    categories: list[str]
    series: list[Series]


class FactRow(BaseModel):
    number: str
    category: str
    facts: dict[str, str]
    object_code: str | None = Field(default=None, exclude=True)
    reason: str | None = Field(default=None, exclude=True)
    contract_no: str | None = Field(default=None, exclude=True)
    contract_record_id: str | None = Field(default=None, exclude=True)
    shipments: frozenset[str] = Field(default_factory=frozenset, exclude=True)
    parent_order_no: str | None = Field(default=None, exclude=True)


class Attribution(BaseModel):
    row_index: int
    reason: str
    evidence_indices: list[int]


class GuidanceChoice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    row_index: int
    evidence_indices: list[int] = Field(max_length=3)
    action_index: int


class AnalysisResult(BaseModel):
    _guidance_config: ModelConfig | None = PrivateAttr(default=None)

    scene: Scene
    business_date: date
    generated_at: datetime
    mapping_version_id: int | None = None
    ruling_version_id: int | None = None
    ruling_method: str | None = None
    batch_ids: list[int] = Field(default_factory=list)
    source_systems: list[str] = Field(default_factory=list)
    data_updated_at: datetime | None = None
    metrics: dict[str, Decimal | None]
    framework_execution: FrameworkExecution | None = None
    metric_definitions: dict[str, str]
    rows: list[FactRow] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    chart: Chart
    trend: Chart
    warnings: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    narrative: str
    attribution: Attribution | None = None
    evidence_notice: str | None = None
    evidence: list[RawEvidence | DocumentEvidence | SettlementEvidence] = Field(
        default_factory=list
    )

    @property
    def guidance_config(self) -> ModelConfig | None:
        return self._guidance_config


def contract_evidence_basis(
    db: Session, context: PermissionContext, result: AnalysisResult,
) -> list[ContractEvidenceBinding]:
    if result.scene != "receivables":
        return []
    bindings = [
        contract_evidence_binding(item.evidence_id, item.contract_record_id, item.document_version)
        for item in result.evidence
        if isinstance(item, DocumentEvidence) and item.contract_record_id
    ]
    if bindings and db.scalar(select(1).where(
        current_web_operation_condition(context, MAPPING_READ, all_company=True)
    )):
        return bindings
    return []


type AuthorizeOtcModelBody = Callable[
    [AnalysisResult, tuple[playbook_evidence.ModelContractBasis, ...], ModelConfig],
    AbstractContextManager[None],
]


class _ModelBodyRejected(Exception):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error


def _model_body_guard(
    authorize: AuthorizeOtcModelBody,
    result: AnalysisResult,
    basis: tuple[playbook_evidence.ModelContractBasis, ...],
    config: ModelConfig,
) -> AuthorizeBody:
    frozen = result.model_copy(deep=True)
    expected_config = config.model_copy(deep=True)

    @contextmanager
    def guard() -> Iterator[None]:
        scope = ExitStack()
        try:
            scope.enter_context(authorize(frozen, basis, expected_config))
        except Exception as error:
            # 授权方错误不能被模型不可用或响应校验的回退路径吸收。
            raise _ModelBodyRejected(error) from error
        try:
            yield
        finally:
            try:
                scope.close()
            except Exception as error:
                raise _ModelBodyRejected(error) from error

    return guard


def _model_header_guard(
    db: Session,
    workspace: int,
    cipher: CredentialCipher,
    gateway: ModelGateway,
    expected: ModelConfig,
    *,
    verify: Callable[[], None] | None = None,
) -> AuthorizeBody:
    @contextmanager
    def guard() -> Iterator[None]:
        try:
            lock_mapping(db, workspace)
            require_guidance_config(db, workspace, cipher, gateway, expected)
            if verify is not None:
                verify()
        finally:
            db.rollback()
        yield

    return guard


def require_guidance_config(
    db: Session, workspace: int, cipher: CredentialCipher, gateway: ModelGateway,
    expected: ModelConfig,
) -> None:
    if effective_model(db, workspace, cipher, gateway)[0] != expected:
        raise HTTPException(409, "模型配置已变化，请重新运行分析")


def verify_web_result(
    db: Session, context: PermissionContext, result: AnalysisResult,
    storage: StorageProvider,
) -> None:
    workspace = context.selected_workspace()
    lock_mapping(db, workspace)
    documents = [item for item in result.evidence if isinstance(item, DocumentEvidence)]
    playbook_evidence.lock_documents(db, workspace, {item.document_id for item in documents})
    current = verify_scope(db, context)
    require_analysis(db, current, result.scene)
    mapping = active_mapping(db, workspace)
    if mapping is None or mapping.id != result.mapping_version_id:
        raise HTTPException(409, "分析业务日的生效口径已变化，请重新分析")
    ruling = effective_ruling(db, workspace, mapping.id, result.business_date)
    if ruling is None or ruling.id != result.ruling_version_id:
        raise HTTPException(409, "分析业务日的生效口径已变化，请重新分析")
    if documents:
        try:
            with open_warehouse(db, storage, workspace) as raw:
                facts = AnalyticsWarehouse(raw, context, mapping)
                playbook_evidence.require_current_contract_evidence(
                    db, facts, result.business_date, result.scene, documents,
                )
        except (SQLAlchemyError, OSError, ValueError):
            raise HTTPException(503, "暂时无法读取落仓台账，请稍后重试") from None


def require_analysis(db: Session, context: PermissionContext, scene: Scene) -> None:
    permissions = {PLAYBOOK_READ}
    if scene == "receivables":
        permissions.add(RECEIVABLES_DOMAIN)
    if context.credential_type == "mcp" and context.user_id is None:
        # 角色令牌可以查授权指标。原件阅读仍须有可核验的成员身份。
        granted = set(
            db.scalars(
                select(RolePermission.permission_code)
                .join(Role, Role.id == RolePermission.role_id)
                .where(
                    Role.workspace_id == context.selected_workspace(),
                    Role.id.in_(context.role_ids),
                    RolePermission.permission_code.in_(permissions),
                )
            )
        )
        allowed = permissions <= (granted & context.permissions)
    else:
        allowed = (
            db.scalar(
                select(1).where(
                    *(
                        current_operation_condition(context, permission)
                        for permission in sorted(permissions)
                    )
                )
            )
            is not None
        )
    if not allowed:
        raise HTTPException(403, "当前账号缺少场景查看权限或回款指标权限")


def raw_sources(
    warehouse: AnalyticsWarehouse,
    obj: str,
    label: str,
    business_key: str,
    keys: Collection[str],
    *,
    parent: tuple[str, str, Collection[str]] | None = None,
    event: tuple[str, date] | None = None,
) -> list[RawEvidence]:
    if not keys:
        return []
    result: dict[tuple[int, str, str], RawEvidence] = {}
    required = {business_key}
    if event:
        required.add(event[0])
    for binding in warehouse.bindings(obj):
        if not warehouse.usable(binding, required):
            continue
        physical = binding.fields[business_key]
        selector = (physical, keys)
        fields = [business_key]
        if parent:
            parent_object, parent_key, parent_numbers = parent
            joined = {
                text_value(value)
                for target in warehouse.joins(binding, parent_key, parent_object)
                if (target_key := target.fields.get(parent_key))
                for (value,) in warehouse.scan(
                    target, (target_key,), relation=(target_key, parent_numbers)
                )
            }
            if not joined:
                continue
            selector = (binding.fields[parent_key], joined)
        if event:
            fields.append(event[0])
        table = warehouse.warehouse.tables[binding.source.table_name]
        for batch, raw, value, *event_date in warehouse.scan(
            binding,
            ("ingest_batch_id", "raw_doc_no", *(binding.fields[field] for field in fields)),
            relation=selector,
            within_scope=parent is None or bool(OWNERSHIP.intersection(binding.fields)),
        ):
            number = text_value(value)
            if number not in keys or not (raw_number := text_value(raw)):
                continue
            if event and ((day := business_event_date(event_date[0])) is None or day > event[1]):
                continue
            batch_id = int(text_value(batch))
            result[batch_id, raw_number, number] = RawEvidence(
                raw_doc_no=raw_number,
                business_no=number,
                batch_id=batch_id,
                source_system=table.batches[batch_id].source_system,
                label=label,
                object_code=obj,
            )
    return [result[key] for key in sorted(result)]


def structure(title: str, unit: str, figures: dict[str, Decimal | None]) -> Chart:
    return Chart(
        title=title,
        unit=unit,
        categories=list(figures),
        series=[Series(name=unit, data=list(figures.values()))],
    )


def timeline(title: str, unit: str, values: dict[str, dict[date, Decimal]]) -> Chart:
    dates = sorted({day for series in values.values() for day in series})
    return Chart(
        title=title,
        unit=unit,
        categories=[day.isoformat() for day in dates],
        series=[
            Series(name=name, data=[series.get(day) for day in dates])
            for name, series in values.items()
        ],
    )


def fulfillment(
    db: Session, warehouse: FulfillmentWarehouse, day: date, days: int, *, signed: bool
) -> tuple[AnalysisResult, set[str]]:
    orders = order_views(warehouse, day, days, db=db)
    supplemented = {
        text_value(row["shipment_no"]) for row in warehouse.shipment_headers
        if row.get("receipt_date_supplemented")
    }
    historical = day < utc_now().astimezone(BUSINESS_TZ).date()
    work = [] if historical else work_order_views(warehouse)
    order_numbers = {row.sales_order_no for row in orders}
    order_links = warehouse.rows("sales_orders", ("sales_order_no", "contract_no"))
    contracts_by_order: dict[str, set[str]] = defaultdict(set)
    for row in order_links:
        order_no = text_value(row["sales_order_no"])
        if order_no in order_numbers and (contract_no := text_value(row["contract_no"])):
            contracts_by_order[order_no].add(contract_no)
    contract_numbers = {number for group in contracts_by_order.values() for number in group}
    shipments = [shipment for order in orders for shipment in order.shipments]
    dispatched: dict[date, Decimal] = defaultdict(Decimal)
    received: dict[date, Decimal] = defaultdict(Decimal)
    for row in shipments:
        if row.shipped_date and row.shipped_quantity is not None:
            dispatched[row.shipped_date] += row.shipped_quantity
        if row.signed_date and row.signed_quantity is not None:
            received[row.signed_date] += row.signed_quantity
    orders_with_amount = [row for row in orders if row.unshipped_quantity is not None]
    shipped_waiting = [
        row.shipped_quantity
        for row in shipments
        if row.shipped_quantity is not None and row.signed_quantity is None
    ]
    differences = [
        row.difference_quantity for row in shipments if row.difference_quantity is not None
    ]
    remaining = (
        sum((row.unshipped_quantity or ZERO for row in orders_with_amount), ZERO)
        if orders_with_amount
        else None
    )
    difference = sum(differences, ZERO) if differences else None
    awaiting = sum(shipped_waiting, ZERO) if dispatched else None
    unallocated = sum((row.unallocated_quantity for row in work), ZERO) if work else None
    dispatch_total = sum(dispatched.values(), ZERO)
    receipt_total = sum(received.values(), ZERO)
    delivered = (
        (receipt_total if signed else dispatch_total)
        if (received if signed else dispatched)
        else None
    )
    execution, framework_evidence = framework_execution(warehouse, orders, day, signed=signed)
    limitations = [
        "仅采用已落仓、可对齐且在所选业务日内发生的发收事实。",
        "待发量仅汇总数量可以核实的订单，缺签收凭据不判定延期。",
        *execution.reasons,
    ]
    if warehouse.context.data_scope != DataScope.ALL:
        limitations.append("合产分配涉及跨部门订单，当前范围不展示整张工单余量。")
    elif historical:
        limitations.append("合产分配未记录生效日期，历史业务日不展示整张工单余量。")
    warnings = []
    if shipments and dispatch_total != receipt_total:
        warnings.append(
            f"交付口径差异：有效发货 {dispatch_total} 件，有效签收 {receipt_total} 件，"
            f"本次按{'签收' if signed else '发货'}口径计入交付量。"
        )
    rows = []
    for order in orders:
        facts = {}
        if order.promised_date:
            facts["约定交期"] = order.promised_date.isoformat()
        if order.order_quantity is not None:
            facts["订单数量"] = str(order.order_quantity)
        if order.unshipped_quantity is not None:
            facts["待发量"] = str(order.unshipped_quantity)
        else:
            warnings.append(f"{order.sales_order_no} 待发量缺少完整可核对依据")
        for letter in order.reference_letters:
            facts[letter.label] = letter.reference_no
        linked = contracts_by_order[order.sales_order_no]
        reason = "、".join(order.labels) or None
        if order.unshipped_quantity is None and not reason:
            reason = "待发量缺少完整可核对依据"
        rows.append(
            FactRow(
                number=order.sales_order_no,
                category=" · ".join(order.labels) or "销售订单",
                facts=facts,
                object_code="sales_orders",
                reason=reason,
                shipments=frozenset(order.review_shipment_nos).union(
                    item.shipment_no for item in order.shipments
                    if item.difference_quantity not in (None, ZERO) or item.signed_quantity is None
                ),
                contract_no=(
                    next(iter(linked)) if not order.review_sources and len(linked) == 1 else None
                ),
            )
        )
        for shipment in order.shipments:
            facts = {"销售订单": order.sales_order_no}
            if shipment.shipment_no in supplemented and shipment.signed_date is not None:
                facts["签收日期来源"] = "人工补录"
            for name, value in {
                "已发量": shipment.shipped_quantity,
                "已签收量": shipment.signed_quantity,
                "发收差额": shipment.difference_quantity,
                "出库日期": shipment.shipped_date,
                "签收日期": shipment.signed_date,
            }.items():
                if value is not None:
                    facts[name] = str(value)
            reason = None
            if shipment.signed_quantity is None:
                reason = "签收量缺少唯一可核对依据"
            elif shipment.difference_quantity not in (None, ZERO):
                reason = "已核实发货量与签收量不一致"
            rows.append(
                FactRow(
                    number=shipment.shipment_no,
                    category="发货与签收",
                    facts=facts,
                    object_code="shipments",
                    parent_order_no=order.sales_order_no,
                    reason=reason,
                )
            )
        for number in order.review_shipment_nos:
            warnings.append(f"{number} 出库记录需核对")
            rows.append(FactRow(
                number=number, category="出库待核", facts={"销售订单": order.sales_order_no},
                object_code="shipments", parent_order_no=order.sales_order_no, reason="出库记录无法唯一核对",
            ))
    for item in work:
        rows.append(
            FactRow(
                number=item.work_order_no,
                category=item.unallocated_label or "合产工单",
                object_code="work_orders",
                facts={
                    "总完工量": str(item.completed_quantity),
                    "待分配量": str(item.unallocated_quantity),
                },
            )
        )
    confirmed_originals = {order.sales_order_no for order in orders if not order.review_sources}
    evidence = raw_sources(warehouse, "sales_orders", "销售订单", "sales_order_no", confirmed_originals)
    evidence += raw_sources(
        warehouse,
        "shipments",
        "发货原单",
        "shipment_no",
        {row.shipment_no for row in shipments},
        parent=("sales_orders", "sales_order_no", order_numbers),
        event=("shipped_date", day),
    )
    evidence += raw_sources(
        warehouse,
        "work_orders",
        "合产工单",
        "work_order_no",
        {row.work_order_no for row in work},
    )
    contributions = warehouse.contribution_sources(orders, work, day)
    warnings.extend(
        f"{number} 存在相互冲突的签收单，签收量待核"
        for number in sorted(
            {item.business_no for item in contributions if item.label == "冲突待核签收单"}
        )
    )
    evidence += contributions
    evidence += framework_evidence
    checks = [
        Check(
            label="订单与已发核对",
            passed=bool(orders_with_amount)
            and all(
                row.order_quantity is not None
                and row.unshipped_quantity
                == max(
                    row.order_quantity
                    - sum((shipment.shipped_quantity or ZERO for shipment in row.shipments), ZERO),
                    ZERO,
                )
                for row in orders_with_amount
            ),
            detail=f"可核对 {len(orders_with_amount)} 笔，待补数量 {len(orders) - len(orders_with_amount)} 笔。",
        ),
    ]
    if shipments:
        checks.append(
            Check(
                label="发收差额核对",
                passed=bool(differences)
                and all(
                    row.difference_quantity is None
                    or (
                        row.shipped_quantity is not None
                        and row.signed_quantity is not None
                        and row.difference_quantity == row.shipped_quantity - row.signed_quantity
                    )
                    for row in shipments
                ),
                detail=f"可核对 {len(differences)} 笔，待补发收依据 {len(shipments) - len(differences)} 笔。",
            )
        )
    if work:
        checks.append(
            Check(
                label="合产分配核对",
                passed=all(
                    sum((line.allocated_quantity for line in item.allocations), ZERO)
                    + item.unallocated_quantity
                    == item.completed_quantity
                    for item in work
                ),
                detail=f"可核对 {len(work)} 张工单的完工量、明确分配量和待分配量。",
            )
        )
    return AnalysisResult(
        scene="fulfillment",
        business_date=day,
        generated_at=utc_now(),
        metrics={
            "unshipped_quantity": remaining,
            "awaiting_receipt_quantity": awaiting,
            "shipment_difference": difference,
            "unallocated_quantity": unallocated,
            "delivered_quantity": delivered,
            "framework_execution_rate": execution.rate,
        },
        framework_execution=execution,
        metric_definitions=OTC_METRICS,
        rows=rows,
        checks=checks,
        chart=structure(
            "履约数量结构",
            "件",
            {
                "待发": remaining,
                "已发待签收": awaiting,
                "发收差额": difference,
                "合产待分配": unallocated,
            },
        ),
        trend=timeline("发货与签收趋势", "件", {"发货量": dispatched, "签收量": received}),
        warnings=warnings,
        limitations=limitations,
        narrative=ADVICE["fulfillment"],
        evidence=list(evidence),
    ), contract_numbers


def receivables(
    db: Session,
    warehouse: ReceivablesWarehouse,
    day: date,
    days: int,
    contracts: list[ContractRow],
) -> AnalysisResult:
    revised = latest_revisions(
        db, warehouse.context, {row.settlement_key for row in contracts}, day
    )
    paid, ambiguous_payments = payments(warehouse, contracts, day)
    calculated: list[Receivable] = []
    recorded: dict[date, Decimal] = defaultdict(Decimal)
    for row in warehouse.payment_rows:
        paid_on = business_event_date(row["payment_date"])
        payment_no = text_value(row["payment_no"])
        amount = quantity(row["payment_amount"])
        if (
            paid_on and paid_on <= day and payment_no and amount is not None
            and paid.get(text_value(row["contract_no"])) is not None
        ):
            recorded[paid_on] += amount
    warnings, rows, checks = [], [], []
    supplements: list[SettlementEvidence] = []
    for contract in contracts:
        number = text_value(contract.values["contract_no"])
        revision = revised.get(contract.settlement_key)
        row = receivable_view(contract, paid.get(number), revision, day, days, False)
        if row is None:
            continue
        calculated.append(row)
        if "contract_signed_date" in row.missing_items:
            reason = MISSING["contract_signed_date"]
            warnings.append(f"{number} · {reason}")
            amount = quantity(contract.values.get("contract_amount"))
            rows.append(
                FactRow(
                    number=number,
                    category=row.status or "正常监测",
                    facts={"合同台账金额": str(amount)} if amount is not None else {},
                    reason=reason,
                    object_code="contracts",
                    contract_record_id=contract.id,
                )
            )
            continue
        contract_amount = quantity(contract.values.get("contract_amount"))
        ledger_amount = quantity(contract.values.get("receivable_amount"))
        confirmed = revision.confirmed_amount if revision else None
        facts: dict[str, str] = {}
        for name, value in {
            "合同台账金额": contract_amount,
            "结算台账金额": ledger_amount,
            "核准应收金额": confirmed,
            "累计到账": row.paid_amount,
            "未收金额": row.outstanding_amount,
            "到期日期": row.due_date,
            "付款触发日期": row.trigger_date,
            "付款节点": row.payment_node,
        }.items():
            if value is not None:
                facts[name] = str(value)
        if row.source and revision is not None:
            facts["结算依据"] = (
                f"{row.source.label}（{row.source.username}，"
                f"{as_utc(row.source.created_at).astimezone(BUSINESS_TZ).date()}）"
            )
            supplements.append(
                SettlementEvidence(
                    revision_id=revision.id,
                    record_id=contract.id,
                    contract_no=number,
                    version=revision.version,
                    username=revision.username,
                    created_at=as_utc(revision.created_at),
                    explanation=revision.explanation,
                )
            )
        reason = None
        if row.missing_items:
            reason = "、".join(MISSING[key] for key in row.missing_items)
            warnings.append(f"{number} · {reason}")
        elif row.status == "已确认逾期":
            reason = "应收与到账已核对，剩余应收已超过有效到期日"
        elif row.status == "即将到期":
            reason = "剩余应收已进入催收预警期"
        if row.outstanding_amount is not None:
            checks.append(
                row.paid_amount is not None
                and (amount := confirmed if confirmed is not None else contract_amount) is not None
                and row.outstanding_amount == max(amount - row.paid_amount, ZERO)
            )
        rows.append(
            FactRow(
                number=number,
                category=row.status or "正常监测",
                facts=facts,
                object_code="contracts",
                reason=reason,
                contract_record_id=contract.id,
            )
        )
    totals = receivable_totals(calculated)
    evidence = warehouse.contract_sources(db, contracts)
    evidence += warehouse.payment_sources(contracts, paid, day, ambiguous_payments)
    return AnalysisResult(
        scene="receivables",
        business_date=day,
        generated_at=utc_now(),
        metrics=totals,
        metric_definitions=OTC_METRICS,
        rows=rows,
        checks=[
            Check(
                label="应收与到账核对",
                passed=bool(checks) and len(checks) == len(rows) and all(checks),
                detail=f"可核对 {len(checks)} 笔，待核对 {len(rows) - sum(checks)} 笔。"
                "仅将金额可核对、账期与触发日期有效且超期的未收款计入逾期。",
            )
        ],
        chart=structure(
            "应收状态结构",
            "元",
            {
                "已确认逾期": totals["overdue_receivables"],
                "即将到期": totals["upcoming_receivables"],
                "资料不足（已知金额）": totals["insufficient_receivables"],
            },
        ),
        trend=timeline("已核对回款趋势", "元", {"到账金额": recorded}),
        warnings=warnings,
        limitations=[
            "金额冲突或缺付款依据的记录单列核对，未知金额不纳入合计。",
            "按所选业务日截断合同与到账资料，合同生效日期待核时不判断逾期。",
            "原文供核对依据，补录说明单独标记，经营数字沿用生效口径。",
        ],
        narrative=ADVICE["receivables"],
        evidence=[*evidence, *supplements],
    )


def bind_raw_evidence(result: AnalysisResult) -> None:
    rows: dict[tuple[str, str], int | None] = {}
    for index, row in enumerate(result.rows):
        if row.object_code is not None:
            key = (row.object_code, row.number)
            rows[key] = None if key in rows else index
    contract_rows = {
        row.contract_record_id: index
        for index, row in enumerate(result.rows) if row.contract_record_id is not None
    }
    dispatch_rows = {
        (row.number, row.parent_order_no): index
        for index, row in enumerate(result.rows) if row.parent_order_no is not None
    }
    for item in result.evidence:
        if isinstance(item, RawEvidence) and item.object_code is not None:
            if item.contract_record_id is not None:
                item.fact_row_index = contract_rows.get(item.contract_record_id)
            elif item.parent_order_no is not None:
                item.fact_row_index = dispatch_rows.get(
                    (item.business_no, item.parent_order_no), rows.get(("sales_orders", item.parent_order_no))
                )
            else:
                item.fact_row_index = rows.get((item.object_code, item.business_no))


def attribution_options(
    result: AnalysisResult, *, sent_document_indices: set[int] | None = None
) -> dict[int, Attribution]:
    options = {}
    number_counts = Counter((row.object_code, row.number) for row in result.rows)
    for index, row in enumerate(result.rows):
        if row.reason is None:
            continue
        indices: list[tuple[int, int]] = []
        for evidence_index, item in enumerate(result.evidence):
            if isinstance(item, RawEvidence):
                # 优先展示参与金额或数量核对的实际明细。
                priority = 0 if item.object_code in {"shipments", "payments"} else 2
                if item.fact_row_index == index:
                    matches = True
                elif item.contract_record_id is not None:
                    matches = item.contract_record_id == row.contract_record_id
                elif item.parent_order_no is not None:
                    matches = row.object_code == "sales_orders" and row.number == item.parent_order_no
                else:
                    matches = (
                        item.object_code is not None
                        and number_counts[item.object_code, item.business_no] == 1
                        and (
                            (item.object_code == row.object_code and item.business_no == row.number)
                            or (item.object_code == "shipments" and item.business_no in row.shipments)
                        )
                    )
            elif isinstance(item, SettlementEvidence):
                priority = 1
                matches = item.record_id == row.contract_record_id
            elif row.contract_record_id is not None:
                priority = 1
                matches = item.contract_record_id == row.contract_record_id and (
                    sent_document_indices is None or evidence_index in sent_document_indices
                )
            else:
                priority = 1
                matches = False
            if matches:
                indices.append((priority, evidence_index))
        ordered = [evidence_index for _, evidence_index in sorted(indices)]
        # 默认归因只展示三项，优先保留每种有据可查的证据。
        first_by_kind: dict[str, int] = {}
        for evidence_index in ordered:
            first_by_kind.setdefault(result.evidence[evidence_index].kind, evidence_index)
        ordered = list(dict.fromkeys((*first_by_kind.values(), *ordered)))
        options[index] = Attribution(
            row_index=index,
            reason=row.reason,
            evidence_indices=ordered[:6],
        )
        if len(options) == 80:
            break
    return options


@dataclass(frozen=True)
class GuidanceRequest:
    config: ModelConfig
    basis: tuple[playbook_evidence.ModelContractBasis, ...]
    options: dict[int, Attribution]
    payload: str


def guidance_documents(result: AnalysisResult) -> dict[int, DocumentEvidence]:
    return {
        index: item for index, item in enumerate(result.evidence)
        if isinstance(item, DocumentEvidence)
    }


def prepare_guidance(
    result: AnalysisResult,
    db: Session,
    context: PermissionContext,
    gateway: ModelGateway,
    cipher: CredentialCipher,
) -> GuidanceRequest | None:
    if not result.rows:
        return None
    config = effective_model(db, context.selected_workspace(), cipher, gateway)[0]
    if not gateway.available(config):
        return None
    payload = result.model_dump(
        mode="json",
        include={"metrics", "rows", "checks", "warnings", "limitations", "evidence_notice"},
    )
    # 正式核准值用于归因，原文框文字在依据区供授权人核对。
    basis = playbook_evidence.guidance_material(db, context, guidance_documents(result))
    payload["合同依据"] = [item.model_fields() for item in basis]
    options = attribution_options(
        result, sent_document_indices={item.evidence_index for item in basis}
    )
    rows = payload["rows"]
    payload["rows"] = (
        [{"row_index": index, **rows[index]} for index in options] if options else rows[:80]
    )
    payload["归因候选"] = [option.model_dump() for option in options.values()]
    relevant = {index for option in options.values() for index in option.evidence_indices}
    payload["单据依据"] = [
        {
            "依据序号": index,
            "依据类别": item.label if isinstance(item, RawEvidence) else "核准结算补录",
        }
        for index in sorted(relevant)
        if not isinstance((item := result.evidence[index]), DocumentEvidence)
    ]
    payload["跟进动作"] = list(RECOMMENDATIONS[result.scene])
    return GuidanceRequest(config, basis, options, dumps(payload, ensure_ascii=False))


def require_guidance_basis(
    db: Session, context: PermissionContext, result: AnalysisResult, guidance: GuidanceRequest,
) -> None:
    if playbook_evidence.guidance_material(db, context, guidance_documents(result)) != guidance.basis:
        raise HTTPException(409, "归因依据已变化，请重新分析")


def request_model_advice(
    scene: Scene,
    guidance: GuidanceRequest,
    gateway: ModelGateway,
    authorize_headers: AuthorizeBody,
    authorize_body: AuthorizeBody,
) -> str:
    try:
        return gateway.answer(
            guidance.config,
            GUIDES[scene]
            + " 从归因候选中选出最值得跟进的一项，依据序号限选该候选列出的依据，最多三个。"
            + ' 只返回 JSON {"row_index": 行序号, "evidence_indices": [依据序号],'
            + ' "action_index": 跟进动作从零开始的序号}。无需计算或改写事实。'
            + " 没有归因候选时，从跟进动作中原样返回一句。",
            guidance.payload,
            authorize=authorize_headers,
            authorize_body=authorize_body,
        )
    except _ModelBodyRejected as rejected:
        raise rejected.error from None
    except ModelUnavailable:
        return ""


def apply_model_advice(
    result: AnalysisResult, guidance: GuidanceRequest | None, advice: str,
) -> None:
    if guidance is not None:
        result._guidance_config = guidance.config
        try:
            if advice in RECOMMENDATIONS[result.scene]:
                result.narrative = advice
                return
            choice = GuidanceChoice.model_validate_json(advice)
            option = guidance.options.get(choice.row_index)
            if (
                option is not None
                and set(choice.evidence_indices) <= set(option.evidence_indices)
                and 0 <= choice.action_index < len(RECOMMENDATIONS[result.scene])
            ):
                selected = list(dict.fromkeys(choice.evidence_indices)) or option.evidence_indices[:3]
                result.attribution = option.model_copy(update={"evidence_indices": selected})
                result.narrative = RECOMMENDATIONS[result.scene][choice.action_index]
                return
        except ValidationError:
            pass
    if result.rows:
        result.limitations.append("本次采用场景指导书的标准跟进动作。")


def apply_guidance(
    result: AnalysisResult,
    db: Session,
    context: PermissionContext,
    gateway: ModelGateway,
    cipher: CredentialCipher,
    authorize_model_body: AuthorizeOtcModelBody | None,
    authorize_model_headers: Callable[[ModelConfig], AbstractContextManager[None]] | None,
    verify_result: Callable[[], None],
) -> None:
    guidance = prepare_guidance(result, db, context, gateway, cipher)
    advice = ""
    if guidance is not None:
        workspace = context.selected_workspace()
        config = guidance.config

        def verify_web_payload() -> None:
            verify_result()
            require_guidance_basis(db, context, result, guidance)

        header_guard = (
            partial(authorize_model_headers, config)
            if authorize_model_headers is not None
            else _model_header_guard(
                db, workspace, cipher, gateway, config,
                verify=(lambda: require_analysis(db, verify_scope(db, context), result.scene))
                if authorize_model_body is None else None,
            )
        )
        body_guard = (
            _model_header_guard(db, workspace, cipher, gateway, config, verify=verify_web_payload)
            if authorize_model_body is None
            else _model_body_guard(authorize_model_body, result, guidance.basis, config)
        )
        # 计算是只读的。无论入口如何，都在连接模型前结束计算事务。
        db.rollback()
        advice = request_model_advice(result.scene, guidance, gateway, header_guard, body_guard)
        if authorize_model_body is None:
            # 短事务的行锁保留到本地保存和提交，模型请求已经结束。
            verify_web_payload()
            require_guidance_config(db, workspace, cipher, gateway, config)
        else:
            lock_mapping(db, workspace)
            require_guidance_config(db, workspace, cipher, gateway, config)
            db.rollback()
    apply_model_advice(result, guidance, advice)


def calculate_otc_facts(
    context: PermissionContext,
    scene: Scene,
    business_date: date,
    *,
    db: Session,
    storage: StorageProvider,
) -> AnalysisResult:
    """计算已裁剪的事实、口径和证据，可直接用于企业只读查数。"""
    workspace_id = context.selected_workspace()
    require_analysis(db, context, scene)
    if business_date > utc_now().astimezone(BUSINESS_TZ).date():
        raise HTTPException(422, "业务日期不能晚于今天")
    lock_mapping(db, workspace_id)
    current = verify_scope(db, context, lock=False)
    require_analysis(db, current, scene)
    mapping = active_mapping(db, workspace_id)
    if mapping is None:
        raise HTTPException(409, "请先完成经营台账映射并确认生效口径")
    ruling = effective_ruling(db, workspace_id, mapping.id, business_date)
    if ruling is None:
        raise HTTPException(409, "所选业务日没有生效指标口径，请先确认口径")
    try:
        with open_warehouse(db, storage, workspace_id) as raw, localcontext(prec=90):
            days = warning_days(db, context)
            allowed_records = None
            if scene == "fulfillment":
                warehouse = FulfillmentWarehouse(raw, context, mapping, business_date)
                result, numbers = fulfillment(
                    db, warehouse, business_date, days, signed=ruling.method == "signed_quantity"
                )
            else:
                warehouse = ReceivablesWarehouse(raw, context, mapping, business_date)
                contracts = warehouse.contracts(db)
                result = receivables(db, warehouse, business_date, days, contracts)
                numbers = {text_value(row.values["contract_no"]) for row in contracts}
                allowed_records = {row.id for row in contracts if row.signed_on is not None}
            linked, withheld, fulfillment_records = playbook_evidence.linked_evidence(
                db,
                context,
                warehouse,
                numbers,
                scene,
                allowed_records,
                business_date,
            )
            for row in result.rows:
                if row.contract_no is not None:
                    row.contract_record_id = fulfillment_records.get(row.contract_no)
            documents = [DocumentEvidence.model_validate(item) for item in linked]
            batch_ids = {item.batch_id for item in result.evidence if isinstance(item, RawEvidence)}
            batches = [
                batch
                for table in raw.tables.values()
                for key, batch in table.batches.items()
                if key in batch_ids
            ]
            result.batch_ids = sorted(batch_ids)
            result.source_systems = sorted({batch.source_system for batch in batches})
            result.data_updated_at = max(
                (as_utc(batch.created_at) for batch in batches), default=None
            )
    except (SQLAlchemyError, OSError, ValueError):
        raise HTTPException(503, "暂时无法读取落仓台账，请稍后重试") from None
    result.mapping_version_id = mapping.id
    result.ruling_version_id = ruling.id
    result.ruling_method = ruling.method
    result.evidence.extend(documents)
    bind_raw_evidence(result)
    if first := next(iter(attribution_options(result).values()), None):
        result.attribution = first.model_copy(update={"evidence_indices": first.evidence_indices[:3]})
    result.evidence_notice = RESTRICTED_NOTICE if withheld else None
    if not result.rows:
        result.limitations.append("当前可查范围内没有符合场景的经营记录。")
    require_analysis(db, verify_scope(db, context), scene)
    return result


def analyze_otc(
    context: PermissionContext,
    scene: Scene,
    business_date: date,
    *,
    db: Session,
    storage: StorageProvider,
    gateway: ModelGateway,
    cipher: CredentialCipher,
    authorize_model_body: AuthorizeOtcModelBody | None = None,
    authorize_model_headers: Callable[[ModelConfig], AbstractContextManager[None]] | None = None,
) -> AnalysisResult:
    """Web 或服务端受控归因。

    计算事务只读。Web 写入前由本方法复核，受控调用可提供独立的正文授权回调。
    """
    if db.new or db.dirty or db.deleted:
        raise ValueError("场景分析需要独立的只读会话")
    result = calculate_otc_facts(
        context, scene, business_date, db=db, storage=storage
    )
    def verify_result() -> None:
        verify_web_result(db, context, result, storage)

    apply_guidance(
        result, db, context, gateway, cipher, authorize_model_body, authorize_model_headers, verify_result,
    )
    if authorize_model_body is not None:
        require_analysis(db, verify_scope(db, context), scene)
    elif result.guidance_config is None:
        db.rollback()
        verify_result()
    return result
