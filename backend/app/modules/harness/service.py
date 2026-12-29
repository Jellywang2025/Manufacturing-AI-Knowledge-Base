"""业务提案、事务内处置和对话/平台共用授权。"""

from collections import defaultdict
from datetime import datetime, timedelta
from os import getenv
from typing import Literal, cast

from fastapi import FastAPI, HTTPException
from pydantic import JsonValue
from sqlalchemy import Select, exists, false, or_, select, true
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    background_web_context,
    current_web_operation_condition,
)
from app.decision_ports import (
    BindingCheck,
    DecisionCommand,
    DecisionReceipt,
    ProposalCard,
    Risk,
    RuleAssetsPort,
    RuleResult,
    fresh_actor,
)
from app.infra.worker_queue import utc_now
from app.modules.harness import facts
from app.modules.harness.events import EventBusPort, lock_publication, utc
from app.modules.harness.models import HistoryEntry, Proposal
from app.modules.harness.replay import assess, submission_problem
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.system.audit import audit
from app.modules.system.models import Role, RolePermission, User, UserRole

READ = "harness:read"
DECIDE = "harness:decide"
DENIED = "harness.decision.denied"
DENIALS = "harness_denials"
ACTIONS = ["approve", "reject", "exception", "transfer", "snooze"]
RESULTS = {
    "approve": ("approved", "批准已生效"),
    "reject": ("rejected", "已驳回，待重新核算"),
    "exception": ("excepted", "本单特批已生效"),
    "transfer": ("pending", "已转交"),
    "snooze": ("snoozed", "已设置提醒"),
}
EVENT_TYPES = {
    "approve": "proposal.approved", "reject": "proposal.recalculate",
    "exception": "proposal.exception", "transfer": "proposal.transferred", "snooze": "proposal.snoozed",
}
PRIMARY_ROLES = {"receivable": ("finance-director", "chair"), "commitment": ("chair", "sales-director")}


def rule_stamp(rule: RuleResult) -> list[JsonValue]:
    return [rule.source, rule.asset_id, rule.version, rule.level]


def card(row: Proposal, context: PermissionContext) -> ProposalCard:
    return ProposalCard(
        workspace_id=row.workspace_id, proposal_id=row.id, version=row.version,
        risk=cast(Risk, row.risk), object_id=row.object_id, fact_version=row.fact_version,
        assignee_id=row.assignee_id, status=row.status, level=row.level,
        facts=row.facts, impact=row.impact, options=row.options,
        actions=ACTIONS if row.is_open and row.assignee_id == context.user_id and context.allows(DECIDE) else [],
    )


def choices(risk: Risk, selected: str) -> list[dict[str, JsonValue]]:
    first = "核对台账与到账凭证，落实回款跟进" if risk == "receivable" else "核对分段签收，落实交付跟进"
    second = "请经办人补齐凭证后重新核算" if risk == "receivable" else "请经办人核对承诺及签收依据后重算"
    return [{"action": selected, "label": first}, {"action": "reject", "label": second}]


def history_payload(row: Proposal) -> dict[str, JsonValue]:
    return {
        "状态": row.status, "版本": row.version, "责任人": row.assignee_id, "风险等级": row.level,
        "事实": row.facts, "影响范围": row.impact,
    }


def record(
    db: Session, row: Proposal, now: datetime, action: str,
    before: dict[str, JsonValue] | None = None, actor: int | None = None,
    details: dict[str, JsonValue] | None = None,
) -> None:
    db.add(HistoryEntry(
        proposal_id=row.id, actor_id=actor, at=now, status=row.status, action=action,
        before=before, after={**history_payload(row), **(details or {})},
    ))


def candidates(db: Session, workspace: int, risk: Risk) -> list[tuple[int, tuple[str, ...]]]:
    rows = db.execute(
        select(User.id, Role.code)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .join(RolePermission, RolePermission.role_id == Role.id)
        .where(User.workspace_id == workspace, ~User.is_fde_admin, User.is_active, User.deleted_at.is_(None),
               Role.workspace_id == workspace, Role.is_active, Role.deleted_at.is_(None),
               RolePermission.permission_code == DECIDE)
        .order_by(User.id, Role.code)
    )
    codes: dict[int, list[str]] = defaultdict(list)
    for identifier, code in rows:
        codes[identifier].append(code)
    ranking = PRIMARY_ROLES[risk]
    return sorted(
        [(identifier, tuple(roles)) for identifier, roles in codes.items()],
        key=lambda item: (next((i for i, role in enumerate(ranking) if role in item[1]), len(ranking)), item[0]),
    )


