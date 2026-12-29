"""华兴故事线 6 建立可追溯的重点订单承诺。"""

from collections.abc import Mapping
from datetime import date, timedelta

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, background_web_context
from app.modules.otc.commitments import new_commitment, progress
from app.modules.otc.facts import open_facts
from app.modules.otc.schemas import (
    CommitmentInput,
    ContactInput,
    PayerInput,
    SegmentInput,
    SegmentProgress,
)
from app.modules.system.models import User


def stage(
    db: Session, context: PermissionContext, today: date,
    users: Mapping[str, User], batches: Mapping[str, int],
) -> None:
    sales = users["sales-clerk"]
    scoped = background_web_context(db, context.selected_workspace(), sales.id)
    with open_facts(db, scoped, orders=True) as source:
        if source is None:
            raise ValueError("华兴缺少可复核的业务原单")
        (found,) = source.contract_choices("HX-HT002", 2)
        contract, order = source.require_delivery(found.record.id, "SO-002")
        lead = today - timedelta(days=8)
        if contract.record.source_batch_id != batches["hx_contracts"] or order.source_batch_id != batches["hx_sales_orders"]:
            raise ValueError("华兴重点承诺未能核对来源")
    row = new_commitment(db, scoped.selected_workspace(), CommitmentInput(
        contract_id=contract.record.id, sales_order_no=order.number, priority=True,
        customer_promised_receipt_date=lead,
        payer=PayerInput(name="华兴样例客户乙", relationship="signing_customer"),
        contact=ContactInput(name="华兴样例客户乙采购经办人", effective_from=lead),
        segments=[SegmentInput(segment_no="01", planned_quantity=90)],
    ), contract, order, sales)
    progress(db, row, sales, "01", SegmentProgress(
        shipped_quantity=90, signed_quantity=0, evidence_reference="华兴发货单 HX-SH002，签收日期待核",
    ))
