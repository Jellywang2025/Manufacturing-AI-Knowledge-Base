from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from time import perf_counter

import pytest
from fastapi import FastAPI
from knowledge_qa_support import qa_database
from sqlalchemy import delete, event, text, update
from test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    JsonObject,
    OpenClient,
    admin_token,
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

from app.core.pagination import Page
from app.modules.ingestion.models import IngestionBatch
from app.modules.sandbox import otc
from app.modules.system.models import AuditLog, DataScope, Role, RolePermission
from tests.sqlite_case_template import PreparedAdminClient
from tests.test_ontology_mapping_contract import activate, land_sheet, landed_mapping


def test_ac01_sync_batch_history_uses_business_title_and_keeps_search(prepared_admin_client):
    with prepared_admin_client() as (client, token):
        workspace = create_workspace(client, token, "history-sync-title", "同步历史厂")["id"]
        app = client.app
        assert isinstance(app, FastAPI)
        with app.state.session_factory() as db:
            db.add(IngestionBatch(
                workspace_id=int(workspace), source_system="ERP", status="completed",
                target_table="raw_supplier_deliveries_v2", row_count=1,
            ))
            db.commit()

        result = client.get(
            f"{API}/workspaces/{workspace}/history", headers=headers(token, workspace),
            params={"category": "batches", "q": "raw_supplier_deliveries_v2"},
        )
        assert_status(result, 200)
        payload = result.json()
        assert payload["total"] == 1
        (batch,) = payload["items"]
        assert batch["title"] == "落仓台账"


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


