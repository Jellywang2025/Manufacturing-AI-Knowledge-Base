import test_quick_search_contract as contract
from test_quick_search_contract import (
    Company,
    document_hit,
    expect_hits,
    hit,
    land_business,
    quick_path,
    search,
)

from tests.test_system_contract import MCP_TOKENS, assert_status, headers, mcp_token_payload

company = contract.company


def test_search_limits_orders_after_authorizing_rows(company: Company) -> None:
    keyword = "QS-LIMIT_"
    hidden = [
        (f"{keyword}{index:02}", company.peer.id, company.sales_dept)
        for index in range(45)
    ]
    own = f"{keyword}OWN"
    land_business(
        company, [*hidden, (own, company.sales.id, company.sales_dept)], ["LIMIT-HT"],
    )

    full_access = search(company, company.boss.auth, keyword)
    assert_status(full_access, 200)
    assert 0 < len(full_access.json()["items"]) < len(hidden)
    scoped = search(company, company.sales.auth, keyword)
    expect_hits(scoped, hit("order", own, own))
    assert "X-Total-Count" not in scoped.headers


def test_search_without_mapping_returns_readable_document_only_for_web_session(
    company: Company,
) -> None:
    filename = "QS-NOMAP_%公开原件.pdf"
    entry = document_hit(company, filename, "COMPANY")
    document_hit(company, "QS-NOMAP_AX公开原件.pdf", "COMPANY")
    issued = company.client.post(
        MCP_TOKENS, headers=company.admin, json=mcp_token_payload(company.sales.id),
    )
    assert_status(issued, 201, 200)

    web = search(company, company.sales.auth, "  qs-nomap_%  ")
    expect_hits(web, entry)
    path = quick_path(company.workspace)
    for auth, status in (({}, 401), (headers(issued.json()["plain_token"]), 403)):
        denied = company.client.get(path, headers=auth, params={"q": filename})
        assert_status(denied, status)
        assert denied.json().keys() == {"detail"}
        assert filename not in denied.text
