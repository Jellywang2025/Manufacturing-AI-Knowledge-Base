from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.policy import PermissionContext, require_fresh_web_authority
from app.decision_ports import DecisionCommand, Notification, Provider, Reason
from app.infra.db import Database
from app.modules.im.adapters import provider
from app.modules.im.delivery import (
    WECOM_RECEIPT_WINDOW,
    Delivery,
    can_request_form_code,
    decisions,
    has_refresh_code,
    origin,
    update_slot,
)
from app.modules.im.models import FormGrant, ImCard, ImConfig, ImDeniedClick, ImEmployee, ImReceipt
from app.modules.im.oauth import FORM_COOKIE, card_config
from app.modules.im.organization import Admin, binding_context, denied
from app.modules.im.proofs import digest
from app.modules.im.provider import CardClick, Credentials, PlatformError
from app.modules.im.receipts import enqueue, refreshed
from app.modules.system.audit import audit
from app.modules.system.models import as_utc, utc_now
from app.modules.system.schemas import Id, Input

router = APIRouter(prefix="/im", tags=["办公平台卡片"])
MAX_CALLBACK_BODY = 65_536


class FormInput(Input):
    action: Literal["reject", "exception"]
    reason: Reason | None = None
    expires_on: date | None = None


@dataclass(frozen=True, repr=False)
class Checked:
    card_id: int
    config_id: int
    employee_id: int
    revision: int
    member: str
    request_key: str
    command: DecisionCommand


def command(card: ImCard, action: str, fields: dict[str, Any]) -> DecisionCommand:
    if action not in {"approve", "reject", "exception"} or action not in card.actions:
        raise denied()
    try:
        expiry = fields.get("expires_on") if action == "exception" else None
        if isinstance(expiry, str) and len(expiry) > 10:
            # 飞书日期选择器可附带时区，业务使用用户选中的日历日。
            expiry = date.fromisoformat(expiry[:10])
        return DecisionCommand.model_validate(
            {
                "version": card.version,
                "fact_version": card.fact_version,
                "action": action,
                "reason": (fields.get("exception_reason") or fields.get("reason"))
                if action != "approve"
                else None,
                "expires_on": expiry,
            }
        )
    except (ValidationError, ValueError):
        raise HTTPException(422, "请核对处置理由与到期日期") from None


def receipt_view(receipt: ImReceipt) -> dict[str, Any]:
    return {**receipt.payload, "refresh_status": receipt.status}


def _bound_card(
    db: Session,
    key: Checked,
    *,
    lock: bool = False,
) -> tuple[ImCard, ImConfig, ImEmployee, PermissionContext]:
    card, config, employee, context = _bound_identity(
        db, key.card_id, key.config_id, key.employee_id, key.revision, key.member, lock=lock
    )
    if (
        key.command.action not in card.actions
        or card.version != key.command.version
        or card.fact_version != key.command.fact_version
    ):
        raise denied()
    return card, config, employee, context


def _bound_identity(
    db: Session,
    card_id: int,
    config_id: int,
    employee_id: int,
    revision: int,
    member: str,
    *,
    lock: bool = False,
) -> tuple[ImCard, ImConfig, ImEmployee, PermissionContext]:
    flags = {"read": True} if lock else None
    config = db.get(ImConfig, config_id, with_for_update=flags, populate_existing=True)
    employee = db.get(ImEmployee, employee_id, with_for_update=flags, populate_existing=True)
    card = db.get(ImCard, card_id, with_for_update=True if lock else None, populate_existing=True)
    if (
        config is None
        or employee is None
        or card is None
        or not config.enabled
        or card.status != "sent"
        or config.revision != revision
        or card.config_revision != config.revision
        or card.config_id != config.id
        or card.workspace_id != config.workspace_id
        or card.employee_id != employee.id
        or card.binding_revision != employee.revision
        or card.user_id != employee.user_id
        or employee.external_id != member
    ):
        raise denied()
    context = binding_context(db, config, employee)
    return card, config, employee, context


def _audit_denial(db: Session, key: Checked) -> None:
    target = db.execute(
        select(ImCard.id, ImCard.workspace_id, ImCard.user_id, ImCard.proposal_id)
        .join(ImEmployee, ImEmployee.id == ImCard.employee_id)
        .where(
            ImCard.id == key.card_id,
            ImCard.config_id == key.config_id,
            ImEmployee.id == key.employee_id,
            ImEmployee.external_id == key.member,
        )
    ).one_or_none()
    if target is None:
        return
    try:
        db.add(ImDeniedClick(card_id=target.id, request_key=key.request_key))
        db.flush()
    except IntegrityError:
        db.rollback()
        return
    audit(db, target.user_id, target.workspace_id, "harness.decision.denied", target.proposal_id)
    db.commit()


