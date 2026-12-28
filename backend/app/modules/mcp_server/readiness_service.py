from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from json import dumps

from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import (
    DataScope,
    PermissionContext,
    require_fresh_web_authority,
    require_web_permission,
)
from app.modules.analytics.overview_service import (
    apply_receipt_supplements,
    business_date,
    business_event_date,
    effective_ruling,
    order_views,
    shipment_view,
    warning_days,
)
from app.modules.analytics.schemas import READ, Order
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.ingestion.quality_models import DataGap
from app.modules.ingestion.quality_schemas import GapType
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.mcp_server.models import Publication
from app.modules.mcp_server.schemas import (
    PUBLISH,
    TOOL_LABELS,
    AllocationRepairFact,
    Finding,
    GapBasis,
    Readiness,
    ReceiptRepairFact,
    RepairGroup,
    Status,
    ToolStatus,
    Warning,
)
from app.modules.ontology.mapping_allocations import quantity
from app.modules.ontology.mapping_schemas import Binding
from app.modules.ontology.mapping_sources import Warehouse
from app.modules.ontology.mapping_validation import validate_mapping
from app.modules.ontology.ruling_models import RulingCard
from app.modules.ontology.ruling_sources import active_mapping, ruling_warehouse
from app.modules.system.models import Workspace
from app.web_authority import current_web_authority

RECEIPT_GAP: GapType = "missing_receipt_date"
ALLOCATION_GAP: GapType = "missing_production_allocation"
GAP_READ = "ingestion:gap:read"
UNPUBLISHED = "当前企业 MCP 服务尚未发布或发布已暂停"
GAP_MESSAGES: dict[GapType, tuple[str, str]] = {
    RECEIPT_GAP: ("部分出库记录缺少有效签收依据", "仅依据可查签收记录统计，出库不作为签收依据。"),
    ALLOCATION_GAP: (
        "部分合并生产工单缺少分配依据",
        "按明确的分配记录归集，未分配完工量不分摊到订单。",
    ),
    "custom": (
        "已登记的数据缺口尚无法定位到可核查的单据或指标",
        "发布后按各项实际能核对的单据、口径或正式原文提供结果，未定位的影响不计入。",
    ),
}


@dataclass(frozen=True)
class Gate:
    status: Status
    enabled: bool
    published: bool
    blockers: tuple[Finding, ...] = ()
    gap_types: tuple[GapType, ...] = ()
    warning_revision: str | None = None
    mapping_version_id: int | None = None
    ruling_version_id: int | None = None
    gap_basis: tuple[GapBasis, ...] = field(default=(), repr=False)
    registered_gaps: tuple[tuple[GapType, int], ...] = field(default=(), repr=False)
    unallocated_numbers: tuple[str, ...] = field(default=(), repr=False)
    missing_receipt_numbers: frozenset[str] = field(default=frozenset(), repr=False)


def mapped_rows(
    warehouse: Warehouse, binding: Binding, fields: Sequence[str]
) -> Iterator[dict[str, object]]:
    mapped = {name: binding.fields[name] for name in fields if name in binding.fields}
    if mapped:
        for values in warehouse.rows(binding.source, tuple(mapped.values())):
            yield dict(zip(mapped, values, strict=True))


def missing_receipts(db: Session, facts: AnalyticsWarehouse, today: date) -> dict[str, list[str]]:
    # 体检沿用生效映射和工作台签收规则。未裁剪的单号只用于计算门禁版本。
    dispatches: dict[str, list[date]] = defaultdict(list)
    headers: dict[str, list[dict[str, object]]] = defaultdict(list)
    details: dict[str, list[dict[str, object]]] = defaultdict(list)
    undated: set[str] = set()
    for binding in facts.draft.bindings:
        if binding.object != "shipments":
            continue
        receipt_fields = ("shipment_no", "customer_signed_at", "signed_quantity")
        fields = receipt_fields if binding.kind == "detail" else (*receipt_fields, "shipped_date")
        for row in mapped_rows(facts.warehouse, binding, fields):
            number = text_value(row.get("shipment_no"))
            if not number:
                continue
            if binding.kind == "main":
                day = business_event_date(row.get("shipped_date"))
                if day is None:
                    undated.add(number)
                    continue
                if day > today:
                    continue
                dispatches[number].append(day)
                headers[number].append({name: row.get(name) for name in fields})
            else:
                details[number].append({name: row.get(name) for name in receipt_fields})
    unique: dict[str, date | None] = {
        number: days[0] for number, days in dispatches.items()
        if len(days) == 1 and number not in undated
    }
    apply_receipt_supplements(
        db, facts, today, [headers[number][0] for number in unique], unique, details, set(),
    )
    return {
        number: sorted({day.isoformat() for day in days})
        for number, days in dispatches.items()
        if len(set(days)) != 1
        or shipment_view(
            number, days[0], None, today, headers[number] + details.get(number, [])
        ).signed_date is None
    }


