"""履约与代付规则，与 HTTP、数据落仓和宿主持久化解耦。"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True)
class OrderLineReference:
    """为一单多品预留行业标识，当前承诺仍以销售订单为单位。"""

    sales_order_no: str
    line_no: str


def delivery_progress(planned: int, shipped: int, signed: int) -> int:
    if not 0 <= signed <= shipped <= planned:
        raise ValueError("签收量不能超过已发量，已发量不能超过计划量")
    return planned - shipped


def missed_commitment(
    promised_on: date, today: date, incomplete: bool, completed_on: date | None,
) -> bool:
    return (incomplete and today > promised_on) or (
        not incomplete and completed_on is not None and completed_on > promised_on
    )


def allocation_total(received_cents: int, allocations: Sequence[tuple[str, int]]) -> int:
    if not allocations or any(amount <= 0 for _, amount in allocations):
        raise ValueError("请填写正数分摊金额")
    if len({contract for contract, _ in allocations}) != len(allocations):
        raise ValueError("同一认领组不能重复填写同一张合同")
    total = sum(amount for _, amount in allocations)
    if total > received_cents:
        raise ValueError("分摊合计超过实到金额，本次认领未入账")
    return total


def cents(amount: Decimal) -> int:
    value = amount * 100
    if not value.is_finite() or value != value.to_integral_value():
        raise ValueError("金额必须精确到分")
    return int(value)


def amount_text(value: int) -> str:
    return format(Decimal(value).scaleb(-2), ".2f")
