from typing import Literal

type Method = Literal["shipped_quantity", "signed_quantity"]
type DeliveryCode = Literal["delivered_quantity"]

DELIVERY_CODE: DeliveryCode = "delivered_quantity"

DEFINITIONS: dict[Method, str] = {
    "shipped_quantity": "按发货算，合计实际出库件数",
    "signed_quantity": "按签收算，合计已核实的客户实收件数",
}

DELIVERY_FIELDS = (
    "shipment_no", "shipped_date", "shipped_quantity", "customer_signed_at", "signed_quantity",
)
