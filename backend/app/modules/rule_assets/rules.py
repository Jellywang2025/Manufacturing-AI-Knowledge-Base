from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from operator import eq, ge, gt, le, lt, ne

from app.decision_ports import Risk, RiskFacts
from app.modules.rule_assets.schemas import Condition, Operator, RuleContent

_COMPARE: dict[Operator, Callable[[Decimal, Decimal], bool]] = {
    "eq": eq, "ne": ne, "gt": gt, "gte": ge, "lt": lt, "lte": le,
}


@dataclass(frozen=True)
class IndustryRule:
    title: str
    summary: str
    groups: tuple[tuple[tuple[str, str, str | bool], ...], ...]

    def content(self) -> RuleContent:
        return RuleContent.model_validate({
            "groups": [
                [{"metric": metric, "operator": op, "threshold": value} for metric, op, value in group]
                for group in self.groups
            ],
        })


DEFAULTS: dict[Risk, IndustryRule] = {
    "receivable": IndustryRule(
        "大额临期及逾期回款",
        "未收金额达到 10 万元，且将在 3 天内到期、今日到期或已逾期。",
        ((("amount_due", "gte", "100000"), ("days_overdue", "gte", "-3")),),
    ),
    "commitment": IndustryRule(
        "重点订单延期或承诺失效",
        "重点订单出现延期，或承诺已失效。",
        (
            (("priority", "eq", True), ("days_late", "gt", "0")),
            (("priority", "eq", True), ("promise_invalid", "eq", True)),
        ),
    ),
}


def matches(content: RuleContent, facts: RiskFacts) -> bool:
    def check(condition: Condition) -> bool:
        value = facts.metrics.get(condition.metric)
        threshold = condition.threshold
        if isinstance(threshold, bool):
            return isinstance(value, bool) and ((threshold == value) == (condition.operator == "eq"))
        return isinstance(value, Decimal) and value.is_finite() and _COMPARE[condition.operator](value, threshold)

    return any(all(check(condition) for condition in group) for group in content.groups)
