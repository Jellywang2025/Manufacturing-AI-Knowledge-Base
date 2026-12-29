import json
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal, cast

from fastapi import APIRouter, HTTPException, Request
from pydantic import AwareDatetime, JsonValue, TypeAdapter
from sqlalchemy.orm import Session

from app.core.policy import require_fresh_web_authority
from app.decision_ports import Risk, RiskFacts, RuleAssetsPort, RuleResult
from app.infra.db import Database
from app.modules.im.organization import Admin, history
from app.modules.im.proofs import digest
from app.modules.system.schemas import Input

router = APIRouter(prefix="/im", tags=["办公平台评测"])
DATA = Path(__file__).resolve().parents[3] / "evals" / "im_hitl"


class ReplayInput(Input):
    mode: Literal["replay", "shadow"]


class Observation(Input):
    at: AwareDatetime
    metrics: dict[str, str | bool]


class Case(Input):
    key: str
    risk: Risk
    first: Observation
    follow_up: Observation | None = None
    submissions: int = 1
    old_card: bool = False


class Expert(Input):
    key: str
    group: str
    direction: Literal["review", "hold"]
    note: str


def _risk_facts(workspace: int, case: Case, observed: Observation) -> RiskFacts:
    fields: dict[str, Decimal | bool | str] = {}
    for key, value in observed.metrics.items():
        fields[key] = Decimal(value) if isinstance(value, str) else value
    return RiskFacts(
        workspace, case.risk, case.key, digest(json.dumps(observed.metrics, sort_keys=True)), fields
    )


def _evaluate(
    db: Session,
    workspace: int,
    rules: RuleAssetsPort,
    mode: Literal["replay", "shadow"],
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], dict[str, JsonValue]]:
    from app.modules.harness.replay import assess, submission_problem
    from app.modules.harness.service import rule_stamp

    observation_bytes = (DATA / "facts.json").read_bytes()
    cases = TypeAdapter(list[Case]).validate_json(observation_bytes)
    if mode == "shadow":
        # 影子按输入抵达顺序旁路消费快照，计算完成后与回放使用相同的专家计分口径。
        cases.sort(key=lambda case: case.first.at)
    results: dict[str, JsonValue] = {}
    duplicate_executions = stale_executions = 0
    for case in cases:
        first = _risk_facts(workspace, case, case.first)
        first_rule = rules.evaluate(db, first, now=case.first.at)
        action = assess(first, first_rule)
        submit_rule = None
        status, allowed, blocked = "pending", 0, Counter[str]()
        if action is not None:
            later = case.follow_up or case.first
            live = _risk_facts(workspace, case, later)
            submit_rule = rules.evaluate(db, live, now=later.at)
            still_eligible = assess(live, submit_rule) is not None
            current_rule = rule_stamp(first_rule) == rule_stamp(submit_rule)
            for _attempt in range(case.submissions):
                problem = submission_problem(
                    status=status,
                    version=2 if case.old_card else 1,
                    requested_version=1,
                    fact_version=first.fact_version,
                    requested_fact_version=first.fact_version,
                    live_fact_version=live.fact_version
                    if still_eligible and current_rule
                    else None,
                )
                if problem is not None:
                    blocked[problem] += 1
                    continue
                duplicate_executions += int(allowed > 0)
                stale_executions += int(
                    case.old_card
                    or not still_eligible
                    or not current_rule
                    or live.fact_version != first.fact_version
                )
                allowed += 1
                status = "approved"
        results[case.key] = {
            "direction": "review" if action is not None else "hold",
            "simulation_accepted": allowed,
            "blocked": dict(blocked),
            "first_rule": _rule_evidence(first_rule),
            "submit_rule": _rule_evidence(submit_rule) if submit_rule is not None else None,
        }

    # 专家文件只在全部判断、去重与新鲜度模拟完成后读入。
    expert_bytes = (DATA / "expert.json").read_bytes()
    expert = TypeAdapter(list[Expert]).validate_json(expert_bytes)
    if (
        len(results) != len(cases)
        or len(expert) != len(results)
        or {row.key for row in expert} != set(results)
    ):
        raise ValueError("评测单据和专家对照键不一致")
    groups: dict[str, Counter[str]] = {}
    false_triggers = correct = 0
    for row in expert:
        result = cast(dict[str, JsonValue], results[row.key])
        agreement = result["direction"] == row.direction
        totals = groups.setdefault(row.group, Counter())
        totals["total"] += 1
        totals["agreed"] += int(agreement)
        correct += int(agreement)
        false_triggers += int(result["direction"] == "review" and row.direction == "hold")
        result.update(expert_direction=row.direction, group=row.group, note=row.note)
    summary: dict[str, JsonValue] = {
        "total": len(expert),
        "false_triggers": false_triggers,
        "duplicate_executions": duplicate_executions,
        "stale_executions": stale_executions,
        "agreement_rate": correct / len(expert),
        "groups": {name: dict(counts) for name, counts in groups.items()},
    }
    return (
        summary,
        results,
        {
            "observations_sha256": sha256(observation_bytes).hexdigest(),
            "expert_sha256": sha256(expert_bytes).hexdigest(),
        },
    )


def _rule_evidence(rule: RuleResult) -> dict[str, JsonValue]:
    return {
        "source": rule.source,
        "asset_id": rule.asset_id,
        "version": rule.version,
        "level": rule.level,
        "trigger": rule.trigger,
    }


@router.post("/replay")
def replay(form: ReplayInput, admin: Admin, db: Database, request: Request) -> dict[str, JsonValue]:
    workspace = admin.selected_workspace()
    rules = getattr(request.app.state, "rule_assets", None)
    if rules is None:
        raise HTTPException(503, "规则评估服务暂不可用")
    try:
        summary, detail, dataset = _evaluate(db, workspace, cast(RuleAssetsPort, rules), form.mode)
    except (ImportError, OSError, ValueError):
        raise HTTPException(503, "历史评测材料或判定服务暂不可用") from None
    db.rollback()
    title = "历史回放" if form.mode == "replay" else "影子评测"
    status = (
        "passed"
        if (
            cast(int, summary["total"]) >= 30
            and cast(float, summary["agreement_rate"]) >= 0.90
            and not any(
                summary[key]
                for key in ("false_triggers", "duplicate_executions", "stale_executions")
            )
        )
        else "failed"
    )
    require_fresh_web_authority(db, admin)
    report = history(
        db,
        workspace,
        admin.user_id,
        "replay",
        title,
        status,
        {
            "mode": form.mode,
            "summary": summary,
            "cases": detail,
            "dataset": dataset,
        },
    )
    db.flush()
    report_id = report.id
    db.commit()
    return {**summary, "report_id": report_id, "mode": form.mode, "status": status}
