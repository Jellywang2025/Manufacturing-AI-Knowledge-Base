"""审计 CSV 的真实 ASGI 流块、字节与权限契约。"""

import csv
import io
import json
from datetime import UTC, datetime

import anyio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import event, insert
from starlette.types import Message, Receive, Scope, Send

from app.modules.system.models import AuditLog
from tests.test_analytics_overview_contract import account
from tests.test_system_contract import (
    AUDIT_LOGS,
    ROLES,
    OpenClient,
    admin_token,
    create_department,
    create_role,
    create_workspace,
    headers,
    role_payload,
)

CSV_URL = f"{AUDIT_LOGS}/export"
CSV_HEADER = (
    "\ufeffid,user_id,mcp_token_id,fde_mcp_token_id,action,resource_id,created_at,ip,request_id,"
    "actor_name,action_label,diff\r\n"
).encode()
EVENT_TIME = datetime(2026, 1, 3, 4, 5, 6, tzinfo=UTC)


def seed_audit(client: TestClient, workspace: int, rows: list[dict[str, object]]) -> list[int]:
    app = client.app
    assert isinstance(app, FastAPI)
    with app.state.session_factory.begin() as db:
        return list(db.scalars(
            insert(AuditLog).returning(AuditLog.id, sort_by_parameter_order=True),
            [dict(row, workspace_id=workspace, created_at=EVENT_TIME) for row in rows],
        ))


def export_chunks(
    client: TestClient, auth: dict[str, str], params: dict[str, str], trace: list[str] | None = None,
) -> tuple[Response, list[bytes]]:
    """在传输合并前记录应用实际发送的非空响应块。"""
    messages: list[Message] = []

    async def capture(scope: Scope, receive: Receive, send: Send) -> None:
        async def observe(message: Message) -> None:
            messages.append(message.copy())
            if trace is not None and message.get("body") == CSV_HEADER:
                trace.append("header")
            await send(message)

        await client.app(scope, receive, observe)

    async def request() -> Response:
        async with AsyncClient(transport=ASGITransport(app=capture), base_url="http://test") as api:
            return await api.get(CSV_URL, headers=auth, params=params)

    response = anyio.run(request)
    body = [message for message in messages if message["type"] == "http.response.body"]
    assert not body[-1].get("more_body", False)
    chunks = [message["body"] for message in body if message.get("body")]
    assert b"".join(chunks) == response.content
    return response, chunks


def records(chunk: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(chunk.decode(), newline=""), strict=True))