def _check_form_code(card: ImCard, config: ImConfig) -> None:
    if config.provider == "wecom" and not has_refresh_code(card, utc_now()):
        message = (
            "请先返回原卡点击「开启表单」，再提交处置"
            if can_request_form_code(card)
            else "原卡刷新凭证不可用，请打开查看原单与证据"
        )
        raise HTTPException(409, message)


def _submit(
    db: Session,
    request: Request,
    key: Checked,
    *,
    click: CardClick | None = None,
    form_check: Callable[[Session, PermissionContext], FormGrant] | None = None,
) -> dict[str, Any]:
    try:
        return _decide(db, request, key, click=click, form_check=form_check)
    except HTTPException as error:
        db.rollback()
        if error.status_code in {401, 403, 404, 409}:
            _audit_denial(db, key)
        raise


def _decide(
    db: Session,
    request: Request,
    key: Checked,
    *,
    click: CardClick | None,
    form_check: Callable[[Session, PermissionContext], FormGrant] | None,
) -> dict[str, Any]:
    card, config, _employee, context = _bound_card(db, key)
    proposal_id = card.proposal_id
    existing = db.scalar(select(ImReceipt).where(ImReceipt.card_id == card.id))
    if form_check is not None:
        form_check(db, context)
    if existing is not None:
        if existing.request_key == key.request_key:
            return receipt_view(existing)
        raise HTTPException(409, "此提案已处置")
    if form_check is not None:
        _check_form_code(card, config)

    grant: FormGrant | None = None

    def check_binding(locked: Session, fresh: PermissionContext) -> None:
        nonlocal grant
        _card, _config, _bound, current = _bound_card(locked, key, lock=True)
        if (
            fresh.user_id != current.user_id
            or fresh.workspace_id != current.workspace_id
            or fresh.web_auth_version != current.web_auth_version
            or not set(fresh.role_ids) <= set(current.role_ids)
            or not fresh.allows("harness:decide")
        ):
            raise denied()
        if form_check is not None:
            _check_form_code(_card, _config)
            grant = form_check(locked, current)
            if grant.receipt_id is not None:
                raise HTTPException(409, "此表单已提交")

    # 入口只做只读检查。主体、绑定与卡片均在 S2 拿到提案锁后再行锁定。
    db.rollback()
    try:
        result = decisions(request.app).decide(
            db,
            context,
            proposal_id,
            key.command,
            channel="im",
            check_binding=check_binding,
        )
        card = db.get(ImCard, key.card_id)
        assert card is not None
        receipt = enqueue(
            db,
            request.app,
            card,
            key.request_key,
            result,
            callback_code=click.credential if click else None,
            callback_at=click.at if click else None,
        )
        if grant is not None:
            grant.receipt_id = receipt.id
        receipt_id = receipt.id
        db.commit()
    except HTTPException as error:
        db.rollback()
        if error.status_code == 409:
            # 两次相同请求可能都在首笔提交前通过预检。
            card, _, _, current = _bound_card(db, key)
            if form_check is not None:
                form_check(db, current)
            received = db.scalar(
                select(ImReceipt).where(
                    ImReceipt.card_id == card.id, ImReceipt.request_key == key.request_key
                )
            )
            if received is not None:
                return receipt_view(received)
        raise
    status = refreshed(request.app, receipt_id)
    return {**result.model_dump(mode="json"), "refresh_status": status}


