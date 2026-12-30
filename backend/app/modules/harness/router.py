from typing import Literal, cast
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response

from app.core.pagination import Filters, ListPage
from app.core.policy import PermissionContext, WebContext
from app.decision_ports import (
    ActivationCard,
    ActivationCommand,
    DecisionCommand,
    DecisionReceipt,
    ProposalCard,
    ProposalKind,
    fresh_actor,
)
from app.infra.db import Database
from app.modules.harness import facts, followups, inbox, source_events
from app.modules.harness.events import utc
from app.modules.harness.models import HistoryEntry, Proposal
from app.modules.harness.service import (
    DECIDE,
    READ,
    Decisions,
    candidates,
    history_scope,
    recipient_context,
    visible_history,
)
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.system.models import User
from app.modules.system.schemas import Id, Input

router = APIRouter(prefix="/harness", tags=["待我拍板"])


class ScanCommand(Input):
    pass


def service(request: Request) -> Decisions:
    return request.app.state.harness


def require(context: PermissionContext, permission: str) -> None:
    if context.is_fde_admin or not context.allows(permission):
        raise HTTPException(403, "当前账号缺少操作权限")


@router.get("/inbox")
def read_inbox(
    request: Request, response: Response, db: Database, context: WebContext,
    page: ListPage, filters: Filters, kind: inbox.Kind | None = None, risk: ProposalKind | None = None,
    level: Literal["normal", "high"] | None = None,
):
    response.headers["Cache-Control"] = "no-store"
    if not context.is_fde_admin and not any(context.allows(p) for p in (READ, *inbox.LEGACY, *followups.OPERATIONS.values())):
        raise HTTPException(403, "当前账号没有待办查看权限")
    if kind == "proposal":
        require(context, READ)
    return inbox.inbox(db, service(request), context, filters, page, kind, risk, level)


@router.get("/proposals/{proposal_id}")
def get_proposal(
    proposal_id: Id, request: Request, response: Response, db: Database, context: WebContext,
) -> ProposalCard:
    response.headers["Cache-Control"] = "no-store"
    require(context, READ)
    return service(request).get(db, context, proposal_id)


@router.post("/proposals/{proposal_id}/decisions")
def decide(
    proposal_id: Id, command: DecisionCommand, request: Request, db: Database, context: WebContext,
) -> DecisionReceipt:
    return submit(proposal_id, command, request, db, context, "web")


@router.post("/assistant/proposals/{proposal_id}/decisions")
def assistant_decide(
    proposal_id: Id, command: DecisionCommand, request: Request, db: Database, context: WebContext,
) -> DecisionReceipt:
    return submit(proposal_id, command, request, db, context, "assistant")


def submit(
    proposal_id: int, command: DecisionCommand, request: Request, db: Database, context: PermissionContext,
    channel: Literal["web", "assistant"],
) -> DecisionReceipt:
    try:
        receipt = service(request).decide(db, context, proposal_id, command, channel=channel)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    return receipt


@router.get("/proposals/{proposal_id}/recipients")
def recipients(
    proposal_id: Id, request: Request, response: Response, db: Database, context: WebContext,
) -> list[dict[str, str | int]]:
    response.headers["Cache-Control"] = "no-store"
    require(context, DECIDE)
    decisions = service(request)
    card = decisions.get(db, context, proposal_id)
    if "transfer" not in card.actions or card.risk not in ("receivable", "commitment"):
        raise HTTPException(409, "当前提案不可转交")
    now = decisions.clock().astimezone(BUSINESS_TZ).date()
    eligible = []
    for user_id, _ in candidates(db, card.workspace_id, card.risk):
        if user_id == context.user_id:
            continue
        actor = recipient_context(db, card.workspace_id, user_id, card.risk)
        if actor is not None and facts.visible(db, actor, card.risk, card.object_id, now):
            user = db.get_one(User, user_id)
            eligible.append({"id": user_id, "name": user.display_name or user.username})
    return eligible


@router.get("/proposals/{proposal_id}/history/{entry_id}")
def detail(proposal_id: Id, entry_id: Id, request: Request, response: Response, db: Database, context: WebContext):
    response.headers["Cache-Control"] = "no-store"
    require(context, READ)
    today = service(request).clock().astimezone(BUSINESS_TZ).date()
    checked = history_scope(db, context, today, proposal_id)
    found = db.execute(checked.with_only_columns(
        Proposal.risk, Proposal.object_id, Proposal.assignee_id, HistoryEntry,
    ).select_from(Proposal).join(HistoryEntry, HistoryEntry.proposal_id == Proposal.id).where(
        HistoryEntry.id == entry_id,
    )).one_or_none()
    if found is None:
        raise HTTPException(404, "未找到可访问的处置历史")
    risk, key, assignee, entry = found
    copied = assignee != context.user_id
    current_cash_visible = risk != "receivable" or key in facts.receivables(db, context, today, {key})
    return {
        "id": entry.id, "proposal_id": proposal_id, "action": entry.action, "actor_id": entry.actor_id,
        "at": utc(entry.at), "status": entry.status,
        "before": visible_history(
            db, context, cast(ProposalKind, risk), entry.before, current_cash_visible=current_cash_visible, copied=copied,
        ),
        "after": visible_history(
            db, context, cast(ProposalKind, risk), entry.after, current_cash_visible=current_cash_visible, copied=copied,
        ),
    }


@router.post("/followups/{followup_id}/complete", status_code=204)
def complete_followup(
    followup_id: Id, request: Request, db: Database, context: WebContext, _command: ScanCommand | None = None,
) -> None:
    followups.complete(db, context, followup_id, service(request).clock)
    db.commit()


@router.post("/followups/{followup_id}/reassign", status_code=204)
def reassign_followup(followup_id: Id, request: Request, db: Database, context: WebContext) -> None:
    require(context, DECIDE)
    followups.reassign(db, context, followup_id, service(request).clock)
    db.commit()


@router.post("/assets/{asset_id}/decisions")
def decide_asset(
    asset_id: Id, command: ActivationCommand, request: Request, db: Database, context: WebContext,
) -> ActivationCard:
    require(context, inbox.ACTIVATE)
    rules = service(request).rules
    if rules is None:
        raise HTTPException(503, "规则服务暂不可用")
    receipt = rules.decide(db, context, asset_id, command)
    db.commit()
    return receipt


@router.post("/scan", status_code=202)
def scan(
    request: Request, db: Database, context: WebContext, _command: ScanCommand | None = None,
) -> dict[str, int]:
    require(context, DECIDE)
    context = fresh_actor(db, context, DECIDE, enterprise_only=True)
    decisions = service(request)
    now = decisions.clock()
    scan_id = uuid4().hex
    workspace = context.selected_workspace()
    queued = sum(decisions.bus.emit(db, workspace, "source.manual", f"scan:{scan_id}:{risk}", {
        "risk": risk,
    }, now=now) for risk in source_events.RISKS if context.allows(facts.SOURCE_PERMISSIONS[risk]))
    if queued == 0:
        raise HTTPException(403, "当前账号缺少风险原单权限")
    db.commit()
    return {"queued": queued}