@pytest.mark.parametrize("postgres", [False, pytest.param(True, marks=pytest.mark.slow)])
def test_history_time_sort_is_global_stable_and_authorized(
    postgres: bool, open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (qa_database() if postgres else nullcontext()) as url:
        if url:
            monkeypatch.setenv("DATABASE_URL", url)
            monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
        with open_client() as client:
            root = admin_token(client, isolated_env)
            workspace = create_workspace(client, root, "sort-history", "排序历史厂")
            other = create_workspace(client, root, "sort-other", "排序隔离厂")
            fde = headers(root, workspace["id"])
            department = create_department(client, fde, "审计")
            role = create_role(client, fde, role_payload("ALL", permissions=["system:audit:read"]))
            create_employee(client, fde, employee_payload("history-sorter", department["id"], role["id"]))
            auth = headers(login(client, "history-sorter", EMPLOYEE_PASSWORD)["access_token"], workspace["id"])
            oldest = datetime(2026, 12, 1, tzinfo=UTC)
            newest = oldest + timedelta(days=1)
            action = "ingestion.batch.completed"
            app = client.app
            assert isinstance(app, FastAPI)
            with app.state.session_factory() as db:
                rows = [
                    AuditLog(workspace_id=workspace["id"], action=action, created_at=at)
                    for at in (newest, oldest, oldest)
                ]
                db.add_all([*rows, AuditLog(workspace_id=other["id"], action=action, created_at=oldest),
                            AuditLog(workspace_id=workspace["id"], action="role.update", created_at=oldest)])
                db.flush()
                latest, first, second = [row.id for row in rows]
                db.commit()

            endpoints = [
                (f"{API}/workspaces/{workspace['id']}/history", {"category": "audit", "status": action}),
                (f"{API}/system/audit-logs", {"action": action}),
            ]
            for path, filters in endpoints:
                for sort, expected in [
                    ({}, [latest, second, first]),
                    ({"sort": "created_at:asc"}, [second, first, latest]),
                    ({"sort": "created_at:desc"}, [latest, second, first]),
                ]:
                    found = []
                    for offset in range(4):
                        response = client.get(path, headers=auth, params={**filters, **sort, "limit": 1, "offset": offset})
                        assert_status(response, 200)
                        payload = response.json()
                        if isinstance(payload, list):
                            assert response.headers["X-Total-Count"] == "3"
                        else:
                            assert payload["total"] == 3
                            payload = payload["items"]
                        found.extend(row["id"] for row in payload)
                    assert found == expected
                for invalid in ("id:asc", "created_at:ASC", "created_at", ""):
                    assert_status(client.get(path, headers=auth, params={**filters, "sort": invalid}), 422)
                repeated = (*filters.items(), ("sort", "created_at:asc"), ("sort", "created_at:desc"))
                assert_status(client.get(path, headers=auth, params=repeated), 422)

            with app.state.session_factory() as db:
                db.execute(delete(RolePermission).where(RolePermission.role_id == role["id"]))
                db.commit()
            for path, filters in endpoints:
                response = client.get(path, headers=auth, params={**filters, "sort": "created_at:asc"})
                if path.endswith("/audit-logs"):
                    assert_status(response, 403)
                else:
                    assert_status(response, 200)
                    assert response.json()["items"] == []



@pytest.mark.parametrize("all_company", [False, True])
def test_local_history_count_rechecks_permission_at_query_time(
    prepared_admin_client: PreparedAdminClient, monkeypatch: pytest.MonkeyPatch, all_company: bool,
) -> None:
    with prepared_admin_client() as (client, token):
        workspace = create_workspace(client, token, "history-revocation", "历史撤权验证厂")
        fde = headers(token, workspace["id"])
        if all_company:
            activate(client, fde, landed_mapping(client, fde, merged=False))
            path = f"{API}/ontology/mappings/versions"
            permission = "ontology:mapping:read"
        else:
            land_sheet(client, fde, "customers", ["customer_no", "customer_name"], [("C-REVOKE", "客户")])
            path = f"{API}/ingestion/batches"
            permission = "ingestion:read"
        department = create_department(client, fde, "仓管")
        role = create_role(client, fde, role_payload("ALL", permissions=[permission]))
        create_employee(client, fde, employee_payload("history-reader", department["id"], role["id"]))
        auth = headers(login(client, "history-reader", EMPLOYEE_PASSWORD)["access_token"], workspace["id"])
        before = client.get(path, headers=auth, params={"offset": 1})
        assert_status(before, 200)
        assert before.json() == [] and before.headers["X-Total-Count"] == "1"

        original = Page.rows

        def revoke_then_page(page, db, *args, **kwargs):
            if all_company:
                db.execute(update(Role).where(Role.id == role["id"]).values(data_scope=DataScope.SELF_ONLY))
            else:
                db.execute(delete(RolePermission).where(RolePermission.role_id == role["id"]))
            db.commit()
            return original(page, db, *args, **kwargs)

        # 入口检查已完成，随后撤权提交，页与总数均不得观察旧授权。
        monkeypatch.setattr(Page, "rows", revoke_then_page)
        result = client.get(path, headers=auth, params={"offset": 1})
        assert_status(result, 200)
        assert result.json() == [] and result.headers["X-Total-Count"] == "0"
        assert_status(client.get(path, headers=auth), 403)


@pytest.mark.parametrize("postgres", [False, pytest.param(True, marks=pytest.mark.slow)])
def test_settlement_history_uses_shanghai_business_day(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, postgres: bool,
) -> None:
    original = otc.sheets

    def boundary_sheets(today: date, **ownership: int | None) -> tuple[otc.Sheet, ...]:
        result = []
        for sheet in original(today, **ownership):
            if sheet.table == "contracts":
                contract = sheet.columns.index("contract_no")
                signed = sheet.columns.index("signed_date")
                rows = list(sheet.rows)
                (index,) = (i for i, row in enumerate(rows) if row[contract] == "HX-HT001")
                tomorrow = today + timedelta(days=1)
                row = rows[index]
                rows[index] = row[:signed] + (f"{tomorrow}T00:30:00+14:00",) + row[signed + 1:]
                sheet = replace(sheet, rows=tuple(rows))
            result.append(sheet)
        return tuple(result)

    monkeypatch.setattr(otc, "sheets", boundary_sheets)
    with (qa_database() if postgres else nullcontext()) as url:
        if url:
            monkeypatch.setenv("DATABASE_URL", url)
            # 这里只验证结算日期和历史读取，不消费沙箱生成的识别队列。
            monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            created = client.post(f"{API}/workspaces/sandbox/otc", headers=headers(token), json={"code": "date-boundary"})
            assert_status(created, 201)
            case = created.json()
            workspace = case["workspace"]["id"]
            auth = headers(token, workspace)
            today = date.fromisoformat(case["business_date"])
            overview = client.get(f"{API}/analysis/overview", headers=auth)
            assert_status(overview, 200)
            receivable = next(row for row in overview.json()["receivables"] if row["contract_no"] == "HX-HT001")
            endpoint = f"{API}/analysis/overview/receivables/{receivable['id']}/supplement"
            saved = client.put(endpoint, headers=auth, json={
                "due_date": today.isoformat(), "explanation": "确认业务日内合同的结算依据。",
            })
            assert_status(saved, 204)
            local = client.get(f"{endpoint}/history", headers=auth)
            assert_status(local, 200)
            assert len(local.json()) == 1
            history = client.get(f"{API}/workspaces/{workspace}/history", headers=auth, params={
                "category": "supplements", "kind": "settlement_revision",
            })
            assert_status(history, 200)
            assert history.json()["total"] == 1
            detail = client.get(history.json()["items"][0]["detail_url"], headers=auth)
            assert_status(detail, 200)
            assert detail.json() == local.json()[0]
            ledger = client.get(f"{API}/knowledge/contracts", headers=auth, params={
                "contract_no": "HX-HT001", "signed_from": today.isoformat(), "signed_to": today.isoformat(),
            })
            assert_status(ledger, 200)
            assert ledger.headers["X-Total-Count"] == "0"



def test_blank_customer_filter_keeps_unmatched_contracts(
    prepared_admin_client: PreparedAdminClient,
) -> None:
    with prepared_admin_client() as (client, token):
        workspace = create_workspace(client, token, "history-blank-customer", "历史客户筛选验证")
        auth = headers(token, workspace["id"])
        mapping = landed_mapping(client, auth, merged=False)
        land_sheet(client, auth, "contracts", [
            "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
        ], [("UNMATCHED", "UNKNOWN-CUSTOMER", "direct", "2026-11-30", 100)])
        activate(client, auth, mapping)
        result = client.get(f"{API}/knowledge/contracts", headers=auth, params={
            "contract_no": "UNMATCHED", "customer_name": " ",
        })
        assert_status(result, 200)
        assert result.headers["X-Total-Count"] == "1"
        assert result.json()[0]["customer_name"] is None


def test_contract_history_detail_identifies_one_row_among_repeated_numbers(
    prepared_admin_client: PreparedAdminClient,
) -> None:
    with prepared_admin_client() as (client, token):
        workspace = create_workspace(client, token, "history-contract-detail", "同号合同历史详情")
        auth = headers(token, workspace["id"])
        mapping = landed_mapping(client, auth, merged=False)
        land_sheet(client, auth, "contracts", [
            "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
        ], [("HISTORY-DUPLICATE", "C-01", "direct", "2026-11-30", i) for i in range(22)])
        activate(client, auth, mapping)
        history = client.get(f"{API}/workspaces/{workspace['id']}/history", headers=auth, params={
            "category": "business", "kind": "contract", "q": "HISTORY-DUPLICATE", "limit": 1,
        })
        assert_status(history, 200)
        assert history.json()["total"] == 22
        chosen = history.json()["items"][0]
        result = client.get(chosen["detail_url"], headers=auth)
        assert_status(result, 200)
        assert result.headers["X-Total-Count"] == "1"
        assert [row["id"] for row in result.json()] == [chosen["id"]]
        assert result.json()[0]["contract_amount"] == "21"
        empty = client.get(chosen["detail_url"] + "&offset=1", headers=auth)
        assert_status(empty, 200)
        assert empty.json() == [] and empty.headers["X-Total-Count"] == "1"
        other = create_workspace(client, token, "history-contract-other", "同号其他空间")
        other_auth = headers(token, other["id"])
        other_mapping = landed_mapping(client, other_auth, merged=False)
        land_sheet(client, other_auth, "contracts", [
            "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
        ], [("HISTORY-DUPLICATE", "C-01", "direct", "2026-11-30", 21)])
        activate(client, other_auth, other_mapping)
        hidden = client.get(chosen["detail_url"], headers=other_auth)
        assert_status(hidden, 200)
        assert hidden.json() == [] and hidden.headers["X-Total-Count"] == "0"



def use_contract_table(mapping: JsonObject, table: str) -> None:
    for binding in mapping["bindings"]:
        if binding["object"] == "contracts":
            binding["source"]["table_name"] = f"raw_{table}"
    for join in mapping["joins"]:
        if join["to_table"] == "raw_contracts":
            join["to_table"] = f"raw_{table}"


@pytest.mark.parametrize("contract_sheet", ["contracts", pytest.param("straße", id="unicode")])
def test_combined_history_uses_only_mapped_tables_for_contracts(
    prepared_admin_client: PreparedAdminClient, contract_sheet: str,
) -> None:
    with prepared_admin_client() as (client, token):
        workspace = create_workspace(client, token, "history-mapped-warehouse", "历史映射范围")
        ws = workspace["id"]
        auth = headers(token, ws)
        mapping = landed_mapping(client, auth, merged=False)
        if contract_sheet != "contracts":
            land_sheet(client, auth, contract_sheet, [
                "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
            ], [("HT-01", "C-01", "direct", "2026-05-01", 600)])
            use_contract_table(mapping, contract_sheet)
        activate(client, auth, mapping)
        app = client.app
        assert isinstance(app, FastAPI)
        with app.state.session_factory() as db:
            # 只有历史元数据的无关落仓批次不参与生效合同映射。
            batch = IngestionBatch(
                workspace_id=ws, source_system="合成旧仓", target_table="raw_history_unmapped",
                row_count=1, status="completed", filename="独立批次.xlsx",
            )
            db.add(batch)
            db.flush()
            batch_id = batch.id
            db.commit()

        combined = client.get(f"{API}/workspaces/{ws}/history", headers=auth, params={"limit": 200})
        assert_status(combined, 200)
        assert combined.json()["total"] == len(combined.json()["items"])
        assert any(item["kind"] == "batch" and item["id"] == batch_id for item in combined.json()["items"])
        assert any(item["kind"] == "contract" for item in combined.json()["items"])
        assert_status(client.get(f"{API}/knowledge/contracts", headers=auth), 200)

        with app.state.session_factory() as db:
            db.add(IngestionBatch(
                workspace_id=ws, source_system="合成旧仓", target_table=f"raw_{contract_sheet}",
                row_count=1, status="completed", filename="缺回执合同.xlsx",
            ))
            db.commit()
        assert_status(client.get(f"{API}/knowledge/contracts", headers=auth), 503)
        assert_status(client.get(
            f"{API}/workspaces/{ws}/history", headers=auth,
            params={"category": "supplements", "kind": "settlement_revision"},
        ), 503)
        assert_status(client.get(
            f"{API}/workspaces/{ws}/history", headers=auth, params={"category": "batches"},
        ), 200)



@pytest.mark.slow
def test_large_history_combines_categories_and_preserves_filtered_total(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2000, 1, 1, tzinfo=UTC)
    count = 100_000
    with qa_database() as url:
        monkeypatch.setenv("DATABASE_URL", url)
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "history-mixed", "历史合查性能验证")
            ws = workspace["id"]
            auth = headers(token, ws)
            mapping = activate(client, auth, landed_mapping(client, auth, merged=False))
            app = client.app
            assert isinstance(app, FastAPI)
            with app.state.session_factory() as db:
                params = {"ws": ws, "mapping": mapping["id"], "start": start, "count": count}
                for insert in (
                    """
                    INSERT INTO ingestion_quality_run
                        (workspace_id, overall_score, alignment_rate, dimensions, created_at)
                    SELECT :ws, 75, 0.75, '[]', :start + n * INTERVAL '1 second'
                    FROM generate_series(1, :count) n
                    """,
                    """
                    INSERT INTO ingestion_batch
                        (workspace_id, source_system, target_table, row_count, status, filename, created_at)
                    SELECT :ws, 'synthetic', 'raw_mixed_history', 0, 'failed',
                           'hist-' || n || '.xlsx', :start + n * INTERVAL '1 second'
                    FROM generate_series(1, :count) n
                    """,
                    """
                    INSERT INTO ontology_mapping_version (workspace_id, created_by, created_at, draft, yaml)
                    SELECT :ws, m.created_by, :start + n * INTERVAL '1 second', m.draft, m.yaml
                    FROM ontology_mapping_version m CROSS JOIN generate_series(1, :count) n
                    WHERE m.id = :mapping
                    """,
                ):
                    assert db.execute(text(insert), params).rowcount == count
                db.commit()
                db.execute(text("ANALYZE"))
                db.commit()

            history = f"{API}/workspaces/{ws}/history"
            for path, category, total in (
                (history, "quality", count),
                (history, "batches", count),
                (history, "mappings", count),
                (f"{API}/ontology/mappings/versions", None, count),
                (history, None, 99_999),
            ):
                bound = 33_333 if total == 99_999 else count
                parameters = {"from": start.isoformat(), "to": (start + timedelta(seconds=bound)).isoformat()}
                if category:
                    parameters["category"] = category
                for offset in (0, total - 20, total):
                    began = perf_counter()
                    result = client.get(path, headers=auth, params={**parameters, "limit": 20, "offset": offset})
                    elapsed = perf_counter() - began
                    print(f"history-pressure {category or path} offset={offset} total={total} seconds={elapsed:.6f}")
                    assert_status(result, 200)
                    data = result.json()
                    items = data["items"] if isinstance(data, dict) else data
                    actual_total = data["total"] if isinstance(data, dict) else int(result.headers["X-Total-Count"])
                    assert actual_total == total
                    assert len(items) == (0 if offset == total else 20)
                    if offset == 0 and total == 99_999:
                        assert [item["kind"] for item in items[:3]] == ["batch", "mapping_version", "quality_check"]
                    assert elapsed <= 1.0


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

            selected = client.get(history_url, headers=auth, params={
                "category": "business", "kind": "contract", "q": "PG-099999", "limit": 1,
            }).json()["items"][0]
            detail = client.get(selected["detail_url"], headers=auth)
            assert_status(detail, 200)
            assert detail.headers["X-Total-Count"] == "1"
            assert detail.json()[0]["id"] == selected["id"]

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
                ("C-GERMAN", "\u00a0Straße 汉字\u3000"),
            ])
            use_contract_table(mapping, "straße")
            land_sheet(client, auth, "straße", [
                "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
            ], [
                ("HT-01", "C-01", "direct", "2026-05-01", 600),
                ("ISO-WEEK-TIME", "C-GERMAN", "direct", "2026-W49-12:30", 100),
                ("ISO-WEEK", "C-GERMAN", "direct", "2026-W49-1", 100),
                ("ISO-COMPACT", "C-GERMAN", "direct", "20261130", 100),
                ("ISO-STAMP", "C-GERMAN", "direct", "2026-11-30T12:30:00+08:00", 100),
                ("ISO-OFFSET-FRACTION", "C-GERMAN", "direct", "2026-11-30T12:30:00+08:00:00.5", 100),
                ("ISO-FRACTION", "C-GERMAN", "direct", "20261130T12,5", 100),
                (" \u3000ISO-WIDE\u3000 ", "C-GERMAN", "direct", "\u00a02026-11-30\u3000", 100),
                ("INVALID-24-HOUR", "C-GERMAN", "direct", "2026-11-30T24:00", 100),
                ("INVALID-MIXED-TIME", "C-GERMAN", "direct", "2026-11-30T12:3004", 100),
                ("INVALID-TAIL", "C-GERMAN", "direct", "2026-11-30无效尾缀", 100),
                ("INVALID-DAY", "C-GERMAN", "direct", "2026-11-31", 100),
            ])
            activate(client, auth, mapping)
            page = client.get(f"{API}/knowledge/contracts", headers=auth, params={
                "customer_name": "STRASSE", "signed_from": "2026-11-30", "signed_to": "2026-11-30",
            })
            assert page.status_code == 200
            assert page.headers["X-Total-Count"] == "7"
            assert [row["contract_no"] for row in page.json()] == [
                "ISO-COMPACT", "ISO-FRACTION", "ISO-OFFSET-FRACTION", "ISO-STAMP",
                "ISO-WEEK", "ISO-WEEK-TIME", "ISO-WIDE",
            ]

            app = client.app
            assert isinstance(app, FastAPI)
            published = False

            def publish_after_names(conn, cursor, statement, parameters, context, executemany):
                nonlocal published
                if published or "SELECT DISTINCT ingestion_batch.target_table" not in statement:
                    return
                published = True
                with app.state.session_factory() as writer:
                    writer.add(IngestionBatch(
                        workspace_id=workspace["id"], source_system="合成同期落仓", target_table="raw_STRASSE",
                        row_count=1, status="completed", filename="缺回执别名.xlsx",
                    ))
                    writer.commit()

            event.listen(app.state.database_engine, "after_cursor_execute", publish_after_names)
            try:
                # 两次元数据读取之间新增合法等价拼写，仍须发现其缺失回执。
                assert_status(client.get(f"{API}/knowledge/contracts", headers=auth), 503)
                assert published
            finally:
                event.remove(app.state.database_engine, "after_cursor_execute", publish_after_names)
