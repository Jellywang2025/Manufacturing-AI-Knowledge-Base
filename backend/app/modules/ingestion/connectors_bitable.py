"""飞书多维表格只读搜索和事务内 dlt 落仓。"""

import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from json import dumps, loads
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx

from app.infra.raw_warehouse import TRACE, RawRecord, RawWorkspace
from app.modules.ingestion.connectors_db import MAX_ROWS, SourceInputError
from app.modules.ingestion.loader_raw import RawGrid
from app.modules.ingestion.schemas import BitableOptions
from app.spec07_ports import Echo

_HOST = "https://open.feishu.cn"
_IDENTIFIER = re.compile(r"[a-zA-Z0-9_]{1,128}")
_FEISHU_ERROR = "无法读取飞书多维表格，请检查只读权限、表格和字段配置"
_ID = "feishu_record_id"
_MODIFIED = "feishu_modified_at"
_RESERVED = frozenset((*TRACE, _ID, _MODIFIED))


@dataclass(frozen=True)
class Cursor:
    timestamp: int = 0
    ids: tuple[str, ...] = ()
    # 双向表在边界毫秒按业务投影去重，保留旧版只含 ids 的单向游标。
    projections: dict[str, str] | None = None


def connection_ids(uri: str) -> tuple[str, str, str]:
    try:
        parts = urlsplit(uri)
        path = parts.path.lstrip("/").split("/")
        if (
            parts.scheme == "feishu"
            and len(path) == 2
            and not (parts.query or parts.fragment)
            and all(_IDENTIFIER.fullmatch(item) for item in (parts.netloc, *path))
        ):
            return parts.netloc, path[0], path[1]
    except ValueError:
        pass
    raise SourceInputError("请检查飞书应用与多维表格的连接配置")


def _client() -> httpx.Client:
    return httpx.Client(base_url=_HOST, timeout=15, follow_redirects=False, trust_env=False)


def _post(client: httpx.Client, endpoint: str, **options) -> dict:
    try:
        response = client.post(endpoint, **options)
        response.raise_for_status()
        body = response.json()
        if isinstance(body, dict) and body.get("code") == 0:
            return body
    except (httpx.HTTPError, ValueError):
        pass
    raise SourceInputError(_FEISHU_ERROR)


def _auth(client: httpx.Client, app_id: str, secret: str) -> dict[str, str]:
    response = _post(
        client,
        "/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": secret},
    )
    token = response.get("tenant_access_token")
    if not isinstance(token, str) or not token or any(char in token for char in "\r\n"):
        raise SourceInputError(_FEISHU_ERROR)
    return {"Authorization": f"Bearer {token}"}


def _records(
    client: httpx.Client,
    uri: str,
    secret: str,
    options: BitableOptions,
    cursor: Cursor,
    *,
    probe: bool = False,
    through: Cursor | None = None,
):
    app_id, base, table = connection_ids(uri)
    headers = _auth(client, app_id, secret)
    endpoint = f"/open-apis/bitable/v1/apps/{base}/tables/{table}/records/search"
    body: dict[str, object] = {
        "automatic_fields": True,
        "sort": [{"field_name": options.modified_field, "desc": False}],
    }
    conditions = []
    if cursor.timestamp:
        conditions.append(
            {
                "field_name": options.modified_field,
                "operator": "isGreater",
                "value": ["ExactDate", str(cursor.timestamp - 1)],
            }
        )
    if through is not None:
        conditions.append(
            {
                "field_name": options.modified_field,
                "operator": "isLess",
                "value": ["ExactDate", str(through.timestamp + 1)],
            }
        )
    if conditions:
        body["filter"] = {"conjunction": "and", "conditions": conditions}
    tokens = set()
    page: dict[str, str | int] = {"page_size": 1 if probe else 500}
    scanned = 0
    while True:
        result = _post(client, endpoint, headers=headers, params=page, json=body).get("data")
        if not isinstance(result, dict) or not isinstance(result.get("items", []), list):
            raise SourceInputError(_FEISHU_ERROR)
        for item in result.get("items", []):
            scanned += 1
            if scanned > MAX_ROWS * 2:
                raise SourceInputError("飞书单批记录过多，请缩小同步范围")
            if not isinstance(item, dict):
                raise SourceInputError(_FEISHU_ERROR)
            yield item
        if probe or result.get("has_more") is False:
            return
        following = result.get("page_token")
        if (
            not isinstance(following, str)
            or not following
            or following in tokens
            or len(tokens) >= 1000
        ):
            raise SourceInputError("飞书分页返回异常，已取消本次同步")
        tokens.add(following)
        page["page_token"] = following


