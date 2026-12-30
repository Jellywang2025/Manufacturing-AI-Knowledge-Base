"""连接器配置、版本历史和锁内绑定检查。"""

from json import dumps
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import AwareDatetime
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.policy import WebContext
from app.infra.db import Database
from app.modules.external_actions.access import READ, Admin, Reader, actor, denied
from app.modules.external_actions.connector_service import (
    cipher,
    credentials,
    load_connector,
    target_for,
    version_is,
    view,
)
from app.modules.external_actions.models import Connector, ConnectorHistory
from app.modules.external_actions.schemas import (
    TEMPLATES,
    ConnectorCreate,
    ConnectorEdit,
    KingdeeSettings,
    NoticeSettings,
    Versioned,
    configuration,
    gateway_url,
)
from app.modules.external_actions.transport import invoke
from app.modules.system.audit import audit
from app.modules.system.models import as_utc
from app.modules.system.schemas import Id
from app.spec07_ports import JsonObject

router = APIRouter(prefix="/external-actions", tags=["受控外部动作"])
Search = Annotated[str | None, Query(max_length=120)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=2_147_483_647)]
From = Annotated[AwareDatetime | None, Query(alias="from")]
To = Annotated[AwareDatetime | None, Query(alias="to")]


def record(db: Session, row: Connector, user: int | None, status: str) -> None:
    db.add(
        ConnectorHistory(
            connector_id=row.id,
            version=row.version,
            status=status,
            actor_id=user,
            snapshot=view(row, settings=True),
        )
    )
    audit(db, user, row.workspace_id, f"external.connector.{status}", row.id)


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
    db: Database, context: Reader, q: Search = None, limit: Limit = 20, offset: Offset = 0
):
    query = select(Connector).where(Connector.workspace_id == context.selected_workspace())
    if not context.is_fde_admin:
        query = query.where(Connector.enabled.is_(True), Connector.verified.is_(True))
    if q:
        query = query.where(
            Connector.name.icontains(q, autoescape=True)
            | Connector.code.icontains(q, autoescape=True)
        )
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Connector.id.desc()).limit(limit).offset(offset))
    return {"items": [view(row) for row in rows], "total": total, "limit": limit, "offset": offset}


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
    db: Database,
    context: Admin,
) -> JsonObject:
    try:
        row = load_connector(db, context.selected_workspace(), connector_id, lock=True)
        actor(db, context)
        version_is(row.version, form.version)
        if TEMPLATES[row.kind].tier != 1:
            raise HTTPException(409, "此模板仅支持预览和字段绑定")
        target, binding_version = target_for(db, cipher(request), row, established=False)
        db.rollback()
        result = await invoke(request.app, target, "verify")
        row = load_connector(db, context.selected_workspace(), connector_id, lock=True)
        actual = actor(db, context)
        version_is(row.version, form.version)
        _, current_binding = target_for(db, cipher(request), row, established=False)
        if result.status != "succeeded" or current_binding != binding_version:
            if row.enabled or row.verified:
                row.version += 1
                row.enabled = row.verified = False
                record(db, row, actual.user_id, "verification_failed")
                db.commit()
            raise HTTPException(409, "目标授权或安全能力未通过核验")
        row.version += 1
        row.enabled = row.verified = True
        row.datasource_version = binding_version
        source_id = target.settings.get("datasource_id")
        row.datasource_id = source_id if isinstance(source_id, int) else None
        record(db, row, actual.user_id, "verified")
        data = view(row)
        db.commit()
        return data
    except HTTPException:
        denied(request, db, context, connector_id)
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
        query = query.where(ConnectorHistory.created_at >= date_from)
    if date_to:
        query = query.where(ConnectorHistory.created_at <= date_to)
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