def test_audit_export_groups_complete_rows_after_the_immediate_header(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = int(create_workspace(client, token, "csv-chunks", "审计分块")["id"])
        audit_ids = seed_audit(client, workspace, [
            {"action": "role.update", "resource_id": number} for number in range(1, 514)
        ])
        app = client.app
        assert isinstance(app, FastAPI)
        engine = app.state.session_factory.kw["bind"]
        trace: list[str] = []

        def observe_query(_conn, _cursor, statement, _values, _context, _many) -> None:
            if "FROM sys_audit_log" in statement and "ORDER BY" in statement:
                trace.append("data_query")

        event.listen(engine, "before_cursor_execute", observe_query)
        try:
            response, (header, *data) = export_chunks(
                client, headers(token, workspace), {"action": "role.update"}, trace,
            )
        finally:
            event.remove(engine, "before_cursor_execute", observe_query)

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"] == 'attachment; filename="audit-logs.csv"'
    assert response.headers["cache-control"] == "no-store"
    assert trace == ["header", "data_query"]
    assert header == CSV_HEADER
    expected = CSV_HEADER + b"".join(
        f"{audit_id},,,,role.update,{number},2026-01-03T04:05:06Z,,,,编辑角色,\r\n".encode()
        for number, audit_id in reversed(list(enumerate(audit_ids, 1)))
    )
    assert response.content == expected
    assert len(data) == 3
    assert [len(records(chunk)) for chunk in data] == [256, 256, 1]


def test_audit_export_limits_encoded_bytes_without_splitting_long_rows(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    actor = '\t=合成,\r\n"换行"'
    normal_value = "编码" * 6500
    overlong_value = "编码" * 13000
    changes = ["尾行", overlong_value, normal_value, normal_value]
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = int(create_workspace(client, token, "csv-bytes", "审计容量")["id"])
        audit_ids = seed_audit(client, workspace, [
            {"action": "role.update", "resource_id": number, "actor_name": actor,
             "diff": {"after": {"name": change}}}
            for number, change in enumerate(changes, 1)
        ])
        response, (header, *data) = export_chunks(
            client, headers(token, workspace), {"action": "role.update"},
        )

    assert response.status_code == 200
    assert header == CSV_HEADER
    assert len(data) == 4
    assert len(data[0]) < 64 * 1024
    assert len(data[1]) < 64 * 1024
    assert len(data[0]) + len(data[1]) > 64 * 1024
    assert len(data[2]) > 64 * 1024
    assert len(data[3]) < 1024

    expected = io.StringIO(newline="")
    writer = csv.writer(expected)
    seeded = list(enumerate(zip(audit_ids, changes, strict=True), 1))
    for offset, (audit_id, change) in reversed(seeded):
        writer.writerow([
            audit_id, "", "", "", "role.update", offset, "2026-01-03T04:05:06Z", "", "",
            "'" + actor, "编辑角色", json.dumps({"after": {"name": change}}, ensure_ascii=False),
        ])
    assert response.content == CSV_HEADER + expected.getvalue().encode()
    first, second, oversized, tail = [records(chunk) for chunk in data]
    assert [len(rows) for rows in (first, second, oversized, tail)] == [1, 1, 1, 1]
    assert [int(rows[0][0]) for rows in (first, second, oversized, tail)] == audit_ids[::-1]


def test_audit_export_preserves_empty_stream_mcp_scope_and_revocation(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    mcp_action = "mcp.call.query_orders.allowed"
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = int(create_workspace(client, token, "csv-reader", "审计授权")["id"])
        other = int(create_workspace(client, token, "csv-other", "隔离空间")["id"])
        admin = headers(token, workspace)
        dept = create_department(client, admin, "合成审计部门")["id"]
        role = create_role(client, admin, role_payload("ALL", permissions=["system:audit:read"]))["id"]
        reader = account(client, admin, "csv_scope_reader", dept, [role])
        ordinary_id, mcp_id = seed_audit(client, workspace, [
            {"action": "role.update", "actor_name": "合成审计筛选"},
            {"action": mcp_action, "actor_name": "合成审计筛选"},
        ])
        (other_id,) = seed_audit(client, other, [
            {"action": mcp_action, "actor_name": "合成审计筛选"},
        ])
        params = {"q": "合成审计筛选"}
        mcp_only = {**params, "category": "enterprise_mcp_calls"}
        regular, (regular_header, *regular_data) = export_chunks(client, reader.auth, params)
        scoped, (scoped_header, *scoped_data) = export_chunks(client, reader.auth, mcp_only)
        isolated, (isolated_header, *isolated_data) = export_chunks(
            client, headers(token, other), mcp_only,
        )
        empty, empty_chunks = export_chunks(client, reader.auth, {**mcp_only, "action": "role.update"})
        assert client.post(f"{ROLES}/{role}/disable", headers=admin).status_code == 204
        denied, denied_chunks = export_chunks(client, reader.auth, mcp_only)

    assert regular.status_code == scoped.status_code == isolated.status_code == empty.status_code == 200
    assert regular_header == scoped_header == isolated_header == CSV_HEADER
    assert [(int(row[0]), row[4]) for row in records(b"".join(regular_data))] == [
        (mcp_id, mcp_action), (ordinary_id, "role.update"),
    ]
    assert [(int(row[0]), row[4]) for row in records(b"".join(scoped_data))] == [(mcp_id, mcp_action)]
    assert [(int(row[0]), row[4]) for row in records(b"".join(isolated_data))] == [(other_id, mcp_action)]
    assert empty_chunks == [CSV_HEADER]
    assert denied.status_code == 401
    assert not denied.content.startswith(CSV_HEADER)
    assert all(not chunk.startswith(CSV_HEADER) for chunk in denied_chunks)
