"""业务提案、事务内处置和对话/平台共用授权。"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from os import getenv
from typing import Literal, cast
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException
from pydantic import JsonValue
from sqlalchemy import Select, Text, and_, case, false, or_, select, true, tuple_
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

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
    ProposalKind,
    Risk,
    RuleAssetsPort,
    RuleResult,
    fresh_actor,
)
from app.modules.harness import facts
from app.modules.harness.events import EventBusPort, lock_publication, source_epoch, utc
from app.modules.harness.models import HistoryEntry, Proposal, Publication
from app.modules.harness.replay import assess, eligible, submission_problem
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.otc.access import CLAIM_READ, COMMITMENT_READ
from app.modules.otc.models import Commitment
from app.modules.otc.queries import commitment_visibility
from app.modules.system.audit import audit
from app.modules.system.models import DataScope, Role, RolePermission, User, UserRole
from app.spec07_ports import Recheck, StopKind, StopRef, StopSource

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
PRIMARY_ROLES = {
    "receivable": ("finance-director", "chair"), "commitment": ("chair", "sales-director"),
    "external": ("chair",), "margin": ("finance-director", "chair"), "assistant": ("chair",),
}
STOP_ACCESS: dict[StopKind, tuple[str, ...]] = {
    "external": ("external:approve",), "margin": ("margin:read", "margin:decide"),
    "assistant": ("analytics:overview:read", "exploration:draft"),
}


def sources(db: Session) -> dict[StopKind, StopSource]:
    return db.info.get("stop_sources", {})


def rule_stamp(rule: RuleResult) -> list[JsonValue]:
    return [rule.source, rule.asset_id, rule.version, rule.level]


def card(row: Proposal, context: PermissionContext) -> ProposalCard:
    actions = ["approve", "reject"] if row.risk in STOP_ACCESS else ACTIONS
    return ProposalCard(
        workspace_id=row.workspace_id, proposal_id=row.id, version=row.version,
        risk=cast(ProposalKind, row.risk), object_id=row.object_id, fact_version=row.fact_version,
        assignee_id=row.assignee_id, status=row.status, level=row.level,
        facts=row.facts, impact=row.impact, options=row.options,
        actions=actions if row.is_open and row.assignee_id == context.user_id and context.allows(DECIDE) else [],
    )


def project_card(db: Session, row: Proposal, context: PermissionContext, today: date) -> ProposalCard | None:
    if row.assignee_id == context.user_id:
        return card(row, context)
    if row.escalated_to_id != context.user_id or row.risk in STOP_ACCESS:
        return None
    risk = cast(Risk, row.risk)
    source = facts.read(db, context, risk, today, {row.object_id}).get(row.object_id)
    if source is None and not facts.visible(db, context, risk, row.object_id, today):
        return None
    redacted: dict[str, JsonValue] = {
        "summary": "原单已升级抄送，明细按当前权限查看。",
        "原单": facts.original_link(row.workspace_id, risk, row.object_id),
    }
    return ProposalCard(
        workspace_id=row.workspace_id, proposal_id=row.id, version=row.version,
        risk=risk, object_id=row.object_id,
        fact_version=source.rule_input.fact_version if source is not None else facts.fingerprint(
            [row.workspace_id, row.id, row.version, "escalated"],
        ),
        assignee_id=row.assignee_id, status=row.status, level=row.level,
        facts=source.facts if source is not None else redacted,
        impact=source.impact if source is not None else {}, options=[], actions=[],
    )


def choices(risk: Risk, selected: str) -> list[dict[str, JsonValue]]:
    first = "核对台账与到账凭证，落实回款跟进" if risk == "receivable" else "核对分段签收，落实交付跟进"
    second = "请经办人补齐凭证后重新核算" if risk == "receivable" else "请经办人核对承诺及签收依据后重算"
    return [{"action": selected, "label": first}, {"action": "reject", "label": second}]


def history_payload(row: Proposal) -> dict[str, JsonValue]:
    return {
        "状态": row.status, "版本": row.version, "责任人": row.assignee_id, "风险等级": row.level,
        "事实": row.facts, "影响范围": row.impact,
        "_scope": row.source_scope, "_needs_claim": row.source_needs_claim,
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


def candidates(db: Session, workspace: int, risk: ProposalKind) -> list[tuple[int, tuple[str, ...]]]:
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


def recipient_context(db: Session, workspace: int, user_id: int, risk: ProposalKind) -> PermissionContext | None:
    try:
        current = background_web_context(db, workspace, user_id)
    except HTTPException as error:
        if error.status_code not in (401, 403):
            raise
        return None
    operations = (facts.SOURCE_PERMISSIONS[risk],) if risk in ("receivable", "commitment") else STOP_ACCESS[risk]
    if current.is_fde_admin or not all(current.allows(p) for p in (READ, DECIDE, *operations)):
        return None
    return current


def source_proof(context: PermissionContext):
    constraints = (
        Proposal.workspace_id == Publication.workspace_id,
        Proposal.source_epoch == case((Proposal.risk == "receivable", Publication.cash_epoch),
                                      else_=Publication.delivery_epoch),
        or_(~Proposal.source_needs_claim, current_web_operation_condition(context, CLAIM_READ)),
    )
    if context.data_scope != DataScope.ALL:
        return (*constraints, Proposal.source_scope == facts.scope_stamp(context))
    return constraints


def proposal_scope(
    db: Session, context: PermissionContext, *, decide: bool = False, proposal_id: int | None = None,
) -> Select[tuple[Proposal]]:
    permission = DECIDE if decide else READ
    reportable = Proposal.assignee_id == context.user_id
    if not decide:
        reportable = or_(reportable, Proposal.escalated_to_id == context.user_id)
    base = select(Proposal).where(
        Proposal.workspace_id == context.selected_workspace(), reportable,
        current_web_operation_condition(context, permission), false() if context.is_fde_admin else true(),
    )
    # 单卡先在当前授权下定位类型，只构造该类原单的行域。所有后续查询仍核同一类型和完整权限。
    target = None
    if proposal_id is not None:
        base = base.where(Proposal.id == proposal_id)
        target = db.scalar(base.with_only_columns(Proposal.risk))
        if target is None:
            return base.where(false())
        base = base.where(Proposal.risk == target)
    risks: list[ColumnElement[bool]] = [
        (Proposal.risk == risk) & current_web_operation_condition(context, operation)
        for risk, operation in facts.SOURCE_PERMISSIONS.items()
        if (target is None or target == risk) and context.allows(operation)
    ]
    for kind, source in sources(db).items():
        if target is not None and target != kind:
            continue
        required = (READ, DECIDE, *STOP_ACCESS[kind])
        if all(context.allows(code) for code in required):
            risks.append(and_(
                Proposal.risk == kind, Proposal.assignee_id == context.user_id,
                *(current_web_operation_condition(context, code) for code in required if code != permission),
                source.visible(context, Proposal.object_id.expression, db=db),
            ))
    return base.where(or_(false(), *risks))


def original_scope(db: Session, query: Select[tuple[Proposal]], context: PermissionContext, day: date):
    # 只取有界样本。少量原单沿用精确回读，大批订单在数据库中核对原始批次、行号和行域。
    def sample(risk: Risk) -> list[str]:
        if not context.allows(facts.SOURCE_PERMISSIONS[risk]):
            return []
        return list(db.scalars(query.with_only_columns(Proposal.object_id).where(Proposal.risk == risk).limit(31)))

    keys = sample("receivable")
    cash = facts.contracts(db, context, day, set(keys) if len(keys) <= 30 else None)
    allowed: list[ColumnElement[bool]] = [Proposal.risk.in_(tuple(STOP_ACCESS))]
    if cash:
        allowed.append((Proposal.risk == "receivable") & facts.text_members(db, Proposal.object_id, cash))
    orders = sample("commitment")
    bulk = len(orders) > 30
    identity = tuple_(Proposal.object_id, Proposal.source_label)
    if bulk:
        visible = select(sql_cast(Commitment.id, Text), Commitment.sales_order_no).where(
            *commitment_visibility(db, context, COMMITMENT_READ),
        )
        # 当前映射已重验全部承诺，包含证明尚未失效的订单。历史不必再次联接原单表。
        allowed.append((Proposal.risk == "commitment") & identity.in_(visible).is_(True))
    elif orders:
        delivery = [(str(row.id), row.sales_order_no) for row in facts.commitment_rows(db, context, set(orders))]
        if delivery:
            allowed.append((Proposal.risk == "commitment") & identity.in_(delivery))
    return or_(false(), *allowed), bulk


def scope(
    db: Session, context: PermissionContext, day: date, *, proposal_id: int | None = None,
) -> Select[tuple[Proposal]]:
    query = proposal_scope(db, context, proposal_id=proposal_id)
    own = Proposal.assignee_id == context.user_id
    copied = (Proposal.escalated_to_id == context.user_id) & ~own
    copy_scope, _ = original_scope(db, query.where(copied), context, day)
    direct = and_(own, or_(Proposal.risk.in_(tuple(STOP_ACCESS)), and_(*source_proof(context))))
    allowed = or_(direct, copied & copy_scope)
    return query.outerjoin(Publication, Publication.workspace_id == Proposal.workspace_id).where(allowed)


def history_scope(
    db: Session, context: PermissionContext, day: date, proposal_id: int | None = None,
) -> Select[tuple[Proposal]]:
    # 历史可见性使用当前原单，风险结清、规则变化或卡片关闭后仍然可追溯。
    query = proposal_scope(db, context, proposal_id=proposal_id)
    if proposal_id is None and context.allows(COMMITMENT_READ):
        # 登记后的承诺原单不可换绑。映射发布和落仓变更在同一事务内使来源版本失效。
        # 仅责任人、相同行域、当前来源版本复用收件箱证明，仍在本次查询核对原单。
        epoch = select(Publication.delivery_epoch).where(
            Publication.workspace_id == context.selected_workspace(),
        ).scalar_subquery()
        verified = and_(
            Proposal.risk == "commitment", Proposal.assignee_id == context.user_id,
            Proposal.source_scope == facts.scope_stamp(context),
            Proposal.source_epoch == epoch,
        ).is_(True)
        # 抄送、来源或行域变化时按当前映射重验，不因旧证明失效一律错拒。回款仍走合同权限。
        remaining, bulk = original_scope(db, query.where(~verified), context, day)
        if bulk:
            return query.where(remaining)
        # 新批次尚无统计信息时，PG 会在每个并行进程上反复排序整张承诺表。
        # 将本空间的窄投影保留为独立输入，按唯一的原单键精确匹配。
        orders = select(Commitment.id, Commitment.sales_order_no).where(
            Commitment.workspace_id == context.selected_workspace(),
        ).offset(0).subquery()
        identifier = sql_cast(orders.c.id, Text)
        if db.get_bind().dialect.name == "postgresql":
            identifier = identifier.collate("C")
        query = query.outerjoin(orders, and_(
            identifier == Proposal.object_id,
            Proposal.risk == "commitment",
        ))
        return query.where(case((verified, orders.c.sales_order_no == Proposal.source_label), else_=remaining))
    allowed, _ = original_scope(db, query, context, day)
    return query.where(allowed)


def visible_history(
    db: Session, context: PermissionContext, risk: ProposalKind, values: dict[str, JsonValue] | None,
    *, current_cash_visible: bool, copied: bool,
) -> dict[str, JsonValue] | None:
    if values is None:
        return None
    result = {key: value for key, value in values.items() if key not in {"_scope", "_needs_claim"}}
    proof = values.get("_scope")
    allowed_scope = context.data_scope == DataScope.ALL or proof == facts.scope_stamp(context)
    allowed_receipt = values.get("_needs_claim") is not True or db.scalar(
        select(current_web_operation_condition(context, CLAIM_READ)),
    )
    if (risk == "receivable" and not (current_cash_visible and allowed_scope and allowed_receipt)) or (
        copied and not allowed_scope
    ):
        result.pop("事实", None)
        result.pop("影响范围", None)
    return result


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
        today = self.clock().astimezone(BUSINESS_TZ).date()
        row = db.scalar(scope(db, context, today, proposal_id=proposal_id))
        projected = project_card(db, row, context, today) if row is not None else None
        if projected is None:
            raise HTTPException(404, "未找到可访问的提案")
        return projected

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

    @staticmethod
    def latest_stop(db: Session, workspace: int, kind: StopKind, key: str) -> Proposal | None:
        # 前置条件是持有来源业务键的锁，包含尚未生成第一张卡的情形。
        return db.scalar(select(Proposal).where(
            Proposal.workspace_id == workspace, Proposal.risk == kind, Proposal.object_id == key,
        ).order_by(Proposal.id.desc()).limit(1).with_for_update().execution_options(populate_existing=True))

    def open(
        self, db: Session, workspace_id: int, kind: StopKind, object_id: str, *,
        fact_version: str, recheck: Recheck | None = None,
    ) -> StopRef:
        source = sources(db).get(kind)
        if source is None:
            raise HTTPException(503, "提案来源尚未启用")
        for identifier, _ in candidates(db, workspace_id, kind):
            actor = recipient_context(db, workspace_id, identifier, kind)
            if actor is None:
                continue
            snapshot = source.load(db, actor, object_id, lock=True)
            if snapshot is not None and snapshot.fact_version == fact_version:
                break
        else:
            raise HTTPException(409, "没有能核对此原单当前版本的拍板人")
        row = self.latest_stop(db, workspace_id, kind, object_id)
        if recheck is not None and recheck(db).selected_workspace() != workspace_id:
            raise HTTPException(403, "当前授权空间已变化")
        current = recipient_context(db, workspace_id, identifier, kind)
        if current is None:
            raise HTTPException(409, "拍板人权限已变化，请重新核算")
        live = source.load(db, current, object_id, lock=False)
        if live is None or live.fact_version != fact_version:
            raise HTTPException(409, "原单已变化，请重新核算")
        stamp = facts.scope_stamp(current)
        if (
            row is not None and row.fact_version == fact_version and row.status != "resolved"
            and (not row.is_open or (row.assignee_id == identifier and row.source_scope == stamp))
        ):
            return StopRef(row.id, row.version, row.fact_version, row.status)
        now = self.clock()
        before = None
        if row is None or not row.is_open:
            row = Proposal(
                workspace_id=workspace_id, risk=kind, object_id=object_id,
                prior_proposal_id=row.id if row else None, status="pending", level="high",
                version=1, rule=[], source_epoch=0, source_needs_claim=False,
                created_at=now, reminder_cycle=1,
            )
            db.add(row)
        else:
            before = history_payload(row)
            row.version += 1
        row.source_scope, row.assignee_id, row.updated_at = stamp, identifier, now
        row.fact_version, row.source_label = live.fact_version, live.label
        row.facts, row.impact = dict(live.facts), live.impact
        if kind == "external":
            row.facts["原单"] = "/business/external-actions?" + urlencode({
                "workspace": workspace_id, "externalRun": object_id,
            })
        elif kind == "assistant":
            row.facts["原单"] = "/analysis/overview?" + urlencode({
                "workspace": workspace_id, "sales_order_no": live.facts["order_no"],
            })
        row.options = [
            {"action": "approve", "label": live.suggestion},
            {"action": "reject", "label": "驳回并记录理由"},
        ]
        db.flush()
        # 助手草稿由来源审计和唯一创建事件留痕。未拍板时不写人工决定台账。
        if kind != "assistant" or before is not None:
            record(db, row, now, "created" if before is None else "merged", before)
        self.emit(db, row, "proposal.created" if before is None else "proposal.updated", now, {
            "version": row.version, "recipient_id": identifier,
        })
        return StopRef(row.id, row.version, row.fact_version, row.status)

    def retire(self, db: Session, workspace_id: int, kind: StopKind, object_id: str) -> None:
        row = self.latest_stop(db, workspace_id, kind, object_id)
        if row is not None and row.is_open:
            before = history_payload(row)
            now = self.clock()
            row.version += 1
            row.status, row.closed_at, row.updated_at = "resolved", now, now
            record(db, row, now, "resolved", before)

    def resolve_stop(
        self, db: Session, row: Proposal, current: PermissionContext, command: DecisionCommand,
        channel: Literal["web", "assistant", "im"], source: StopSource,
    ) -> DecisionReceipt:
        if command.action not in ("approve", "reject"):
            raise HTTPException(422, "这张提案只允许批准或驳回")
        if row.assignee_id != current.user_id or not current.allows(READ) or not all(
            current.allows(operation) for operation in STOP_ACCESS[cast(StopKind, row.risk)]
        ):
            raise HTTPException(403, "当前账号不能处置此提案")
        live = source.load(db, current, row.object_id, lock=False)
        if (
            row.status != "pending" or row.version != command.version or row.fact_version != command.fact_version
            or live is None or live.fact_version != row.fact_version
        ):
            raise HTTPException(409, "提案或原单已变化，请重新核对")
        approved = command.action == "approve"
        source.decided(db, current, row.object_id, row.id, approved=approved, fact_version=row.fact_version)
        before = history_payload(row)
        now = self.clock()
        row.status = "approved" if approved else "rejected"
        row.version += 1
        row.closed_at = row.updated_at = now
        event = self.emit(db, row, "proposal.approved" if approved else "proposal.rejected", now, {
            "version": row.version, "recipient_id": row.assignee_id,
        })
        record(db, row, now, command.action, before, current.user_id, {"渠道": channel, "理由": command.reason})
        audit(
            db, current.user_id, row.workspace_id, f"harness.decision.{command.action}", row.id,
            before={"status": before["状态"], "version": before["版本"]},
            after={"status": row.status, "version": row.version, "reason": command.reason},
        )
        return DecisionReceipt(proposal_id=row.id, version=row.version, status=row.status,
                               message="已批准，后续进度请查看原单" if approved else "已驳回", event_id=event)

    def resolve(
        self, db: Session, row: Proposal, current: PermissionContext, command: DecisionCommand,
        channel: Literal["web", "assistant", "im"],
    ) -> DecisionReceipt:
        risk = cast(Risk, row.risk)
        publication = lock_publication(db, row.workspace_id, write=command.action == "exception")
        now = self.clock()
        today = now.astimezone(BUSINESS_TZ).date()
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
        new_owner = None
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
        if target is not None and target_source is not None and new_owner is not None:
            row.assignee_id = target
            row.fact_version, row.facts, row.impact = (
                target_source.rule_input.fact_version, target_source.facts, target_source.impact,
            )
            row.source_epoch = source_epoch(publication, risk)
            row.source_scope = facts.scope_stamp(new_owner)
            row.source_needs_claim = target_source.needs_claim
            row.escalation_id = self.escalation(db, row, now)
            row.escalated_to_id = None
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
            query = proposal_scope(db, context, decide=True, proposal_id=proposal_id)
            identity = db.execute(query.with_only_columns(Proposal.risk, Proposal.object_id)).one_or_none()
            if identity is None:
                raise HTTPException(404, "未找到可访问的提案")
            source = sources(db).get(cast(StopKind, identity.risk))
            if source is not None and source.load(db, context, identity.object_id, lock=True) is None:
                raise HTTPException(409, "提案或原单已变化，请重新核对")
            row = db.scalar(query.where(
                Proposal.risk == identity.risk, Proposal.object_id == identity.object_id,
            ).with_for_update(of=Proposal).execution_options(populate_existing=True))
            if row is None:
                raise HTTPException(404, "未找到可访问的提案")
            current = fresh_actor(db, context, DECIDE, enterprise_only=True)
            if channel == "im":
                if check_binding is None:
                    raise HTTPException(403, "当前互动卡缺少授权绑定")
                check_binding(db, current)
            if source is not None:
                return self.resolve_stop(db, row, current, command, channel, source)
            if not current.allows(facts.SOURCE_PERMISSIONS[cast(Risk, row.risk)]):
                raise HTTPException(403, "当前账号缺少原单操作权限")
            return self.resolve(db, row, current, command, channel)
        except HTTPException as error:
            # IM 原卡与表单在外层回滚后按持久请求键统一记录入口与锁内拒绝。
            if channel != "im" and error.status_code in (401, 403, 409) and context.user_id is not None:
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
        selected: str, actor: PermissionContext, now: datetime, epoch: int,
    ) -> None:
        inputs = source.rule_input
        stamp = rule_stamp(rule)
        authorised = facts.scope_stamp(actor)
        if (
            row is not None and row.fact_version == inputs.fact_version and row.rule == stamp
            and (row.assignee_id == actor.user_id or not row.is_open)
            and row.status not in ("excepted", "resolved")
        ):
            same_proof = (
                row.source_epoch == epoch and row.source_scope == authorised
                and row.source_needs_claim == source.needs_claim
            )
            if not row.is_open and row.assignee_id == actor.user_id:
                row.source_epoch, row.source_scope = epoch, authorised
                row.source_needs_claim = source.needs_claim
            if same_proof or not row.is_open:
                return
        prior = row.id if row is not None else None
        if row is not None and (
            row.status == "excepted" or (row.closed_at is not None and utc(row.closed_at) + self.cooldown <= now)
        ):
            row = None
        if row is None:
            assert actor.user_id is not None
            row = Proposal(
                workspace_id=inputs.workspace_id, risk=inputs.risk, object_id=inputs.object_id,
                source_label=source.label, assignee_id=actor.user_id, version=1,
                fact_version=inputs.fact_version, rule=stamp, status="pending", level=rule.level,
                facts=source.facts, impact=source.impact, options=choices(inputs.risk, selected),
                source_epoch=epoch, source_scope=authorised, source_needs_claim=source.needs_claim,
                prior_proposal_id=prior,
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
            row.escalated_to_id = None
            row.status, row.closed_at, row.remind_at = "pending", None, None
        row.version += 1
        row.updated_at, row.rule, row.level = now, stamp, rule.level
        row.fact_version, row.facts, row.impact = inputs.fact_version, source.facts, source.impact
        row.source_epoch, row.source_scope = epoch, authorised
        row.source_needs_claim = source.needs_claim
        row.options = choices(inputs.risk, selected)
        record(db, row, now, "merged", previous)
        self.emit(db, row, "proposal.updated", now, {"version": row.version, "recipient_id": row.assignee_id})
        if reset and row.status == "pending":
            row.reminder_cycle += 1
            self.reminders(db, row, now)

    def scan(self, db: Session, workspace: int, risk: Risk, keys: set[str] | None) -> None:
        rules = self.rules
        if rules is None or keys == set():
            return
        history = select(Proposal).where(Proposal.workspace_id == workspace, Proposal.risk == risk)
        if keys is not None:
            history = history.where(facts.text_members(db, Proposal.object_id, keys))
        newer = Proposal.__table__.alias("newer")
        rows = db.scalars(history.where(
            ~select(newer.c.id).where(
                newer.c.workspace_id == Proposal.workspace_id, newer.c.risk == Proposal.risk,
                newer.c.object_id == Proposal.object_id, newer.c.id > Proposal.id,
            ).exists(),
        ).order_by(Proposal.id).with_for_update().execution_options(populate_existing=True))
        latest = {row.object_id: row for row in rows}
        publication = lock_publication(db, workspace)
        now = self.clock()
        today = now.astimezone(BUSINESS_TZ).date()
        epoch = source_epoch(publication, risk)
        snapshots: dict[str, list[tuple[facts.Snapshot, PermissionContext]]] = defaultdict(list)
        for identifier, _ in candidates(db, workspace, risk):
            actor = recipient_context(db, workspace, identifier, risk)
            if actor is None:
                continue
            for key, source in facts.read(db, actor, risk, today, keys).items():
                snapshots[key].append((source, actor))
        for key in sorted(latest.keys() | snapshots.keys()):
            row = latest.get(key)
            available = snapshots.get(key, [])
            chosen = next(
                (item for item in available if row is not None and item[1].user_id == row.assignee_id),
                available[0] if available else None,
            )
            if chosen is not None and eligible(chosen[0].rule_input):
                source, actor = chosen
                rule = rules.evaluate(db, source.rule_input, now=now)
                selected = assess(source.rule_input, rule)
                if selected is not None:
                    self.apply_snapshot(db, row, source, rule, selected, actor, now, epoch)
                    continue
            if row is not None and row.is_open:
                previous = history_payload(row)
                if chosen is not None and chosen[1].user_id == row.assignee_id:
                    verified, actor = chosen
                    row.source_epoch, row.source_scope = epoch, facts.scope_stamp(actor)
                    row.source_needs_claim = verified.needs_claim
                    row.facts, row.impact = verified.facts, verified.impact
                    row.fact_version = verified.rule_input.fact_version
                row.status, row.closed_at, row.updated_at, row.remind_at = "resolved", now, now, None
                row.version += 1
                record(db, row, now, "resolved", previous)
