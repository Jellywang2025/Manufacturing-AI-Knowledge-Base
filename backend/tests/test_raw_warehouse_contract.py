"""AC-02 通过正式上传和映射数据源验证原始层。"""

import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import inspect, update
from sqlalchemy.engine import Engine

from app.infra.raw_warehouse import ROW_NUMBER
from tests.raw_warehouse_support import isolated_raw_database, raw_at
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
    with isolated_raw_database(url) as app_url:
        monkeypatch.setenv("DATABASE_URL", app_url)
        yield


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
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要两条 PostgreSQL 独立事务",
)
@pytest.mark.parametrize("change", ["new_table", "old_array", "missing_layout"])
def test_batch_receipt_refreshes_a_previously_read_catalog(
    isolated_env: dict[str, str], change: str,
) -> None:
    initial = "raw_existing"
    target = "raw_new_table" if change == "new_table" else initial
    at = datetime.now(UTC).replace(tzinfo=None)
    with raw_at(isolated_env, 91) as writer:
        writer.land(initial, ("order_no",), 1, "合成", at, [(("OLD",), "OLD")])
        writer.connection.commit()
    with raw_at(isolated_env, 91) as reader:
        assert list(reader.layouts) == [initial]
        with raw_at(isolated_env, 91) as writer:
            writer.land(target, ("order_no", "description"), 2, "合成", at, [(("NEW", "新增"), "NEW")])
            receipt = update(writer.receipts).where(writer.receipts.c.batch_id == 2)
            if change == "old_array":
                writer.connection.execute(receipt.values(fields=["order_no", "description"]))
            elif change == "missing_layout":
                writer.connection.execute(receipt.values(
                    fields={"columns": ["order_no", "description"], "physical": "missing_layout"},
                ))
            writer.connection.commit()
        reader.require_batches(target, (2,))
        if change == "missing_layout":
            with pytest.raises(ValueError, match="物理布局不存在"):
                list(reader.rows(target, ("order_no", "description"), (2,)))
        else:
            assert list(reader.rows(target, ("order_no", "description"), (2,))) == [("NEW", "新增")]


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
