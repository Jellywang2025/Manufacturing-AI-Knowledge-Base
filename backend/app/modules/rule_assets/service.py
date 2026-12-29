from datetime import datetime

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.decision_ports import ActivationCard, ActivationCommand, RiskFacts, RuleResult
from app.modules.rule_assets import queries
from app.modules.rule_assets.evaluation import evaluate_with_content
from app.modules.rule_assets.exceptions import grant_exception
from app.modules.rule_assets.lifecycle import decide_asset


class RuleAssets:
    guides = staticmethod(queries.guides)
    pending = staticmethod(queries.pending)
    grant_exception = staticmethod(grant_exception)

    def evaluate(self, db: Session, facts: RiskFacts, *, now: datetime) -> RuleResult:
        return evaluate_with_content(db, facts, now=now)[0]

    def decide(
        self, db: Session, context: PermissionContext, asset_id: int, command: ActivationCommand,
    ) -> ActivationCard:
        return decide_asset(db, context, asset_id, command)
