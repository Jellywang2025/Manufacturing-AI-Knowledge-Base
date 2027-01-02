from collections.abc import Mapping
from datetime import date, timedelta

from pydantic import JsonValue
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, background_web_context
from app.modules.margin.models import Cost, RevenueSource, Snapshot
from app.modules.margin.query import anchor, warehouse
from app.modules.margin.schemas import READ
from app.modules.margin.service import original_one, refresh, update_origin
from app.modules.margin.snapshots import book_digest, save_domains
from app.modules.ontology.facade import ontology_queries
from app.modules.system.models import User
from app.spec07_ports import JsonObject, StopPort


def stage(
    db: Session, context: PermissionContext, today: date, users: Mapping[str, User],
    batches: Mapping[str, int],
) -> None:
    workspace = context.selected_workspace()
    finance = background_web_context(db, workspace, users["finance-director"].id)
    mapping = ontology_queries(db, finance).active_mapping()
    if mapping is None:
        raise ValueError("演示台账没有生效映射")
    db.add_all([
        RevenueSource(workspace_id=workspace, mapping_id=mapping.id, basis=basis, table_name=table,
                      amount_field=column, revision=1, actor_id=users["finance-director"].id,
                      reference="华兴合成演示台账金额按不含税元生成")
        for basis, table, column in (
            ("contract", "raw_sales_orders", "order_amount"),
            ("invoice", "raw_invoices", "invoice_amount"),
            ("received", "raw_payments", "payment_amount"),
        )
    ])
    db.flush()
    # 金额以分写入。订单身份、客户及合同沿用已落仓华兴台账。
    data = (
        ("SO-001", "华北", 84_000_000, 1_200_000, 790_017, 1_200_000, True, "华兴生产成本核对单"),
        ("HX-SO-CASH-A", "华东", 24_000_000, 4_800_000, 913_527, 600_000, True, "华东加急加班及折让核对单"),
        ("HX-SO-CASH-B", "华东", None, 0, 13_019, 500_000, True, "折让与运费已核，生产成本待回填"),
        ("SO-002", "华南", 12_600_001, 900_000, 75_000, 900_000, False, "退货单已到，红字行与原票待核平"),
    )
    staged = {}
    contract_keys = {}
    for number, region, cost, expedite, freight, discount, aligned, note in data:
        mapping, original = original_one(db, finance, number, READ)
        if original["batch"] != batches["hx_sales_orders"]:
            raise ValueError("毛利核对单无法关联华兴演示原单")
        row = Cost(workspace_id=workspace, order_no=number, version=1, region=region,
                   cost=cost, expedite=expedite, freight=freight, discount=discount,
                   red_aligned=aligned, evidence=note)
        update_origin(row, mapping, original)
        db.add(row)
        staged[number] = row
        contract_keys[number] = original["contract"]
    urgent = staged["HX-SO-CASH-A"]
    with warehouse(db, finance) as source:
        if source is None:
            raise ValueError("合成封存账缺少已生效行域")
        scope_revision = source.scope_revision
    period = today.replace(day=1)
    for expedite in (4_800_000, 300_000):
        period = (period - timedelta(days=1)).replace(day=1)
        # 两本演示封存账是独立的合成账页，不修改当前 OTC 发票或收款台账。
        book: JsonObject = {
            basis: list[JsonValue]([anchor("margin_snapshot", f"{urgent.order_no}@{period:%Y-%m}/{basis}", "合成封存账分录",
                           value=value, batch=urgent.source_batch, position=index,
                           business_date=period.isoformat(), basis=basis)])
            for index, (basis, value) in enumerate(
                (("contract", "300000.00"), ("invoice", "300000.00"), ("received", "0.00")), start=1
            )
        }
        book["domains"] = [[str(urgent.owner_id or ""), str(urgent.department_id or "")]]
        db.add(Snapshot(
            workspace_id=workspace, order_no=urgent.order_no, period=period, region=urgent.region,
            contract=30_000_000, invoice=30_000_000, received=0, cost=24_000_000, expedite=expedite,
            freight=913_527, discount=600_000, red_aligned=True,
            source_batch=urgent.source_batch, source_position=urgent.source_position,
            evidence=f"华东 {period:%Y-%m} 月末封存成本与加急费用明细",
            contract_key=contract_keys[urgent.order_no], signer_id=users["finance-director"].id,
            witness=book_digest({"book": book, "expedite": expedite}), evidence_rows=book, scope_complete=True,
            scope_revision=scope_revision,
        ))
        db.flush()
        save_domains(db, workspace, urgent.order_no, period, book)
    db.flush()
    stops: StopPort = db.info["spec07_stops"]
    refresh(db, stops, urgent)