def _prepare_wecom_update(
    db: Session,
    request: Request,
    config: ImConfig,
    card: ImCard,
    click: CardClick,
    *,
    from_receipt: bool,
) -> Response:
    _, _, _, initial = _bound_identity(
        db, card.id, config.id, card.employee_id, config.revision, click.member
    )
    require_fresh_web_authority(db, initial, "harness:decide")
    card, config, _, actor = _bound_identity(
        db, card.id, config.id, card.employee_id, config.revision, click.member, lock=True
    )
    if (
        not click.credential
        or not actor.allows("harness:decide")
        or actor.web_auth_version != initial.web_auth_version
    ):
        raise denied()
    receipt = db.scalar(select(ImReceipt).where(ImReceipt.card_id == card.id))
    if from_receipt:
        if receipt is None or not receipt.reopen_action or receipt.status != "refreshed":
            raise denied()
    elif not can_request_form_code(card) or receipt is not None:
        raise denied()
    latest = decisions(request.app).get(db, actor, card.proposal_id)
    if (
        latest.assignee_id != actor.user_id
        or latest.workspace_id != card.workspace_id
        or latest.proposal_id != card.proposal_id
        or latest.version < card.version
        or (latest.version == card.version and latest.fact_version != card.fact_version)
        or "approve" not in latest.actions
        or update_slot(card, utc_now()) is not None
    ):
        raise HTTPException(409, "该原卡已更新或处置，请重新打开当前提案")
    if receipt is not None:
        decided_version = receipt.payload.get("version")
        if not isinstance(decided_version, int) or latest.version <= decided_version:
            raise HTTPException(409, "此提案暂无更新的待办")
    elif not (set(card.actions) & set(latest.actions) & {"reject", "exception"}):
        raise HTTPException(409, "当前提案没有可用表单")
    if card.form_code_key != click.request_key and not has_refresh_code(card, utc_now()):
        card.send_credential = request.app.state.credential_cipher.encrypt(click.credential)
        card.credential_expires_at = click.at + WECOM_RECEIPT_WINDOW
        card.form_code_key = click.request_key
    notice = None
    config_id = config.id
    if latest.version > card.version and has_refresh_code(card, utc_now()):
        # 旧卡按钮只给仍在聊天中显示的原卡取码，业务动作从不换绑至新版。
        notice = Notification(
            f"im-card-code:{card.id}:{latest.version}",
            card.workspace_id,
            latest.proposal_id,
            latest.version,
            card.user_id,
            "created",
        )
    db.commit()
    if notice is not None:
        service: Delivery = request.app.state.im
        try:
            service.deliver(config_id, notice)
        except PlatformError:
            raise HTTPException(502, "原卡更新未确认，请稍后重试或查看原单与证据") from None
    return PlainTextResponse("success")


def _action_card(
    db: Session, kind: Provider, displayed: ImCard, click: CardClick
) -> tuple[ImCard, str]:
    action = click.action
    if kind == "wecom":
        action, _, marker = click.action.partition("-")
        if action != "approve":
            raise denied()
    else:
        marker = click.value.get("cardVersion")
        if kind == "dingtalk":
            if action != "approve-button":
                raise denied()
            action = "approve"
            if marker is None and displayed.replaces_id is None:
                return displayed, action
    if marker == displayed.handle:
        return displayed, action
    if not isinstance(marker, str) or len(marker) != len(displayed.handle):
        raise denied()
    # 旧动作仍指向原来的卡片版本，已证实的拒绝可以归属至该版本。
    original = db.scalar(
        select(ImCard).where(
            ImCard.config_id == displayed.config_id,
            ImCard.proposal_id == displayed.proposal_id,
            ImCard.user_id == displayed.user_id,
            ImCard.version < displayed.version,
            ImCard.status == "superseded",
            ImCard.handle == marker,
        )
    )
    if original is None:
        raise denied()
    return original, action


def handle_callback(
    kind: Provider, config_id: int, request: Request, db: Session, body: bytes
) -> Response:
    config = db.get(ImConfig, config_id)
    if config is None or not config.enabled or config.provider != kind:
        raise denied()
    creds = Credentials.read(config, request.app.state.credential_cipher)
    # 企微使用 GET 校验取回明文挑战，POST 空正文不进入校验。
    if (request.method == "GET") != (kind == "wecom" and not body):
        raise denied()
    try:
        click = provider(request.app, creds).callback(
            body, httpx.Headers(request.headers.raw), httpx.QueryParams(str(request.query_params))
        )
    except PlatformError:
        raise denied() from None
    if isinstance(click, str):
        if kind == "wecom":
            return PlainTextResponse(click)
        return JSONResponse({"challenge": click})
    card = db.scalar(
        select(ImCard).where(ImCard.config_id == config_id, ImCard.remote_id == click.remote_id)
    )
    if card is None:
        raise denied()
    if kind == "wecom":
        if click.action == f"open-form-{card.handle}":
            return _prepare_wecom_update(db, request, config, card, click, from_receipt=False)
        if click.action == f"refresh-latest-{card.handle}":
            return _prepare_wecom_update(db, request, config, card, click, from_receipt=True)
    card, action = _action_card(db, kind, card, click)
    result = _submit(
        db,
        request,
        Checked(
            card.id,
            config.id,
            card.employee_id,
            config.revision,
            click.member,
            click.request_key,
            command(card, action, click.form),
        ),
        click=click,
    )
    if kind == "wecom":
        return PlainTextResponse("success")
    if kind == "feishu":
        message = (
            result["message"]
            if result["refresh_status"] == "refreshed"
            else "处置已记录，原卡刷新待确认"
        )
        return JSONResponse({"toast": {"type": "success", "content": message}})
    return JSONResponse({"success": True})


@router.get("/callbacks/{kind}/{config_id}")
@router.post("/callbacks/{kind}/{config_id}")
async def callback(kind: Provider, config_id: Id, request: Request, db: Database) -> Response:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_CALLBACK_BODY:
            raise HTTPException(413, "平台报文过大")
        body.extend(chunk)
    return await run_in_threadpool(handle_callback, kind, config_id, request, db, bytes(body))