def evaluate(db: Session, workspace_id: int, facts: AnalyticsWarehouse, today: date) -> Gate:
    publication = db.get(Publication, workspace_id)
    enabled = bool(publication and publication.enabled)
    warehouse = facts.warehouse
    draft = facts.draft
    validation = validate_mapping(warehouse, draft)
    ruling = effective_ruling(db, workspace_id, facts.mapping.id, today)
    blockers = []
    if validation.coverage.mapped < validation.coverage.required:
        blockers.append(
            Finding(code="missing_mapping", message="当前生效映射缺少必要业务字段或对单关系")
        )
    elif not validation.valid:
        blockers.append(
            Finding(code="broken_primary_keys", message="关键业务单号或对单关系未通过映射校验")
        )
    if ruling is None:
        blockers.append(
            Finding(code="unconfirmed_ruling", message="交付数量口径尚未确认或尚未生效")
        )
    if blockers:
        return Gate("red", enabled, False, tuple(blockers))

    gaps = db.scalars(
        select(DataGap)
        .where(
            DataGap.workspace_id == workspace_id,
            DataGap.deleted_at.is_(None),
            DataGap.status != "RESOLVED",
        )
        .order_by(DataGap.id)
    ).all()
    gap_types: set[GapType] = {gap.gap_type for gap in gaps}
    gap_basis = tuple(
        GapBasis(
            id=gap.id,
            title=gap.title,
            affected_scope=gap.affected_scope,
            degradation_strategy=gap.degradation_strategy,
        )
        for gap in gaps
    )
    missing = missing_receipts(db, facts, today)
    if missing:
        gap_types.add(RECEIPT_GAP)
    unallocated: list[tuple[str, int | str]] = []
    if "merged" in draft.enabled_paths:
        size = validation.allocation_page_size
        for offset in range(0, validation.allocation_count, size):
            page = (
                validation if not offset else validate_mapping(warehouse, draft, offset // size + 1)
            )
            unallocated.extend(
                (row.work_order_no, row.unallocated_quantity)
                for row in page.allocation_preview
                if quantity(row.unallocated_quantity)
            )
    if unallocated:
        gap_types.add(ALLOCATION_GAP)
    assert ruling is not None
    if not gap_types:
        return Gate(
            "green",
            enabled,
            enabled,
            mapping_version_id=facts.mapping.id,
            ruling_version_id=ruling.id,
        )

    revision = sha256(
        dumps(
            [
                facts.mapping.id,
                ruling.id,
                sorted(missing.items()),
                unallocated,
                sorted(gap_types),
                [
                    (gap.gap_type, basis.model_dump())
                    for gap, basis in zip(gaps, gap_basis, strict=True)
                ],
            ]
        ).encode()
    ).hexdigest()
    confirmed = bool(publication and publication.confirmed_warnings == revision)
    return Gate(
        "yellow",
        enabled,
        enabled and confirmed,
        gap_types=tuple(sorted(gap_types)),
        warning_revision=revision,
        mapping_version_id=facts.mapping.id,
        ruling_version_id=ruling.id,
        gap_basis=gap_basis,
        registered_gaps=tuple((gap.gap_type, gap.id) for gap in gaps),
        unallocated_numbers=tuple(sorted({number for number, _ in unallocated})),
        missing_receipt_numbers=frozenset(missing),
    )


def lock_publication_workspace(db: Session, workspace: int) -> None:
    # 独占发布变更，允许资料写入记录审计时获取外键所需的键共享锁。
    db.scalar(select(Workspace.id).where(Workspace.id == workspace).with_for_update(key_share=True))


@contextmanager
def evaluated_source(
    request: Request, db: Session, context: PermissionContext, *, write: bool = False
) -> Iterator[tuple[Gate, AnalyticsWarehouse | None, date]]:
    workspace = context.selected_workspace()
    if write:
        lock_publication_workspace(db, workspace)
    else:
        lock_mapping(db, workspace)
    mapping = active_mapping(db, workspace)
    today = business_date()
    if mapping is None:
        publication = db.get(Publication, workspace)
        yield (
            Gate(
                "red",
                bool(publication and publication.enabled),
                False,
                (Finding(code="missing_mapping", message="当前工作空间没有生效的对象与数据映射"),),
            ),
            None,
            today,
        )
        return
    if write:
        # 口径确认锁定裁决卡。持有当前映射的裁决卡至放行结束，避免确认在复核后插入新版。
        db.scalars(
            select(RulingCard.id)
            .where(RulingCard.workspace_id == workspace, RulingCard.mapping_version_id == mapping.id)
            .order_by(RulingCard.id)
            .with_for_update(read=True)
        ).all()
    with ruling_warehouse(request, db, workspace) as warehouse:
        facts = AnalyticsWarehouse(warehouse, context, mapping)
        yield evaluate(db, workspace, facts, today), facts, today


def visible_receipt_pairs(gate: Gate, orders: Sequence[Order]) -> set[tuple[str, str]]:
    return {
        (order.sales_order_no, shipment.shipment_no)
        for order in orders
        for shipment in order.shipments
        if shipment.shipment_no in gate.missing_receipt_numbers
        and (shipment.signed_date is None or shipment.signed_quantity is None)
    }


def can_see_allocation_facts(context: PermissionContext) -> bool:
    return context.allows(READ) and context.data_scope == DataScope.ALL


def visible_warnings(
    gate: Gate, context: PermissionContext, orders: Sequence[Order]
) -> list[Warning]:
    warnings = []
    for kind in gate.gap_types:
        message, limitation = GAP_MESSAGES[kind]
        if kind == RECEIPT_GAP and not gate.missing_receipt_numbers:
            message = "签收缺口台账尚有未结案记录"
        elif kind == RECEIPT_GAP:
            numbers = sorted({shipment for _, shipment in visible_receipt_pairs(gate, orders)})
            if numbers:
                message = f"出库单 {'、'.join(numbers[:20])} 缺少有效签收依据"
                if len(numbers) > 20:
                    message += "，其余请查看订单跟进"
        elif (
            kind == ALLOCATION_GAP and gate.unallocated_numbers and can_see_allocation_facts(context)
        ):
            numbers = "、".join(gate.unallocated_numbers[:20])
            message = f"合产工单 {numbers} 有完工量待分配"
            if len(gate.unallocated_numbers) > 20:
                message += "，其余请查看订单跟进"
        warnings.append(Warning(code=kind, message=message, limitation=limitation))
    return warnings


def warning_orders(
    db: Session, context: PermissionContext, gate: Gate, facts: AnalyticsWarehouse | None, today: date
) -> Sequence[Order]:
    if gate.missing_receipt_numbers and facts is not None and context.allows(READ):
        return order_views(facts, today, warning_days(db, context), db=db)
    return []


def gate_warnings(
    db: Session,
    context: PermissionContext,
    gate: Gate,
    facts: AnalyticsWarehouse | None,
    today: date,
) -> list[Warning]:
    return visible_warnings(gate, context, warning_orders(db, context, gate, facts, today))


def repair_targets(gate: Gate, context: PermissionContext, orders: Sequence[Order]) -> list[RepairGroup]:
    gap_ids: dict[GapType, list[int]] = defaultdict(list)
    if context.allows(GAP_READ):
        for kind, gap_id in gate.registered_gaps:
            gap_ids[kind].append(gap_id)

    def reference(kind: GapType, *numbers: str) -> str:
        locator = [context.selected_workspace(), gate.mapping_version_id, kind, *numbers]
        return sha256(dumps(locator).encode()).hexdigest()

    groups = []
    for kind in gate.gap_types:
        facts: list[ReceiptRepairFact | AllocationRepairFact] = []
        if kind == RECEIPT_GAP:
            facts.extend(
                ReceiptRepairFact(
                    ref=reference(kind, order, shipment), sales_order_no=order, shipment_no=shipment
                )
                for order, shipment in sorted(visible_receipt_pairs(gate, orders))
            )
        elif kind == ALLOCATION_GAP and can_see_allocation_facts(context):
            facts.extend(
                AllocationRepairFact(ref=reference(kind, number), work_order_no=number)
                for number in gate.unallocated_numbers
            )
        if gap_ids[kind] or facts:
            groups.append(RepairGroup(code=kind, gap_ids=gap_ids[kind], facts=facts))
    return groups


def _project(gate: Gate, context: PermissionContext, orders: Sequence[Order]) -> Readiness:
    return Readiness(
        status=gate.status,
        published=gate.published,
        enabled=gate.enabled,
        blockers=list(gate.blockers),
        warnings=visible_warnings(gate, context, orders),
        tools=[
            ToolStatus(name=name, label=label, status=gate.status)
            for name, label in TOOL_LABELS.items()
        ],
        warning_revision=gate.warning_revision,
        gap_basis=list(gate.gap_basis) if context.allows(GAP_READ) else [],
        repair_targets=repair_targets(gate, context, orders),
    )


def describe(
    request: Request, db: Session, context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
) -> Readiness:
    def publisher() -> PermissionContext:
        return require_web_permission(PUBLISH)(current_web_authority(request, db, context, credentials))

    # 就绪状态和确认版本属于工作空间，单号和修复引用只属于当前可读范围。
    with evaluated_source(request, db, publisher()) as (gate, facts, today):
        current = publisher()
        if facts is not None and current != facts.context:
            facts = AnalyticsWarehouse(facts.warehouse, current, facts.mapping)
        orders = warning_orders(db, current, gate, facts, today)
        result = _project(gate, current, orders)

    # 关闭数据源后才锁会话。若取数期间读域变化，旧范围的订单不得参与交付。
    require_fresh_web_authority(db, context, PUBLISH)
    latest = publisher()
    return result if latest == current else _project(gate, latest, [])


def require_published(gate: Gate) -> None:
    if not gate.published:
        raise HTTPException(403, UNPUBLISHED)
