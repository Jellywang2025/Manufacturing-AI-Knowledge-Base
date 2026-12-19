"""AC-01 在真实 PostgreSQL 上验证多维表、体检与源头整改单。"""

import os
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy.orm import Session

from app.infra.raw_warehouse import RawFilter, RawWorkspace
from app.modules.ingestion import connectors_bitable
from tests.raw_warehouse_support import raw_at
from tests.test_data_gap_contract import GAPS, gap_payload
from tests.test_ingestion_quality_contract import (
    KNOWN_ISSUES,
    load_otc_workbook,
    quality_issues,
    run_quality_check,
)
from tests.test_ingestion_raw_contract import DATASOURCES, INGESTION, UPLOADS, Auth
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import ObjectId, OpenClient, admin_token, create_workspace, headers

pytestmark = [
    pytest.mark.slow,
    pytest.mark.usefixtures("warehouse_database"),
    pytest.mark.skipif(
        not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独占 PostgreSQL 16"
    ),
]


def _workspaces(
    client,
    env: dict[str, str],
) -> tuple[ObjectId, Auth, ObjectId, Auth]:
    token = admin_token(client, env)
    a = create_workspace(client, token, "source-a", "合成甲厂")["id"]
    b = create_workspace(client, token, "source-b", "合成乙厂")["id"]
    return a, headers(token, a), b, headers(token, b)


def test_ac01_bitable_pages_write_one_receipt_and_resume(
    isolated_env: dict[str, str],
    open_client: OpenClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    def record(key: str, stamp: int, **fields: str) -> dict:
        return {"record_id": key, "last_modified_time": stamp, "fields": fields}

    def page(items: list[dict], following: str | None = None) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "items": items,
                    "has_more": following is not None,
                    "page_token": following,
                },
            },
        )

    phase = 0
    initial = [record(f"rec{i}", 1000, name=f"行{i}") for i in range(514)]

    def fake(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "open.feishu.cn"
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            assert request.method == "POST"
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "synthetic-token"})
        assert request.method == "POST" and request.url.path.endswith("/records/search")
        assert request.headers.get("Authorization") == "Bearer synthetic-token"
        body = json.loads(request.content)
        token = request.url.params.get("page_token")
        if phase == 0:
            assert "filter" not in body
            if token is None:
                return page(initial[:500], "page2")
            assert token == "page2"
            return page([*initial[499:], record("loopback", 1000, origin="local-a")])
        assert body["filter"]["conditions"][0]["value"] == ["ExactDate", "999"]
        if phase == 1:
            return httpx.Response(503)
        return page(
            [
                initial[0],
                record("rec3", 1100, name="新名字", grade="合格"),
                record("recnew", 1000, name="同毫秒补发"),
                record("loopnext", 1100, origin="local-a"),
            ]
        )

    monkeypatch.setattr(
        connectors_bitable,
        "_client",
        lambda: httpx.Client(
            base_url="https://open.feishu.cn",
            transport=httpx.MockTransport(fake),
        ),
    )
    with open_client() as client:
        a, auth, b, other = _workspaces(client, isolated_env)
        source = client.post(
            DATASOURCES,
            headers=auth,
            json={
                "db_type": "feishu_bitable",
                "name": "合成表",
                "source_system": "合成飞书",
                "connection_uri": "feishu://cli_mock/base_mock/tbl_mock",
                "password": "mock-app-secret",
                "connector_config": {
                    "modified_field": "更新时间",
                    "fingerprint_field": "origin",
                    "source_fingerprint": "local-a",
                },
            },
        )
        assert source.status_code == 201
        assert "mock-app-secret" not in source.text and "base_mock" not in source.text
        endpoint = f"{DATASOURCES}/{source.json()['datasource_id']}/sync"
        target = {"target_table": "raw_mock_bitable"}
        first = client.post(endpoint, json=target, headers=auth)
        assert first.status_code == 201
        assert first.json()["row_count"] == 514
        assert client.post(endpoint, json=target, headers=other).status_code == 404
        phase = 1
        assert client.post(endpoint, json=target, headers=auth).status_code == 422
        phase = 2
        second = client.post(endpoint, json=target, headers=auth)
        assert second.status_code == 201 and second.json()["row_count"] == 2
        first_id, second_id = first.json()["batch_id"], second.json()["batch_id"]
        with raw_at(isolated_env, a) as raw:
            assert raw.receipt("raw_mock_bitable", first_id) == (514, None)
            assert raw.receipt("raw_mock_bitable", second_id) == (2, None)
            assert list(
                raw.rows(
                    "raw_mock_bitable",
                    ("name", "grade"),
                    [first_id, second_id],
                    relation=RawFilter("feishu_record_id", {"rec3"}),
                )
            ) == [("行3", None), ("新名字", "合格")]
        with raw_at(isolated_env, b) as raw:
            assert not raw.columns("raw_mock_bitable")


