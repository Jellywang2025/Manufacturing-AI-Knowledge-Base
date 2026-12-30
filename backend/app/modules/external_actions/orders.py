"""订单按生效落仓映射和当前组织行域解析。"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import islice
from re import fullmatch

from fastapi import HTTPException
from sqlalchemy import (
    BigInteger,
    Integer,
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

from app.core.policy import PermissionContext, current_web_operation_condition
from app.infra.raw_warehouse import _ESCAPE, FINGERPRINT, ROW_NUMBER, RawWorkspace
from app.modules.analytics.sql_guard import organization_filters
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.external_actions.access import READ
from app.modules.external_actions.models import Run
from app.modules.external_actions.versions import stamp
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_list_queries import trim
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.ontology.catalog import mapping_view
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.otc.facts import decimal_value
from app.modules.system.models import AuditLog, as_utc
from otc_domain_pack.mapping_schemas import Draft

IDENTITY_DIGITS = "^[0-9]{1,10}$"
MAX_SOURCE_ID = 2_147_483_647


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


def _project_identity(raw: CTE, field: str | None, columns: set[str], postgres: bool):
    if field is None or field not in columns:
        return null(), true()
    value = trim(raw.c[RawWorkspace.quality_field(field)], postgres)
    # 先限制输入形状，再比较完整列宽。无效值和合法空值在行域中有不同含义。
    number = case((value.regexp_match(IDENTITY_DIGITS), cast(value, BigInteger)))
    valid_id = number.between(1, MAX_SOURCE_ID)
    return case((valid_id, cast(number, Integer))), or_(value.is_(None), value == "", valid_id)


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
    if as_of is None:
        mapping = ontology_queries(db, context).active_mapping()
        visible_batches = None
    else:
        as_of = as_utc(as_of)
        historical = db.scalar(
            select(MappingVersion)
            .where(
                MappingVersion.workspace_id == workspace,
                MappingVersion.created_at <= as_of,
            )
            .order_by(MappingVersion.created_at.desc(), MappingVersion.id.desc())
            .limit(1)
        )
        mapping = mapping_view(historical) if historical else None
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
    if mapping is None:
        return None
    draft = Draft.model_validate(mapping.public_draft)
    tables = {
        binding.source.table_name for binding in draft.bindings if binding.object == "sales_orders"
    }
    with read_landed_catalog(db, context, source_tables=tables) as landed:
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


def order_scope(
    db: Session,
    context: PermissionContext,
    *,
    require_unique: bool = False,
) -> ColumnElement[bool]:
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
                binding.source, sorted(columns), include_fingerprint=require_unique
            )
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
            department, department_valid = _project_identity(
                raw, fields.get("department_id"), columns, catalog.postgres
            )
            owner, owner_valid = _project_identity(
                raw, fields.get("owner_user_id"), columns, catalog.postgres
            )
            visible = and_(
                visible, department_valid, owner_valid,
                raw.c.ingest_batch_id.between(1, MAX_SOURCE_ID),
                raw.c[ROW_NUMBER.value].between(1, MAX_SOURCE_ID),
            )
            # 每个有效绑定都贡献同号行，缺金额/合同投影的绑定也参与批准判重。
            original = select(
                raw.c.ingest_batch_id.label("batch"),
                raw.c[ROW_NUMBER.value].label("position"),
                number.label("number"),
                department.label("department"),
                owner.label("owner"),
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
        return (
            select(rows.c.batch)
            .where(
                rows.c.batch == Run.source_batch,
                rows.c.position == Run.source_position,
                rows.c.number == func.replace(Run.order_no, _ESCAPE, _ESCAPE + "1"),
                rows.c.department.is_not_distinct_from(Run.source_department),
                rows.c.owner.is_not_distinct_from(Run.source_owner),
                select(func.max(MappingVersion.id))
                .where(MappingVersion.workspace_id == context.selected_workspace())
                .correlate(None)
                .scalar_subquery() == mapping.id,
                *filters,
            )
            .correlate(Run)
            .exists()
        )


def action_scope(db: Session, context: PermissionContext) -> tuple[ColumnElement[bool], ...]:
    return (
        Run.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, READ),
        order_scope(db, context),
    )
