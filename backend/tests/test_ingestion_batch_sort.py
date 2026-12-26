from fastapi import FastAPI
from test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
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

from app.modules.ingestion.models import IngestionBatch

BATCHES = f"{API}/ingestion/batches"


def test_batch_sort_pages_filtered_rows_with_stable_ties(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "sort-local", "排序测试厂")
        other = create_workspace(client, token, "sort-other", "隔离测试厂")
        app = client.app
        assert isinstance(app, FastAPI)
        with app.state.session_factory() as db:
            rows = [
                IngestionBatch(
                    workspace_id=workspace["id"], source_system="ledger", target_table="raw_orders",
                    row_count=count, status="failed",
                )
                for count in (2, 10, 2, 10, 3)
            ]
            db.add_all(rows)
            db.flush()
            first, second, third, fourth, fifth = [row.id for row in rows]
            db.add_all([
                IngestionBatch(
                    workspace_id=workspace_id, source_system=source, target_table="raw_orders",
                    row_count=0, status=status,
                )
                for workspace_id, source, status in (
                    (other["id"], "ledger", "failed"),
                    (workspace["id"], "unrelated", "failed"),
                    (workspace["id"], "ledger", "completed"),
                )
            ])
            db.commit()

        auth = headers(token, workspace["id"])
        ordering = (
            ({}, [fifth, fourth, third, second, first]),
            ({"row_count_order": "asc"}, [third, first, fifth, fourth, second]),
            ({"row_count_order": "desc"}, [fourth, second, fifth, third, first]),
        )
        for sort, expected in ordering:
            # Limit one forces equal values to straddle page boundaries in both directions.
            for offset, batch_id in enumerate(expected):
                response = client.get(BATCHES, headers=auth, params={
                    "limit": 1, "offset": offset, "status": "failed", "q": "ledger", **sort,
                })
                assert_status(response, 200)
                assert response.headers["X-Total-Count"] == "5"
                assert [row["batch_id"] for row in response.json()] == [batch_id]

        empty = client.get(BATCHES, headers=auth, params={
            "limit": 1, "offset": 5, "status": "failed", "q": "ledger", "row_count_order": "desc",
        })
        assert_status(empty, 200)
        assert empty.headers["X-Total-Count"] == "5"
        assert empty.json() == []


def test_batch_sort_validates_direction_and_preserves_workspace_permissions(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "sort-fenced", "访问测试厂")
        other = create_workspace(client, token, "sort-private", "另一个测试厂")
        admin = headers(token, workspace["id"])
        department = create_department(client, admin, "仓储")
        for username, permissions in (
            ("sort-reader", ["ingestion:read"]), ("sort-denied", []),
        ):
            role = create_role(client, admin, {**role_payload("ALL", permissions=permissions), "code": username})
            create_employee(client, admin, employee_payload(username, department["id"], role["id"]))

        params = {"row_count_order": "asc"}
        reader_token = login(client, "sort-reader", EMPLOYEE_PASSWORD)["access_token"]
        denied_token = login(client, "sort-denied", EMPLOYEE_PASSWORD)["access_token"]
        assert_status(client.get(BATCHES, headers=headers(reader_token, workspace["id"]), params=params), 200)
        assert_status(client.get(BATCHES, headers=headers(reader_token, other["id"]), params=params), 403)
        assert_status(client.get(BATCHES, headers=headers(denied_token, workspace["id"]), params=params), 403)
        assert_status(client.get(BATCHES, headers=admin, params={"row_count_order": "ascending"}), 422)