def recipient_context(db: Session, workspace: int, user_id: int, risk: Risk) -> PermissionContext | None:
    try:
        current = background_web_context(db, workspace, user_id)
    except HTTPException as error:
        if error.status_code not in (401, 403):
            raise
        return None
    if current.is_fde_admin or not all(current.allows(p) for p in (READ, DECIDE, facts.SOURCE_PERMISSIONS[risk])):
        return None
    return current


def scope(db: Session, context: PermissionContext, *, decide: bool = False) -> Select[tuple[Proposal]]:
    permission = DECIDE if decide else READ
    reportable = Proposal.assignee_id == context.user_id
    if not decide:
        reportable = or_(reportable, (
            (Proposal.escalation_id == context.user_id)
            & exists().where(
                HistoryEntry.proposal_id == Proposal.id, HistoryEntry.action == "escalated",
                HistoryEntry.after["抄送对象"].as_integer() == context.user_id,
            )
        ))
    risks = [
        (Proposal.risk == risk) & current_web_operation_condition(context, operation)
        for risk, operation in facts.SOURCE_PERMISSIONS.items()
        if context.allows(operation)
    ]
    return select(Proposal).where(
        Proposal.workspace_id == context.selected_workspace(), reportable,
        current_web_operation_condition(context, permission), or_(false(), *risks),
        false() if context.is_fde_admin else true(),
    )


