"""连接器配置、版本历史和锁内绑定检查。"""

from json import dumps
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import AwareDatetime
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.policy import WebContext, current_web_operation_condition
from app.infra.db import Database
from app.infra.worker_queue import utc_now
from app.modules.external_actions.access import (
    READ,
    Admin,
    AsyncWeb,
    Reader,
    actor,
    denied,
    threaded_db,
)
from app.modules.external_actions.connector_service import (
    cipher,
    credentials,
    enabled_condition,
    load_connector,
    target_for,
    verification_failed,
    version_is,
    view,
)
from app.modules.external_actions.connector_service import (
    connector_history as record,
)
from app.modules.external_actions.evaluation import history_at
from app.modules.external_actions.models import Connector, ConnectorHistory
from app.modules.external_actions.schemas import (
    TEMPLATES,
    ConnectorCreate,
    ConnectorEdit,
    CredentialScope,
    KingdeeSettings,
    NoticeSettings,
    VerifiedVendorSettings,
    Versioned,
    configuration,
    gateway_url,
)
from app.modules.external_actions.transport import NOTICE_TARGETS, Target, invoke
from app.modules.system.models import as_utc
from app.modules.system.schemas import Id
from app.spec07_ports import JsonObject
from app.web_authority import WebAuthority

router = APIRouter(prefix="/external-actions", tags=["受控外部动作"])
Search = Annotated[str | None, Query(max_length=120)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=2_147_483_647)]
From = Annotated[AwareDatetime | None, Query(alias="from")]
To = Annotated[AwareDatetime | None, Query(alias="to")]


def validate(
    request: Request, kind: str, values: JsonObject, secrets: dict[str, str]
) -> JsonObject:
    try:
        form = configuration(kind, values, secrets)
        settings = form.model_dump(mode="json")
        if isinstance(form, (KingdeeSettings, NoticeSettings)):
            settings["base_url"] = gateway_url(
                form.base_url,
                allow_loopback=getattr(request.app.state, "external_transport", None) is not None,
            )
        if isinstance(form, VerifiedVendorSettings) and form.evidence_url:
            settings["evidence_url"] = gateway_url(
                form.evidence_url,
                allow_loopback=getattr(request.app.state, "external_transport", None) is not None,
            )
        return settings
    except ValueError:
        raise HTTPException(422, "连接器类型、目标地址、字段映射或凭据项不符合模板") from None


@router.get("/templates")
def templates(context: WebContext) -> dict[str, list[JsonObject]]:
    context.selected_workspace()
    if not context.allows(READ):
        raise HTTPException(403, "当前账号缺少连接器查看权限")
    return {
        "items": [
            {
                "kind": kind,
                "name": item.label,
                "tier": item.tier,
                "actions": list(item.actions),
                "fields": dict(item.fields),
                "executable": item.tier == 1,
                "preset": dict(item.preset or {}),
            }
            for kind, item in TEMPLATES.items()
        ]
    }


@router.get("/connectors")
def connectors(
    db: Database,
    context: Reader,
    q: Search = None,
    limit: Limit = 20,
    offset: Offset = 0,
    status: Literal["enabled", "disabled", "preview"] | None = None,
    as_of: AwareDatetime | None = None,
):
    current = WebAuthority.capture(context).recheck(db)
    if as_of is not None:
        query = historical_selection(current, as_of)
        if q:
            if "\x00" in q:
                raise HTTPException(422, "搜索条件无效")
            query = query.where(
                ConnectorHistory.snapshot["name"].as_string().icontains(q, autoescape=True)
                | Connector.code.icontains(q, autoescape=True)
            )
        total = db.scalar(select(func.count()).select_from(query.subquery()))
        rows = db.scalars(query.order_by(Connector.id.desc()).limit(limit).offset(offset))
        return {"items": [historical_view(row) for row in rows], "total": total, "limit": limit, "offset": offset}
    query = select(Connector).where(
        Connector.workspace_id == current.selected_workspace(),
        current_web_operation_condition(current, READ),
    )
    enabled = enabled_condition()
    previews = Connector.kind.in_(
        [kind for kind, template in TEMPLATES.items() if template.tier == 2]
    )
    if not current.is_fde_admin or status == "enabled":
        query = query.where(enabled, ~previews)
    if status == "disabled":
        query = query.where(~enabled, ~previews)
    elif status == "preview":
        query = query.where(previews)
    if q:
        if "\x00" in q:
            raise HTTPException(422, "搜索条件无效")
        query = query.where(
            Connector.name.icontains(q, autoescape=True)
            | Connector.code.icontains(q, autoescape=True)
        )
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Connector.id.desc()).limit(limit).offset(offset))
    return {"items": [view(row) for row in rows], "total": total, "limit": limit, "offset": offset}


