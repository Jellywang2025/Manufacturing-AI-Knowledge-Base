import test_quick_search_contract as contract
from test_quick_search_contract import (
    Company,
    contracts_for,
    document_hit,
    expect_hits,
    hit,
    land_business,
    quick_path,
    search,
)

from tests.test_ontology_mapping_contract import MAPPINGS, activate, land_sheet
from tests.test_system_contract import (
    AUDIT_LOGS,
    MCP_TOKENS,
    assert_status,
    headers,
    mcp_token_payload,
)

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
    audit_before = company.client.get(AUDIT_LOGS, headers=company.admin)
    assert_status(audit_before, 200)
    for auth, status in (({}, 401), (headers(issued.json()["plain_token"]), 403)):
        denied = company.client.get(path, headers=auth, params={"q": filename})
        assert_status(denied, status)
        assert denied.json().keys() == {"detail"}
        assert filename not in denied.text
    audit_after = company.client.get(AUDIT_LOGS, headers=company.admin)
    assert_status(audit_after, 200)
    assert audit_after.json() == audit_before.json()
    schema = company.client.get("/openapi.json").json()
    parameters = schema["paths"][quick_path("{workspace_id}")]["get"]["parameters"]
    assert any(
        parameter["name"] == "workspace_id" and parameter["in"] == "path" and parameter["required"]
        for parameter in parameters
    )


def test_search_matches_logical_order_number_after_raw_storage_encoding(company: Company) -> None:
    order = "QS-SO-\ue000ABC"
    land_business(company, [(order, company.sales.id, company.sales_dept)], ["QS-HT"])

    expect_hits(search(company, company.sales.auth, "1ABC"))
    expect_hits(search(company, company.sales.auth, "\ue000ABC"), hit("order", order, order))


def test_search_uses_ledger_identity_for_a_page_of_repeated_contract_rows(company: Company) -> None:
    number = "QS-REPEATED-HT"
    land_business(
        company, [("QS-REPEATED-SO", company.sales.id, company.sales_dept)], [number],
    )
    land_sheet(
        company.client, company.admin, "contracts",
        ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount"],
        [(number, "C-01", "direct", "2026-05-01", 100)] * 45,
    )

    records = contracts_for(company, company.boss.auth, number)
    assert len(records) == len({record["id"] for record in records}) == 20
    expect_hits(
        search(company, company.boss.auth, number),
        *(hit("contract", number, record["id"]) for record in records),
    )


def test_search_preserves_version_disambiguated_contract_identity(company: Company) -> None:
    number = "QS-HIST-HT"
    land_business(
        company, [("QS-HIST-SO", company.sales.id, company.sales_dept)], ["QS-BASE-HT"],
    )
    land_sheet(
        company.client, company.admin, "contracts",
        ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount", "other_date"],
        [(number, "C-01", "direct", "2026-05-02", 100, "2026-05-03"),
         (number, "C-01", "direct", "2026-05-03", 100, "2026-05-02")],
    )
    previous = {record["id"] for record in contracts_for(company, company.boss.auth, number)}
    versions = company.client.get(f"{MAPPINGS}/versions", headers=company.admin)
    assert_status(versions, 200)
    version_id = versions.json()[0]["id"]
    current = company.client.get(f"{MAPPINGS}/versions/{version_id}", headers=company.admin)
    assert_status(current, 200)
    draft = current.json()["draft"]
    contract_binding = next(binding for binding in draft["bindings"] if binding["object"] == "contracts")
    contract_binding["fields"]["signed_date"] = "other_date"
    activate(company.client, company.admin, draft)

    identifiers = {record["id"] for record in contracts_for(company, company.boss.auth, number)}
    assert len(previous) == len(identifiers) == 2
    assert previous.isdisjoint(identifiers)
    expect_hits(
        search(company, company.boss.auth, number),
        *(hit("contract", number, identifier) for identifier in identifiers),
    )
