"""多源配置、并发新鲜度和统一同步写入。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import cast

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, JsonValue, TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.crypto import CredentialCipher, mask_secret
from app.modules.ingestion import connectors_bitable as bitable
from app.modules.ingestion import connectors_db as relational
from app.modules.ingestion.loader_raw import RawGrid, target_table
from app.modules.ingestion.models import Datasource, IngestionBatch
from app.modules.ingestion.schemas import BitableOptions, DatasourceInput, DbType, SyncInput
from app.spec07_ports import ActionsPort, Echo

type Position = bitable.Cursor | relational.IntegerCursor | None
_POSITION = TypeAdapter(Position)


@dataclass(frozen=True)
class Source:
    id: int
    workspace_id: int
    version: int
    source_system: str
    db_type: DbType
    connection: str = field(repr=False)
    password: str = field(repr=False)
    options: BitableOptions | None
    cursors: dict[str, JsonValue]


class SyncInstructions(BaseModel):
    sync: SyncInput
    version: int
    start: Position = None
    end: Position = None


def source_for(
    db: Session,
    workspace: int,
    datasource_id: int,
    *,
    lock: bool = False,
) -> Datasource:
    query = (
        select(Datasource)
        .where(
            Datasource.id == datasource_id,
            Datasource.workspace_id == workspace,
            Datasource.deleted_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    datasource = db.scalar(query.with_for_update(key_share=True) if lock else query)
    if datasource is None:
        raise HTTPException(404, "只读数据源不存在")
    return datasource


def config_values(payload: DatasourceInput) -> tuple[str, str]:
    uri = payload.connection_uri.get_secret_value()
    password = payload.password.get_secret_value() if payload.password else ""
    if payload.db_type == "feishu_bitable":
        bitable.connection_ids(uri)
        if not password or payload.connector_config is None:
            raise ValueError("请填写飞书只读凭据、修改时间列及来源指纹")
        connection = uri
    else:
        if payload.connector_config is not None:
            raise ValueError("关系库不支持飞书多维表格配置")
        address, password = relational.connection_url(payload.db_type, uri, password)
        connection = address.render_as_string(hide_password=False)
    if password and (
        any(char in password for char in "\r\n\x00")
        or any(password in label for label in (payload.name, payload.source_system))
        or (payload.connector_config and password in payload.connector_config.model_dump_json())
    ):
        raise ValueError("请在只读密码输入框中单独填写有效凭据")
    return connection, password


def configure_source(
    source: Datasource,
    payload: DatasourceInput,
    cipher: CredentialCipher,
) -> None:
    uri, password = config_values(payload)
    options = payload.connector_config.model_dump() if payload.connector_config else None
    if source.id is not None:
        before = snapshot(source, cipher)
        if (before.connection, before.password, before.db_type, source.connector_config) != (
            uri,
            password,
            payload.db_type,
            options,
        ):
            source.sync_cursor = None
        source.version += 1
    source.name = payload.name
    source.source_system = payload.source_system
    source.db_type = payload.db_type
    source.connection_encrypted = cipher.encrypt(uri)
    source.password_encrypted = cipher.encrypt(password) if password else None
    source.password_masked = mask_secret(password)
    source.connector_config = options


def snapshot(source: Datasource, cipher: CredentialCipher) -> Source:
    return Source(
        source.id,
        source.workspace_id,
        source.version,
        source.source_system,
        cast(DbType, source.db_type),
        cipher.decrypt(source.connection_encrypted),
        cipher.decrypt(source.password_encrypted) if source.password_encrypted else "",
        BitableOptions.model_validate(source.connector_config) if source.connector_config else None,
        source.sync_cursor or {},
    )


def verify_candidate(
    settings: Settings,
    workspace: int,
    payload: DatasourceInput,
    *,
    local_fixture: bool,
) -> None:
    connection, password = config_values(payload)
    if payload.connector_config is not None:
        bitable.test_connection(connection, password, payload.connector_config)
    else:
        relational.test_connection(
            settings,
            workspace,
            payload.db_type,
            connection,
            password,
            allow_local_fixture=local_fixture,
        )


def validate_sync(source: Source, config: SyncInput) -> None:
    target_table(config.target_table)
    if source.options is not None:
        if config.query is not None or config.incremental_column is not None:
            raise ValueError("飞书多维表格同步使用修改时间游标，无需填写 SQL 查询或增量列")
    else:
        if config.incremental_column:
            relational.incremental_query(
                config.query or "", source.db_type, config.incremental_column, None
            )
        else:
            relational.readonly_query(config.query or "", source.db_type)
        relational.connection_url(source.db_type, source.connection, source.password)


def document_column(source: Source, config: SyncInput, grid: RawGrid) -> str | None:
    if source.options is not None:
        return (config.doc_no_column if grid[1] else None) or "feishu_record_id"
    return config.doc_no_column


def _cursor_key(config: SyncInput) -> str:
    if config.incremental_column is None:
        return config.target_table.casefold()
    signature = sha256(config.model_dump_json().encode()).hexdigest()
    return f"{config.target_table.casefold()}:{signature}"


def cursor_for(source: Source, config: SyncInput) -> Position:
    position = _POSITION.validate_python(source.cursors.get(_cursor_key(config)))
    if source.options is None:
        return position if isinstance(position, relational.IntegerCursor) else None
    return position if isinstance(position, bitable.Cursor) else bitable.Cursor()


def _receipts(app: FastAPI, source: Source) -> Callable[[set[str]], list[Echo]] | None:
    actions: ActionsPort | None = getattr(app.state, "external_actions", None)
    if actions is None:
        return None
    identity = source.workspace_id, source.id, source.version
    with app.state.session_factory() as db:
        if not actions.bound(db, *identity):
            return None

    def load(ids: set[str]) -> list[Echo]:
        with app.state.session_factory() as db:
            return actions.echoes(db, *identity, ids)

    return load


def read_source(
    settings: Settings,
    source: Source,
    config: SyncInput,
    start: Position,
    *,
    app: FastAPI,
    local_fixture: bool,
    end: Position = None,
    empty: bool = False,
) -> tuple[RawGrid, Position]:
    validate_sync(source, config)
    if source.options is not None:
        assert isinstance(start, bitable.Cursor)
        assert end is None or isinstance(end, bitable.Cursor)
        return bitable.fetch_rows(
            source.connection,
            source.password,
            source.options,
            start,
            through=end,
            empty=empty,
            echoes=_receipts(app, source),
        )
    if config.incremental_column is not None:
        assert config.query is not None and (
            start is None or isinstance(start, relational.IntegerCursor)
        )
        assert end is None or isinstance(end, relational.IntegerCursor)
        return relational.fetch_increment(
            settings,
            source.workspace_id,
            source.db_type,
            source.connection,
            source.password,
            config.query,
            config.incremental_column,
            start,
            allow_local_fixture=local_fixture,
            through=end,
            empty=empty,
        )
    return relational.fetch_rows(
        settings,
        source.workspace_id,
        source.db_type,
        source.connection,
        source.password,
        config.query,
        allow_local_fixture=local_fixture,
    ), None


def check_source_write(
    db: Session,
    source: Source,
    config: SyncInput,
    start: Position,
    advance: Position,
    *,
    publish: bool = True,
) -> None:
    current = source_for(db, source.workspace_id, source.id, lock=True)
    if current.version != source.version:
        raise HTTPException(409, "源库配置已更新")
    if advance is not None:
        # 多个请求可并行读源，但只允许读到现行游标的请求提交。
        state = current.sync_cursor or {}
        key = _cursor_key(config)
        entry = state.get(key)
        original = source.cursors.get(key)
        if entry != original or cursor_for(source, config) != start:
            raise HTTPException(409, "同步游标已更新，请重新同步")
        if publish:
            value = _POSITION.dump_python(advance, mode="json")
            current.sync_cursor = {**state, key: value}


def make_batch(
    source: Source,
    config: SyncInput,
    start: Position,
    cipher: CredentialCipher,
    *,
    retry_of: int | None = None,
    end: Position = None,
) -> IngestionBatch:
    instructions = SyncInstructions(
        sync=config,
        version=source.version,
        start=start,
        end=end,
    )
    return IngestionBatch(
        workspace_id=source.workspace_id,
        datasource_id=source.id,
        source_system=source.source_system,
        target_table=target_table(config.target_table),
        status="processing",
        retry_of_batch_id=retry_of,
        sync_encrypted=cipher.encrypt(instructions.model_dump_json()),
    )
