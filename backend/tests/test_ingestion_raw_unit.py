import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion.connectors_db import (
    SourceInputError,
    connection_url,
    readonly_query,
    sqlite_rows,
)
from app.modules.ingestion.loader_raw import normalize_rows, parse_upload
from app.modules.ingestion.schemas import DbType
from tests.raw_warehouse_support import raw_at, rows_at
from tests.test_ingestion_raw_contract import (
    BATCHES,
    CDE_LIST,
    DATASOURCES,
    FIXTURE_DIR,
    SOURCE_SYSTEM,
    UPLOADS,
    XLSX_MIME,
    OpenClient,
    csv_orders,
    tabular_records,
    upload,
    xlsx_grids,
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
    grids = parse_upload("orders.csv", b"order_no,amount\n, -5 \n,0\n0007,42\n")
    _, normalized = normalize_rows(grids, "order_no")
    assert normalized == [(("", " -5 "), "row:1"), (("", "0"), "row:2"), (("0007", "42"), "0007")]


def test_excel_primary_column_outranks_customer_reference_and_keeps_missing_key_visible() -> None:
    grids = [
        (
            ["customer_no", "shipment_no", "sales_order_no"],
            [
                ("C-01", "SH-01", "0007"),
                ("C-02", None, "0012"),
            ],
        ),
        (["customer_no", "sales_order_no", "shipment_no"], [("C-03", "0020", "SH-03")]),
    ]
    _, rows = normalize_rows(grids, None, excel=True)
    assert [doc_no for _, doc_no in rows] == ["SH-01", "row:2", "0020"]


@pytest.mark.parametrize(
    "header", ["ingest_batch_id", "bad-name", '"doc,number"', "order_no,Order_No"]
)
def test_upload_rejects_reserved_invalid_and_case_duplicate_columns(header: str) -> None:
    with pytest.raises(ValueError):
        parse_upload("orders.csv", f"{header}\n1\n".encode())


@pytest.mark.parametrize("doc_no_column", [None, "customer_no"], ids=["automatic", "explicit"])
def test_whole_otc_workbook_preserves_each_sheets_document_trace(
    open_client: OpenClient, isolated_env: dict[str, str], doc_no_column: str | None
) -> None:
    fixture = FIXTURE_DIR / "otc-workbook.xlsx"
    content = fixture.read_bytes()
    data = {"source_system": SOURCE_SYSTEM, "target_table": "raw_otc_whole_book"}
    if doc_no_column is not None:
        data["doc_no_column"] = doc_no_column
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        started = datetime.now(UTC).replace(tzinfo=None)
        response = client.post(
            UPLOADS,
            headers=headers(token, workspace),
            data=data,
            files={"file": (fixture.name, content, XLSX_MIME)},
        )
        finished = datetime.now(UTC).replace(tzinfo=None)
        assert response.status_code == 201
        batch = response.json()
        assert batch["row_count"] == 45

    document_columns = {
        "customers": "customer_no",
        "contracts": "contract_no",
        "opportunities": "opportunity_no",
        "sales_orders": "sales_order_no",
        "work_orders": "work_order_no",
        "production_allocations": "allocation_no",
        "shipments": "shipment_no",
        "invoices": "invoice_no",
        "payments": "payment_no",
    }
    for sheet, column in tuple(document_columns.items()):
        document_columns[f"hx_{sheet}"] = column
    document_columns["hx_missing_receipt"] = "shipment_no"
    columns = tuple(dict.fromkeys(document_columns.values()))
    sheets = xlsx_grids(content)
    assert set(sheets) == set(document_columns)
    expected = Counter()
    line = 0
    for sheet, grid in sheets.items():
        document_key = document_columns[sheet]
        for row in tabular_records(grid):
            line += 1
            assert row[document_key], (sheet, line)
            trace = row.get(doc_no_column or document_key) or f"row:{line}"
            expected[(*[row.get(column) or None for column in columns], trace)] += 1

    with raw_at(isolated_env, workspace) as raw:
        records = rows_at(
            raw,
            "raw_otc_whole_book",
            (*columns, "raw_doc_no", "source_system", "ingest_batch_id", "ingested_at"),
        )

    assert line == len(records) == 45
    assert Counter(row[:-3] for row in records) == expected
    assert {(row[-3], row[-2]) for row in records} == {(SOURCE_SYSTEM, batch["batch_id"])}
    [ingested_at] = {row[-1] for row in records}
    assert started <= ingested_at <= finished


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
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(*_: object) -> None:
        raise OSError("fixture warehouse failure")

    monkeypatch.setattr(RawWorkspace, "land", unavailable)
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        auth = headers(token, workspace)
        result = upload(client, auth, "orders.csv", csv_orders([("0007", "客户甲", "")]))
        assert result.status_code == 503
        [batch] = client.get(BATCHES, headers=auth).json()
        assert batch["status"] == "failed" and batch["row_count"] == 0
        assert batch["storage_key"].startswith(f"raw-uploads/{workspace}/")


@pytest.mark.parametrize(
    ("db_type", "uri", "driver", "query"),
    [
        (
            "mssql",
            "mssql://reader@example.invalid/erp",
            "mssql+pymssql",
            "SELECT TOP 10 [单号] FROM dbo.orders",
        ),
        (
            "mysql",
            "mysql://reader@example.invalid/erp",
            "mysql+pymysql",
            "SELECT `单号` FROM orders LIMIT 10",
        ),
        (
            "oracle",
            "oracle://reader@example.invalid/?service_name=erp",
            "oracle+oracledb",
            'SELECT "单号" FROM orders FETCH FIRST 10 ROWS ONLY',
        ),
    ],
)
def test_ac01_uses_locked_pure_drivers_and_validates_source_dialect(
    db_type: DbType,
    uri: str,
    driver: str,
    query: str,
) -> None:
    url, _ = connection_url(db_type, uri)
    assert url.drivername == driver
    assert readonly_query(query, db_type)

    with pytest.raises(SourceInputError, match="只读查询"):
        readonly_query("UPDATE orders SET note = '测试'", db_type)


def test_ac01_oracle_increment_keeps_raw_driver_identifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from pydantic import SecretStr

    from app.core.config import Settings
    from app.modules.ingestion import connectors_db

    native = MagicMock()
    result = native.exec_driver_sql.return_value.__enter__.return_value
    result.cursor.description = [("CHANGEID",)]
    result.keys.return_value = ["changeid"]
    result.fetchmany.side_effect = [[(21,)], [(22,)]]

    @contextmanager
    def mock_connection(*_args, **_kwargs):
        yield native

    monkeypatch.setattr(connectors_db, "_source_connection", mock_connection)
    settings = Settings(
        database_url=SecretStr("sqlite:///:memory:"), app_secret_encryption_key=SecretStr("fixture")
    )
    args = (
        settings,
        1,
        "oracle",
        "oracle://reader@mock.invalid/?service_name=erp",
        "",
        "SELECT changeid FROM orders",
        "changeid",
    )
    first, cursor = connectors_db.fetch_increment(*args, None, allow_local_fixture=False)
    assert first[1] == [(21,)] and cursor == connectors_db.IntegerCursor("CHANGEID", 21)
    second, _ = connectors_db.fetch_increment(*args, cursor, allow_local_fixture=False)
    assert second[1] == [(22,)]
    assert 'source_rows."CHANGEID" > 21' in native.exec_driver_sql.call_args.args[0]
