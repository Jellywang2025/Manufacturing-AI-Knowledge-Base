from collections.abc import Callable
from datetime import datetime, timedelta
from secrets import token_hex
from typing import cast
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.decision_ports import DecisionsPort, Notification, ProposalCard
from app.modules.im.adapters import provider
from app.modules.im.models import ImCard, ImConfig, ImEmployee, ImReceipt
from app.modules.im.organization import binding_context, history
from app.modules.im.provider import CardView, Credentials, PlatformError, RemoteCard
from app.modules.otc.models import Commitment
from app.modules.system.models import as_utc, utc_now

CARD_ACTIONS = frozenset({"approve", "reject", "exception"})
SEND_LEASE = timedelta(seconds=35)
# 飞书消息 UUID 在一小时内去重，超过该窗口的未知送达结果需要人工核对。
SAFE_RESEND = timedelta(minutes=50)
WECOM_RECEIPT_WINDOW = timedelta(hours=24)


def update_slot(card: ImCard, now: datetime) -> str | None:
    if card.send_claim is None:
        return None
    return "busy" if card.claim_until and as_utc(card.claim_until) > now else "uncertain"


def finish_update_slot(card: ImCard, claim: str, *, uncertain: bool) -> bool:
    if card.send_claim != claim:
        return False
    # 等不到明确结果时保留占位，防止尚在途的旧更新覆盖新版。
    if not uncertain:
        card.send_claim = None
    card.claim_until = None
    return True


def has_refresh_code(card: ImCard, now: datetime) -> bool:
    return bool(
        card.send_credential
        and card.credential_expires_at
        and as_utc(card.credential_expires_at) > now
    )


def can_request_form_code(card: ImCard) -> bool:
    return (
        card.replaces_id is not None
        and "approve" in card.actions
        and bool(set(card.actions) & {"reject", "exception"})
    )


def origin(redirect: str) -> str:
    parsed = urlsplit(redirect)
    return f"{parsed.scheme}://{parsed.netloc}"


def decisions(app: FastAPI) -> DecisionsPort:
    service = getattr(app.state, "harness", None)
    if service is None:
        raise HTTPException(503, "拍板服务暂不可用")
    return cast(DecisionsPort, service)


def source_reference(db: Session, card: ProposalCard) -> str:
    if card.risk in ("external", "assistant", "margin"):
        number = card.object_id if card.risk == "margin" else card.facts.get("order_no")
        return f"销售订单 {number}"[:160]
    if card.risk == "commitment":
        source = db.scalar(
            select(Commitment.sales_order_no).where(
                Commitment.workspace_id == card.workspace_id,
                Commitment.id == int(card.object_id),
            )
        )
        if source is not None:
            return f"销售订单 {source}"[:160]
    return (
        f"回款原单 {card.object_id}" if card.risk == "receivable" else f"交付承诺 {card.object_id}"
    )[:160]


