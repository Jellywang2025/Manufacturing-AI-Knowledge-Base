import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.modules.ingestion.connectors_db import (
    SourceInputError,
    connection_url,
    readonly_query,
    sqlite_rows,
)
from app.modules.ingestion.loader_raw import normalize_rows, parse_upload
from tests.test_ingestion_raw_contract import (
    BATCHES,
    CDE_LIST,
    DATASOURCES,
    SOURCE_SYSTEM,
    OpenClient,
    csv_orders,
    upload,
)
from tests.test_system_contract import (
    EMPLOYEE_PASSWORD,
    admin_token,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    role_payload,
)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1; SELECT 2",
        "SELECT/* comment */1",
        "-- comment\nSELECT 1",
        "WITH x AS (DELETE FROM orders RETURNING *) SELECT * FROM x",
        "SELECT * INTO orders FROM other_orders",
        "SELECT * FROM pragma_table_info('orders')",
        "SELECT pg_notify('channel', 'message')",
        "SELECT public.nextval('sequence')",
        "WITH orders AS (SELECT 1 AS id) SELECT id, side_effect(id) AS reason FROM orders",
        "WITH stage AS (WITH orders AS (SELECT 1 AS id) SELECT id, side_effect(id) AS flag FROM orders) SELECT * FROM stage",
        "SELECT public.filter(order_no) FROM orders",
        "WITH orders AS (SELECT 1) REPLACE INTO orders VALUES (2)",
    ],
)
def test_only_single_readonly_query_is_accepted(query: str) -> None:
    with pytest.raises(SourceInputError):
        readonly_query(query)


def test_readonly_sqlite_keeps_literal_text_and_rejects_non_query_functions(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("CREATE TABLE orders (doc_no TEXT, note TEXT)")
        db.execute("INSERT INTO orders VALUES ('0007', '正常')")
    query = "WITH recent AS (SELECT doc_no FROM orders) SELECT doc_no, 'a;--b' FROM recent;"
    assert sqlite_rows(source, readonly_query(query))[1] == [("0007", "a;--b")]
    with pytest.raises(SourceInputError):
        sqlite_rows(source, "PRAGMA user_version=99")


def test_readonly_query_accepts_cte_columns_and_common_functions(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    with closing(sqlite3.connect(source)):
        pass
    query = (
        "WITH incoming(id) AS (SELECT 'a07') SELECT replace(id, 'a', '0') AS doc_no FROM incoming"
    )
    assert sqlite_rows(source, readonly_query(query))[1] == [("007",)]
    assert readonly_query("SELECT array_agg(id), now() FROM orders")
    nested = "WITH stage AS (WITH incoming(id) AS (SELECT '007') SELECT id FROM incoming) SELECT id FROM stage"
    assert sqlite_rows(source, readonly_query(nested))[1] == [("007",)]


def test_upload_preserves_whitespace_and_missing_keys_have_distinct_trace_ids() -> None:
    columns, rows = parse_upload("orders.csv", b"order_no,amount\n, -5 \n,0\n0007,42\n")
    normalized = normalize_rows(columns, rows, "order_no")
    assert normalized == [(("", " -5 "), "row:1"), (("", "0"), "row:2"), (("0007", "42"), "0007")]


@pytest.mark.parametrize(
    "header", ["ingest_batch_id", "bad-name", '"doc,number"', "order_no,Order_No"]
)
def test_upload_rejects_reserved_invalid_and_case_duplicate_columns(header: str) -> None:
    with pytest.raises(ValueError):
        parse_upload("orders.csv", f"{header}\n1\n".encode())


def test_postgres_connection_address_extracts_credentials_and_rejects_startup_options() -> None:
    clean, password = connection_url("postgresql", "postgresql://reader:read%40only@db:5432/erp")
    assert password == "read@only"
    assert clean.password is None
    assert clean.render_as_string() == "postgresql://reader@db:5432/erp"
    with pytest.raises(SourceInputError):
        connection_url("postgresql", "postgresql://reader@db/erp?options=-c+other_setting%3Don")


def test_enterprise_grants_allow_read_and_upload_in_own_workspace(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        other = create_workspace(client, token, "factory-b", "工厂 B")["id"]
        auth = headers(token, workspace)
        department = create_department(client, auth, "销售部")["id"]
        role = create_role(
            client,
            auth,
            role_payload(
                "ALL",
                permissions=[
                    "ingestion:read",
                    "ingestion:upload",
                ],
            ),
        )["id"]
        create_employee(client, auth, employee_payload("ingestion-reader", department, role))
        employee = login(client, "ingestion-reader", EMPLOYEE_PASSWORD)["access_token"]
        own_headers = headers(employee, workspace)
        assert client.get(CDE_LIST, headers=own_headers).status_code == 200
        result = upload(client, own_headers, "orders.csv", csv_orders([("007", "客户甲", "")]))
        assert result.status_code == 201
        assert client.get(BATCHES, headers=own_headers).json()[0]["source_system"] == SOURCE_SYSTEM
        assert client.get(BATCHES, headers=headers(employee, other)).status_code == 403
        assert client.post(DATASOURCES, headers=own_headers, json={}).status_code == 403


def test_storage_failure_keeps_archived_input_and_failed_batch(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        auth = headers(token, workspace)
        (Path(isolated_env["DUCKDB_DATA_DIR"]) / f"{workspace}.duckdb").mkdir(parents=True)
        result = upload(client, auth, "orders.csv", csv_orders([("0007", "客户甲", "")]))
        assert result.status_code == 503
        [batch] = client.get(BATCHES, headers=auth).json()
        assert batch["status"] == "failed" and batch["row_count"] == 0
        assert batch["storage_key"].startswith(f"raw-uploads/{workspace}/")
