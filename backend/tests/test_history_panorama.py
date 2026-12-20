from time import perf_counter

import pytest
from fastapi import FastAPI
from knowledge_qa_support import qa_database
from sqlalchemy import event, text
from test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    OpenClient,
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

from app.modules.system.models import AuditLog
from tests.sqlite_case_template import PreparedAdminClient
from tests.test_ontology_mapping_contract import activate, land_sheet, landed_mapping


def test_audit_history_has_a_filtered_total_even_on_an_empty_page(
    prepared_admin_client: PreparedAdminClient,
) -> None:
    with prepared_admin_client() as (client, token):
        first = create_workspace(client, token, "history-first", "历史测试一厂")
        other = create_workspace(client, token, "history-other", "历史测试二厂")
        app = client.app
        assert isinstance(app, FastAPI)
        with app.state.session_factory() as db:
            db.add_all([
                AuditLog(workspace_id=first["id"], action="ingestion.batch.completed", resource_id=8),
                AuditLog(workspace_id=first["id"], action="ingestion.batch.completed", resource_id=9),
                AuditLog(workspace_id=other["id"], action="ingestion.batch.completed", resource_id=10),
            ])
            db.commit()
        first_auth = headers(token, first["id"])
        expected = {"limit": 1, "offset": 2}
        response = client.get(
            f"{API}/workspaces/{first['id']}/history",
            headers=first_auth,
            params={**expected, "category": "audit", "status": "ingestion.batch.completed"},
        )
        assert response.status_code == 200
        assert response.json() == {"items": [], "total": 2, **expected}
        response = client.get(
            f"{API}/system/audit-logs",
            headers=first_auth,
            params={**expected, "action": "ingestion.batch.completed"},
        )
        assert response.status_code == 200
        assert response.json() == []
        assert response.headers["X-Total-Count"] == "2"


