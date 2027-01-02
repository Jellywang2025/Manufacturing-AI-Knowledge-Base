from ontology_core.objects import Relation
from ontology_core.registry import Capability, DomainPack
from ontology_core.schema import FieldTemplate, ObjectTemplate, Template
from otc_domain_pack.mapping_schemas import PathCode

TEMPLATE = Template(
    paths=[
        FieldTemplate(code="direct", name="直接合同"),
        FieldTemplate(code="framework", name="框架合同"),
        FieldTemplate(code="make_to_order", name="按单生产"),
        FieldTemplate(code="merged", name="合并生产"),
    ],
    objects=[
        ObjectTemplate(
            code=code,
            name=name,
            fields=[FieldTemplate(code=key, name=label) for key, label in fields],
            kind="bridge" if kind == "bridge" else "main",
            supports_detail=detail,
        )
        for code, name, fields, kind, detail in (
            (
                "customers",
                "客户",
                [
                    ("customer_no", "客户编号"),
                    ("customer_name", "客户名称"),
                ],
                "main",
                False,
            ),
            (
                "contracts",
                "销售合同",
                [
                    ("contract_no", "合同号"),
                    ("customer_no", "客户编号"),
                    ("contract_type", "合同类型"),
                    ("signed_date", "签订日期"),
                    ("contract_amount", "合同金额"),
                    ("contract_quantity", "合同约定数量"),
                    ("owner_user_id", "负责人账号编号"),
                    ("department_id", "归属部门编号"),
                    ("payment_node", "付款节点"),
                    ("payment_trigger_date", "付款实际触发日期"),
                    ("payment_due_date", "正式付款到期日"),
                    ("receivable_amount", "结算台账金额"),
                    ("prepayment_amount", "约定预付款"),
                ],
                "main",
                False,
            ),
            (
                "opportunities",
                "商机",
                [
                    ("opportunity_no", "商机编号"),
                    ("customer_no", "客户编号"),
                    ("contract_no", "对单合同号"),
                    ("opportunity_status", "商机状态"),
                ],
                "main",
                False,
            ),
            (
                "sales_orders",
                "销售订单",
                [
                    ("sales_order_no", "销售订单号"),
                    ("line_no", "明细行号"),
                    ("contract_no", "合同号"),
                    ("opportunity_no", "商机编号"),
                    ("customer_no", "客户编号"),
                    ("product_code", "产品编码"),
                    ("order_quantity", "订单数量"),
                    ("order_amount", "订单金额"),
                    ("promised_date", "承诺交付日期"),
                    ("owner_user_id", "负责人账号编号"),
                    ("department_id", "归属部门编号"),
                    ("reference_letter_no", "参考函件编号"),
                    ("reference_delivery_date", "函件拟定交期"),
                    ("reference_letter_effective", "参考函件是否生效"),
                    ("consignee_name", "收货单位名称"),
                ],
                "main",
                True,
            ),
            (
                "work_orders",
                "生产工单",
                [
                    ("work_order_no", "工单号"),
                    ("production_mode", "生产方式"),
                    ("sales_order_no", "销售订单号"),
                    ("product_code", "产品编码"),
                    ("completed_quantity", "完工数量"),
                    ("completed_date", "完工日期"),
                ],
                "main",
                True,
            ),
            (
                "production_allocations",
                "合产分配记录",
                [
                    ("allocation_no", "分配记录号"),
                    ("work_order_no", "分配工单号"),
                    ("sales_order_no", "分配订单号"),
                    ("allocated_quantity", "分配数量"),
                ],
                "bridge",
                False,
            ),
            (
                "shipments",
                "发货与签收",
                [
                    ("shipment_no", "发货单号"),
                    ("sales_order_no", "销售订单号"),
                    ("shipped_quantity", "发货数量"),
                    ("shipped_date", "发货日期"),
                    ("customer_signed_at", "客户签收时间"),
                    ("signed_quantity", "签收数量"),
                ],
                "main",
                True,
            ),
            (
                "invoices",
                "开票",
                [
                    ("invoice_no", "发票编号"),
                    ("contract_no", "合同号"),
                    ("sales_order_no", "销售订单号"),
                    ("invoice_date", "开票日期"),
                    ("invoice_amount", "开票金额"),
                ],
                "main",
                True,
            ),
            (
                "payments",
                "回款",
                [
                    ("payment_no", "回款单号"),
                    ("invoice_no", "发票编号"),
                    ("contract_no", "合同号"),
                    ("payment_date", "回款日期"),
                    ("payment_amount", "回款金额"),
                ],
                "main",
                True,
            ),
        )
    ],
)

OTC_PACK = DomainPack(code="otc", version="1", template=TEMPLATE, capabilities={
    "contracts": {Capability.Reconcilable, Capability.RulableMetric, Capability.EvidenceLinkable},
    "sales_orders": {Capability.Reconcilable, Capability.CommitmentTrackable},
    "shipments": {Capability.Reconcilable, Capability.Supplementable, Capability.RulableMetric},
    "payments": {Capability.Reconcilable, Capability.Supplementable, Capability.RulableMetric},
    "invoices": {Capability.EvidenceLinkable},
})
OTC_OBJECT_RELATIONS = {
    "contracts": (Relation(code="party", name="签约客户", target="customers"),),
    "opportunities": (Relation(code="follow_on", name="转签合同", target="contracts"),),
    "sales_orders": (Relation(code="contract", name="执行合同", target="contracts"),),
    "shipments": (Relation(code="order", name="对应销售订单", target="sales_orders"),),
    "invoices": (Relation(code="contract", name="开票合同", target="contracts"),),
    "payments": (Relation(code="invoice", name="对应发票", target="invoices"),),
    "production_allocations": (
        Relation(code="work_order", name="归属工单", target="work_orders"),
        Relation(code="order", name="分配至订单", target="sales_orders"),
    ),
}
CONTRACT_PATHS: set[PathCode] = {"direct", "framework"}
PRODUCTION_PATHS: set[PathCode] = {"make_to_order", "merged"}
PATH_ALIASES: dict[PathCode, tuple[str, ...]] = {"merged": ("合产",)}

OBJECTS = {item.code: item for item in TEMPLATE.objects}
PATH_LABELS = {item.code: item.name for item in TEMPLATE.paths}

# 覆盖率按已启用业务所需字段计算。其余字段配置后仍逐项校验。
BASE_FIELDS = {
    "customers": ("customer_no", "customer_name"),
    "contracts": ("contract_no", "customer_no", "contract_amount"),
    "sales_orders": ("sales_order_no", "contract_no", "product_code", "order_quantity"),
    "work_orders": ("work_order_no", "product_code", "completed_quantity"),
    "shipments": ("shipment_no", "sales_order_no", "shipped_quantity"),
    "invoices": ("invoice_no", "contract_no", "invoice_amount"),
    "payments": ("payment_no", "contract_no", "payment_amount"),
}
