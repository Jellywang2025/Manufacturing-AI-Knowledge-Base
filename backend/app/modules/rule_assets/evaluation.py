from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, aliased

from app.decision_ports import RiskFacts, RuleResult
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.rule_assets.models import Asset, AssetEvent, AssetVersion, OrderException
from app.modules.rule_assets.rules import DEFAULTS, matches
from app.modules.rule_assets.schemas import RuleContent
from app.modules.system.models import as_utc


def winning_rule(db: Session, facts: RiskFacts, now: datetime) -> tuple[RuleResult, RuleContent | None]:
    # 回放只使用观察时已生效的版本，未来的激活或停用动作不参与判断。
    previous = aliased(AssetEvent)
    effective = (
        select(previous.id).where(
            previous.asset_id == Asset.id, previous.action.in_(("activate", "disable")),
            previous.created_at <= now,
        )
        .order_by(previous.created_at.desc(), previous.id.desc()).limit(1).correlate(Asset).scalar_subquery()
    )
    candidates = db.execute(
        select(Asset.id, Asset.source, AssetVersion.version, AssetVersion.content)
        .select_from(Asset)
        .join(AssetEvent, AssetEvent.id == effective)
        .join(AssetVersion, (AssetVersion.asset_id == Asset.id) & (AssetVersion.version == AssetEvent.version))
        .where(
            Asset.workspace_id == facts.workspace_id, Asset.kind == "rule", Asset.object_type == facts.risk,
            AssetEvent.action == "activate",
        )
        .order_by(Asset.source, AssetEvent.created_at.desc(), Asset.id.desc())
        .execution_options(yield_per=50),
    )
    try:
        for identifier, source, version, payload in candidates:
            content = RuleContent.model_validate(payload)
            if matches(content, facts):
                return RuleResult(
                    "factory" if source == "factory" else "industry",
                    content.action == "trigger", content.level, identifier, version,
                ), content
    finally:
        candidates.close()
    default = DEFAULTS[facts.risk].content()
    if matches(default, facts):
        return RuleResult("industry", True, default.level), default
    return RuleResult("none", False, "normal"), None


def evaluate_with_content(
    db: Session, facts: RiskFacts, *, now: datetime,
) -> tuple[RuleResult, RuleContent | None]:
    now = as_utc(now)
    exception_id = db.scalar(select(OrderException.id).where(
        OrderException.workspace_id == facts.workspace_id,
        OrderException.risk == facts.risk,
        OrderException.object_id == facts.object_id,
        OrderException.created_at <= now,
        OrderException.expires_on >= now.astimezone(BUSINESS_TZ).date(),
        or_(OrderException.revoked_at.is_(None), OrderException.revoked_at > now),
    ).limit(1))
    if exception_id is not None:
        return RuleResult("exception", False, "normal"), None
    return winning_rule(db, facts, now)
