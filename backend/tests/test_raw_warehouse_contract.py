"""AC-02 通过正式上传和映射数据源验证原始层。"""

import os
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import inspect, make_url, update
from sqlalchemy.engine import Engine

from app.infra.raw_warehouse import ROW_NUMBER
from tests.raw_warehouse_support import raw_at
from tests.test_ingestion_raw_contract import UPLOADS
from tests.test_system_contract import (
    OpenClient,
    admin_token,
    assert_status,
    create_workspace,
    headers,
)


@pytest.fixture
def warehouse_database(isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch):
    url = os.environ.get("MAKB_RAW_TEST_POSTGRES_URL")
    if url is None:
        yield
        return
    base = make_url(url)
    database = "makb04a_s2_" + uuid4().hex
    with psycopg.connect(
        base.set(drivername="postgresql").render_as_string(hide_password=False),
        autocommit=True,
    ) as control:
        control.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            app_url = base.set(database=database).render_as_string(hide_password=False)
            monkeypatch.setenv("DATABASE_URL", app_url)
            yield
        finally:
            control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))


def test_sqlite_reads_historical_batches_across_compound_query_limit(
    isolated_env: dict[str, str],
) -> None:
    with raw_at(isolated_env, 61) as raw, raw.connection.begin():
        assert raw.connection.dialect.name == "sqlite"
        table = "raw_many_layouts"
        count = 501
        for number in range(1, count + 1):
            raw.land(
                table, (f"field_{number}",), number, "fixture", datetime.now(UTC),
                [((str(number),), str(number))],
            )
        assert len(raw.layouts[table]) == count
        fields = ("ingest_batch_id", ROW_NUMBER, "raw_doc_no", "field_1")
        assert list(raw.rows(table, fields, (1,))) == [(1, 1, "1", "1")]
        batch_ids = tuple(range(count, 0, -1))
        expected = [
            (number, 1, str(number), "1" if number == 1 else None)
            for number in range(1, count + 1)
        ]
        assert list(raw.rows(table, fields, batch_ids)) == expected
        # 旧回执只记录批次表头。混合读取仍要找全历史行并保持稳定顺序。
        raw.connection.execute(
            update(raw.receipts).where(raw.receipts.c.batch_id == 1).values(fields=["field_1"])
        )
        assert list(raw.rows(table, fields, batch_ids)) == expected


@pytest.mark.usefixtures("warehouse_database")
def test_upload_keeps_two_workspaces_and_long_expanded_fields_distinct(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        admin = admin_token(client, isolated_env)
        ws_a = create_workspace(client, admin, "raw-factory-a", "原始层工厂一")["id"]
        ws_b = create_workspace(client, admin, "raw-factory-b", "原始层工厂二")["id"]
        first = "工" * 22 + "甲"
        second = "工" * 22 + "乙"
        target = "raw_订单"

        def upload(workspace: int, csv: str) -> None:
            response = client.post(
                UPLOADS,
                headers=headers(admin, workspace),
                data={"source_system": "合成台账", "target_table": target, "doc_no_column": "单号"},
                files={"file": ("订单.csv", csv.encode(), "text/csv")},
            )
            assert_status(response, 201)

        upload(ws_a, f"单号,{first}\nSO-1,第一厂\n")
        upload(ws_a, f"单号,{first},{second}\nSO-2,补增甲,补增乙\n")
        upload(ws_b, "单号,备注\nSO-1,第二厂\n")

        for workspace, expected in ((ws_a, {"单号", first, second}), (ws_b, {"单号", "备注"})):
            response = client.get(
                "/api/v1/ontology/mappings/sources", headers=headers(admin, workspace)
            )
            assert_status(response, 200)
            (entry,) = response.json()
            assert entry["table_name"] == target
            assert set(entry["columns"]) == expected

        factory = client.app.state.session_factory  # type: ignore[union-attr]
        with factory() as db:
            connection = db.connection()
            assert isinstance(connection.engine, Engine)
            catalog = inspect(connection)
            for workspace in (ws_a, ws_b):
                namespace = f"ws_raw_{workspace}"
                if connection.dialect.name == "postgresql":
                    assert catalog.has_table(target, schema=namespace)
                else:
                    assert catalog.has_table(f"{namespace}__{target}")
