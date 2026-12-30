from datetime import timedelta
from secrets import token_urlsafe
from typing import Annotated, cast
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import StringConstraints
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.security import SessionTokens
from app.decision_ports import ProposalCard, Provider
from app.infra.db import Database
from app.modules.im.adapters import provider
from app.modules.im.delivery import decisions
from app.modules.im.models import FormGrant, ImCard, ImConfig, ImEmployee, OAuthState
from app.modules.im.organization import binding_context, denied, get_config
from app.modules.im.proofs import digest
from app.modules.im.provider import Credentials, PlatformError
from app.modules.otc.models import Commitment
from app.modules.system.audit import audit
from app.modules.system.models import User, as_utc, utc_now
from app.modules.system.schemas import Id, Input, LoginView

router = APIRouter(prefix="/im", tags=["办公平台登录"])
BROWSER_COOKIE = "makb_im_oauth"
FORM_COOKIE = "makb_im_form"
STATE_LIFETIME = timedelta(minutes=10)
FORM_LIFETIME = timedelta(minutes=15)


class CallbackInput(Input):
    state: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{32,80}$")]
    code: Annotated[str, StringConstraints(min_length=1, max_length=2048)]


class FormReturn(Input):
    form_path: str


class DetailReturn(LoginView):
    detail_path: str


def _source_url(db: Session, visible: ProposalCard, document_allowed: bool) -> str:
    path = visible.facts.get("原单")
    if not isinstance(path, str):
        raise HTTPException(404, "提案没有可访问的原单")
    parts = urlsplit(path)
    if (
        parts.scheme
        or parts.netloc
        or parts.path != {
            "receivable": "/knowledge/contracts", "commitment": "/analysis/commitments",
            "margin": "/business/margin", "external": "/business/external-actions",
            "assistant": "/analysis/overview",
        }[visible.risk]
    ):
        raise HTTPException(404, "提案没有可访问的原单")
    if visible.risk == "commitment" and document_allowed:
        source = db.execute(
            select(Commitment.contract_id, Commitment.contract_no).where(
                Commitment.workspace_id == visible.workspace_id,
                Commitment.id == int(visible.object_id),
            )
        ).one_or_none()
        if source is not None:
            return "/knowledge/contracts?" + urlencode(
                {"contract_no": source.contract_no, "record_id": source.contract_id, "preview": 1}
            )
    if parts.path == "/knowledge/contracts" and document_allowed:
        query = parse_qs(parts.query)
        query["preview"] = ["1"]
        return parts.path + "?" + urlencode(query, doseq=True)
    return path


def state_denied() -> HTTPException:
    return HTTPException(401, "授权请求已失效，请重新发起")


