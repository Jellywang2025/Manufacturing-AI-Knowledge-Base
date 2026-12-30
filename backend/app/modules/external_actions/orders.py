"""订单按生效落仓映射和当前组织行域解析。"""

from dataclasses import dataclass
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import false, func, or_, select, true, tuple_, union_all
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from app.core.policy import PermissionContext, current_web_operation_condition
from app.infra.raw_warehouse import _ESCAPE, ROW_NUMBER, RawWorkspace
from app.modules.analytics.sql_guard import organization_filters
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.external_actions.access import READ
from app.modules.external_actions.models import Run
from app.modules.external_actions.versions import stamp
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_list_queries import trim
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.otc.facts import decimal_value
from app.modules.system.models import DataScope
from otc_domain_pack.mapping_schemas import Draft


@dataclass(frozen=True)
class Order:
    number: str
    contract: str
    amount: Decimal
    batch: int
    position: int
    department: int | None
    owner: int | None
    version: str


def _identity(value: object) -> int | None:
    cleaned = text_value(value)
    return (
        int(cleaned) if len(cleaned) <= 10 and cleaned.isascii() and cleaned.isdecimal() else None
    )


def find_order(
    db: Session,
    context: PermissionContext,
    number: str,
    *,
    lock: bool = True,
) -> Order | None:
    if not number or "\x00" in number:
        return None
    workspace = context.selected_workspace()
    if lock:
        lock_mapping(db, workspace)
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        return None
    draft = Draft.model_validate(mapping.public_draft)
    tables = {
        binding.source.table_name for binding in draft.bindings if binding.object == "sales_orders"
    }
    with read_landed_catalog(db, context, source_tables=tables) as landed:
        source = AnalyticsWarehouse(landed, context, mapping, draft=draft)
        if number not in source.related_keys("sales_orders", "sales_order_no", {number}):
            return None
        for binding in source.bindings("sales_orders"):
            fields = binding.fields
            required = {"sales_order_no", "contract_no", "order_amount"}
            if not source.usable(binding, required):
                continue
            shape = [fields[name] for name in ("sales_order_no", "contract_no", "order_amount")]
            optional = [
                name
                for name in ("department_id", "owner_user_id")
                if name in fields
                and fields[name] in landed.tables[binding.source.table_name].columns
            ]
            shape += [fields[name] for name in optional]
            rows = source.scan(
                binding,
                ("ingest_batch_id", "raw_doc_no", *shape),
                identity=True,
                fingerprint=True,
                relation=(fields["sales_order_no"], (number,)),
            )
            for batch, _, position, witness, order, contract, raw_amount, *extra in rows:
                amount = decimal_value(raw_amount)
                if (
                    text_value(order) != number
                    or not isinstance(batch, int)
                    or not isinstance(position, int)
                    or amount is None
                    or not 0 <= amount < Decimal("1e22")
                    or amount != amount.quantize(Decimal("0.000001"))
                    or not text_value(contract)
                ):
                    continue
                if (
                    lock
                    and db.scalar(
                        select(IngestionBatch.id)
                        .where(
                            IngestionBatch.id == batch,
                            IngestionBatch.workspace_id == workspace,
                        )
                        .with_for_update(read=True)
                    )
                    is None
                ):
                    return None
                identities = dict(zip(optional, map(_identity, extra), strict=True))
                version = stamp(
                    [mapping.id, batch, position, witness, order, contract, raw_amount, extra]
                )
                return Order(
                    number,
                    text_value(contract),
                    amount,
                    batch,
                    position,
                    identities.get("department_id"),
                    identities.get("owner_user_id"),
                    version,
                )
    return None


def require_order(db: Session, context: PermissionContext, number: str) -> Order:
    order = find_order(db, context, number)
    if order is None:
        raise HTTPException(404, "找不到可操作且金额可核对的销售订单")
    return order


def snapshot_scope(context: PermissionContext) -> ColumnElement[bool]:
    """拍板索引先按服务端保存的原单组织行域过滤，详情再重取当前源记录。"""
    if context.data_scope == DataScope.ALL:
        return true()
    return or_(
        false(),
        Run.source_department.in_(context.allowed_dept_ids),
        Run.source_owner == context.user_id
        if context.include_self and context.user_id is not None
        else false(),
    )


def order_scope(db: Session, context: PermissionContext) -> ColumnElement[bool]:
    """按当前映射批量核对批次和行号，在 SQL 分页前处理可见性。"""
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        return false()
    draft = Draft.model_validate(mapping.public_draft)
    tables = {
        binding.source.table_name for binding in draft.bindings if binding.object == "sales_orders"
    }
    with read_landed_catalog(db, context, source_tables=tables) as catalog:
        source = AnalyticsWarehouse(catalog, context, mapping, draft=draft)
        projections = []
        for binding in source.bindings("sales_orders"):
            if not source.usable(binding, {"sales_order_no", "order_amount", "contract_no"}):
                continue
            fields = binding.fields
            available = catalog.tables[binding.source.table_name].columns
            scope = organization_filters(
                context, fields.get("department_id"), fields.get("owner_user_id")
            )
            columns = {fields["sales_order_no"]}
            columns.update(item.field for item in scope or () if item.field in available)
            raw = catalog.quality_projection(binding.source, sorted(columns))
            if raw is None:
                continue
            number = trim(
                raw.c[RawWorkspace.quality_field(fields["sales_order_no"])],
                catalog.postgres,
                matching=True,
            )
            visible = (
                true()
                if scope is None
                else or_(
                    false(),
                    *(
                        trim(
                            raw.c[RawWorkspace.quality_field(item.field)],
                            catalog.postgres,
                            matching=True,
                        ).in_(item.values)
                        for item in scope
                        if item.field in available
                    ),
                )
            )
            # 列表只选身份字段，业务指纹按单查证。
            projections.append(
                select(
                    raw.c.ingest_batch_id.label("batch"),
                    raw.c[ROW_NUMBER.value].label("position"),
                    number.label("number"),
                    visible.label("visible"),
                )
            )
        if not projections:
            return false()
        rows = (projections[0] if len(projections) == 1 else union_all(*projections)).subquery()
        unique = select(
            rows, func.count().over(partition_by=rows.c.number).label("copies")
        ).subquery()
        return (
            tuple_(
                Run.source_batch,
                Run.source_position,
                func.replace(Run.order_no, _ESCAPE, _ESCAPE + "1"),
            )
            .in_(
                select(unique.c.batch, unique.c.position, unique.c.number).where(
                    unique.c.visible, unique.c.copies == 1
                ),
            )
            .is_(True)
        )


def action_scope(db: Session, context: PermissionContext) -> tuple[ColumnElement[bool], ...]:
    return (
        Run.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, READ),
        order_scope(db, context),
    )