class Decisions:
    def __init__(self, app: FastAPI, bus: EventBusPort):
        self.app = app
        self.bus = bus
        self.reminder_delay = timedelta(hours=int(getenv("HARNESS_REMINDER_HOURS", "24")))
        self.escalation_delay = timedelta(hours=int(getenv("HARNESS_ESCALATION_HOURS", "48")))
        self.cooldown = timedelta(minutes=int(getenv("HARNESS_COOLDOWN_MINUTES", "60")))
        if not timedelta(0) < self.reminder_delay < self.escalation_delay or self.cooldown < timedelta(0):
            raise ValueError("Harness 提醒、升级或冷却间隔无效")

    def clock(self) -> datetime:
        return self.app.state.harness_clock()

    @property
    def rules(self) -> RuleAssetsPort | None:
        return getattr(self.app.state, "rule_assets", None)

    def get(self, db: Session, context: PermissionContext, proposal_id: int) -> ProposalCard:
        row = db.scalar(scope(db, context).where(Proposal.id == proposal_id))
        today = self.clock().astimezone(BUSINESS_TZ).date()
        if row is None or not facts.visible(db, context, cast(Risk, row.risk), row.object_id, today):
            raise HTTPException(404, "未找到可访问的提案")
        return card(row, context)

    def emit(
        self, db: Session, row: Proposal, kind: str, now: datetime,
        payload: dict[str, JsonValue], *, due: datetime | None = None, suffix: str | None = None,
    ) -> str:
        event_id = f"proposal:{row.id}:{suffix or row.version}:{kind}"
        self.bus.emit(db, row.workspace_id, kind, event_id, payload, proposal_id=row.id, now=now, available_at=due)
        return event_id

    def reminders(self, db: Session, row: Proposal, now: datetime) -> None:
        cycle = row.reminder_cycle
        if row.level == "high":
            self.emit(db, row, "proposal.reminder", now, {"cycle": cycle},
                      due=now + self.reminder_delay, suffix=f"cycle-{cycle}")
            self.emit(db, row, "proposal.escalated", now, {"cycle": cycle},
                      due=now + self.escalation_delay, suffix=f"cycle-{cycle}")

    def resolve(
        self, db: Session, row: Proposal, current: PermissionContext, command: DecisionCommand,
        channel: Literal["web", "assistant", "im"], now: datetime,
    ) -> DecisionReceipt:
        risk = cast(Risk, row.risk)
        today = now.astimezone(BUSINESS_TZ).date()
        lock_publication(db, row.workspace_id, write=command.action == "exception")
        if not facts.visible(db, current, risk, row.object_id, today):
            raise HTTPException(404, "未找到可访问的提案")
        submitted = submission_problem(
            status=row.status, version=row.version, fact_version=row.fact_version,
            requested_version=command.version, requested_fact_version=command.fact_version,
            live_fact_version=row.fact_version,
        )
        if submitted == "already_processed":
            raise HTTPException(409, "这张提案已处置")
        if submitted == "stale":
            raise HTTPException(409, "提案已更新，请重新核算后操作")
        source = facts.read(db, current, risk, today, {row.object_id}).get(row.object_id)
        rules = self.rules
        if rules is None:
            raise HTTPException(503, "规则服务暂不可用")
        decision = rules.evaluate(db, source.rule_input, now=now) if source is not None else None
        live = (
            source.rule_input.fact_version if source is not None and decision is not None
            and assess(source.rule_input, decision) is not None and rule_stamp(decision) == row.rule else None
        )
        if submission_problem(
            status=row.status, version=row.version, fact_version=row.fact_version,
            requested_version=command.version, requested_fact_version=command.fact_version,
            live_fact_version=live,
        ) is not None or source is None:
            raise HTTPException(409, "源事实或适用规则已变化，请重新核算")
        if command.expires_on is not None and command.expires_on < today:
            raise HTTPException(422, "特批到期日不能早于当前业务日期")
        if command.remind_at is not None and command.remind_at <= now:
            raise HTTPException(422, "请选择未来的提醒时间")
        target = command.target_user_id
        target_source = None
        if target is not None:
            if target == current.user_id:
                raise HTTPException(422, "请选择其他责任人")
            actor = db.scalar(select(User.id).where(User.id == target).with_for_update(read=True))
            new_owner = recipient_context(db, row.workspace_id, actor, risk) if actor is not None else None
            if new_owner is None or not facts.visible(db, new_owner, risk, row.object_id, today):
                raise HTTPException(404, "未找到可处理此原单的责任人")
            target_source = facts.read(db, new_owner, risk, today, {row.object_id}).get(row.object_id)
            if target_source is None:
                raise HTTPException(409, "拟转交责任人的原单事实尚待核对")
        before = history_payload(row)
        exception_id = None
        if command.expires_on is not None:
            exception_id = rules.grant_exception(
                db, current, source.rule_input, proposal_id=row.id, expires_on=command.expires_on,
                reason=command.reason, propose_rule=command.propose_rule,
            )
        row.status, message = RESULTS[command.action]
        row.version += 1
        row.updated_at = now
        row.closed_at = None if row.is_open else now
        row.remind_at = command.remind_at
        if target is not None and target_source is not None:
            row.assignee_id = target
            row.fact_version, row.facts, row.impact = (
                target_source.rule_input.fact_version, target_source.facts, target_source.impact,
            )
            row.escalation_id = self.escalation(db, row, now)
        payload: dict[str, JsonValue] = {"version": row.version, "recipient_id": row.assignee_id}
        event_id = self.emit(db, row, EVENT_TYPES[command.action], now, payload)
        if row.is_open:
            row.reminder_cycle += 1
            if command.remind_at is not None:
                self.emit(db, row, "proposal.resume", now, {"cycle": row.reminder_cycle}, due=command.remind_at)
            else:
                self.reminders(db, row, now)
        record(db, row, now, command.action, before, current.user_id, {
            "渠道": channel, "理由": command.reason, "特批 ID": exception_id,
            "特批到期日": command.expires_on.isoformat() if command.expires_on else None,
        })
        audit(
            db, current.user_id, row.workspace_id, f"harness.decision.{command.action}", row.id,
            before={"status": before["状态"], "version": before["版本"]},
            after={"status": row.status, "version": row.version, "reason": command.reason},
        )
        return DecisionReceipt(proposal_id=row.id, version=row.version, status=row.status,
                               message=message, event_id=event_id)

    def decide(
        self, db: Session, context: PermissionContext, proposal_id: int, command: DecisionCommand,
        *, channel: Literal["web", "assistant", "im"], check_binding: BindingCheck | None = None,
    ) -> DecisionReceipt:
        workspace = context.selected_workspace()
        try:
            if not context.allows(DECIDE) or context.is_fde_admin:
                raise HTTPException(403, "当前账号没有提案处置权限")
            row = db.scalar(
                scope(db, context, decide=True).where(Proposal.id == proposal_id)
                .with_for_update().execution_options(populate_existing=True)
            )
            if row is None:
                raise HTTPException(404, "未找到可访问的提案")
            current = fresh_actor(db, context, DECIDE, enterprise_only=True)
            if channel == "im":
                if check_binding is None:
                    raise HTTPException(403, "当前互动卡缺少授权绑定")
                check_binding(db, current)
            if not current.allows(facts.SOURCE_PERMISSIONS[cast(Risk, row.risk)]):
                raise HTTPException(403, "当前账号缺少原单操作权限")
            return self.resolve(db, row, current, command, channel, self.clock())
        except HTTPException as error:
            if error.status_code in (401, 403, 409) and context.user_id is not None:
                db.info.setdefault(DENIALS, []).append((context.user_id, workspace, proposal_id))
            raise

    def escalation(self, db: Session, row: Proposal, now: datetime) -> int | None:
        risk = cast(Risk, row.risk)
        today = now.astimezone(BUSINESS_TZ).date()
        for identifier, roles in candidates(db, row.workspace_id, risk):
            if identifier == row.assignee_id or "chair" not in roles:
                continue
            actor = recipient_context(db, row.workspace_id, identifier, risk)
            if actor is not None and facts.visible(db, actor, risk, row.object_id, today):
                return identifier
        return None

    def apply_snapshot(
        self, db: Session, row: Proposal | None, source: facts.Snapshot, rule: RuleResult,
        selected: str, actor: PermissionContext, now: datetime,
    ) -> None:
        inputs = source.rule_input
        stamp = rule_stamp(rule)
        if (
            row is not None and row.fact_version == inputs.fact_version and row.rule == stamp
            and (row.assignee_id == actor.user_id or not row.is_open)
            and row.status not in ("excepted", "resolved")
        ):
            return
        if row is not None and row.closed_at is not None and utc(row.closed_at) + self.cooldown <= now:
            row = None
        if row is None:
            assert actor.user_id is not None
            row = Proposal(
                workspace_id=inputs.workspace_id, risk=inputs.risk, object_id=inputs.object_id,
                source_label=source.label, assignee_id=actor.user_id, version=1,
                fact_version=inputs.fact_version, rule=stamp, status="pending", level=rule.level,
                facts=source.facts, impact=source.impact, options=choices(inputs.risk, selected),
                created_at=now, updated_at=now, reminder_cycle=1,
            )
            db.add(row)
            db.flush()
            row.escalation_id = self.escalation(db, row, now)
            record(db, row, now, "created")
            self.emit(db, row, "proposal.created", now, {"recipient_id": row.assignee_id})
            self.reminders(db, row, now)
            return
        previous = history_payload(row)
        reset = not row.is_open or row.level != rule.level or row.assignee_id != actor.user_id
        if not row.is_open or row.assignee_id != actor.user_id:
            assert actor.user_id is not None
            row.assignee_id = actor.user_id
            row.escalation_id = self.escalation(db, row, now)
            row.status, row.closed_at, row.remind_at = "pending", None, None
        row.version += 1
        row.updated_at, row.rule, row.level = now, stamp, rule.level
        row.fact_version, row.facts, row.impact = inputs.fact_version, source.facts, source.impact
        row.options = choices(inputs.risk, selected)
        record(db, row, now, "merged", previous)
        if reset and row.status == "pending":
            row.reminder_cycle += 1
            self.reminders(db, row, now)

    def scan(self, db: Session, workspace: int, risk: Risk, now: datetime, keys: set[str] | None) -> None:
        rules = self.rules
        if rules is None or keys == set():
            return
        history = select(Proposal).where(Proposal.workspace_id == workspace, Proposal.risk == risk)
        if keys is not None:
            history = history.where(Proposal.object_id.in_(keys))
        newer = Proposal.__table__.alias("newer")
        rows = db.scalars(history.where(
            ~exists().where(newer.c.workspace_id == Proposal.workspace_id, newer.c.risk == Proposal.risk,
                            newer.c.object_id == Proposal.object_id, newer.c.id > Proposal.id),
        ).order_by(Proposal.id).with_for_update().execution_options(populate_existing=True))
        latest = {row.object_id: row for row in rows}
        lock_publication(db, workspace)
        today = now.astimezone(BUSINESS_TZ).date()
        snapshots: dict[str, list[tuple[facts.Snapshot, PermissionContext]]] = defaultdict(list)
        for identifier, _ in candidates(db, workspace, risk):
            actor = recipient_context(db, workspace, identifier, risk)
            if actor is None:
                continue
            for key, source in facts.read(db, actor, risk, today, keys).items():
                snapshots[key].append((source, actor))
        for key in sorted(latest.keys() | snapshots.keys()):
            row = latest.get(key)
            eligible = snapshots.get(key, [])
            chosen = next(
                (item for item in eligible if row is not None and item[1].user_id == row.assignee_id),
                eligible[0] if eligible else None,
            )
            if chosen is not None:
                source, actor = chosen
                rule = rules.evaluate(db, source.rule_input, now=now)
                selected = assess(source.rule_input, rule)
                if selected is not None:
                    self.apply_snapshot(db, row, source, rule, selected, actor, now)
                    continue
            if row is not None and row.is_open:
                previous = history_payload(row)
                row.status, row.closed_at, row.updated_at, row.remind_at = "resolved", now, now, None
                row.version += 1
                record(db, row, now, "resolved", previous)


def now_from_app(app: FastAPI) -> datetime:
    return getattr(app.state, "harness_clock", utc_now)()
