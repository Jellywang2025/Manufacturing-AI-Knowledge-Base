"""将来源变化映射到毛利原单。所有任务随原始事务提交，执行时由毛利服务重新核权。"""

from itertools import groupby
from typing import Any

from sqlalchemy import literal, or_, select, union_all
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
    "invoices": ("invoice_no", "sales_order_no", "contract_no"),
    "payments": ("payment_no", "invoice_no", "contract_no"),
}


def projected(catalog: CatalogView, bindings: list[Binding], code: str) -> CTE | None:
    branches = []
    for binding in bindings:
        if binding.object != code:
            continue
        fields = FIELDS[code]
        table = catalog.tables.get(binding.source.table_name)
        if table is None:
            continue
        physical = {key: binding.fields[key] for key in fields if binding.fields.get(key) in table.columns}
        names = tuple(dict.fromkeys(field for field in physical.values() if field != "raw_doc_no"))
        raw = catalog.quality_projection(binding.source, names)
        if raw is not None:
            branches.append(select(raw.c.ingest_batch_id.label("batch"), *(
                (trim(raw.c[RawWorkspace.quality_field(physical[key])], catalog.postgres, matching=True)
                 if key in physical else literal("")).label(key) for key in fields
            )))
    return union_all(*branches).cte() if branches else None


def related_rows(rows: CTE, key: str, batch: int) -> CTE:
    # 空号不能相互匹配，但空号的本次分录仍然可能使原单缺据。
    column = rows.c[key]
    numbers = select(column).where(rows.c.batch == batch, column != "")
    return select(rows).where(or_(rows.c.batch == batch, column.in_(numbers))).cte()


def changed_keys(catalog: CatalogView, bindings: list[Binding], batch: int, changed: set[str]) -> CTE | None:
    """按生效映射反查来源。重号会让既有记录失去唯一性，需同时刷新它原来对应的订单。"""
    branches: list[Any] = []
    orders = projected(catalog, bindings, "sales_orders")
    if orders is None:
        return None
    if "sales_orders" in changed:
        branches.append(select(orders.c.sales_order_no).where(orders.c.batch == batch))
    if "contracts" in changed and (contracts := projected(catalog, bindings, "contracts")) is not None:
        numbers = select(contracts.c.contract_no).where(contracts.c.batch == batch, contracts.c.contract_no != "")
        branches.append(select(orders.c.sales_order_no).where(orders.c.contract_no.in_(numbers)))

    def from_invoices(bills: CTE) -> None:
        branches.append(select(bills.c.sales_order_no).where(bills.c.sales_order_no != ""))
        # 指向未落仓单号或未写单号时，按明示合同重评；有原单时不扩到同合同的其他订单。
        known = select(orders.c.sales_order_no).where(orders.c.sales_order_no == bills.c.sales_order_no,
                                                      orders.c.sales_order_no != "").exists()
        unresolved = select(bills.c.contract_no).where(bills.c.contract_no != "", ~known)
        branches.append(select(orders.c.sales_order_no).where(orders.c.contract_no.in_(unresolved)))

    invoices = projected(catalog, bindings, "invoices")
    if "invoices" in changed and invoices is not None:
        from_invoices(related_rows(invoices, "invoice_no", batch))
    if "payments" in changed and (payments := projected(catalog, bindings, "payments")) is not None:
        receipts = related_rows(payments, "payment_no", batch)
        unresolved = select(receipts.c.contract_no).where(receipts.c.contract_no != "")
        if invoices is not None:
            paid = select(receipts.c.invoice_no).where(receipts.c.invoice_no != "")
            bills = select(invoices).where(invoices.c.invoice_no.in_(paid)).cte()
            from_invoices(bills)
            linked = select(bills.c.invoice_no).join(
                orders, orders.c.sales_order_no == bills.c.sales_order_no,
            ).where(bills.c.invoice_no == receipts.c.invoice_no, orders.c.contract_no == receipts.c.contract_no,
                    orders.c.sales_order_no != "", orders.c.contract_no == bills.c.contract_no)
            unresolved = unresolved.where(~linked.exists())
        branches.append(select(orders.c.sales_order_no).where(orders.c.contract_no.in_(unresolved)))
    return union_all(*branches).cte() if branches else None


def batch_completed(db: Session, batch: IngestionBatch) -> None:
    workspace = batch.workspace_id
    if not batch.row_count or not (record := active_mapping_record(db, workspace)):
        return
    draft = Draft.model_validate(record.public_draft)
    bindings = [binding for binding in draft.bindings if (
        binding.object in FIELDS and (
            binding.kind in {"main", "bridge"}
            and (binding.declared_path is None or binding.declared_path in draft.enabled_paths)
            or binding.object in {"invoices", "payments"} and binding.kind == "detail"
        )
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