def test_connection(uri: str, secret: str, options: BitableOptions) -> None:
    with _client() as client:
        list(_records(client, uri, secret, options, Cursor(), probe=True))


def _cell(value: object) -> object:
    if (
        isinstance(value, list)
        and value
        and all(isinstance(part, dict) and isinstance(part.get("text"), str) for part in value)
    ):
        return "".join(part["text"] for part in value)
    if isinstance(value, (dict, list)):
        return dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return value


def _column_name(original: str) -> str:
    if (
        original.isidentifier()
        and len(original) <= 128
        and original == original.casefold()
        and original not in _RESERVED
        and not original.startswith("feishu_col_")
    ):
        return original
    readable = re.sub(r"\W+", "_", original).strip("_").casefold()
    code = sha256(original.encode()).hexdigest()[:16]
    return f"feishu_col_{readable[:64]}_{code}"


def _projection(fields: dict) -> str:
    payload = dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def _echo(fields: dict, stamp: int, receipt: Echo | None, options: BitableOptions) -> bool:
    if not receipt or receipt.modified_at != stamp or not receipt.fingerprint:
        return False
    marker = options.fingerprint_field
    if _cell(fields.get(marker)) != receipt.fingerprint:
        return False
    business = {name: _cell(value) for name, value in fields.items() if name != marker}
    expected = {name: _cell(value) for name, value in receipt.fields.items()}
    return _projection(business) == _projection(expected)


def fetch_rows(
    uri: str,
    secret: str,
    options: BitableOptions,
    cursor: Cursor,
    *,
    through: Cursor | None = None,
    empty: bool = False,
    echoes: Callable[[set[str]], list[Echo]] | None = None,
) -> tuple[RawGrid, Cursor]:
    if empty:
        return ([_ID, _MODIFIED], []), cursor
    records: dict[str, tuple[int, dict]] = {}
    held_ids = set(cursor.ids)
    end_ids = set(through.ids) if through is not None else set()
    with _client() as client:
        for item in _records(client, uri, secret, options, cursor, through=through):
            record_id, stamp, fields = (
                item.get("record_id"),
                item.get("last_modified_time"),
                item.get("fields"),
            )
            if (
                not isinstance(record_id, str)
                or not _IDENTIFIER.fullmatch(record_id)
                or type(stamp) is not int
                or stamp < 1
                or not isinstance(fields, dict)
            ):
                raise SourceInputError(_FEISHU_ERROR)
            if stamp < cursor.timestamp:
                continue
            if echoes is None and stamp == cursor.timestamp and record_id in held_ids:
                continue
            if through and (
                stamp > through.timestamp
                or (stamp == through.timestamp and record_id not in end_ids)
            ):
                continue
            prior = records.get(record_id)
            if prior is None or stamp >= prior[0]:
                records[record_id] = stamp, fields
                if len(records) > MAX_ROWS:
                    raise SourceInputError("单批最多处理 100,000 行，请分批落仓")
    stamp = max((stamp for stamp, _ in records.values()), default=cursor.timestamp)
    at_boundary = held_ids if stamp == cursor.timestamp else set()
    at_boundary.update(record_id for record_id, (ts, _) in records.items() if ts == stamp)
    # 等所有分页成功、HTTP 连接关闭后再查本地回执。缺失或冲突的凭据绝不能吞掉人改。
    receipts = {item.record_id: item for item in echoes(set(records))} if echoes and records else {}
    prior_values = cursor.projections or {}
    projections = dict(prior_values) if stamp == cursor.timestamp else {}
    columns: dict[str, None] = dict.fromkeys((_ID, _MODIFIED))
    data = []
    for record_id, (ts, fields) in records.items():
        if echoes is not None:
            value = _projection(fields)
            if ts == stamp:
                projections[record_id] = value
            if ts == cursor.timestamp and prior_values.get(record_id) == value:
                continue
            if (
                through and ts == through.timestamp and through.projections is not None
                and through.projections.get(record_id) != value
            ):
                raise SourceInputError("原批次边界记录已修改，请重新同步")
            if _echo(fields, ts, receipts.get(record_id), options):
                continue
        elif _cell(fields.get(options.fingerprint_field)) == options.source_fingerprint:
            continue
        mapped = {_column_name(name): value for name, value in fields.items()}
        columns.update(dict.fromkeys(mapped))
        data.append({_ID: record_id, _MODIFIED: ts, **mapped})
    grid = list(columns), [tuple(_cell(row.get(name)) for name in columns) for row in data]
    return grid, Cursor(stamp, tuple(sorted(at_boundary)), projections if echoes else None)


