"""AC-02：同一空间独立签发、查询、对照与重算异构指标。"""

from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

import duckdb
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app.infra.minio_client import LocalFsStorageProvider
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion.migrate_legacy_raw import migrate_source
from app.modules.ingestion.models import IngestionBatch
from app.modules.system.models import utc_now
from tests.test_ontology_mapping_contract import activate, land_sheet, landed_mapping
from tests.test_ontology_objects_contract import client_admin  # noqa: F401 - 同一双库测试入口
from tests.test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    role_payload,
)

METRICS = f"{API}/ontology/metrics"


@contextmanager
def capture_version_reads(engine: Engine) -> Iterator[list[str]]:
    statements: list[str] = []

    def record(_connection, _cursor, statement, _parameters, _context, _executemany):
        if "ontology_metric_version" in statement:
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_ac02_independent_signed_metrics_and_same_day_revisions(
    client_admin: tuple[TestClient, str],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, token = client_admin
    workspace = create_workspace(client, token, "metric-factory", "多指标工厂")["id"]
    admin = headers(token, workspace)
    specs = client.get(f"{METRICS}/specs", headers=admin)
    assert_status(specs, 200)
    assert {row["code"] for row in specs.json()} >= {"delivered_quantity", "contract_value", "net_receipts"}
    sales = create_department(client, admin, "销售部")["id"]
    accounting = create_department(client, admin, "财务部")["id"]
    role = create_role(client, admin, role_payload("ALL", permissions=[
        "ontology:ruling:read", "ontology:ruling:confirm",
    ]))["id"]
    user = create_employee(client, admin, employee_payload("approver", accounting, role))["id"]
    approver = headers(login(client, "approver", EMPLOYEE_PASSWORD)["access_token"], workspace)
    draft = landed_mapping(client, admin, merged=False)
    fields = ["shipment_no", "sales_order_no", "shipped_date", "shipped_quantity", "customer_signed_at", "signed_quantity"]
    shipment_id = land_sheet(client, admin, "metrics_dispatch", fields, [
        ("SH-01", "0007", "2026-05-11", 30, "2026-05-12", 25),
    ])
    land_sheet(client, admin, "payments", ["payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount"], [
        ("PAY-REF-01", "INV-01", "HT-01", "2026-05-13", "-20.01"),
    ])
    draft["bindings"] = [binding for binding in draft["bindings"] if binding["object"] != "shipments"] + [{
        "object": "shipments", "kind": "main", "source": {"table_name": "raw_metrics_dispatch"},
        "fields": {field: field for field in fields},
    }]
    activate(client, admin, draft)

    def create(metric: str, first: str, second: str, batch_id=None) -> str:
        result = client.post(METRICS, headers=admin, json={
            "metric_code": metric, "name": metric, "owner_user_id": user, "batch_id": batch_id,
            "positions": [{"department_id": sales, "candidate": first}, {"department_id": accounting, "candidate": second}],
        })
        assert_status(result, 201)
        return f"{METRICS}/{result.json()['id']}"

    def confirm(url: str, candidate: str, revision: int):
        result = client.post(f"{url}/versions", headers=approver, json={
            "candidate": candidate, "effective_on": "2026-05-01", "expected_version": revision,
        })
        assert_status(result, 201)
        return result.json()

    shipment = create("delivered_quantity", "shipped_quantity", "signed_quantity", shipment_id)
    contract = create("contract_value", "signed_amount", "positive_signed_amount")
    receipt = create("net_receipts", "net_amount", "positive_receipts")
    first_version = confirm(shipment, "shipped_quantity", 0)
    confirm(contract, "signed_amount", 0)
    confirm(receipt, "net_amount", 0)
    issued = client.post(f"{shipment}/snapshots", headers=admin, json={"business_date": "2026-05-31"})
    assert_status(issued, 201)
    second_version = confirm(shipment, "signed_quantity", 1)
    assert second_version["previous_candidate"] == "shipped_quantity"
    assert second_version["version"] == 2
    assert second_version["previous_expression"] == "sum(shipped_quantity,shipped_date)"
    assert second_version["expression"] == "sum(signed_quantity,customer_signed_at)"

    def series(*urls: str):
        result = client.post(f"{METRICS}/series", headers=approver, json={
            "card_ids": [int(url.rsplit("/", 1)[1]) for url in urls],
            "start_on": "2026-05-01", "end_on": "2026-05-31",
        })
        assert_status(result, 200)
        return result.json()

    (signed,) = series(shipment)
    assert signed["unit"] == "件"
    assert signed["candidate"] == "signed_quantity"
    assert signed["points"] == [{"date": "2026-05-12", "value": "25", "evidence_count": 1}]
    signed_contract, cash = series(contract, receipt)
    assert [row["unit"] for row in (signed_contract, cash)] == ["元", "元"]
    assert [row["points"][0]["value"] for row in (signed_contract, cash)] == ["600", "279.99"]
    assert [row["date_field"] for row in (signed_contract, cash)] == ["signed_date", "payment_date"]
    assert all(row["data_cutoff"] for row in (signed_contract, cash))

    historical = client.post(f"{shipment}/snapshots", headers=admin, json={
        "business_date": "2026-05-31", "version_id": first_version["id"],
    })
    assert_status(historical, 201)
    assert historical.json()["result"]["points"] == [{"date": "2026-05-11", "value": "30", "evidence_count": 1}]
    repeated = client.post(f"{shipment}/snapshots", headers=admin, json={"business_date": "2026-05-31"})
    assert_status(repeated, 201)
    assert repeated.json() == issued.json()
    filtered = client.get(f"{shipment}/snapshots", headers=approver, params={"status": "recalculated"})
    assert_status(filtered, 200)
    assert filtered.json() == [historical.json()]
    deactivated = client.put(shipment, headers=admin, json={"name": "停用交付", "active": False})
    assert_status(deactivated, 200)
    assert_status(client.post(f"{shipment}/snapshots", headers=admin, json={"business_date": "2026-06-01"}), 409)
    existing = client.post(f"{shipment}/snapshots", headers=admin, json={"business_date": "2026-05-31"})
    assert_status(existing, 201)
    assert existing.json() == issued.json()
    audits = client.get(f"{API}/system/audit-logs", headers=admin, params={"action": "ontology.metric.edit"})
    assert_status(audits, 200)
    assert audits.json()[0]["diff"] == {
        "before": {"name": "delivered_quantity", "active": True}, "after": {"name": "停用交付", "active": False},
    }
    choices = client.get(f"{METRICS}/series-options", headers=approver, params={"q": "net_receipts", "limit": 1})
    assert_status(choices, 200)
    assert choices.headers["X-Total-Count"] == "1"
    assert choices.json() == [{"id": int(receipt.rsplit("/", 1)[1]), "name": "net_receipts", "unit": "元"}]
    assert len(client.get(f"{shipment}/versions", headers=approver).json()) == 2
    other = create_workspace(client, token, "metric-foreign", "其他工厂")["id"]
    assert_status(client.get(shipment, headers=headers(token, other)), 404)
    app = client.app
    assert isinstance(app, FastAPI)
    now = utc_now()
    with app.state.session_factory.begin() as db:
        batch = IngestionBatch(workspace_id=workspace, source_system="台账同步", target_table="raw_contracts",
                               row_count=1, status="completed", created_at=now)
        db.add(batch)
        db.flush()
        batch_id = batch.id
        RawWorkspace(db.connection(), workspace).land(
            "raw_contracts", ("contract_no", "contract_amount"), batch_id, "台账同步", now,
            [(('HT-NODATE', '32.01'), 'HT-NODATE')],
        )
    incomplete = client.post(METRICS, headers=admin, json={
        "metric_code": "contract_value", "name": "缺少签订日的批次", "owner_user_id": user, "batch_id": batch_id,
        "positions": [{"department_id": sales, "candidate": "signed_amount"},
                      {"department_id": accounting, "candidate": "positive_signed_amount"}],
    })
    assert_status(incomplete, 422)

    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["contract_no", "contract_amount", "signed_date"])
    sheet.append(["HT-XLSX-EMPTY", None, "2026-05-16"])
    with BytesIO() as stream:
        book.save(stream)
        xlsx = stream.getvalue()
    archives = tmp_path / "legacy-archives"
    storage = LocalFsStorageProvider(archives)
    backup = tmp_path / "legacy-contracts.duckdb"
    samples = [
        (
            "HT-CSV-EMPTY", None, "2026-05-16", "已登记.CSV",
            b"contract_no,contract_amount,signed_date\nHT-CSV-EMPTY,,2026-05-16\n",
        ),
        ("HT-XLSX-EMPTY", None, "2026-05-16", "已登记.xlsx", xlsx),
        ("HT-FILE-NODATE", "32.01", None, "缺列.csv", b"contract_no,contract_amount\nHT-FILE-NODATE,32.01\n"),
        ("HT-SYNC-NODATE", "32.01", None, None, None),
        ("HT-SYNC-DATED", "3.14", "2026-05-16", None, None),
    ]
    batch_ids: dict[str, int] = {}
    with app.state.session_factory.begin() as db, duckdb.connect(str(backup), config={"threads": "1"}) as legacy:
        legacy.execute(
            "CREATE TABLE raw_contracts (source_system VARCHAR, raw_doc_no VARCHAR, ingest_batch_id BIGINT, "
            "ingested_at TIMESTAMP, contract_no VARCHAR, contract_amount VARCHAR, signed_date VARCHAR)"
        )
        for number, amount, signed_on, filename, content in samples:
            batch = IngestionBatch(
                workspace_id=workspace, source_system="历史台账", target_table="raw_contracts",
                row_count=1, status="completed", created_at=now, filename=filename,
            )
            db.add(batch)
            db.flush()
            batch_ids[number] = batch.id
            legacy.execute("INSERT INTO raw_contracts VALUES (?, ?, ?, ?, ?, ?, ?)", [
                "历史台账", number, batch.id, now, number, amount, signed_on,
            ])
            if filename is not None and content is not None:
                storage.put("raw-uploads", workspace, f"{batch.id}/original{Path(filename).suffix.lower()}", content)
    with app.state.session_factory.begin() as db:
        assert migrate_source(db, workspace, backup, archives) == (len(samples), 0, 0)

    for number in ("HT-FILE-NODATE", "HT-SYNC-NODATE"):
        assert_status(client.post(METRICS, headers=admin, json={
            "metric_code": "contract_value", "name": number, "owner_user_id": user, "batch_id": batch_ids[number],
            "positions": [{"department_id": sales, "candidate": "signed_amount"},
                          {"department_id": accounting, "candidate": "positive_signed_amount"}],
        }), 422)
    create("contract_value", "signed_amount", "positive_signed_amount", batch_ids["HT-SYNC-DATED"])
    for number in ("HT-CSV-EMPTY", "HT-XLSX-EMPTY"):
        old_card = create("contract_value", "signed_amount", "positive_signed_amount", batch_ids[number])
        preview = client.get(f"{old_card}/preview", headers=approver, params={
            "candidate": "signed_amount", "start_on": "2026-05-01", "end_on": "2026-05-31",
        })
        assert_status(preview, 200)
        assert preview.json()["missing_rows"] == 1
        assert preview.json()["points"] == [{"date": "2026-05-16", "value": None, "evidence_count": 0}]


