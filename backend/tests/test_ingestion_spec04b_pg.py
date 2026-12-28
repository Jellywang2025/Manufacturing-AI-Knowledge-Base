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
        conditions = body["filter"]["conditions"]
        lower = {4: "1099", 5: "1199"}.get(phase, "999")
        assert conditions[0]["value"] == ["ExactDate", lower]
        if phase == 1:
            return httpx.Response(503)
        if phase == 3:
            assert conditions[1]["value"] == ["ExactDate", "1101"]
        newly_observed = [
            record("later", 1100, name="边界新单"),
            record("future", 1200, name="更晚单"),
        ]
        return page(
            [
                initial[0],
                record("rec3", 1100, name="新名字", grade="合格"),
                record("recnew", 1000, name="同毫秒补发"),
                record("loopnext", 1100, origin="local-a"),
                *(newly_observed if phase >= 3 else ()),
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
        phase = 3
        replay = client.post(f"{INGESTION}/batches/{second_id}/rerun", headers=auth)
        assert replay.status_code == 201 and replay.json()["row_count"] == 2
        phase = 4
        next_batch = client.post(endpoint, json=target, headers=auth)
        assert next_batch.status_code == 201 and next_batch.json()["row_count"] == 2
        from datetime import UTC, datetime, timedelta
        from typing import cast

        from fastapi import FastAPI

        from app.infra.worker_queue import Queue
        from app.modules.ingestion.schedule import queue_due
        from app.worker import execute

        phase = 5
        schedule_url = endpoint.removesuffix("/sync") + "/schedule"
        configured = client.put(
            schedule_url,
            headers=auth,
            json={
                "enabled": True,
                "interval_seconds": 1,
                "sync": target | {"doc_no_column": "name"},
            },
        )
        assert configured.status_code == 200
        app = cast(FastAPI, client.app)
        when = datetime.now(UTC) + timedelta(seconds=5)
        queue = Queue(app.state.session_factory, clock=lambda: when)
        queue_due(queue)
        task = queue.claim(kinds=("datasource_sync",))
        assert task is not None
        execute(app, queue, task)
        plan = client.get(schedule_url, headers=auth).json()
        assert plan["last_run_status"] == "SUCCEEDED"
        with raw_at(isolated_env, a) as raw:
            assert raw.receipt("raw_mock_bitable", plan["last_batch_id"]) == (0, None)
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
        batch_ids = {}
        for table, doc_column, csv in (
            (
                "raw_sales_orders",
                "sales_order_no",
                (
                    b"sales_order_no,order_amount,promised_date,reviewer,contract_no\n"
                    b"A\t,1_2.30,2026-W21-6,,C-A\nB,,2026-05-23,Sales,\n"
                ),
            ),
            ("raw_contracts", "contract_no", b"contract_no,contract_type\nC-A,direct\n"),
            (
                "raw_shipments",
                "shipment_no",
                (
                    b"shipment_no,sales_order_no,shipped_date,customer_signed_at\n"
                    b"S-A,A,2026-05-22,\nS-B,B,2026-05-22,\nS-M,MISSING,2026-05-22,\n"
                ),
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
            batch_ids[table] = upload.json()["batch_id"]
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
        contract = client.post(
            GAPS,
            headers=auth,
            json=gap_payload("custom")
            | {
                "title": "合同签订日期待补",
                "target_table": "raw_contracts",
                "target_field": "signed_date",
            },
        )
        assert custom.status_code == standard.status_code == contract.status_code == 201
        with patch.object(
            RawWorkspace, "rows", side_effect=AssertionError("质量规则必须由 PG 执行")
        ):
            run = run_quality_check(client, auth)
        assert quality_issues(run, "completeness", "raw_sales_orders", "A", "reviewer")
        assert not quality_issues(run, "accuracy", "raw_sales_orders", "A", "order_amount")
        assert not quality_issues(run, "accuracy", "raw_sales_orders", "A", "promised_date")
        assert (
            len([issue for issue in run["issues"] if issue["issue_type"] == "missing_receipt_date"])
            == 3
        )

        with raw_at(isolated_env, a) as raw, Session(raw.connection) as db:
            assert list(
                raw.rows(
                    "raw_sales_orders",
                    ("sales_order_no",),
                    [batch_ids["raw_sales_orders"]],
                    relation=RawFilter("sales_order_no", {"A"}),
                    quality_text=True,
                )
            ) == [("A\t",)]
            payload = build_remediation_order_payload(db, int(a))
            assert payload.check_id == run["id"]
            assert payload.undecidable_order_count == 2
            assert payload.risk_amount is None
            assert payload.known_risk_amount == Decimal("12.30")
            assert {item.gap_id: item.undecidable_order_count for item in payload.items} == {
                custom.json()["id"]: 1,
                standard.json()["id"]: 2,
                contract.json()["id"]: 1,
            }
            contract_item = next(
                item for item in payload.items if item.gap_id == contract.json()["id"]
            )
            assert contract_item.evidence[0].related_sources[0].sales_order_no == "A"
            receipt_item = next(
                item for item in payload.items if item.gap_id == standard.json()["id"]
            )
            assert not receipt_item.order_count_complete
            assert any(
                evidence.unverified_order_nos == ["MISSING"] for evidence in receipt_item.evidence
            )
            print(f"remediation_sample={payload.model_dump_json()}")
            with pytest.raises(HTTPException, match="体检记录不存在"):
                build_remediation_order_payload(db, int(b), check_id=payload.check_id)

        custom_id = custom.json()["id"]
        reviewed = client.get(f"{GAPS}/{custom_id}", headers=auth)
        assert reviewed.status_code == 200
        custom_form = {"supplement_target_revision": reviewed.json()["supplement_target_revision"]}
        for gap_id, data in (
            (custom_id, b"document_no,supplement_value\nA,Sales\n"),
            (
                standard.json()["id"],
                (b"shipment_no,signed_date\nS-A,2026-05-23\nS-B,2026-05-23\nS-M,2026-05-23\n"),
            ),
        ):
            with patch.object(
                RawWorkspace, "rows", side_effect=AssertionError("复检规则必须由 PG 执行")
            ):
                response = client.post(
                    f"{GAPS}/{gap_id}/supplements",
                    headers=auth,
                    data=custom_form if gap_id == custom_id else None,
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
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import psycopg
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import sessionmaker

    from tests.raw_warehouse_support import isolated_raw_database, wait_for_blocked_session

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
                "query": (
                    'WITH source AS (SELECT change_id AS "ChangeID", order_no FROM erp_orders) '
                    "SELECT * FROM source"
                ),
                "target_table": "raw_erp_orders",
                "doc_no_column": "order_no",
                "incremental_column": "ChangeID",
            }
            first = client.post(endpoint, json=config, headers=auth)
            assert first.status_code == 201 and first.json()["row_count"] == 2
            erp.execute("INSERT INTO erp_orders VALUES (3, 'C')")
            second = client.post(endpoint, json=config, headers=auth)
            assert second.status_code == 201 and second.json()["row_count"] == 1
            erp.execute("INSERT INTO erp_orders VALUES (4, 'D')")
            repeat = client.post(
                f"{INGESTION}/batches/{second.json()['batch_id']}/rerun", headers=auth
            )
            assert repeat.status_code == 201 and repeat.json()["row_count"] == 1
            with patch.object(RawWorkspace, "land", side_effect=ValueError("合成落仓故障")):
                failed = client.post(endpoint, json=config, headers=auth)
            assert failed.status_code == 503
            failed_batch = client.get(f"{INGESTION}/batches", headers=auth).json()[0]
            assert failed_batch["status"] == "failed" and failed_batch["row_count"] == 0
            restored = client.post(
                f"{INGESTION}/batches/{failed_batch['batch_id']}/rerun", headers=auth
            )
            assert restored.status_code == 201 and restored.json()["row_count"] == 1
            unchanged = client.post(endpoint, json=config, headers=auth)
            assert unchanged.status_code == 201 and unchanged.json()["row_count"] == 0
            with raw_at(isolated_env, workspace) as raw:
                assert list(
                    raw.rows("raw_erp_orders", ("order_no",), [second.json()["batch_id"]])
                ) == [("C",)]
            assert erp.execute("SELECT count(*) FROM erp_orders").fetchone() == (4,)
            erp.execute("INSERT INTO erp_orders VALUES (5, 'E')")
            entered = Event()
            release = Event()
            blocker = []
            land = RawWorkspace.land

            def paused_land(raw: RawWorkspace, *args, **kwargs) -> None:
                blocker.append(
                    raw.connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
                )
                entered.set()
                assert release.wait(10)
                land(raw, *args, **kwargs)

            with patch.object(RawWorkspace, "land", paused_land), ThreadPoolExecutor(2) as pool:
                syncing = pool.submit(client.post, endpoint, json=config, headers=auth)
                try:
                    assert entered.wait(10)
                    editing = pool.submit(
                        client.put,
                        endpoint.removesuffix("/sync"),
                        headers=auth,
                        json=payload | {"name": "改名的合成 PG"},
                    )
                    with raw_at(isolated_env, workspace) as observer:
                        wait_for_blocked_session(
                            sessionmaker(observer.connection.engine), blocker[0]
                        )
                finally:
                    release.set()
                assert syncing.result(10).status_code == 201
                assert editing.result(10).status_code == 200


def test_ac01_postgres_otc_workbook_covers_existing_rule_contract(
    isolated_env: dict[str, str],
    open_client: OpenClient,
) -> None:
    from app.modules.ingestion.quality_engine import assess, read_evidence
    from app.modules.ingestion.quality_results import get_run
    from app.modules.ingestion.quality_schemas import IssueDetail

    with open_client() as client:
        workspace, auth, _, _ = _workspaces(client, isolated_env)
        load_otc_workbook(client, auth)
        with patch.object(
            RawWorkspace, "rows", side_effect=AssertionError("质量规则必须由 PG 执行")
        ):
            run = run_quality_check(client, auth)
        for dimension, table, document, field in KNOWN_ISSUES:
            assert quality_issues(run, dimension, table, document, field)
        assert not quality_issues(
            run, "completeness", "raw_shipments", "SH-01", "customer_signed_at"
        )
        assert not quality_issues(run, "accuracy", "raw_invoices", "INV-01", "invoice_amount")
        with raw_at(isolated_env, workspace) as raw, Session(raw.connection) as db:
            recorded = get_run(db, int(workspace), run["id"])
            assert recorded is not None and recorded.raw_batches
            reference = assess(*read_evidence(raw, recorded.raw_batches, {}))
        assert run["dimensions"] == [entry.model_dump() for entry in reference.dimensions()]
        assert sorted(
            IssueDetail.model_validate(issue).model_dump_json() for issue in run["issues"]
        ) == sorted(issue.model_dump_json() for issue in reference.issues)


def test_ac01_legacy_gap_binds_prior_completed_rows_and_allocation_evidence(
    isolated_env: dict[str, str],
    open_client: OpenClient,
) -> None:
    from decimal import Decimal

    from app.modules.ingestion.remediation import build_remediation_order_payload

    with open_client() as client:
        workspace, auth, _, _ = _workspaces(client, isolated_env)
        for table, key, payload in (
            (
                "raw_sales_orders",
                "sales_order_no",
                b"sales_order_no,product_code,order_amount,reviewer\nA,P,1.25,\nB,P,2,Staff\nX,Q,99,Staff\n",
            ),
            (
                "raw_work_orders",
                "work_order_no",
                b"work_order_no,product_code,production_mode,completed_quantity\nW\t,,merged,8\n",
            ),
            (
                "raw_production_allocations",
                "allocation_no",
                b"allocation_no,work_order_no,sales_order_no,allocated_quantity\nD1,W,A,1\nD2,W,X,1\n",
            ),
        ):
            uploaded = client.post(
                UPLOADS,
                headers=auth,
                files={"file": ("sample.csv", payload)},
                data={"source_system": "合成 ERP", "target_table": table, "doc_no_column": key},
            )
            assert uploaded.status_code == 201
        custom = client.post(GAPS, headers=auth, json=gap_payload("custom"))
        allocation = client.post(
            GAPS, headers=auth, json=gap_payload("missing_production_allocation")
        )
        assert custom.status_code == allocation.status_code == 201
        custom_url = f"{GAPS}/{custom.json()['id']}"
        reviewed = client.get(custom_url, headers=auth)
        assert reviewed.status_code == 200
        prior = client.post(
            f"{custom_url}/supplements",
            headers=auth,
            data={"supplement_target_revision": reviewed.json()["supplement_target_revision"]},
            files={
                "file": ("earlier.csv", b"document_no,supplement_value\nA,Staff\n"),
            },
        )
        assert prior.status_code == 201
        bound = client.patch(
            custom_url,
            headers=auth,
            json={
                "target_table": "raw_sales_orders",
                "target_field": "reviewer",
            },
        )
        assert bound.status_code == 200
        product = client.post(
            GAPS,
            headers=auth,
            json=gap_payload("custom")
            | {
                "target_table": "raw_work_orders",
                "target_field": "product_code",
            },
        )
        assert product.status_code == 201
        product_url = f"{GAPS}/{product.json()['id']}"
        product_target = client.get(product_url, headers=auth)
        assert product_target.status_code == 200
        corrected = client.post(
            f"{product_url}/supplements",
            headers=auth,
            data={"supplement_target_revision": product_target.json()["supplement_target_revision"]},
            files={
                "file": ("product.csv", b"document_no,supplement_value\nW,P\n"),
            },
        )
        assert corrected.status_code == 201
        supplied = client.post(
            f"{GAPS}/{allocation.json()['id']}/supplements",
            headers=auth,
            files={
                "file": ("allocation.csv", b"work_order_no,sales_order_no,allocated_qty\nW,B,2\n"),
            },
        )
        assert supplied.status_code == 201
        run = run_quality_check(client, auth)
        assert not quality_issues(run, "completeness", "raw_sales_orders", "A", "reviewer")
        assert quality_issues(run, "alignment", "raw_work_orders", "W", "allocated_quantity")
        with raw_at(isolated_env, workspace) as raw, Session(raw.connection) as db:
            remediation = build_remediation_order_payload(db, int(workspace), run["id"])
            item = next(row for row in remediation.items if row.gap_id == allocation.json()["id"])
            assert item.undecidable_order_count == 2
            assert item.known_risk_amount == Decimal("3.25")
            assert item.risk_amount is None and not item.order_count_complete
            assert item.evidence[0].sales_order_nos == ["A", "B"]
            assert {e.sales_order_no for e in item.evidence[0].related_sources} == {"A", "B"}
