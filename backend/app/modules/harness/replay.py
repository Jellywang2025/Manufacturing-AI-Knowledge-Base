"""真实运行与只读回放共享风险资格和首选动作。"""

from decimal import Decimal
from typing import Literal

from app.decision_ports import RiskFacts, RuleResult

OPEN = ("pending", "snoozed")


def eligible(facts: RiskFacts) -> bool:
    values = facts.metrics
    if facts.risk == "receivable":
        amount, days = values.get("amount_due"), values.get("days_overdue")
        return (
            isinstance(amount, Decimal) and amount.is_finite() and amount > 0
            and isinstance(days, Decimal) and days.is_finite()
        )
    days = values.get("days_late")
    return (
        values.get("priority") is True and isinstance(days, Decimal) and days.is_finite()
        and isinstance(values.get("promise_invalid"), bool)
        and (days > 0 or values.get("promise_invalid") is True)
    )


def assess(facts: RiskFacts, result: RuleResult) -> str | None:
    return "approve" if eligible(facts) and result.trigger and result.source != "exception" else None


def submission_problem(
    *, status: str, version: int, fact_version: str, requested_version: int,
    requested_fact_version: str, live_fact_version: str | None,
) -> Literal["already_processed", "stale"] | None:
    """用同一处置守卫核对回放中的重复操作、旧卡及更新后的事实。"""
    if status not in OPEN:
        return "already_processed"
    if version != requested_version or not fact_version == requested_fact_version == live_fact_version:
        return "stale"
    return None
