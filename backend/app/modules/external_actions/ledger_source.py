"""从当前映射和落仓回执提取原单比对所需的原始字段。"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import ROW_NUMBER, RawWorkspace
from app.modules.analytics.warehouse import active_bindings
from app.modules.external_actions.models import Run
from app.modules.ingestion.models import IngestionBatch
from app.modules.ontology.catalog import mapping_view
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_sources import CatalogView
from ontology_core.ports import MappingView
from otc_domain_pack.mapping_schemas import Binding, Draft

REQUIRED = {"sales_order_no", "order_amount", "contract_no"}
IDENTITY_DIGITS = "^[0-9]{1,10}$"
MAX_SOURCE_ID = 2_147_483_647


@dataclass(frozen=True)
class OrderInput:
    table: str
    number: str
    department: str | None
    owner: str | None
    expected: dict[int, int]


def order_mapping(
    db: Session, context: PermissionContext, as_of: datetime | None = None,
) -> tuple[MappingView, Draft] | None:
    """当前与回放共用来源异常出口，损坏的持久化映射不能当成请求错误。"""
    try:
        if as_of is None:
            mapping = ontology_queries(db, context).active_mapping()
        else:
            historical = db.scalar(
                sa.select(MappingVersion).where(
                    MappingVersion.workspace_id == context.selected_workspace(),
                    MappingVersion.created_at <= as_of,
                ).order_by(MappingVersion.created_at.desc(), MappingVersion.id.desc()).limit(1)
            )
            mapping = mapping_view(historical) if historical else None
        if mapping is None:
            return None
        return mapping, Draft.model_validate(mapping.public_draft)
    except (SQLAlchemyError, ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(503, "暂时无法读取落仓台账，请稍后重试") from None


def _verify_registration(
    db: Session, raw: RawWorkspace, bindings: list[Binding], mapping_id: int,
) -> None:
    """从实收反查登记，避免只查完成批次时把失效的原单当成无数据。"""
    workspace = raw.workspace_id
    sources = [binding.source for binding in bindings]
    if not sources:
        return
    # 先限定绑定批次。一个版本的动作也可能来自现已退出精确范围的其他批次。
    referenced = sa.select(Run.source_batch, Run.source_mapping_id).where(Run.workspace_id == workspace)
    if all(s.batch_id is not None for s in sources):
        referenced = referenced.where(Run.source_batch.in_([s.batch_id for s in sources]))
    refs = referenced.distinct().subquery()
    # 登记保留导入时的拼写，按原仓的逻辑键逐批核验，不折叠工作表或物理表名。
    registration = sa.select(
        refs.c.source_batch, refs.c.source_mapping_id, IngestionBatch.target_table,
        IngestionBatch.sheet_name, IngestionBatch.status,
    ).select_from(refs).outerjoin(IngestionBatch, sa.and_(
        refs.c.source_batch == IngestionBatch.id, IngestionBatch.workspace_id == workspace,
    ))
    unconfirmed: dict[str, set[int]] = {}
    for batch, version, target, sheet, status in db.execute(registration):
        applicable = [s for s in sources if s.batch_id in (None, batch)]
        matches = target is not None and any(
            target.casefold() == s.table_name.casefold() and s.sheet_name in (None, sheet)
            for s in applicable
        )
        if matches and status == "completed":
            continue
        if version == mapping_id or matches:
            raise ValueError("已登记动作缺少有效批次")
        for source in applicable:
            if target is None or target.casefold() != source.table_name.casefold():
                # 真正退出映射的旧表不参与当前计数，实际仍留在所选表的批次必须拒绝。
                unconfirmed.setdefault(source.table_name, set()).add(batch)
    if any(raw.has_batch_rows(table, batches) for table, batches in unconfirmed.items()):
        raise ValueError("仍有实收的动作缺少有效批次")
    if not raw.layouts and not sa.inspect(raw.connection).has_table(raw.receipts.name, schema=raw.schema):
        return
    receipt = raw.receipts.c
    rows = sa.select(
        receipt.logical_key, receipt.batch_id, IngestionBatch.target_table, IngestionBatch.sheet_name,
        IngestionBatch.status, IngestionBatch.row_count, receipt.row_count,
    ).select_from(raw.receipts).outerjoin(
        IngestionBatch, sa.and_(receipt.batch_id == IngestionBatch.id, IngestionBatch.workspace_id == workspace),
    ).where(receipt.logical_key.in_({s.table_name.casefold() for s in sources}))
    empty: dict[str, dict[int, int]] = {}
    for key, batch, target, sheet, status, declared, received in db.execute(rows):
        if target is not None and status == "completed" and target.casefold() == key:
            continue
        if any(s.table_name.casefold() == key and s.batch_id in (None, batch)
               and (target is None or s.sheet_name in (None, sheet)) for s in sources):
            if (target is not None and target.casefold() == key and status == "failed"
                    and declared == received == 0):
                empty.setdefault(target, {})[batch] = 0
                continue
            raise ValueError("原始回执缺少有效批次")
    # 失败导入可能只留下空布局。登记与回执都报零仍须核实所有布局无实收、无历史动作引用。
    for table, candidates in empty.items():
        raw.verify_batch_rows(table, candidates)
        if db.scalar(sa.select(Run.id).where(
            Run.workspace_id == workspace, Run.source_batch.in_(candidates.keys()),
        ).limit(1)) is not None:
            raise ValueError("空批次仍有动作引用")


@contextmanager
def verified_orders(
    db: Session, context: PermissionContext, draft: Draft, mapping_id: int, *, lock: bool = False,
) -> Iterator[tuple[CatalogView, RawWorkspace, list[tuple[OrderInput, dict[int, str]]]]]:
    """台账与锁后业务操作共用当前事务的登记、回执及实收行证明。"""
    bindings = active_bindings(draft, "sales_orders")
    tables = {binding.source.table_name for binding in bindings}
    raw = RawWorkspace(db.connection(), context.selected_workspace())
    locked: set[int] | None = None
    if lock and raw.postgres and tables:
        try:
            raw.lock_source_layouts(tables)
            workspace = IngestionBatch.workspace_id == raw.workspace_id
            keys = {table.casefold() for table in tables}
            registered = db.scalars(sa.select(IngestionBatch.target_table).where(workspace).distinct())
            names = [name for name in registered if name.casefold() in keys]
            locked = set(db.scalars(sa.select(IngestionBatch.id).where(
                workspace, IngestionBatch.target_table == sa.any_(sa.literal(names, type_=sa.ARRAY(sa.Text()))),
            ).order_by(IngestionBatch.id).with_for_update(read=True, nowait=True)))
        except (SQLAlchemyError, ValueError):
            raise HTTPException(503, "暂时无法读取落仓台账，请稍后重试") from None
    with read_landed_catalog(db, context, source_tables=tables) as catalog:
        _verify_registration(db, raw, bindings, mapping_id)
        orders = []
        for item in order_inputs(catalog, draft):
            if locked is not None and not item.expected.keys() <= locked:
                raise ValueError("原单登记在加锁后发生变化")
            orders.append((item, raw.verify_batch_rows(item.table, item.expected, lock=lock)))
        yield catalog, raw, orders


def order_inputs(catalog: CatalogView, draft: Draft) -> Iterator[OrderInput]:
    """只接受同一生效映射下已落仓、匹配工作表的原单。"""
    for binding in active_bindings(draft, "sales_orders"):
        source = binding.source
        fields = binding.fields
        if not REQUIRED <= fields.keys():
            continue
        table = catalog.tables.get(source.table_name)
        if source.batch_id is not None:
            batch = table.batches.get(source.batch_id) if table else None
            if batch is None or source.sheet_name not in (None, batch.sheet_name):
                raise ValueError("原单精确绑定与批次或工作表登记不符")
        if table is None:
            if any(name.casefold() == source.table_name.casefold() for name in catalog.tables):
                raise ValueError("原单逻辑表登记不一致")
            continue
        expected = {
            batch: item.row_count for batch, item in table.batches.items()
            if source.batch_id in (None, batch) and source.sheet_name in (None, item.sheet_name)
        }
        if not expected:
            continue
        required = REQUIRED | ({"department_id", "owner_user_id"} & fields.keys())
        if not {fields[key] for key in required} <= set(table.columns):
            raise ValueError("原单绑定字段已不可核实")
        yield OrderInput(
            source.table_name, fields["sales_order_no"], fields.get("department_id"),
            fields.get("owner_user_id"), expected,
        )


def matching_fields(raw: RawWorkspace, source: OrderInput, verified: dict[int, str]) -> dict[str, Any]:
    columns = sorted({name for name in (source.number, source.department, source.owner) if name})
    rows = raw.quality_projection(
        source.table, columns, list(verified), verified_layouts=verified,
    ).prefix_with("NOT MATERIALIZED", dialect="postgresql")

    def field(name: str | None):
        return rows.c[raw.quality_field(name)] if name else sa.cast(sa.null(), sa.Text)

    return {
        "batch": rows.c.ingest_batch_id,
        "position": rows.c[ROW_NUMBER.value],
        "number": field(source.number),
        "department": field(source.department),
        "owner": field(source.owner),
    }