def test_ac01_pg_quality_rechecks_two_gaps_and_exports_traceable_remediation(
    isolated_env: dict[str, str],
    open_client: OpenClient,
) -> None:
    from decimal import Decimal

    from fastapi import HTTPException

    from app.modules.ingestion.remediation import build_remediation_order_payload

    with open_client() as client:
        a, auth, b, _ = _workspaces(client, isolated_env)
        for table, doc_column, csv in (
            (
                "raw_sales_orders",
                "sales_order_no",
                (b"sales_order_no,order_amount,promised_date,reviewer\nA,12.30,2026-05-23,\n"
                b"B,,2026-05-23,Sales\n"),
            ),
            (
                "raw_shipments",
                "shipment_no",
                (b"shipment_no,sales_order_no,shipped_date,customer_signed_at\n"
                b"S-A,A,2026-05-22,\nS-B,B,2026-05-22,\n"),
            ),
        ):
            upload = client.post(
                UPLOADS,
                headers=auth,
                files={"file": ("sample.csv", csv)},
                data={
                    "source_system": "合成 ERP",
                    "target_table": table,
                    "doc_no_column": doc_column,
                },
            )
            assert upload.status_code == 201
        custom = client.post(
            GAPS,
            headers=auth,
            json=gap_payload("custom")
            | {
                "target_table": "raw_sales_orders",
                "target_field": "reviewer",
            },
        )
        standard = client.post(GAPS, headers=auth, json=gap_payload("missing_receipt_date"))
        assert custom.status_code == standard.status_code == 201
        with patch.object(
            RawWorkspace, "rows", side_effect=AssertionError("质量规则必须由 PG 执行")
        ):
            run = run_quality_check(client, auth)
        assert quality_issues(run, "completeness", "raw_sales_orders", "A", "reviewer")
        assert (
            len([issue for issue in run["issues"] if issue["issue_type"] == "missing_receipt_date"])
            == 2
        )

        with raw_at(isolated_env, a) as raw, Session(raw.connection) as db:
            payload = build_remediation_order_payload(db, int(a))
            assert payload.check_id == run["id"]
            assert payload.undecidable_order_count == 2
            assert payload.risk_amount is None
            assert payload.known_risk_amount == Decimal("12.30")
            assert {item.gap_id: item.undecidable_order_count for item in payload.items} == {
                custom.json()["id"]: 1,
                standard.json()["id"]: 2,
            }
            print(f"remediation_sample={payload.model_dump_json()}")
            with pytest.raises(HTTPException, match="体检记录不存在"):
                build_remediation_order_payload(db, int(b), check_id=payload.check_id)

        for gap_id, data in (
            (custom.json()["id"], b"document_no,supplement_value\nA,Sales\n"),
            (standard.json()["id"], b"shipment_no,signed_date\nS-A,2026-05-23\nS-B,2026-05-23\n"),
        ):
            with patch.object(
                RawWorkspace, "rows", side_effect=AssertionError("复检规则必须由 PG 执行")
            ):
                response = client.post(
                    f"{GAPS}/{gap_id}/supplements",
                    headers=auth,
                    files={"file": ("supplement.csv", data)},
                )
                assert response.status_code == 201
        latest = client.get(f"{INGESTION}/quality/checks/latest", headers=auth).json()
        assert latest["id"] > run["id"]
        assert not quality_issues(latest, "completeness", "raw_sales_orders", "A", "reviewer")
        assert not [
            issue for issue in latest["issues"] if issue["issue_type"] == "missing_receipt_date"
        ]


