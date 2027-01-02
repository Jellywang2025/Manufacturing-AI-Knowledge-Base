"""订单按生效落仓映射和当前组织行域解析。"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import islice
from re import fullmatch

from fastapi import HTTPException
from sqlalchemy import (
    BigInteger,
    String,
    and_,
    case,
    cast,
    false,
    func,
    null,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.selectable import CTE

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import _ESCAPE, FINGERPRINT, ROW_NUMBER, RawWorkspace
from app.modules.analytics.sql_guard import organization_filters
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.external_actions.ledger_source import (
    IDENTITY_DIGITS,
    MAX_SOURCE_ID,
    order_mapping,
    verified_orders,
)
from app.modules.external_actions.models import Run
from app.modules.external_actions.versions import stamp
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_list_queries import trim
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.otc.facts import decimal_value
from app.modules.system.models import AuditLog, as_utc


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
    mapping_id: int | None = None
    witness: str | None = None


def _identity(value: object) -> int | None:
    cleaned = text_value(value)
    if not cleaned:
        return None
    if fullmatch(IDENTITY_DIGITS, cleaned) and 1 <= (number := int(cleaned)) <= MAX_SOURCE_ID:
        return number
    raise HTTPException(409, "销售订单原单的部门或负责人编号无效，请核对源数据")


def _raw_identity(raw: CTE, field: str | None, columns: set[str]):
    return raw.c[RawWorkspace.quality_field(field)] if field and field in columns else null()


def _same_identity(raw, stored, postgres: bool) -> ColumnElement[bool]:
    # 与 _identity 同口径。先按物理行关联，再与台账的有界整数比对，避免在全表
    # 重复展开正则、去空白及类型转换。只有非标准写法才需要解析前导零和空白。
    cleaned = trim(raw, postgres)
    return case(
        (stored.is_(None), or_(raw.is_(None), cleaned == "")),
        (~stored.between(1, MAX_SOURCE_ID), false()),
        (raw == cast(stored, String), true()),
        (cleaned.regexp_match(IDENTITY_DIGITS), cast(cleaned, BigInteger) == stored),
        else_=false(),
    )


def find_order(
    db: Session,
    context: PermissionContext,
    number: str,
    *,
    lock: bool = True,
    as_of: datetime | None = None,
) -> Order | None:
    if not number or "\x00" in number:
        return None
    workspace = context.selected_workspace()
    if lock:
        lock_mapping(db, workspace)
    as_of = as_utc(as_of) if as_of is not None else None
    resolved = order_mapping(db, context, as_of)
    if resolved is None:
        return None
    mapping, draft = resolved
    visible_batches = None
    if as_of is not None:
        # 以完成审计作为录入证据，上传发起早于截止时间不表示内容当时已经可见。
        visible_batches = set(
            db.scalars(
                select(IngestionBatch.id).where(
                    IngestionBatch.workspace_id == workspace,
                    IngestionBatch.created_at <= as_of,
                    IngestionBatch.status == "completed",
                    select(AuditLog.id)
                    .where(
                        AuditLog.workspace_id == workspace,
                        AuditLog.action == "ingestion.batch.completed",
                        AuditLog.resource_id == IngestionBatch.id,
                        AuditLog.created_at <= as_of,
                    )
                    .exists(),
                )
            )
        )
    with verified_orders(db, context, draft, mapping.id, lock=lock) as (landed, raw, verified):
        source = AnalyticsWarehouse(landed, context, mapping, draft=draft)
        if visible_batches is None and number not in source.related_keys(
            "sales_orders", "sales_order_no", {number}
        ):
            return None
        if visible_batches is not None:
            matches = (
                row
                for binding in source.bindings("sales_orders")
                if (field := binding.fields.get("sales_order_no"))
                for row in source.scan(
                    binding,
                    (field,),
                    relation=(field, (number,)),
                    within_scope=False,
                    visible_batches=visible_batches,
                )
            )
            if len(list(islice(matches, 2))) != 1:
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
                visible_batches=visible_batches,
            )
            for batch, _, position, witness, order, contract, raw_amount, *extra in rows:
                amount = decimal_value(raw_amount)
                contract_no = text_value(contract)
                if not 0 < len(contract_no) <= 120 or any(ord(char) < 32 for char in contract_no):
                    raise HTTPException(409, "销售订单的合同号缺失或格式无效，请核对原单数据")
                if (
                    text_value(order) != number
                    or not isinstance(batch, int)
                    or not isinstance(position, int)
                    or amount is None
                    or not 0 <= amount < Decimal("1e22")
                    or amount != amount.quantize(Decimal("0.000001"))
                ):
                    continue
                if not 1 <= batch <= MAX_SOURCE_ID or not 1 <= position <= MAX_SOURCE_ID:
                    raise HTTPException(409, "销售订单原单的批次或行号无效，请核对源数据")
                identities = dict(zip(optional, map(_identity, extra), strict=True))
                if lock:
                    table = binding.source.table_name
                    registered = landed.tables[table].batches[batch]
                    if db.scalar(
                        select(IngestionBatch.id)
                        .where(
                            IngestionBatch.id == batch,
                            IngestionBatch.workspace_id == workspace,
                            IngestionBatch.status == "completed",
                            IngestionBatch.target_table == registered.target_table,
                            IngestionBatch.sheet_name == registered.sheet_name,
                            IngestionBatch.row_count == registered.row_count,
                        )
                        .with_for_update(read=True)
                    ) is None:
                        raise ValueError("原单批次已失效")
                    # 与后续提交前的全量重读共用短事务，避免两次核验间回执被更正。
                    physical = {layouts[batch] for item, layouts in verified if item.table == table and batch in layouts}
                    if len(physical) != 1:
                        raise ValueError("无法唯一定位原单布局")
                    raw.lock_verified_row(
                        table, physical.pop(), batch, position, registered.row_count, shape,
                        (witness, order, contract, raw_amount, *extra),
                    )
                version = stamp(
                    [mapping.id, batch, position, witness, order, contract, raw_amount, extra]
                )
                return Order(
                    number,
                    contract_no,
                    amount,
                    batch,
                    position,
                    identities.get("department_id"),
                    identities.get("owner_user_id"),
                    version,
                    mapping.id,
                    witness if isinstance(witness, str) else None,
                )
    return None


def require_order(
    db: Session, context: PermissionContext, number: str, *, lock: bool = True
) -> Order:
    order = find_order(db, context, number, lock=lock)
    if order is None:
        raise HTTPException(404, "找不到可操作且金额可核对的销售订单")
    return order


def source_identity(department, owner, postgres: bool) -> ColumnElement[bool]:
    return and_(
        _same_identity(department, Run.source_department, postgres),
        _same_identity(owner, Run.source_owner, postgres),
    )


def organization_match(column, values: Collection[str], postgres: bool):
    normalized = trim(column, postgres, matching=True).in_(values)
    # 授权集合来自整数编号。单值先比原文，非标准空白仍走原规则，多值不重复绑定。
    if len(values) == 1:
        return or_(column.in_(values), normalized)
    return normalized


def order_scope(
    db: Session,
    context: PermissionContext,
    *,
    require_unique: bool = False,
) -> ColumnElement[bool]:
    """按当前映射批量核对批次和行号，在 SQL 分页前处理可见性。"""
    resolved = order_mapping(db, context)
    if resolved is None:
        return false()
    mapping, draft = resolved
    with verified_orders(db, context, draft, mapping.id) as (catalog, _, _):
        source = AnalyticsWarehouse(catalog, context, mapping, draft=draft)
        projections = []
        for binding in source.bindings("sales_orders"):
            if not source.usable(binding, {"sales_order_no"}):
                continue
            complete = source.usable(binding, {"sales_order_no", "order_amount", "contract_no"})
            if not require_unique and not complete:
                continue
            fields = binding.fields
            available = catalog.tables[binding.source.table_name].columns
            scope = organization_filters(
                context, fields.get("department_id"), fields.get("owner_user_id")
            )
            columns = {fields["sales_order_no"]}
            columns.update(item.field for item in scope or () if item.field in available)
            columns.update(
                fields[name]
                for name in ("department_id", "owner_user_id")
                if fields.get(name) in available
            )
            raw = catalog.quality_projection(
                binding.source, sorted(columns), include_fingerprint=require_unique,
            )
            if raw is None:
                continue
            raw = raw.prefix_with("NOT MATERIALIZED", dialect="postgresql")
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
                        organization_match(
                            raw.c[RawWorkspace.quality_field(item.field)],
                            item.values,
                            catalog.postgres,
                        )
                        for item in scope
                        if item.field in available
                    ),
                )
            )
            visible = and_(
                visible,
                raw.c.ingest_batch_id.between(1, MAX_SOURCE_ID),
                raw.c[ROW_NUMBER.value].between(1, MAX_SOURCE_ID),
            )
            # 每个有效绑定都贡献同号行，缺金额/合同投影的绑定也参与批准判重。
            original = select(
                raw.c.ingest_batch_id.label("batch"),
                raw.c[ROW_NUMBER.value].label("position"),
                number.label("number"),
                _raw_identity(raw, fields.get("department_id"), columns).label("department"),
                _raw_identity(raw, fields.get("owner_user_id"), columns).label("owner"),
            )
            projections.append(
                original.add_columns(
                    (visible if complete else false()).label("visible"),
                    raw.c[FINGERPRINT.value].label("witness"),
                )
                if require_unique
                else original.where(visible)
            )
        if not projections:
            return false()
        rows = (projections[0] if len(projections) == 1 else union_all(*projections)).subquery()
        if require_unique:
            # 判重须覆盖全部组织，随后才按当前行域裁剪审批和计数。
            rows = select(
                rows, func.count().over(partition_by=rows.c.number).label("copies")
            ).subquery()
            filters = (
                rows.c.visible,
                rows.c.copies == 1,
                Run.source_mapping_id == mapping.id,
                Run.source_witness == rows.c.witness,
            )
        else:
            filters = ()
        same_number = rows.c.number == func.replace(Run.order_no, _ESCAPE, _ESCAPE + "1")
        return (
            select(rows.c.batch)
            .where(
                rows.c.batch == Run.source_batch,
                rows.c.position == Run.source_position,
                same_number,
                source_identity(rows.c.department, rows.c.owner, catalog.postgres),
                select(func.max(MappingVersion.id))
                .where(MappingVersion.workspace_id == context.selected_workspace())
                .correlate(None)
                .scalar_subquery() == mapping.id,
                *filters,
            )
            .correlate(Run)
            .exists()
        )