@router.get("/connectors/{connector_id}/selection")
def connector_selection(
    connector_id: Id, db: Database, context: Reader, as_of: AwareDatetime | None = None,
) -> JsonObject:
    current = WebAuthority.capture(context).recheck(db)
    if as_of is not None:
        past = db.scalar(historical_selection(current, as_of, connector_id))
        if past is None:
            raise HTTPException(404, "找不到该时点的连接器版本")
        return historical_view(past)
    row = db.scalar(
        select(Connector).where(
            Connector.workspace_id == current.selected_workspace(),
            Connector.id == connector_id,
            enabled_condition(),
            current_web_operation_condition(current, READ),
        )
    )
    if row is None or TEMPLATES[row.kind].tier != 1:
        raise HTTPException(404, "找不到可选择的连接器版本")
    return view(row)


def historical_selection(context: WebContext, cutoff: AwareDatetime, connector_id: int | None = None):
    if cutoff > utc_now():
        raise HTTPException(422, "回放截止时间必须位于过去")
    ids = {connector_id} if connector_id is not None else None
    return (
        history_at(cutoff, context.selected_workspace(), ids)
        .join(Connector, Connector.id == ConnectorHistory.connector_id)
        .where(
            Connector.workspace_id == context.selected_workspace(),
            Connector.kind.in_([kind for kind, template in TEMPLATES.items() if template.tier == 1]),
            current_web_operation_condition(context, READ),
        )
    )


def historical_view(row: ConnectorHistory) -> JsonObject:
    result = {
        field: row.snapshot[field]
        for field in ("id", "version", "code", "name", "target_label", "kind", "created_at")
        if field in row.snapshot
    }
    return result | {
        "id": row.connector_id, "version": row.version,
        "enabled": row.status == "verified", "verified": row.status == "verified",
    }


@router.post("/connectors", status_code=201)
def create_connector(
    form: ConnectorCreate, request: Request, db: Database, context: Admin
) -> JsonObject:
    try:
        actual = actor(db, context)
        secrets = {key: value.get_secret_value() for key, value in form.credentials.items()}
        values = validate(request, form.kind, form.settings, secrets)
        row = Connector(
            workspace_id=actual.selected_workspace(),
            code=form.code,
            name=form.name,
            kind=form.kind,
            version=1,
            settings=values,
            credentials=cipher(request).encrypt(dumps(secrets)),
            enabled=False,
            verified=False,
        )
        db.add(row)
        db.flush()
        record(db, row, actual.user_id, "created")
        data = view(row)
        db.commit()
        return data
    except IntegrityError:
        denied(request, db, context)
        raise HTTPException(409, "连接器编码已存在") from None
    except HTTPException:
        denied(request, db, context)
        raise


@router.get("/connectors/{connector_id}")
def connector_detail(connector_id: Id, db: Database, context: Admin) -> JsonObject:
    return view(load_connector(db, context.selected_workspace(), connector_id), settings=True)


@router.put("/connectors/{connector_id}")
def edit_connector(
    connector_id: Id,
    form: ConnectorEdit,
    request: Request,
    db: Database,
    context: Admin,
) -> JsonObject:
    try:
        row = load_connector(db, context.selected_workspace(), connector_id, lock=True)
        actual = actor(db, context)
        version_is(row.version, form.version)
        secrets = (
            credentials(cipher(request), row)
            if form.credentials is None
            else {key: value.get_secret_value() for key, value in form.credentials.items()}
        )
        values = validate(request, row.kind, form.settings, secrets)
        row.name, row.settings = form.name, values
        row.credentials = cipher(request).encrypt(dumps(secrets))
        row.version += 1
        row.enabled = row.verified = False
        row.credential_scope = None
        # 已进入双向模式的数据源仍按回执继续判断入站回声。
        record(db, row, actual.user_id, "edited")
        data = view(row, settings=True)
        db.commit()
        return data
    except HTTPException:
        denied(request, db, context, connector_id)
        raise


@router.post("/connectors/{connector_id}/disable")
def disable_connector(
    connector_id: Id,
    form: Versioned,
    request: Request,
    db: Database,
    context: Admin,
) -> JsonObject:
    try:
        row = load_connector(db, context.selected_workspace(), connector_id, lock=True)
        actual = actor(db, context)
        version_is(row.version, form.version)
        row.version += 1
        row.enabled = row.verified = False
        record(db, row, actual.user_id, "disabled")
        data = view(row)
        db.commit()
        return data
    except HTTPException:
        denied(request, db, context, connector_id)
        raise