def test_ac01_postgres_source_increment_and_rerun_keep_cursor(
    isolated_env: dict[str, str],
    open_client: OpenClient,
) -> None:
    import psycopg
    from sqlalchemy.engine import make_url

    from tests.raw_warehouse_support import isolated_raw_database

    with isolated_raw_database(os.environ["MAKB_RAW_TEST_POSTGRES_URL"]) as source_url:
        source = make_url(source_url)
        dsn = source.set(drivername="postgresql").render_as_string(hide_password=False)
        with psycopg.connect(dsn, autocommit=True) as erp, open_client() as client:
            erp.execute("CREATE TABLE erp_orders (change_id bigint PRIMARY KEY, order_no text)")
            erp.execute("INSERT INTO erp_orders VALUES (1, 'A'), (2, 'B')")
            workspace, auth, _, _ = _workspaces(client, isolated_env)
            payload = {
                "db_type": "postgresql",
                "name": "合成 PG",
                "source_system": "合成 ERP",
                "connection_uri": source.render_as_string(hide_password=False),
            }
            probe = client.post(f"{DATASOURCES}/test", json=payload, headers=auth)
            assert probe.status_code == 200
            connection = client.post(DATASOURCES, json=payload, headers=auth)
            assert connection.status_code == 201
            assert "connection_uri" not in connection.json()
            assert source.database and source.database not in connection.text
            endpoint = f"{DATASOURCES}/{connection.json()['datasource_id']}/sync"
            config = {
                "query": "WITH source AS (SELECT * FROM erp_orders) SELECT * FROM source",
                "target_table": "raw_erp_orders",
                "doc_no_column": "order_no",
                "incremental_column": "change_id",
            }
            first = client.post(endpoint, json=config, headers=auth)
            assert first.status_code == 201 and first.json()["row_count"] == 2
            erp.execute("INSERT INTO erp_orders VALUES (3, 'C')")
            second = client.post(endpoint, json=config, headers=auth)
            assert second.status_code == 201 and second.json()["row_count"] == 1
            repeat = client.post(
                f"{INGESTION}/batches/{second.json()['batch_id']}/rerun", headers=auth
            )
            assert repeat.status_code == 201 and repeat.json()["row_count"] == 1
            unchanged = client.post(endpoint, json=config, headers=auth)
            assert unchanged.status_code == 201 and unchanged.json()["row_count"] == 0
            with raw_at(isolated_env, workspace) as raw:
                assert list(
                    raw.rows("raw_erp_orders", ("order_no",), [second.json()["batch_id"]])
                ) == [("C",)]
            assert erp.execute("SELECT count(*) FROM erp_orders").fetchone() == (3,)


def test_ac01_postgres_otc_workbook_covers_existing_rule_contract(
    isolated_env: dict[str, str], open_client: OpenClient,
) -> None:
    with open_client() as client:
        _, auth, _, _ = _workspaces(client, isolated_env)
        load_otc_workbook(client, auth)
        with patch.object(RawWorkspace, "rows", side_effect=AssertionError("质量规则必须由 PG 执行")):
            run = run_quality_check(client, auth)
        for dimension, table, document, field in KNOWN_ISSUES:
            assert quality_issues(run, dimension, table, document, field)
        assert not quality_issues(run, "completeness", "raw_shipments", "SH-01", "customer_signed_at")
        assert not quality_issues(run, "accuracy", "raw_invoices", "INV-01", "invoice_amount")
