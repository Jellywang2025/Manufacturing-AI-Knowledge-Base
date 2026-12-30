"""华兴 OTC 合成业务材料，日期以运行时上海业务日为基准。"""

from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Literal

from app.modules.otc.sandbox import additional_otc_rows
from ontology_core.schema import SourceRef
from otc_domain_pack.mapping_schemas import Binding, Draft, Join
from otc_domain_pack.mapping_templates import OBJECTS


@dataclass(frozen=True)
class Sheet:
    sheet_name: str
    table: str
    columns: tuple[str, ...]
    rows: tuple[tuple[object, ...], ...]


def sheets(
    today: date, *, sales_id: int | None = None, sales_dept: int | None = None,
    finance_id: int | None = None, finance_dept: int | None = None,
) -> tuple[Sheet, ...]:
    def day(offset: int) -> str:
        return (today + timedelta(days=offset)).isoformat()

    contracts = (
        "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
        "contract_quantity", "payment_node", "payment_trigger_date", "payment_due_date",
        "receivable_amount", "owner_user_id", "department_id",
    )
    orders = (
        "sales_order_no", "contract_no", "opportunity_no", "customer_no", "product_code",
        "order_quantity", "order_amount", "promised_date", "owner_user_id", "department_id",
        "reference_letter_no", "reference_delivery_date", "reference_letter_effective", "consignee_name",
    )
    shipments = (
        "shipment_no", "sales_order_no", "shipped_date", "shipped_quantity",
        "customer_signed_at", "signed_quantity",
    )
    data = (
        Sheet("hx_customers", "customers", ("customer_no", "customer_name"), (
            ("HX-C01", "华兴样例客户甲"), ("HX-C02", "华兴样例客户乙"),
        )),
        Sheet("hx_contracts", "contracts", contracts, (
            ("HX-HT001", "HX-C01", "framework", day(-62), 1_200_000, 1000,
             None, day(-45), None, 1_200_000, finance_id, finance_dept),
            ("HX-HT002", "HX-C02", "direct", day(-45), "180000.01", 90,
             "验收后30天", day(-35), day(-5), "180000.01", sales_id, sales_dept),
        )),
        Sheet("hx_opportunities", "opportunities", (
            "opportunity_no", "customer_no", "contract_no", "opportunity_status",
        ), (("HX-CRM01", "HX-C01", "HX-HT001", "已签约"),)),
        Sheet("hx_sales_orders", "sales_orders", orders, (
            ("SO-001", "HX-HT001", "HX-CRM01", "HX-C01", "HX-P01", 1000, 1_200_000,
             day(-9), sales_id, sales_dept, "HX-LF01", day(9), "否", None),
            ("SO-002", "HX-HT002", None, "HX-C02", "HX-P01", 90, "180000.01",
             day(-8), sales_id, sales_dept, None, None, None, None),
        )),
        Sheet("hx_work_orders", "work_orders", (
            "work_order_no", "production_mode", "product_code", "completed_quantity", "completed_date",
        ), (("MO-088", "merged", "HX-P01", 100, day(-14)),)),
        Sheet("hx_production_allocations", "production_allocations", (
            "allocation_no", "work_order_no", "sales_order_no", "allocated_quantity",
        ), (("HX-AL01", "MO-088", "SO-001", 60), ("HX-AL02", "MO-088", "SO-002", 30))),
        Sheet("hx_shipments", "shipments", shipments, (
            ("HX-SH001", "SO-001", day(-6), 1000, day(-4), 850),
        )),
        Sheet("hx_missing_receipt", "shipments", shipments, (
            ("HX-SH002", "SO-002", day(-12), 90, None, 90),
        )),
        Sheet("hx_invoices", "invoices", (
            "invoice_no", "contract_no", "sales_order_no", "invoice_date", "invoice_amount",
        ), (("HX-INV01", "HX-HT001", "SO-001", day(-45), 1_200_000),
            ("HX-INV02", "HX-HT002", "SO-002", day(-35), "180000.01"))),
        Sheet("hx_payments", "payments", (
            "payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount",
        ), (("HX-PAY01", "HX-INV01", "HX-HT001", day(-40), 0),
            ("HX-PAY02", "HX-INV02", "HX-HT002", day(-30), 0))),
    )
    extra = additional_otc_rows(today, sales=(sales_id, sales_dept), finance=(finance_id, finance_dept))
    return tuple(replace(sheet, rows=sheet.rows + extra.get(sheet.sheet_name, ())) for sheet in data)


def mapping(data: tuple[Sheet, ...]) -> Draft:
    joins: tuple[tuple[str, str, str, str, Literal["framework", "merged"] | None], ...] = (
        ("sales_orders", "contract_no", "contracts", "contract_no", None),
        ("shipments", "sales_order_no", "sales_orders", "sales_order_no", None),
        ("invoices", "sales_order_no", "sales_orders", "sales_order_no", None),
        ("invoices", "contract_no", "contracts", "contract_no", None),
        ("payments", "invoice_no", "invoices", "invoice_no", None),
        ("payments", "contract_no", "contracts", "contract_no", None),
        ("sales_orders", "opportunity_no", "opportunities", "opportunity_no", "framework"),
        ("production_allocations", "work_order_no", "work_orders", "work_order_no", "merged"),
        ("production_allocations", "sales_order_no", "sales_orders", "sales_order_no", "merged"),
    )
    unique = {sheet.table: sheet for sheet in data}
    return Draft(
        enabled_paths=["direct", "framework", "merged"],
        bindings=[
            Binding(
                object=table, source=SourceRef(table_name=f"raw_{table}"),
                kind=OBJECTS[table].kind,
                fields={
                    field.code: field.code for field in OBJECTS[table].fields
                    if field.code in sheet.columns
                },
            )
            for table, sheet in unique.items()
        ],
        joins=[
            Join(
                from_table=f"raw_{child}", from_column=foreign,
                to_table=f"raw_{parent}", to_column=primary, path=path,
            )
            for child, foreign, parent, primary, path in joins
        ],
    )
