import csv
import io
from collections.abc import Sequence

from openpyxl import Workbook

from app.modules.ingestion.schemas import CdeField, CdeItem, CellValue, Role

ROLE_NAMES: dict[Role, str] = {
    "sales": "销售",
    "production": "生产",
    "warehouse": "仓库",
    "finance": "财务",
}
CSV_MIME = "text/csv"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _item(
    role: Role,
    code: str,
    name: str,
    fields: dict[str, str],
    samples: Sequence[Sequence[CellValue]],
    guide: str,
    masking: str,
) -> CdeItem:
    return CdeItem(
        role=role,
        table_code=code,
        table_name=name,
        plain_guide=guide,
        masking_boundary=masking,
        required_fields=[
            CdeField(field_code=key, field_name=label) for key, label in fields.items()
        ],
        sample_rows=[dict(zip(fields, row, strict=True)) for row in samples],
    )


CATALOG = (
    _item(
        "sales",
        "customers",
        "客户台账",
        {"customer_no": "客户编号", "customer_name": "客户简称"},
        [("C-01", "客户甲"), ("C-02", "客户乙"), ("C-03", "客户丙")],
        "从客户台账导出客户编号和简称。每个客户一行。",
        "客户名称改为代号，客户编号与合同、订单中所用的编号保持一致。",
    ),
    _item(
        "sales",
        "contracts",
        "销售合同",
        {
            "contract_no": "合同号",
            "customer_no": "客户编号",
            "contract_type": "合同类型",
            "signed_date": "签订日期",
            "contract_amount": "合同金额",
        },
        [
            ("HT-001", "C-01", "framework", "2026-05-01", 18000),
            ("HT-002", "C-02", "direct", "2026-05-02", 5600),
            ("HT-003", "C-03", "direct", "2026-05-09", 2700),
        ],
        "从合同台账取框架和直接合同。每份合同一行，框架合同后续各批在销售订单表记录。",
        "用一致编号替换真实合同号和客户编号。金额需要脱敏时，各表采用同一口径。",
    ),
    _item(
        "sales",
        "opportunities",
        "CRM 商机",
        {
            "opportunity_no": "商机号",
            "customer_no": "客户编号",
            "contract_no": "合同号",
            "opportunity_status": "商机状态",
        },
        [
            ("CRM-01", "C-01", "HT-001", "已转项目"),
            ("CRM-02", "C-02", "HT-002", "已转项目"),
            ("CRM-03", "C-03", None, "跟进中"),
        ],
        "从 CRM 导出商机编号和当前状态，已签合同的商机带上销售台账里可对照的合同号。",
        "按相同转换规则处理商机号、合同号、客户编号。去掉联系人、电话和沟通详情。",
    ),
    _item(
        "sales",
        "sales_orders",
        "销售订单",
        {
            "sales_order_no": "销售订单号",
            "contract_no": "合同号",
            "opportunity_no": "商机号",
            "customer_no": "客户编号",
            "product_code": "产品编号",
            "order_quantity": "订单数量",
            "order_amount": "订单金额",
            "promised_date": "承诺交期",
        },
        [
            ("0007", "HT-001", "CRM-01", "C-01", "P-01", 100, 6000, "2026-05-12"),
            ("0012", "HT-001", "CRM-01", "C-01", "P-01", 80, 4800, "2026-05-18"),
            ("0020", "HT-002", "CRM-02", "C-02", "P-02", 70, 5600, "2026-05-14"),
        ],
        "从下单系统按实际批次导出，每批留独立订单号，共用原商机号和合同号。",
        "订单、合同和产品编号按同一规则替换，保留单号前导零，去掉备注里的客户信息。",
    ),
    _item(
        "production",
        "work_orders",
        "生产工单",
        {
            "work_order_no": "生产工单号",
            "production_mode": "生产方式",
            "sales_order_no": "销售订单号",
            "product_code": "产品编号",
            "completed_quantity": "实际完工量",
            "completed_date": "完工日期",
        },
        [
            ("WO-01", "make_to_order", "0020", "P-02", 70, "2026-05-11"),
            ("WO-02", "merged", None, "P-01", 180, "2026-05-10"),
            ("WO-03", "merged", None, "P-01", 20, "2026-05-16"),
        ],
        "从生产台账取工单实际完工量。按单生产带销售订单号，合产数量到分货表按单登记。",
        "保留工单、订单及产品之间的关联，去掉工艺配方、员工姓名和工时明细。",
    ),
    _item(
        "production",
        "production_allocations",
        "合产分配记录",
        {
            "allocation_no": "分配记录号",
            "work_order_no": "生产工单号",
            "sales_order_no": "销售订单号",
            "allocated_quantity": "分配数量",
        },
        [
            ("AL-01", "WO-02", "0007", 100),
            ("AL-02", "WO-02", "0012", 70),
            ("AL-03", "WO-02", "0012", 10),
        ],
        "从合产分货表取每次实际分给各销售订单的数量，尚未分配的工单留空待核对。",
        "分配记录、工单、订单编号统一替换，保留实际分货数量。",
    ),
    _item(
        "warehouse",
        "shipments",
        "发货与签收",
        {
            "shipment_no": "发货单号",
            "sales_order_no": "销售订单号",
            "shipped_quantity": "发货数量",
            "shipped_date": "发货日期",
            "customer_signed_at": "客户签收日期",
        },
        [
            ("SH-01", "0007", 100, "2026-05-11", "2026-05-12"),
            ("SH-02", "0012", 65, "2026-05-16", None),
            ("SH-03", "0020", 70, "2026-05-13", "2026-05-14"),
        ],
        "从发货台账取实际出库数量与发货日，按已收到的客户回单填签收日，未收到时留空。",
        "去掉收货地址、签收人和电话，统一替换发货单号和销售订单号。",
    ),
    _item(
        "finance",
        "invoices",
        "开票台账",
        {
            "invoice_no": "发票号",
            "contract_no": "合同号",
            "sales_order_no": "销售订单号",
            "invoice_date": "开票日期",
            "invoice_amount": "开票金额",
        },
        [
            ("INV-01", "HT-001", "0007", "2026-05-12", 6000),
            ("INV-02", "HT-002", "0020", "2026-05-14", 5600),
            ("INV-03", "HT-001", "0007", "2026-05-20", -300),
        ],
        "从开票台账取每张票的合同号、订单号、开票日和金额，红字发票保留负数。",
        "替换真实发票号和关联编号，移除税号、购方地址和开户信息。",
    ),
    _item(
        "finance",
        "payments",
        "回款台账",
        {
            "payment_no": "回款单号",
            "invoice_no": "发票号",
            "contract_no": "合同号",
            "payment_date": "回款日期",
            "payment_amount": "回款金额",
        },
        [
            ("PAY-01", "INV-01", "HT-001", "2026-05-15", 3000),
            ("PAY-02", "INV-02", "HT-002", "2026-05-17", 5600),
            ("PAY-03", "INV-01", "HT-001", "2026-05-25", 2700),
        ],
        "从应收核销或收款台账取实际到账款项，分次到款分行记录，带上合同号及已核销的发票号。",
        "去掉收付款账号和银行流水，发票号、合同号与开票台账使用同一映射。",
    ),
)


def cde_list(role: Role | None) -> list[CdeItem]:
    return [item for item in CATALOG if role is None or item.role == role]


def export_rows(role: Role | None) -> list[list[CellValue]]:
    rows: list[list[CellValue]] = [
        [
            "岗位",
            "表编码",
            "业务表",
            "字段编码",
            "必需字段",
            "样例一",
            "样例二",
            "样例三",
            "脱敏边界",
            "取数指引",
        ]
    ]
    for item in cde_list(role):
        for field in item.required_fields:
            rows.append(
                [
                    ROLE_NAMES[item.role],
                    item.table_code,
                    item.table_name,
                    field.field_code,
                    field.field_name,
                    *(sample[field.field_code] for sample in item.sample_rows),
                    item.masking_boundary,
                    item.plain_guide,
                ]
            )
    return rows


def export_csv(role: Role | None) -> bytes:
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(export_rows(role))
    return stream.getvalue().encode("utf-8-sig")


def export_xlsx(role: Role | None) -> bytes:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "OTC 最小取数清单"
    sheet.freeze_panes = "F2"
    for row in export_rows(role):
        sheet.append(row)
    sheet.auto_filter.ref = sheet.dimensions
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()