def _form_grant(db: Session, request: Request, card: ImCard) -> FormGrant:
    value = request.cookies.get(FORM_COOKIE, "")
    if len(value) != 43:
        raise HTTPException(401, "请从原卡完成办公平台授权")
    grant = db.get(FormGrant, digest(value), populate_existing=True)
    if (
        grant is None
        or grant.card_id != card.id
        or grant.binding_revision != card.binding_revision
        or as_utc(grant.expires_at) <= utc_now()
    ):
        raise HTTPException(401, "请对这张原卡重新完成办公平台授权")
    return grant


def _grant(db: Session, request: Request, card: ImCard, auth_version: int | None) -> FormGrant:
    grant = _form_grant(db, request, card)
    if grant.auth_version != auth_version:
        raise HTTPException(401, "请对这张原卡重新完成办公平台授权")
    return grant


def _form_context(
    db: Session, request: Request, handle: str
) -> tuple[ImCard, ImConfig, ImEmployee, FormGrant]:
    card, config = card_config(db, handle)
    if config.provider not in {"dingtalk", "wecom"}:
        raise denied()
    employee = db.get(ImEmployee, card.employee_id)
    if (
        employee is None
        or employee.user_id != card.user_id
        or employee.revision != card.binding_revision
        or card.sent_at is None
    ):
        raise denied()
    context = binding_context(db, config, employee)
    grant = _grant(db, request, card, context.web_auth_version)
    return card, config, employee, grant


@router.get("/forms/{handle}")
def form_view(handle: str, request: Request, response: Response, db: Database) -> dict[str, Any]:
    card, config, _employee, _grant_record = _form_context(db, request, handle)
    receipt = db.scalar(select(ImReceipt).where(ImReceipt.card_id == card.id))
    response.headers["Cache-Control"] = "no-store"
    return {
        "reference": card.reference,
        "provider": config.provider,
        "actions": [action for action in card.actions if action in {"reject", "exception"}],
        "receipt": receipt_view(receipt) if receipt else None,
        "needs_form_code": config.provider == "wecom"
        and receipt is None
        and not has_refresh_code(card, utc_now()),
        "can_request_form_code": config.provider == "wecom" and can_request_form_code(card),
        "detail_path": f"/im/cards/{card.handle}/detail",
    }


@router.post("/forms/{handle}")
def form_submit(
    handle: str, form: FormInput, request: Request, response: Response, db: Database
) -> dict[str, Any]:
    card = db.scalar(select(ImCard).where(ImCard.handle == handle))
    if card is None:
        raise denied()
    config = db.get(ImConfig, card.config_id)
    employee = db.get(ImEmployee, card.employee_id)
    if (
        config is None
        or employee is None
        or config.workspace_id != card.workspace_id
        or config.provider not in {"dingtalk", "wecom"}
        or request.headers.get("Origin") != origin(config.redirect_uri)
    ):
        raise denied()
    # 证明请求来自这张卡的既有 OAuth 授权，业务授权仍须重核。
    grant = _form_grant(db, request, card)
    card_id = card.id

    def check_form(locked: Session, actor: PermissionContext) -> FormGrant:
        latest = locked.get(ImCard, card_id, populate_existing=True)
        if latest is None:
            raise denied()
        return _grant(locked, request, latest, actor.web_auth_version)

    response.headers["Cache-Control"] = "no-store"
    return _submit(
        db,
        request,
        Checked(
            card.id,
            config.id,
            employee.id,
            config.revision,
            employee.external_id,
            "form:" + digest(grant.digest + ":" + form.model_dump_json()),
            command(card, form.action, form.model_dump()),
        ),
        form_check=check_form,
    )


@router.post("/receipts/{receipt_id}/refresh")
def retry_refresh(receipt_id: Id, request: Request, admin: Admin, db: Database) -> dict[str, str]:
    found = db.scalar(
        select(ImReceipt.id)
        .join(ImCard, ImCard.id == ImReceipt.card_id)
        .where(
            ImReceipt.id == receipt_id,
            ImCard.workspace_id == admin.selected_workspace(),
        )
    )
    if found is None:
        raise HTTPException(404, "回执不存在")
    require_fresh_web_authority(db, admin)
    db.rollback()
    return {"refresh_status": refreshed(request.app, found)}


@router.post("/deliveries/{card_id}/retry")
def retry_delivery(card_id: Id, request: Request, admin: Admin, db: Database) -> dict[str, str]:
    workspace = admin.selected_workspace()
    require_fresh_web_authority(db, admin)
    db.rollback()
    service: Delivery = request.app.state.im
    return {"delivery_status": service.retry(workspace, card_id)}
