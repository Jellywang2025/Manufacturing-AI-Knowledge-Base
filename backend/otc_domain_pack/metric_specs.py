"""OTC 企业台账的指标声明。"""

from ontology_core.metrics import MetricCandidate, MetricSpec
from otc_domain_pack.delivery import DEFINITIONS, DELIVERY_CODE

DELIVERY = MetricSpec(
    code=DELIVERY_CODE, version=1, label="交付数量", object_code="shipments", unit="件",
    candidates=(
        MetricCandidate(code="shipped_quantity", label=DEFINITIONS["shipped_quantity"],
                        expression="sum(shipped_quantity,shipped_date)"),
        MetricCandidate(code="signed_quantity", label=DEFINITIONS["signed_quantity"],
                        expression="sum(signed_quantity,customer_signed_at)"),
    ),
    deduplicate_by=("shipment_no",), evidence_fields=("raw_doc_no",), dimensions=("sales_order_no",),
)

CONTRACT_VALUE = MetricSpec(
    code="contract_value", version=1, label="签约额", object_code="contracts", unit="元",
    candidates=(
        MetricCandidate(code="signed_amount", label="合同台账签约金额净额", expression="sum(contract_amount,signed_date)"),
        MetricCandidate(code="positive_signed_amount", label="仅正向签约金额", expression="sum_positive(contract_amount,signed_date)"),
    ),
    deduplicate_by=("contract_no",), evidence_fields=("raw_doc_no",), dimensions=("customer_no",),
)

NET_RECEIPTS = MetricSpec(
    code="net_receipts", version=1, label="净回款额", object_code="payments", unit="元",
    candidates=(
        MetricCandidate(code="net_amount", label="实到回款扣除已入账退款", expression="sum(payment_amount,payment_date)"),
        MetricCandidate(code="positive_receipts", label="仅正向回款入账", expression="sum_positive(payment_amount,payment_date)"),
    ),
    deduplicate_by=("payment_no",), evidence_fields=("raw_doc_no",), dimensions=("contract_no",),
)

OTC_METRIC_SPECS = {spec.code: spec for spec in (DELIVERY, CONTRACT_VALUE, NET_RECEIPTS)}