def test_ac02_custom_metric_uses_submitted_form_and_pins_definition(client_admin: tuple[TestClient, str]) -> None:  # noqa: F811
    client, token = client_admin
    workspace = create_workspace(client, token, "meter-factory", "计量工厂")["id"]
    admin = headers(token, workspace)
    department = create_department(client, admin, "计量室")["id"]
    role = create_role(client, admin, role_payload("ALL", permissions=[
        "ontology:ruling:read", "ontology:ruling:confirm", "ontology:object:read",
    ]))["id"]
    observer = create_role(client, admin, {**role_payload("ALL", permissions=["ontology:ruling:read"]),
                                          "code": "metric-reader"})["id"]
    owner = create_employee(client, admin, employee_payload("quality-owner", department, role))["id"]
    create_employee(client, admin, employee_payload("metric-observer", department, observer))
    approved = headers(login(client, "quality-owner", EMPLOYEE_PASSWORD)["access_token"], workspace)
    ungranted = headers(login(client, "metric-observer", EMPLOYEE_PASSWORD)["access_token"], workspace)
    object_ = client.post(f"{API}/ontology/objects", headers=admin, json={
        "code": "maintenance", "name": "维修工时", "capabilities": ["Supplementable", "RulableMetric"],
        "fields": [
            {"code": "work_order", "name": "工单", "kind": "text", "required": True},
            {"code": "hours", "name": "工时", "kind": "number", "required": True},
            {"code": "ended_on", "name": "完工日", "kind": "date", "required": True},
        ], "form_fields": ["work_order", "hours", "ended_on"],
    })
    assert_status(object_, 201)
    form = f"{API}/ontology/forms/{object_.json()['id']}/entries"
    for number, hours in (("M-3", "1.01"), ("M-4", "2.04"), ("M-4", "2.04")):
        entry = client.post(form, headers=admin, json={"object_version": 1, "values": {
            "work_order": number, "hours": hours, "ended_on": "2026-12-01",
        }})
        assert_status(entry, 201)
    spec = {
        "code": "service_hours", "version": 1, "label": "维修工时", "object_code": "maintenance", "unit": "小时",
        "deduplicate_by": ["work_order"], "evidence_fields": ["work_order"],
        "candidates": [{"code": "actual", "label": "按已填实耗工时合计", "expression": "sum(hours,ended_on)"}],
    }
    assert_status(client.post(f"{METRICS}/specs", headers=admin, json={
        **spec, "candidates": [{**spec["candidates"][0], "expression": "SELECT hours FROM maintenance"}],
    }), 422)
    assert_status(client.post(f"{METRICS}/specs", headers=admin, json=spec), 201)
    card = client.post(METRICS, headers=admin, json={
        "metric_code": "service_hours", "name": "总工时", "owner_user_id": owner,
        "positions": [{"department_id": department, "candidate": "actual"}],
    })
    assert_status(card, 201)
    id_ = card.json()["id"]
    assert_status(client.post(f"{METRICS}/{id_}/versions", headers=approved, json={
        "candidate": "actual", "effective_on": "2026-12-01", "expected_version": 0,
    }), 201)
    revised = client.post(f"{METRICS}/specs", headers=admin, json={
        **spec, "version": 2, "candidates": [{**spec["candidates"][0], "label": "工时新声明"}],
    })
    assert_status(revised, 201)
    result = client.post(f"{METRICS}/series", headers=approved, json={
        "card_ids": [id_], "start_on": "2026-12-01", "end_on": "2026-12-31",
    })
    assert_status(result, 200)
    (curve,) = result.json()
    assert (curve["unit"], curve["spec_version"], curve["definition"]) == ("小时", 1, "按已填实耗工时合计")
    assert curve["points"] == [{"date": "2026-12-01", "value": "3.05", "evidence_count": 2}]
    app = client.app
    assert isinstance(app, FastAPI)
    for endpoint in (METRICS, f"{METRICS}/{id_}"):
        with capture_version_reads(app.state.database_engine) as reads:
            response = client.get(endpoint, headers=approved)
        assert_status(response, 200)
        data = response.json()
        assert (data[0] if isinstance(data, list) else data)["effective"]["candidate"] == "actual"
        assert len(reads) == 1
        assert "ontology_object" in reads[0]
    original = client.post(f"{METRICS}/{id_}/snapshots", headers=admin, json={"business_date": "2026-12-31"})
    assert_status(original, 201)
    assert_status(client.get(f"{METRICS}/{id_}", headers=ungranted), 404)
    assert_status(client.get(f"{METRICS}/{id_}/versions", headers=ungranted), 404)
    assert_status(client.get(f"{METRICS}/{id_}/snapshots", headers=ungranted), 404)
    assert_status(client.get(f"{METRICS}/{id_}/preview", headers=ungranted, params={
        "candidate": "actual", "start_on": "2026-12-01", "end_on": "2026-12-31",
    }), 404)
    assert_status(client.post(f"{METRICS}/series", headers=ungranted, json={
        "card_ids": [id_], "start_on": "2026-12-01", "end_on": "2026-12-31",
    }), 404)
    assert all(row["code"] != "service_hours" for row in client.get(f"{METRICS}/specs", headers=ungranted).json())
    log = client.get(f"{API}/system/audit-logs", headers=admin, params={"action": "ontology.form.submit"})
    assert_status(log, 200)
    assert log.json()[0]["diff"] == {
        "before": {}, "after": {"object_id": object_.json()["id"], "object_version": 1},
    }
    signs = client.get(f"{API}/system/audit-logs", headers=admin, params={"action": "ontology.metric.confirm"})
    assert_status(signs, 200)
    assert set(signs.json()[0]["diff"]["after"]) == {"version_id", "version", "effective_on"}
    for kind, expected in (
        ("object_version", "维修工时"), ("form_entry", "工单"), ("metric_spec", "维修工时"),
        ("metric_card", "总工时"), ("metric_version", "按已填实耗工时合计"),
        ("metric_snapshot", "3.05"),
    ):
        history = client.get(f"{API}/workspaces/{workspace}/history", headers=admin, params={"kind": kind, "limit": 20})
        assert_status(history, 200)
        items = history.json()["items"]
        assert items, kind
        unauthorized_history = client.get(f"{API}/workspaces/{workspace}/history", headers=ungranted, params={"kind": kind})
        assert_status(unauthorized_history, 200)
        assert unauthorized_history.json()["items"] == []
        for item in items:
            detail = client.get(item["detail_url"], headers=admin)
            assert_status(detail, 200)
            rows = detail.json()
            exact = [row for row in (rows if isinstance(rows, list) else [rows]) if row["id"] == item["id"]]
            assert len(exact) == 1, kind
            assert expected in detail.text, kind
            if kind == "form_entry":
                assert exact[0]["object_id"] == item["parent_id"]
                assert exact[0]["field_labels"]["work_order"] == "工单"
            if kind == "metric_spec":
                assert_status(client.get(item["detail_url"], headers=ungranted), 404)