def cookie(response: Response, key: str, value: str, seconds: int) -> None:
    response.set_cookie(
        key,
        value,
        path="/api/v1/im",
        max_age=seconds,
        secure=True,
        httponly=True,
        samesite="lax",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"


def start(
    db: Session,
    request: Request,
    response: Response,
    config: ImConfig,
    *,
    purpose: str,
    card_id: int | None = None,
) -> dict[str, str]:
    if not config.enabled:
        raise denied()
    credentials = Credentials.read(config, request.app.state.credential_cipher)
    browser = request.cookies.get(BROWSER_COOKIE, "")
    if len(browser) != 43:
        browser = token_urlsafe(32)
    state = token_urlsafe(32)
    db.execute(
        delete(OAuthState)
        .where(OAuthState.expires_at <= utc_now())
        .execution_options(synchronize_session=False)
    )
    db.add(
        OAuthState(
            digest=digest(state),
            browser_digest=digest(browser),
            config_id=config.id,
            revision=config.revision,
            purpose=purpose,
            card_id=card_id,
            expires_at=utc_now() + STATE_LIFETIME,
        )
    )
    db.commit()
    cookie(response, BROWSER_COOKIE, browser, int(STATE_LIFETIME.total_seconds()))
    return {"authorization_url": provider(request.app, credentials).authorize(state)}


@router.get("/oauth/{kind}/start")
def login_start(
    kind: Provider,
    workspace_id: Id,
    request: Request,
    response: Response,
    db: Database,
) -> dict[str, str]:
    config = get_config(db, workspace_id, kind)
    if config is None:
        raise denied()
    return start(db, request, response, config, purpose="login")


def card_config(db: Session, handle: str) -> tuple[ImCard, ImConfig]:
    row = db.execute(
        select(ImCard, ImConfig)
        .join(ImConfig, ImConfig.id == ImCard.config_id)
        .where(
            ImCard.handle == handle,
            ImCard.workspace_id == ImConfig.workspace_id,
            ImConfig.enabled,
            ImCard.config_revision == ImConfig.revision,
            ImCard.status == "sent",
        )
        .execution_options(populate_existing=True)
    ).one_or_none()
    if row is None:
        raise denied()
    return row[0], row[1]


@router.get("/forms/{handle}/start")
def form_start(handle: str, request: Request, response: Response, db: Database) -> dict[str, str]:
    card, config = card_config(db, handle)
    if config.provider not in {"dingtalk", "wecom"} or not set(card.actions) & {
        "reject",
        "exception",
    }:
        raise denied()
    return start(db, request, response, config, purpose="form", card_id=card.id)


@router.get("/cards/{handle}/detail/start")
def detail_start(handle: str, request: Request, response: Response, db: Database) -> dict[str, str]:
    card, config = card_config(db, handle)
    return start(db, request, response, config, purpose="detail", card_id=card.id)


@router.post("/oauth/{kind}/callback")
def login_callback(
    kind: Provider,
    form: CallbackInput,
    request: Request,
    response: Response,
    db: Database,
) -> DetailReturn | LoginView | FormReturn:
    browser = request.cookies.get(BROWSER_COOKIE, "")
    if len(browser) != 43:
        raise state_denied()
    state = db.get(OAuthState, digest(form.state))
    if (
        state is None
        or as_utc(state.expires_at) <= utc_now()
        or state.browser_digest != digest(browser)
    ):
        raise state_denied()
    config = db.get(ImConfig, state.config_id)
    if (
        config is None
        or config.provider != kind
        or not config.enabled
        or config.revision != state.revision
    ):
        raise state_denied()
    removed = db.execute(
        delete(OAuthState)
        .where(
            OAuthState.digest == state.digest,
            OAuthState.browser_digest == state.browser_digest,
            OAuthState.expires_at > utc_now(),
        )
        .returning(OAuthState.digest)
        .execution_options(synchronize_session=False)
    ).scalar_one_or_none()
    if removed is None:
        raise state_denied()
    credentials = Credentials.read(config, request.app.state.credential_cipher)
    db.commit()
    try:
        identity = provider(request.app, credentials).identity(form.code)
    except (PlatformError, AttributeError, KeyError, TypeError, ValueError):
        raise denied() from None

    config = db.get(ImConfig, credentials.id, populate_existing=True)
    if config is None or config.revision != credentials.revision or not config.enabled:
        raise denied()
    employee = db.scalar(
        select(ImEmployee).where(
            ImEmployee.config_id == config.id,
            ImEmployee.external_id == identity,
            ImEmployee.directory_revision == config.directory_revision,
        )
    )
    if employee is None or employee.user_id is None:
        raise denied()
    # 与站内变更同样先锁主体，再锁绑定，发放后仍由两种凭据各自复核。
    user = db.get(User, employee.user_id, with_for_update={"read": True}, populate_existing=True)
    employee = db.get(
        ImEmployee, employee.id, with_for_update={"read": True}, populate_existing=True
    )
    if user is None or employee is None or employee.user_id != user.id:
        raise denied()
    card = None
    if state.card_id is not None:
        card = db.get(ImCard, state.card_id, populate_existing=True)
        if (
            card is None
            or card.status != "sent"
            or card.config_id != config.id
            or card.config_revision != config.revision
            or card.employee_id != employee.id
            or card.binding_revision != employee.revision
            or card.user_id != user.id
        ):
            raise denied()
    elif state.purpose != "login":
        raise denied()
    context = binding_context(db, config, employee)
    if state.purpose == "form":
        assert state.card_id is not None and card is not None
        grant = token_urlsafe(32)
        db.execute(
            delete(FormGrant)
            .where(FormGrant.expires_at <= utc_now())
            .execution_options(synchronize_session=False)
        )
        db.add(
            FormGrant(
                digest=digest(grant),
                card_id=card.id,
                auth_version=user.auth_version,
                binding_revision=employee.revision,
                expires_at=utc_now() + FORM_LIFETIME,
            )
        )
        db.commit()
        cookie(response, FORM_COOKIE, grant, int(FORM_LIFETIME.total_seconds()))
        return FormReturn(form_path=f"/im/forms/{card.handle}")
    tokens = cast(SessionTokens, request.app.state.session_tokens)
    detail_path = None
    if state.purpose == "detail" and card is not None:
        visible = decisions(request.app).get(db, context, card.proposal_id)
        detail_path = _source_url(db, visible, context.allows("knowledge:read"))
    access = tokens.issue(user.id, user.auth_version, im_binding=(employee.id, employee.revision))
    audit(db, context.user_id, config.workspace_id, "im.oauth.login", employee.id)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    if detail_path is not None:
        return DetailReturn(
            access_token=access, must_change_password=False, detail_path=detail_path
        )
    return LoginView(access_token=access, must_change_password=False)
