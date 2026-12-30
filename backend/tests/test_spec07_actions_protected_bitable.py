"""AC-01 飞书公开增量入口的回声与游标契约。"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from inspect import signature
from typing import cast

import httpx
import pytest

from app.modules.ingestion import connectors_bitable as bitable
from app.modules.ingestion.connectors_db import SourceInputError
from app.modules.ingestion.loader_raw import RawGrid
from app.modules.ingestion.schemas import BitableOptions
from app.spec07_ports import Echo
from tests.raw_warehouse_support import raw_at
from tests.test_system_contract import (
    API,
    JsonObject,
    OpenClient,
    admin_token,
    assert_status,
    create_workspace,
    headers,
)

URI = "feishu://cli_fixture/base_fixture/tbl_fixture"
SECRET = "synthetic-bitable-secret"
STAMP = 1_769_999_999_000
OPTIONS = BitableOptions(
    modified_field="更新时间", fingerprint_field="origin", source_fingerprint="local-a",
)


def record(key: str, stamp: int, amount: int, origin: str = "local-a") -> JsonObject:
    return {
        "record_id": key, "last_modified_time": stamp,
        "fields": {"amount": amount, "origin": origin},
    }


@dataclass
class Table:
    items: list[JsonObject] = field(default_factory=list)
    fail_next_page: bool = False
    lower_bounds: list[int | None] = field(default_factory=list)

    def request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "open.feishu.cn"
        assert request.method == "POST"
        body = json.loads(request.content)
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            assert body == {"app_id": "cli_fixture", "app_secret": SECRET}
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "fixture-token"})
        assert request.url.path == (
            "/open-apis/bitable/v1/apps/base_fixture/tables/tbl_fixture/records/search"
        )
        assert request.headers["Authorization"] == "Bearer fixture-token"
        conditions = body.get("filter", {}).get("conditions", [])
        lower = next(
            (int(item["value"][1]) for item in conditions if item["operator"] == "isGreater"),
            None,
        )
        self.lower_bounds.append(lower)
        items = [
            row for row in self.items
            if lower is None or row["last_modified_time"] > lower
        ]
        if request.url.params.get("page_token") == "fixture-page-2":
            return httpx.Response(503, json={"code": 503, "msg": "fixture page unavailable"})
        if self.fail_next_page:
            return httpx.Response(
                200, json={"code": 0, "data": {
                    "items": items, "has_more": True, "page_token": "fixture-page-2",
                }},
            )
        return httpx.Response(200, json={"code": 0, "data": {"items": items, "has_more": False}})


@pytest.fixture
def bitable_table(monkeypatch: pytest.MonkeyPatch) -> Table:
    table = Table()
    monkeypatch.setattr(
        bitable, "_client",
        lambda: httpx.Client(
            base_url="https://open.feishu.cn",
            transport=httpx.MockTransport(table.request),
            trust_env=False,
        ),
    )
    return table


def observed(grid: RawGrid) -> dict[object, object]:
    columns, rows = grid
    if not rows:
        return {}
    return {row[columns.index("feishu_record_id")]: row[columns.index("amount")] for row in rows}


def read_bound(
    cursor: bitable.Cursor, echoes: Callable[[set[str]], list[Echo]],
) -> tuple[RawGrid, bitable.Cursor]:
    entry = bitable.fetch_rows
    if "echoes" not in signature(entry).parameters:
        # 冻结基线同样走真实旧入口，让行为差异在数据断言处显现。
        return entry(URI, SECRET, OPTIONS, cursor)
    fetch = cast(Callable[..., tuple[RawGrid, bitable.Cursor]], entry)
    return fetch(URI, SECRET, OPTIONS, cursor, echoes=echoes)


def test_ac01_bitable_rechecks_human_edits_and_copy_even_with_original_watermark(
    bitable_table: Table,
) -> None:
    receipt = Echo("rec_self", "local-a", STAMP, {"amount": 125})
    callbacks: list[set[str]] = []

    def echoes(ids: set[str]) -> list[Echo]:
        callbacks.append(set(ids))
        return [receipt] if receipt.record_id in ids else []

    unchanged = record("rec_self", STAMP, 125)
    bitable_table.items = [
        unchanged, record("rec_other", STAMP, 80, "other-system"),
    ]
    grid, first = read_bound(bitable.Cursor(), echoes)
    assert observed(grid) == {"rec_other": 80}
    assert first.timestamp == STAMP

    bitable_table.items = [
        record("rec_self", STAMP + 20, 175),
        record("rec_copy", STAMP + 20, 125),
    ]
    grid, second = read_bound(first, echoes)
    assert observed(grid) == {"rec_self": 175, "rec_copy": 125}, (
        f"保留水印的人改与复制行均应入站，实际游标={second.timestamp}，记录={second.ids}"
    )
    assert second.timestamp == STAMP + 20
    assert callbacks[0] == {"rec_self", "rec_other"}
    assert callbacks[1] == {"rec_self", "rec_copy"}
    assert observed(read_bound(second, echoes)[0]) == {}


@pytest.mark.parametrize("origin", ["local-a", "other-system"], ids=["self", "foreign"])
def test_ac01_bitable_same_millisecond_same_id_changed_projection_is_seen_once(
    bitable_table: Table, origin: str,
) -> None:
    receipt = Echo("rec_tie", "local-a", STAMP, {"amount": 125})

    def echoes(ids: set[str]) -> list[Echo]:
        return [receipt] if receipt.record_id in ids else []

    bitable_table.items = [record("rec_tie", STAMP, 125, origin)]
    initial, cursor = read_bound(bitable.Cursor(), echoes)
    assert observed(initial) == ({} if origin == "local-a" else {"rec_tie": 125})

    for amount in (175, 180):
        bitable_table.items = [record("rec_tie", STAMP, amount, origin)]
        changed, cursor = read_bound(cursor, echoes)
        assert observed(changed) == {"rec_tie": amount}
        repeated, next_cursor = read_bound(cursor, echoes)
        assert observed(repeated) == {}
        assert next_cursor == cursor


@pytest.mark.parametrize("evidence", ["missing", "stale", "untrusted", "wrong-origin"])
def test_ac01_bitable_requires_all_echo_evidence_before_dropping(
    bitable_table: Table, evidence: str,
) -> None:
    bitable_table.items = [record("rec_self", STAMP, 125)]
    receipt = Echo(
        "rec_self",
        "other-system" if evidence == "wrong-origin" else "local-a",
        {"stale": STAMP - 1, "untrusted": 0}.get(evidence, STAMP),
        {"amount": 125},
    )

    def echoes(ids: set[str]) -> list[Echo]:
        return [receipt] if evidence != "missing" and receipt.record_id in ids else []

    grid, cursor = read_bound(bitable.Cursor(), echoes)
    assert observed(grid) == {"rec_self": 125}
    assert observed(read_bound(cursor, echoes)[0]) == {}


def test_ac01_bitable_legacy_unidirectional_uses_original_call_shape(bitable_table: Table) -> None:
    bitable_table.items = [
        record("rec_self", STAMP, 125), record("rec_other", STAMP, 80, "other-system"),
    ]
    grid, cursor = bitable.fetch_rows(URI, SECRET, OPTIONS, bitable.Cursor())
    assert observed(grid) == {"rec_other": 80}
    assert cursor.timestamp == STAMP
    assert observed(bitable.fetch_rows(URI, SECRET, OPTIONS, cursor)[0]) == {}


def test_ac01_bitable_incomplete_fetch_replays_original_boundary(bitable_table: Table) -> None:
    bitable_table.items = [record("rec_initial", STAMP, 80, "other-system")]

    def no_receipts(_ids: set[str]) -> list[Echo]:
        return []

    _, cursor = read_bound(bitable.Cursor(), no_receipts)
    bitable_table.items = [record("rec_late", STAMP + 20, 175, "other-system")]
    bitable_table.fail_next_page = True
    with pytest.raises(SourceInputError):
        read_bound(cursor, no_receipts)
    bitable_table.fail_next_page = False
    grid, advanced = read_bound(cursor, no_receipts)
    assert bitable_table.lower_bounds == [None, STAMP - 1, STAMP - 1, STAMP - 1]
    assert observed(grid) == {"rec_late": 175}
    assert advanced.timestamp == STAMP + 20


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_bitable_failed_warehouse_load_keeps_public_sync_cursor(
    bitable_table: Table, isolated_env: dict[str, str], open_client: OpenClient,
) -> None:
    with open_client() as client:
        workspace_token = admin_token(client, isolated_env)
        site = create_workspace(client, workspace_token, "bitable-red60", "飞书合成厂")["id"]
        auth = headers(workspace_token, site)
        source = client.post(
            f"{API}/ingestion/datasources", headers=auth,
            json={
                "db_type": "feishu_bitable", "name": "合成多维表", "source_system": "合成飞书",
                "connection_uri": URI, "password": SECRET,
                "connector_config": OPTIONS.model_dump(),
            },
        )
        assert_status(source, 201)
        endpoint = f"{API}/ingestion/datasources/{source.json()['datasource_id']}/sync"
        sync = {"target_table": "raw_red60_bitable", "doc_no_column": "amount"}
        bitable_table.items = [record("rec_initial", STAMP, 80, "other-system")]
        first = client.post(endpoint, headers=auth, json=sync)
        assert_status(first, 201)
        assert first.json()["row_count"] == 1

        # 通过独占 PG 的真实约束注入 COPY 失败，保持平台数据和同步配置合法。
        table = f'"ws_raw_{int(site)}"."raw_red60_bitable"'
        with raw_at(isolated_env, site) as raw:
            raw.connection.exec_driver_sql(
                f"ALTER TABLE {table} ADD CONSTRAINT red60_write_fault CHECK (raw_doc_no <> '175')"
            )
            raw.connection.commit()
        bitable_table.items = [record("rec_late", STAMP + 20, 175, "other-system")]
        failed = client.post(endpoint, headers=auth, json=sync)
        assert_status(failed, 503)
        with raw_at(isolated_env, site) as raw:
            raw.connection.exec_driver_sql(f"ALTER TABLE {table} DROP CONSTRAINT red60_write_fault")
            raw.connection.commit()
        retried = client.post(endpoint, headers=auth, json=sync)
        assert_status(retried, 201)
        assert retried.json()["row_count"] == 1
        assert bitable_table.lower_bounds[-2:] == [STAMP - 1, STAMP - 1]
        with raw_at(isolated_env, site) as raw:
            assert list(raw.rows(
                sync["target_table"], ("feishu_record_id", "amount"), [retried.json()["batch_id"]],
            )) == [("rec_late", "175")]
