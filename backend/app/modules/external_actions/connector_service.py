"""共享连接器读取、凭据和数据源一致性核查。"""

from json import loads

from fastapi import HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.crypto import CredentialCipher
from app.modules.external_actions.models import Connector, ConnectorHistory
from app.modules.external_actions.schemas import BitableSettings, configuration
from app.modules.external_actions.transport import NOTICE_TARGETS, Target
from app.modules.ingestion.connectors_bitable import connection_ids
from app.modules.ingestion.models import Datasource
from app.modules.system.audit import audit
from app.modules.system.models import as_utc
from app.spec07_ports import JsonObject


def version_is(current: int, expected: int) -> None:
    if current != expected:
        raise HTTPException(409, "版本已变化，请刷新重取")


def cipher(request: Request) -> CredentialCipher:
    return request.app.state.credential_cipher


def credentials(cipher: CredentialCipher, row: Connector) -> dict[str, str]:
    if not row.credentials:
        return {}
    value: dict[str, str] = loads(cipher.decrypt(row.credentials))
    return value


def bind_source(
    db: Session,
    workspace: int,
    form: BitableSettings,
    key: str,
    cipher: CredentialCipher,
) -> tuple[int, str]:
    data = db.scalar(
        select(Datasource)
        .where(
            Datasource.workspace_id == workspace,
            Datasource.id == form.datasource_id,
            Datasource.db_type == "feishu_bitable",
            Datasource.deleted_at.is_(None),
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    message = "飞书数据源与目标表、水印或应用凭据不匹配"
    if data is None or data.password_encrypted is None:
        raise HTTPException(409, message)
    try:
        origin = connection_ids(cipher.decrypt(data.connection_encrypted))
        password = cipher.decrypt(data.password_encrypted)
    except ValueError:
        raise HTTPException(409, message) from None
    config = data.connector_config or {}
    fingerprint = config.get("source_fingerprint")
    if (
        origin != (form.app_id, form.base_id, form.table_id)
        or password != key
        or config.get("fingerprint_field") != form.fingerprint_field
        or not fingerprint
    ):
        raise HTTPException(409, message)
    return data.version, fingerprint


def target_for(
    db: Session,
    cipher: CredentialCipher,
    row: Connector,
    *,
    established: bool,
) -> tuple[Target, int | None]:
    secrets = credentials(cipher, row)
    form = configuration(row.kind, row.settings, secrets)
    fingerprint = None
    version = None
    if isinstance(form, BitableSettings):
        version, fingerprint = bind_source(
            db, row.workspace_id, form, secrets["app_secret"], cipher
        )
        if established and (row.datasource_id, row.datasource_version) != (
            form.datasource_id,
            version,
        ):
            raise HTTPException(409, "飞书数据源版本已变化，请重新核验")
    scope = row.credential_scope if established and row.kind in NOTICE_TARGETS else None
    return Target(row.kind, row.settings, secrets, fingerprint, scope), version


def load_connector(
    db: Session, workspace: int, identifier: int, *, lock: bool = False
) -> Connector:
    query = select(Connector).where(Connector.workspace_id == workspace, Connector.id == identifier)
    if lock:
        query = query.with_for_update()
    row = db.scalar(query.execution_options(populate_existing=True))
    if row is None:
        raise HTTPException(404, "找不到当前空间的连接器")
    return row


def view(row: Connector, *, settings: bool = False) -> JsonObject:
    verified = row.verified and has_evidence_settings(row)
    result: JsonObject = {
        "id": row.id,
        "version": row.version,
        "code": row.code,
        "name": row.name,
        "target_label": " / ".join(label for label in target_identity(row)[1:] if label),
        "kind": row.kind,
        "enabled": row.enabled and verified,
        "verified": verified,
        "created_at": as_utc(row.created_at).isoformat(),
    }
    if settings:
        result["settings"] = row.settings
    return result


def has_evidence_settings(row: Connector) -> bool:
    if row.kind in NOTICE_TARGETS:
        return row.credential_scope is not None
    if row.kind not in {"feishu_bitable", "feishu_approval", "wecom", "dingtalk"}:
        return True
    return bool(row.settings.get("evidence_url"))


def enabled_condition():
    return (
        Connector.enabled.is_(True)
        & Connector.verified.is_(True)
        & or_(Connector.kind.not_in(NOTICE_TARGETS), Connector.credential_scope.is_not(None))
        & or_(
            Connector.kind.not_in(("feishu_bitable", "feishu_approval", "wecom", "dingtalk")),
            Connector.settings["evidence_url"].as_string().is_not(None),
        )
    )


def connector_history(db: Session, row: Connector, user: int | None, status: str) -> None:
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


def verification_failed(
    db: Session, connector_id: int, version: int, workspace: int, user: int | None = None
) -> None:
    row = load_connector(db, workspace, connector_id, lock=True)
    if row.version == version and (row.enabled or row.verified):
        row.version += 1
        row.enabled = row.verified = False
        row.credential_scope = None
        connector_history(db, row, user, "verification_failed")


def target_identity(row: Connector) -> tuple[str, ...]:
    return settings_identity(row.kind, row.settings)


def settings_identity(kind: str, settings: JsonObject) -> tuple[str, ...]:
    # 换本地连接器编码或凭据不会改变同一目标的业务去重。
    keys = {
        "feishu_bitable": ("base_id", "table_id"),
        "kingdee": ("base_url", "account_id", "form_id"),
        "wecom": ("account_id", "target_id"),
        "dingtalk": ("target_id",),
        "feishu_approval": ("account_id", "target_id"),
    }.get(kind, ("base_url", "target_id"))
    # 网关通知使用同一协作路径，不能靠换协议模板重复提交。
    identity = "gateway_notice" if kind in {"openapi", "webhook", "kingdee_notice"} else kind
    return (identity, *(str(settings.get(key, "")) for key in keys))
