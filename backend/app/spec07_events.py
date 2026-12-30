"""将来源变化映射到毛利原单。所有任务随原始事务提交，执行时由毛利服务重新核权。"""

from itertools import groupby
from typing import Any

from sqlalchemy import select, union_all
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.selectable import CTE

from app.infra.raw_warehouse import RawWorkspace
from app.infra.worker_queue import enqueue, enqueue_many
from app.modules.ingestion.models import IngestionBatch
from app.modules.knowledge.contract_list_queries import trim
from app.modules.margin.models import Cost
from app.modules.margin.query import get_policy
from app.modules.ontology.catalog import active_mapping_record
from app.modules.ontology.mapping_sources import CatalogView, open_warehouse
from app.modules.system.audit import audit
from otc_domain_pack.mapping_schemas import Binding, Draft

FIELDS = {
    "contracts": ("contract_no",),
    "sales_orders": ("sales_order_no", "contract_no"),
    "invoices": ("invoice_no", "sales_order_no"),
    "payments": ("payment_no", "invoice_no"),
}


def projected(catalog: CatalogView, bindings: list[Binding], code: str) -> CTE | None:
    branches = []
    for binding in bindings:
        if binding.object != code:
            continue
        fields = FIELDS[code]
        if not binding.fields.keys() >= set(fields):
            continue
        physical = tuple(binding.fields[key] for key in fields)
        names = tuple(dict.fromkeys(field for field in physical if field != "raw_doc_no"))
        raw = catalog.quality_projection(binding.source, names)
        if raw is not None:
            branches.append(select(raw.c.ingest_batch_id.label("batch"), *(
                trim(raw.c[RawWorkspace.quality_field(column)], catalog.postgres, matching=True).label(key)
                for key, column in zip(fields, physical, strict=True)
            )))
    return union_all(*branches).cte() if branches else None


def changed_keys(catalog: CatalogView, bindings: list[Binding], batch: int, changed: set[str]) -> CTE | None:
    """按生效映射反查来源。重号会让既有记录失去唯一性，需同时刷新它原来对应的订单。"""
    branches: list[Any] = []
    if changed & {"contracts", "sales_orders"}:
        orders = projected(catalog, bindings, "sales_orders")
        if orders is not None:
            if "sales_orders" in changed:
                branches.append(select(orders.c.sales_order_no).where(orders.c.batch == batch))
            if "contracts" in changed and (contracts := projected(catalog, bindings, "contracts")) is not None:
                numbers = select(contracts.c.contract_no).where(contracts.c.batch == batch, contracts.c.contract_no != "")
                branches.append(select(orders.c.sales_order_no).where(orders.c.contract_no.in_(numbers)))
    if changed & {"invoices", "payments"}:
        invoices = projected(catalog, bindings, "invoices")
        if invoices is not None:
            if "invoices" in changed:
                numbers = select(invoices.c.invoice_no).where(invoices.c.batch == batch, invoices.c.invoice_no != "")
                branches.append(select(invoices.c.sales_order_no).where(invoices.c.invoice_no.in_(numbers)))
            if "payments" in changed and (payments := projected(catalog, bindings, "payments")) is not None:
                receipts = select(payments.c.payment_no).where(payments.c.batch == batch, payments.c.payment_no != "")
                paid = select(payments.c.invoice_no).where(payments.c.payment_no.in_(receipts), payments.c.invoice_no != "")
                branches.append(select(invoices.c.sales_order_no).where(invoices.c.invoice_no.in_(paid)))
    return union_all(*branches).cte() if branches else None


def batch_completed(db: Session, batch: IngestionBatch) -> None:
    workspace = batch.workspace_id
    if not batch.row_count or not (record := active_mapping_record(db, workspace)):
        return
    draft = Draft.model_validate(record.public_draft)
    bindings = [binding for binding in draft.bindings if (
        binding.object in FIELDS and binding.kind in {"main", "bridge"}
        and (binding.declared_path is None or binding.declared_path in draft.enabled_paths)
    )]
    changed = {binding.object for binding in bindings
               if binding.source.table_name.casefold() == batch.target_table.casefold()
               and binding.source.batch_id in (None, batch.id)}
    if not changed or not db.scalar(select(Cost.order_no).where(Cost.workspace_id == workspace).limit(1)):
        return
    db.flush()
    with open_warehouse(db, workspace, source_tables={item.source.table_name for item in bindings}) as catalog:
        keys = changed_keys(catalog, bindings, batch.id, changed)
        if keys is None or db.scalar(select(keys.c.sales_order_no).where(keys.c.sales_order_no != "").limit(1)) is None:
            audit(db, None, workspace, "margin.recheck_denied", batch.id, after={"reason": "missing_order_key"})
            return
        # 无成本记录的原单不会触发低毛利提案。关联到有依据的原单后再向队列投递。
        orders = select(Cost.order_no).where(
            Cost.workspace_id == workspace, Cost.order_no.in_(select(keys.c.sales_order_no)),
        ).order_by(Cost.order_no)
        enqueue_many(db, workspace, "margin_recheck", ({"order_no": number} for number in db.scalars(orders)))


def assignees_changed(db: Session, users: set[int]) -> None:
    pending = select(Cost.workspace_id, Cost.order_no).where(
        Cost.assignee_id.in_(users), Cost.evaluated_fact.is_not(None), Cost.follow_up == "pending",
    ).order_by(Cost.workspace_id, Cost.order_no)
    for workspace, orders in groupby(db.execute(pending), key=lambda row: row.workspace_id):
        enqueue_many(db, workspace, "margin_recheck", ({"order_no": row.order_no} for row in orders))


def mapping_replaced(db: Session, workspace: int) -> None:
    # 仅整套映射替换才需要按策略任务分批遍历。首装和单笔事件均不走此分支。
    if db.scalar(select(Cost.order_no).where(Cost.workspace_id == workspace).limit(1)):
        enqueue(db, workspace, "margin_policy_recheck", {"policy_version": get_policy(db, workspace).version})


def install_source_events(factory: sessionmaker[Session]) -> None:
    factory.configure(info={
        **(factory.kw.get("info") or {}),
        "batch_completed": batch_completed,
        "assignees_changed": assignees_changed,
        "mapping_replaced": mapping_replaced,
    })