class Delivery:
    def __init__(self, app: FastAPI, refresh_decided: Callable[[FastAPI, Notification], None]):
        self.app = app
        self.refresh_decided = refresh_decided

    @property
    def sessions(self) -> sessionmaker[Session]:
        return self.app.state.session_factory

    def notify(self, notice: Notification) -> None:
        if notice.kind == "decided":
            self.refresh_decided(self.app, notice)
            return
        with self.sessions() as db:
            configs = list(
                db.scalars(
                    select(ImConfig.id)
                    .where(
                        ImConfig.workspace_id == notice.workspace_id,
                        ImConfig.enabled,
                    )
                    .order_by(ImConfig.id)
                )
            )
        failed = False
        for key in configs:
            try:
                self.deliver(key, notice)
            except PlatformError:
                failed = True
        if failed:
            raise PlatformError()

    def retry(self, workspace: int, card_id: int) -> str:
        with self.sessions() as db:
            card = db.get(ImCard, card_id)
            if card is None or card.workspace_id != workspace:
                raise HTTPException(404, "投递记录不存在")
            if card.status not in {
                "failed",
                "uncertain",
                "sending",
                "review_required",
                "awaiting_code",
            }:
                return card.status
            notice = Notification(
                f"im-card-retry:{card.id}",
                workspace,
                card.proposal_id,
                card.version,
                card.user_id,
                "created" if card.actions else "escalated",
            )
            config_id = card.config_id
        try:
            self.deliver(config_id, notice)
        except PlatformError:
            # 已落盘的结果由历史页呈现，重试不会再生成提案。
            pass
        with self.sessions() as db:
            card = db.get(ImCard, card_id)
            assert card is not None
            return card.status

    def deliver(self, config_id: int, notice: Notification) -> None:
        with self.sessions() as db:
            config = db.get(ImConfig, config_id, with_for_update={"read": True})
            if config is None or not config.enabled or config.workspace_id != notice.workspace_id:
                return
            employee = db.scalar(
                select(ImEmployee)
                .where(
                    ImEmployee.config_id == config.id,
                    ImEmployee.user_id == notice.recipient_id,
                    ImEmployee.directory_revision == config.directory_revision,
                )
                .with_for_update()
            )
            if employee is None:
                return
            try:
                context = binding_context(db, config, employee)
                card = decisions(self.app).get(db, context, notice.proposal_id)
            except HTTPException as error:
                if error.status_code not in {401, 403, 404}:
                    raise
                return
            if card.version != notice.version or card.workspace_id != notice.workspace_id:
                return
            actions = tuple(
                action
                for action in card.actions
                if action in CARD_ACTIONS
                and card.assignee_id == context.user_id
                and notice.kind != "escalated"
            )
            if not actions and notice.kind != "escalated":
                return
            rows = list(
                db.scalars(
                    select(ImCard)
                    .where(
                        ImCard.config_id == config.id,
                        ImCard.proposal_id == notice.proposal_id,
                        ImCard.user_id == notice.recipient_id,
                    )
                    .order_by(ImCard.version.desc())
                    .with_for_update()
                )
            )
            now = utc_now()
            if any(
                old.status == "sending" and old.claim_until and as_utc(old.claim_until) > now
                for old in rows
            ):
                raise PlatformError()
            if rows and rows[0].version > notice.version:
                return
            row = next((old for old in rows if old.version == notice.version), None)
            previous = next(
                (old for old in rows if old.version < notice.version and old.remote_id), None
            )
            if previous is not None and update_slot(previous, now) == "busy":
                raise PlatformError()
            if row is None:
                row = ImCard(
                    config_id=config.id,
                    workspace_id=config.workspace_id,
                    config_revision=config.revision,
                    proposal_id=card.proposal_id,
                    user_id=notice.recipient_id,
                    employee_id=employee.id,
                    binding_revision=employee.revision,
                    version=card.version,
                    fact_version=card.fact_version,
                    actions=list(actions),
                    handle=token_hex(16),
                    reference=source_reference(db, card),
                    replaces_id=previous.id if previous else None,
                    status="pending",
                )
                db.add(row)
            elif (
                row.status in {"sent", "skipped"}
                or row.config_revision != config.revision
                or row.binding_revision != employee.revision
            ):
                return
            if row.status == "review_required" and (
                previous is None or update_slot(previous, now) is not None
            ):
                return
            if previous is None and (
                row.status in {"sending", "uncertain"}
                and now - as_utc(row.created_at) > SAFE_RESEND
                or any(
                    old.version < row.version
                    and old.status in {"sending", "uncertain", "review_required"}
                    for old in rows
                )
            ):
                _needs_review(db, row, "review_required", "原投递结果待核实")
                return
            protected = None
            if previous is not None:
                if update_slot(previous, now) == "uncertain":
                    _needs_review(
                        db,
                        row,
                        "review_required",
                        "原卡的上一次更新结果待核实，请查看工作台最新提案",
                    )
                    return
                if (
                    previous.employee_id != employee.id
                    or previous.binding_revision != employee.revision
                ):
                    _needs_review(
                        db, row, "read_latest", "原收件人绑定已变化，请查看工作台最新提案"
                    )
                    return
                if config.provider == "wecom":
                    if not has_refresh_code(previous, now):
                        receipt = db.scalar(
                            select(ImReceipt).where(ImReceipt.card_id == previous.id)
                        )
                        if (
                            receipt is not None
                            and receipt.reopen_action
                            and receipt.status == "refreshed"
                        ):
                            _needs_review(
                                db, row, "awaiting_code", "请在当前企微回执点击「刷新最新待办」"
                            )
                            return
                        can_request = receipt is None and can_request_form_code(previous)
                        _needs_review(
                            db,
                            row,
                            "awaiting_code" if can_request else "read_latest",
                            "请在当前企微原卡点击「开启表单」，更新后重新打开原卡"
                            if can_request
                            else "原卡刷新凭证不可用，请打开查看原单与证据",
                        )
                        return
                    # 发送前在原卡上单次占用凭证，连接明确失败时才可还回。
                    protected, previous.send_credential = previous.send_credential, None
            remote_id = previous.remote_id if previous is not None else None
            replace_id = previous.id if previous is not None else None
            claim = token_hex(16)
            row.status, row.send_claim, row.claim_until = "sending", claim, now + SEND_LEASE
            if previous is not None:
                previous.send_claim, previous.claim_until = claim, row.claim_until
            db.flush()
            existing_id = row.id
            credentials = Credentials.read(config, self.app.state.credential_cipher)
            credential = (
                self.app.state.credential_cipher.decrypt(protected)
                if protected is not None
                else None
            )
            base = origin(credentials.redirect)
            subject = {
                "commitment": "交期承诺", "receivable": "回款风险", "external": "外部动作",
                "margin": "低毛利订单", "assistant": "经营助手提案",
            }[card.risk]
            title = subject + ("待拍板" if actions else "升级提醒")
            summary = card.facts.get("summary")
            recommendation = card.options[0].get("label") if card.options else None
            view = CardView(
                employee.external_id,
                row.handle,
                title,
                row.reference,
                tuple(row.actions),
                base + f"/im/forms/{row.handle}"
                if set(row.actions) & {"reject", "exception"}
                else "",
                base + f"/im/cards/{row.handle}/detail",
                summary[:140] if isinstance(summary, str) else "",
                recommendation[:80] if isinstance(recommendation, str) else "",
                needs_form_code=previous is not None and config.provider == "wecom",
            )
            db.commit()
        try:
            adapter = provider(self.app, credentials)
            sent = (
                adapter.replace(remote_id, view, credential)
                if remote_id is not None
                else adapter.send(view)
            )
        except PlatformError as error:
            self._finish(
                existing_id,
                claim,
                None,
                "uncertain" if error.uncertain else "failed",
                replace_id,
                protected if not error.uncertain else None,
            )
            raise
        except (AttributeError, KeyError, TypeError, ValueError):
            self._finish(existing_id, claim, None, "uncertain", replace_id, None)
            raise PlatformError(uncertain=True) from None
        self._finish(existing_id, claim, sent, "sent", replace_id, None)

    def _finish(
        self,
        card_id: int,
        claim: str,
        result: RemoteCard | None,
        status: str,
        replace_id: int | None,
        restore_credential: str | None,
    ) -> None:
        with self.sessions() as db:
            card = db.get(ImCard, card_id, with_for_update=True)
            if card is None or card.send_claim != claim:
                return
            card.status, card.send_claim, card.claim_until = status, None, None
            previous = (
                db.get(ImCard, replace_id, with_for_update=True) if replace_id is not None else None
            )
            if previous is not None:
                finish_update_slot(previous, claim, uncertain=status == "uncertain")
                if result is not None:
                    previous.remote_id, previous.status = None, "superseded"
                    db.flush()
                elif restore_credential is not None:
                    previous.send_credential = restore_credential
            if result is not None:
                sent_at = utc_now()
                card.remote_id, card.sent_at = result.id, sent_at
                if result.credential:
                    card.send_credential = self.app.state.credential_cipher.encrypt(
                        result.credential
                    )
                    card.credential_expires_at = sent_at + WECOM_RECEIPT_WINDOW
                db.execute(
                    update(ImCard)
                    .where(
                        ImCard.config_id == card.config_id,
                        ImCard.proposal_id == card.proposal_id,
                        ImCard.user_id == card.user_id,
                        ImCard.version < card.version,
                        ImCard.status.in_(("awaiting_code", "failed")),
                        ImCard.remote_id.is_(None),
                    )
                    .values(status="skipped")
                )
            history(
                db,
                card.workspace_id,
                None,
                "delivery",
                card.reference,
                status,
                {
                    "card_id": card.id,
                    "proposal_id": card.proposal_id,
                    "replaces_id": replace_id,
                },
                card.config_id,
            )
            db.commit()


def _needs_review(db: Session, card: ImCard, status: str, reason: str) -> None:
    if card.status == status:
        return
    card.status = status
    db.flush()
    history(
        db,
        card.workspace_id,
        None,
        "delivery",
        card.reference,
        status,
        {
            "card_id": card.id,
            "proposal_id": card.proposal_id,
            "replaces_id": card.replaces_id,
            "reason": reason,
            "inbox_path": "/business/inbox",
        },
        card.config_id,
    )
    db.commit()
