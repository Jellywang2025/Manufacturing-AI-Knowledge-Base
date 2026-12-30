"""华兴演示的追加原单和操作起点，随沙箱外层事务提交。"""

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, background_web_context
from app.modules.otc.claims import import_receipt
from app.modules.otc.commitments import new_commitment
from app.modules.otc.facts import open_facts
from app.modules.otc.schemas import (
    CommitmentInput,
    ContactInput,
    PayerInput,
    ReceiptInput,
    SegmentInput,
)
from app.modules.system.models import User

DELIVERY_CONTRACT = "HX-HT-DELIVERY"
DELIVERY_ORDER = "HX-SO-DELIVERY"
FIRST_CLAIM_CONTRACT = "HX-HT-CASH-A"
SECOND_CLAIM_CONTRACT = "HX-HT-CASH-B"
FIRST_CLAIM_ORDER = "HX-SO-CASH-A"
SECOND_CLAIM_ORDER = "HX-SO-CASH-B"
RECEIPT_NO = "HX-BANK-500000"
PAYER = "华兴样例客户乙关联付款公司"


def additional_otc_rows(
    today: date, users: Mapping[str, User],
) -> dict[str, tuple[tuple[object, ...], ...]]:
    sales, finance = users["sales-clerk"], users["finance-clerk"]
    signed = (today - timedelta(days=15)).isoformat()
    due = (today + timedelta(days=75)).isoformat()
    new_contracts = (
        (DELIVERY_CONTRACT, DELIVERY_ORDER, "HX-C01", "framework", 120_000, 100, sales, 7, "HX-CRM-DELIVERY"),
        (FIRST_CLAIM_CONTRACT, FIRST_CLAIM_ORDER, "HX-C02", "direct", 300_000, 60, finance, 35, None),
        (SECOND_CLAIM_CONTRACT, SECOND_CLAIM_ORDER, "HX-C02", "direct", 200_000, 40, finance, 35, None),
    )
    invoices = tuple(
        (f"HX-INV-AC03-{index}", contract, order, signed, amount)
        for index, (contract, order, _, _, amount, *_) in enumerate(new_contracts, start=1)
    )
    return {
        "hx_contracts": tuple(
            (contract, customer, kind, signed, amount, quantity,
             "签约后90天", signed, due, amount, owner.id, owner.dept_id)
            for contract, _, customer, kind, amount, quantity, owner, *_ in new_contracts
        ),
        "hx_opportunities": (("HX-CRM-DELIVERY", "HX-C01", DELIVERY_CONTRACT, "已签约"),),
        "hx_sales_orders": tuple(
            (order, contract, opportunity, customer, "HX-P01", quantity, amount,
             (today + timedelta(days=days)).isoformat(), owner.id, owner.dept_id, None, None, None,
             "华东重工" if order == FIRST_CLAIM_ORDER else None)
            for contract, order, customer, _, amount, quantity, owner, days, opportunity in new_contracts
        ),
        "hx_invoices": invoices,
        "hx_payments": tuple(
            (f"HX-PAY-AC03-{index}", invoice, contract, signed, 0)
            for index, (invoice, contract, *_) in enumerate(invoices, start=1)
        ),
    }


def stage_otc_sandbox(
    db: Session, context: PermissionContext, today: date,
    users: Mapping[str, User], batches: Mapping[str, int],
) -> None:
    workspace = context.selected_workspace()
    sales, finance = users["sales-clerk"], users["finance-clerk"]
    sales_context = background_web_context(db, workspace, sales.id)
    finance_context = background_web_context(db, workspace, finance.id)
    with open_facts(db, sales_context, orders=True) as facts:
        if facts is None:
            raise ValueError("华兴交付承诺缺少生效映射")
        (found,) = facts.contract_choices(DELIVERY_CONTRACT, 2)
        contract, order = facts.require_delivery(found.record.id, DELIVERY_ORDER)
        if (contract.record.source_batch_id, order.source_batch_id) != (
            batches["hx_contracts"], batches["hx_sales_orders"],
        ):
            raise ValueError("华兴交付承诺未能核对合同与销售订单原单")
    with open_facts(db, finance_context) as facts:
        if facts is None:
            raise ValueError("华兴代付认领缺少生效映射")
        for number, amount in ((FIRST_CLAIM_CONTRACT, 300_000), (SECOND_CLAIM_CONTRACT, 200_000)):
            (found,) = facts.contract_choices(number, 2)
            if found.amount != amount or found.record.source_batch_id != batches["hx_contracts"]:
                raise ValueError("华兴代付认领未能核对目标合同金额和来源")
    form = CommitmentInput(
        contract_id=contract.record.id, sales_order_no=DELIVERY_ORDER,
        supplier_confirmed_date=today - timedelta(days=7),
        factory_expected_completion_date=today - timedelta(days=1),
        logistics_in_transit_date=None,
        customer_promised_receipt_date=today + timedelta(days=7),
        contact=ContactInput(name="华兴样例客户甲采购经办人", effective_from=today - timedelta(days=15)),
        payer=PayerInput(name="华兴样例客户甲", relationship="signing_customer"),
        segments=[
            SegmentInput(segment_no="01", planned_quantity=60),
            SegmentInput(segment_no="02", planned_quantity=40),
        ],
    )
    new_commitment(db, workspace, form, contract, order, sales)
    import_receipt(db, finance_context, ReceiptInput(
        bank_transaction_no=RECEIPT_NO, received_on=today - timedelta(days=1),
        received_amount=Decimal("500000.00"), payer_name=PAYER,
        payer_relationship="affiliated_company", evidence_reference=f"华兴银行电子回单 {RECEIPT_NO}",
    ), finance)