def land(
    raw: RawWorkspace,
    table: str,
    columns: Sequence[str],
    batch_id: int,
    source: str,
    stamp: datetime,
    rows: Sequence[tuple[tuple[str | None, ...], str]],
) -> int:
    # dlt 首次载入即初始化运行时，应用进程统一关闭其外发及本地追踪。
    os.environ["RUNTIME__DLTHUB_TELEMETRY"] = "false"
    os.environ["PIPELINES__ENABLE_RUNTIME_TRACE"] = "false"
    import dlt
    from dlt.common.exceptions import DltException
    from dlt.common.schema.typing import TTableSchema
    from dlt.common.typing import TDataItems

    loaded: dict[int, RawRecord] = {}
    expected = max(1, len(rows))
    row_count = None

    @dlt.destination(
        name="raw_workspace",
        batch_size=512,
        max_parallel_load_jobs=1,
        loader_parallelism_strategy="sequential",
        max_table_nesting=0,
    )
    def destination(items: TDataItems | str, _table: TTableSchema) -> None:
        nonlocal row_count
        if not isinstance(items, list):
            raise SourceInputError("飞书落仓回调未返回记录列表")
        for item in items:
            ordinal = item["ordinal"]
            if not 0 <= ordinal < expected:
                raise SourceInputError("飞书落仓回调没有有效的行位置")
            if rows:
                number, cells = loads(item["payload"])
                loaded[ordinal] = (source, number, stamp, tuple(cells))
        if row_count is None and (len(loaded) == len(rows)):
            row_count = raw.land_records(
                table,
                columns,
                batch_id,
                (loaded[index] for index in range(len(rows))),
            )

    packets = (
        (
            {"ordinal": index, "payload": dumps((number, cells), ensure_ascii=False)}
            for index, (cells, number) in enumerate(rows)
        )
        if rows
        else iter(({"ordinal": 0, "payload": ""},))
    )
    with TemporaryDirectory(prefix="makb-feishu-") as work:
        try:
            pipeline = dlt.pipeline(
                pipeline_name=f"makb_ws_{raw.workspace_id}_batch_{batch_id}",
                pipelines_dir=work,
                destination=destination,
            )
            try:
                info = pipeline.run(packets, table_name="records")
                info.raise_on_failed_jobs()
            finally:
                pipeline.deactivate()
        except (DltException, OSError, ValueError):
            raise SourceInputError("飞书记录落仓失败，请稍后重试") from None
    if row_count is None:
        raise SourceInputError("飞书记录落仓缺少完整回执")
    return row_count
