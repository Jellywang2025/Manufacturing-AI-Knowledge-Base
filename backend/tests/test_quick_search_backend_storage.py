import csv
from datetime import timedelta
from io import StringIO
from urllib.parse import parse_qs, urlsplit

import pytest
import test_quick_search_contract as contract
from test_quick_search_contract import (
    LEDGER,
    Company,
    expect_hits,
    hit,
    land_business,
    order_numbers,
    quick_path,
    search,
)

from app.modules.system.models import utc_now
from tests.test_ontology_mapping_contract import UPLOADS
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    MCP_TOKENS,
    assert_status,
    create_workspace,
    headers,
    mcp_token_payload,
)

company = contract.company


def test_search_checks_mcp_conflicts_and_token_lifecycle_without_audit_writes(
    company: Company, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = company.client
    other = create_workspace(
        client, company.admin["Authorization"].split()[1], "qs-r2-other", "合成对照企业",
    )["id"]
    issue = client.post(
        MCP_TOKENS, headers=company.admin, json=mcp_token_payload(company.sales.id),
    )
    assert_status(issue, 201, 200)
    token = issue.json()
    protocol = headers(token["plain_token"])
    me = f"{API}/auth/me"

    def authentication_events() -> list[dict]:
        response = client.get(AUDIT_LOGS, headers=company.admin, params={"action": "mcp.authenticate"})
        assert_status(response, 200)
        return response.json()

    before = authentication_events()
    blocked = client.get(quick_path(company.workspace), headers=protocol, params={"q": "fixture"})
    assert_status(blocked, 403)
    assert blocked.json() == {"detail": "此操作需要使用工作台账号登录"}
    for path, extra_headers, extra_params in (
        (quick_path(company.workspace), {"X-Workspace-Id": str(other)}, {}),
        (quick_path(company.workspace), {}, {"workspace_id": str(other)}),
        (quick_path(other), {}, {}),
    ):
        conflict = client.get(path, headers={**protocol, **extra_headers}, params={"q": "fixture", **extra_params})
        assert_status(conflict, 403)
        assert conflict.json() == {"detail": "无权访问所选工作空间"}

    def check_unauthorized(auth: dict[str, str]) -> None:
        ordinary = client.get(me, headers=auth)
        rejected = client.get(quick_path(company.workspace), headers=auth, params={"q": "fixture"})
        assert_status(ordinary, 401)
        assert_status(rejected, 401)
        assert rejected.json() == ordinary.json()
        assert rejected.headers.get("WWW-Authenticate") == "Bearer"

    check_unauthorized(headers("mcp_" + "not-issued"))
    with monkeypatch.context() as clock:
        expiry = utc_now() + timedelta(days=1)
        clock.setattr("app.core.policy.utc_now", lambda: expiry)
        check_unauthorized(protocol)
    assert authentication_events() == before

    assert_status(client.get(me, headers=protocol), 200)
    events = authentication_events()
    assert len(events) == len(before) + 1
    assert events[0]["action"] == "mcp.authenticate"
    revoked = client.post(f"{MCP_TOKENS}/{token['id']}/revoke", headers=company.admin)
    assert_status(revoked, 200, 204)
    check_unauthorized(protocol)
    assert authentication_events() == events


def land_csv(company: Company, table: str, columns: list[str], rows: list[tuple]) -> None:
    content = StringIO(newline="")
    writer = csv.writer(content)
    writer.writerow(columns)
    writer.writerows(rows)
    response = company.client.post(
        UPLOADS, headers=company.admin,
        data={"source_system": "编号合成台账", "target_table": f"raw_{table}", "doc_no_column": columns[0]},
        files={"file": (f"{table}.csv", content.getvalue().encode(), "text/csv")},
    )
    assert_status(response, 201)
    assert response.json()["row_count"] == len(rows)


def test_nul_order_query_matches_the_overview_logical_number(company: Company) -> None:
    base_contract = "R2-BASE-HT"
    order = "R2-SO-\x00_%B"
    ordinary = "R2-SO-0_%B"
    land_business(company, [("R2-SETUP", company.sales.id, company.sales_dept)], [base_contract])
    land_csv(
        company, "sales_orders",
        ["sales_order_no", "contract_no", "product_code", "order_quantity", "owner_user_id", "department_id"],
        [(number, base_contract, "P-01", 10, company.sales.id, company.sales_dept) for number in (order, ordinary)],
    )
    auth = company.sales.auth
    assert {order, ordinary} <= order_numbers(company, auth)
    expect_hits(search(company, auth, "\x00_%B"), hit("order", order, order))
    expect_hits(search(company, auth, "0_%B"), hit("order", ordinary, ordinary))
    expect_hits(search(company, auth, "_%B"), hit("order", order, order), hit("order", ordinary, ordinary))


@pytest.mark.parametrize(("special", "tail"), [("\ue000", "1"), ("\x00", "0")], ids=["private-use", "nul"])
def test_encoded_contract_is_searchable_and_history_links_to_ledger_record(
    company: Company, special: str, tail: str,
) -> None:
    number = f"R2-HT-{special}_%B"
    ordinary = f"R2-HT-{tail}_%B"
    land_business(company, [("R2-SETUP", company.sales.id, company.sales_dept)], ["R2-BASE-HT"])
    land_csv(
        company, "contracts",
        ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount"],
        [(value, "C-01", "direct", "2026-05-01", 100) for value in (number, ordinary, "R2-HT-ANYB")],
    )
    client, auth = company.client, company.boss.auth
    query = f"{special}_%B"
    searched = search(company, auth, query)
    ledger = client.get(LEDGER, headers=auth, params={"q": query})
    assert_status(ledger, 200)
    (record,) = ledger.json()
    assert record["contract_no"] == number
    identifier = record["id"]
    expect_hits(searched, hit("contract", number, identifier))

    for filters in ({"contract_no": number}, {"record_id": identifier}, {"contract_no": number, "record_id": identifier}):
        exact = client.get(LEDGER, headers=auth, params=filters)
        assert_status(exact, 200)
        assert exact.json() == [record]

    tail_ledger = client.get(LEDGER, headers=auth, params={"q": f"{tail}_%B"})
    assert_status(tail_ledger, 200)
    (ordinary_record,) = tail_ledger.json()
    assert ordinary_record["contract_no"] == ordinary
    expect_hits(search(company, auth, f"{tail}_%B"), hit("contract", ordinary, ordinary_record["id"]))
    expect_hits(
        search(company, auth, "_%B"),
        hit("contract", number, identifier), hit("contract", ordinary, ordinary_record["id"]),
    )

    history = client.get(
        f"{API}/workspaces/{company.workspace}/history",
        headers=auth, params={"kind": "contract", "q": query},
    )
    assert_status(history, 200)
    (entry,) = history.json()["items"]
    assert (entry["id"], entry["title"]) == (identifier, number)
    detail = urlsplit(entry["detail_url"])
    assert detail.path == LEDGER and parse_qs(detail.query) == {"record_id": [identifier]}
    reopened = client.get(entry["detail_url"], headers=auth)
    assert_status(reopened, 200)
    assert reopened.json() == [record]


def test_contract_history_title_uses_logical_number_after_sql_page(company: Company) -> None:
    number = "R2-HISTORY-\ue000"
    land_business(company, [("R2-SETUP", company.sales.id, company.sales_dept)], [number])
    response = company.client.get(
        f"{API}/workspaces/{company.workspace}/history",
        headers=company.boss.auth, params={"kind": "contract", "q": "R2-HISTORY-"},
    )
    assert_status(response, 200)
    (entry,) = response.json()["items"]
    assert entry["title"] == number