@pytest.mark.slow
def test_contract_and_history_paginate_100k_postgres(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with qa_database() as url:
        monkeypatch.setenv("DATABASE_URL", url)
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "history-perf", "历史性能测试厂")
            auth = headers(token, workspace["id"])
            mapping = landed_mapping(client, auth, merged=False)
            batch = land_sheet(
                client, auth, "contracts", ["contract_no", "customer_no", "contract_type",
                "signed_date", "contract_amount"],
                [(f"PG-{row:06d}", "C-01", "direct", "2026-12-01", "1250.01")
                 for row in range(100_000)],
            )
            activate(client, auth, mapping)
            contracts_url = f"{API}/knowledge/contracts"
            history_url = f"{API}/workspaces/{workspace['id']}/history"
            app = client.app
            assert isinstance(app, FastAPI)
            timings = []

            def start_sql(conn, cursor, statement, parameters, context, executemany):
                context.history_test_started = perf_counter()

            def end_sql(conn, cursor, statement, parameters, context, executemany):
                timings.append((perf_counter() - context.history_test_started, statement.split()[0]))

            event.listen(app.state.database_engine, "before_cursor_execute", start_sql)
            event.listen(app.state.database_engine, "after_cursor_execute", end_sql)
            elapsed_by_page = []
            for path, params in (
                (contracts_url, {"source_batch_id": batch, "signed_from": "2026-12-01"}),
                (history_url, {"category": "business", "kind": "contract", "q": "PG-"}),
            ):
                for offset in (0, 99_980, 100_000):
                    timings.clear()
                    started = perf_counter()
                    response = client.get(path, headers=auth, params={**params, "offset": offset})
                    elapsed = perf_counter() - started
                    sql_total = sum(item[0] for item in timings)
                    slowest = sorted(timings, reverse=True)[:4]
                    print(f"PG16 {path} offset={offset} seconds={elapsed:.6f} "
                          f"SQL={sql_total:.6f} calls={len(timings)} slowest={slowest}")
                    elapsed_by_page.append(elapsed)
                    assert response.status_code == 200
                    if path == contracts_url:
                        items, total = response.json(), int(response.headers["X-Total-Count"])
                    else:
                        items, total = response.json()["items"], response.json()["total"]
                    assert total == 100_000
                    assert len(items) == (0 if offset == 100_000 else 20)
            assert max(elapsed_by_page) <= 1.0

            other = create_workspace(client, token, "history-perf-other", "历史性能隔离厂")
            denied_headers = headers(token, other["id"])
            denied = client.get(history_url, headers=denied_headers, params={"category": "business"})
            assert denied.status_code == 403
            assert "total" not in denied.json()
            department = create_department(client, auth, "普通销售")
            role = create_role(client, auth, role_payload(
                "SELF_ONLY", permissions=["ontology:mapping:read", "knowledge:read"],
            ))
            create_employee(client, auth, employee_payload(
                "history-perf-sales", department["id"], role["id"],
            ))
            sales = headers(
                login(client, "history-perf-sales", EMPLOYEE_PASSWORD)["access_token"], workspace["id"],
            )
            forbidden = client.get(contracts_url, headers=sales)
            assert forbidden.status_code == 403 and "X-Total-Count" not in forbidden.headers
            hidden = client.get(history_url, headers=sales, params={
                "category": "business", "kind": "contract", "offset": 99980,
            })
            assert hidden.status_code == 200 and hidden.json()["total"] == 0

            with app.state.session_factory() as db:
                db.execute(text("""
                    INSERT INTO sys_audit_log (workspace_id, action, resource_id, created_at)
                    SELECT :workspace, CASE WHEN n % 10 = 0 THEN 'history.perf.other'
                        ELSE 'history.perf.primary' END, n,
                        TIMESTAMP '2026-12-01 00:00:00' + n * INTERVAL '1 second'
                    FROM generate_series(1, 100000) AS n
                """), {"workspace": workspace["id"]})
                db.commit()
            for path, filters in (
                (f"{API}/system/audit-logs", {
                    "action": "history.perf.primary", "start_at": "2026-12-01T00:00:00Z",
                }),
                (history_url, {
                    "category": "audit", "status": "history.perf.primary", "from": "2026-12-01T00:00:00Z",
                }),
            ):
                for offset in (0, 89980, 90000):
                    started = perf_counter()
                    response = client.get(path, headers=auth, params={**filters, "limit": 20, "offset": offset})
                    elapsed = perf_counter() - started
                    print(f"PG16 audit {path} offset={offset} count=90000 seconds={elapsed:.6f}")
                    assert response.status_code == 200
                    if path == history_url:
                        items, total = response.json()["items"], response.json()["total"]
                    else:
                        items, total = response.json(), int(response.headers["X-Total-Count"])
                    assert total == 90000
                    assert len(items) == (0 if offset == 90000 else 20)
                    assert elapsed <= 1.0


@pytest.mark.slow
def test_contract_filters_preserve_unicode_names_and_iso_dates_in_postgres(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with qa_database() as url:
        monkeypatch.setenv("DATABASE_URL", url)
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "history-filter", "合同字段口径验证厂")
            auth = headers(token, workspace["id"])
            mapping = landed_mapping(client, auth, merged=False)
            land_sheet(client, auth, "customers", ["customer_no", "customer_name"], [
                ("C-GERMAN", "Straße 汉字"),
            ])
            land_sheet(client, auth, "contracts", [
                "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
            ], [
                ("ISO-WEEK", "C-GERMAN", "direct", "2026-W49-1", 100),
                ("ISO-COMPACT", "C-GERMAN", "direct", "20261130", 100),
                ("ISO-STAMP", "C-GERMAN", "direct", "2026-11-30T12:30:00+08:00", 100),
                ("INVALID-TAIL", "C-GERMAN", "direct", "2026-11-30无效尾缀", 100),
                ("INVALID-DAY", "C-GERMAN", "direct", "2026-11-31", 100),
            ])
            activate(client, auth, mapping)
            page = client.get(f"{API}/knowledge/contracts", headers=auth, params={
                "customer_name": "STRASSE", "signed_from": "2026-11-30", "signed_to": "2026-11-30",
            })
            assert page.status_code == 200
            assert page.headers["X-Total-Count"] == "3"
            assert [row["contract_no"] for row in page.json()] == ["ISO-COMPACT", "ISO-STAMP", "ISO-WEEK"]
