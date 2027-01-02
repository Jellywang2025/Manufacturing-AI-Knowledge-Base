"""订单毛利行业包，复用 OTC 客户、合同及销售订单。"""

from ontology_core.metrics import MetricCandidate, MetricSpec
from ontology_core.objects import Attribute, ObjectDefinition, Relation
from ontology_core.registry import Capability, DomainPack
from ontology_core.schema import FieldTemplate, ObjectTemplate, Template

COST_CODE = "order_margin_cost"
COST = ObjectDefinition(
    name="订单毛利成本依据",
    fields=(
        Attribute(code="sales_order_no", name="销售订单号", required=True),
        Attribute(code="cost", name="生产成本", kind="number"),
        Attribute(code="expedite", name="加急费", kind="number"),
        Attribute(code="freight", name="运费", kind="number"),
        Attribute(code="discount", name="折让", kind="number"),
        Attribute(code="region", name="区域"),
        Attribute(code="period", name="归属月份", kind="date"),
        Attribute(code="basis_note", name="核对依据", required=True),
    ),
    relations=(Relation(code="order", name="原销售订单", target="sales_orders"),),
    capabilities=(Capability.RulableMetric, Capability.Supplementable, Capability.EvidenceLinkable),
    form_fields=("sales_order_no", "cost", "expedite", "freight", "discount", "region", "period", "basis_note"),
)
MARGIN_PACK = DomainPack(
    "margin", "1",
    Template(paths=[], objects=[ObjectTemplate(
        code=COST_CODE, name=COST.name,
        fields=[FieldTemplate(code=field.code, name=field.name) for field in COST.fields],
    )]),
    {COST_CODE: COST.capabilities},
)
MARGIN_COST_METRIC = MetricSpec(
    code="margin_verified_cost", version=1, label="已核生产成本", object_code=COST_CODE, unit="元",
    tax_basis="tax_exclusive", candidates=(
        MetricCandidate(code="verified_cost", label="已核生产成本", expression="sum(cost,period)"),
        MetricCandidate(code="expedite_cost", label="已核加急费", expression="sum(expedite,period)"),
    ), deduplicate_by=("sales_order_no",), evidence_fields=("basis_note",), dimensions=("region",),
)

REVENUE_LABELS = {"contract": "签约收入", "invoice": "开票收入", "received": "实收收入"}
COMPONENTS = {
    "revenue": "收入", "cost": "生产成本", "expedite": "加急费",
    "freight": "运费（单列）", "discount": "折让", "pending_revenue": "待补订单收入",
    "margin_change": "较上月毛利变动", "margin_rate_change": "较上月毛利率变动",
    "expedite_change": "较上月分摊加急费变动",
}
MISSING_REASONS = {
    "cost": "缺生产成本依据",
    "revenue": "缺选定收入口径的有效台账",
    "red": "退货红字尚未对齐",
}
DEFAULT_REDLINE = "0.10"