@router.post("/connectors/{connector_id}/verify")
async def verify_connector(
    connector_id: Id,
    form: Versioned,
    request: Request,
    context: AsyncWeb,
) -> JsonObject:
    if not context.is_fde_admin:
        raise HTTPException(403, "连接器管理需要实施权限")

    def stage(
        db: Session,
        outcome: tuple[Target | None, int | None] | None = None,
        credential_scope: CredentialScope | None = None,
    ):
        row = load_connector(db, context.selected_workspace(), connector_id, lock=True)
        version_is(row.version, form.version)
        if TEMPLATES[row.kind].tier != 1:
            raise HTTPException(409, "此模板仅支持预览和字段绑定")
        try:
            target, binding_version = target_for(db, cipher(request), row, established=False)
        except (HTTPException, ValueError):
            target, binding_version = None, None
        actual = actor(db, context)
        if outcome is None and target is not None:
            return (target, binding_version), None
        if (
            target is None or outcome != (target, binding_version)
            or (row.kind in NOTICE_TARGETS and credential_scope is None)
        ):
            verification_failed(db, row.id, form.version, row.workspace_id, actual.user_id)
            db.commit()
            raise HTTPException(409, "目标授权或安全能力未通过核验")
        row.version += 1
        row.enabled = row.verified = True
        row.credential_scope = credential_scope
        row.datasource_version = binding_version
        source_id = target.settings.get("datasource_id")
        row.datasource_id = source_id if isinstance(source_id, int) else None
        record(db, row, actual.user_id, "verified")
        data = view(row)
        db.commit()
        return None, data

    try:
        prepared, _ = await threaded_db(request, stage)
        assert prepared is not None
        target, _ = prepared
        assert target is not None
        result = await invoke(request.app, target, "verify")
        _, data = await threaded_db(
            request,
            lambda db: stage(
                db,
                prepared if result.status == "succeeded" else (None, None),
                result.credential_scope,
            ),
        )
        assert data is not None
        return data
    except HTTPException:
        await threaded_db(request, lambda db: denied(request, db, context, connector_id))
        raise


@router.post("/connectors/{connector_id}/bind")
def bind_template(
    connector_id: Id,
    form: Versioned,
    request: Request,
    db: Database,
    context: Admin,
) -> JsonObject:
    try:
        row = load_connector(db, context.selected_workspace(), connector_id, lock=True)
        actual = actor(db, context)
        version_is(row.version, form.version)
        if TEMPLATES[row.kind].tier != 2:
            raise HTTPException(409, "可执行连接器通过目标能力核验绑定")
        row.version += 1
        record(db, row, actual.user_id, "bound")
        data = view(row, settings=True)
        db.commit()
        return data
    except HTTPException:
        denied(request, db, context, connector_id)
        raise


def history_view(row: ConnectorHistory) -> JsonObject:
    return {
        "id": row.id,
        "version": row.version,
        "status": row.status,
        "actor_id": row.actor_id,
        "created_at": as_utc(row.created_at).isoformat(),
        "snapshot": row.snapshot,
    }


@router.get("/connectors/{connector_id}/history")
def history(
    connector_id: Id,
    db: Database,
    context: Admin,
    status: Search = None,
    date_from: From = None,
    date_to: To = None,
    limit: Limit = 20,
    offset: Offset = 0,
):
    row = load_connector(db, context.selected_workspace(), connector_id)
    query = select(ConnectorHistory).where(ConnectorHistory.connector_id == row.id)
    if status:
        query = query.where(ConnectorHistory.status == status)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "开始时间不能晚于截止时间")
    if date_from:
        query = query.where(ConnectorHistory.created_at >= as_utc(date_from))
    if date_to:
        query = query.where(ConnectorHistory.created_at <= as_utc(date_to))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    return {
        "items": [
            history_view(item)
            for item in db.scalars(
                query.order_by(ConnectorHistory.version.desc()).limit(limit).offset(offset),
            )
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/connectors/{connector_id}/history/{version}")
def history_detail(connector_id: Id, version: Id, db: Database, context: Admin) -> JsonObject:
    load_connector(db, context.selected_workspace(), connector_id)
    record = db.scalar(
        select(ConnectorHistory).where(
            ConnectorHistory.connector_id == connector_id,
            ConnectorHistory.version == version,
        )
    )
    if record is None:
        raise HTTPException(404, "找不到该连接器版本")
    previous = db.scalar(
        select(ConnectorHistory).where(
            ConnectorHistory.connector_id == connector_id,
            ConnectorHistory.version == version - 1,
        )
    )
    result = history_view(record)
    result["before"] = dict(previous.snapshot) if previous else None
    return result
