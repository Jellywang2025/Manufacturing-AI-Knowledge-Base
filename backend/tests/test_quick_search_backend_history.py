from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest
import test_quick_search_contract as contract
from fastapi import FastAPI
from sqlalchemy import select
from test_knowledge_library_contract import member
from test_quick_search_backend_storage import land_csv
from test_quick_search_contract import LEDGER, Company, expect_hits, hit, land_business, search

from app.core.policy import background_web_context
from app.modules.knowledge.contract_list_queries import contract_rows
from app.modules.ontology.mapping_schemas import Draft
from app.modules.ontology.mapping_sources import open_warehouse
from app.modules.ontology.ruling_sources import active_mapping
from tests.test_system_contract import API, assert_status, create_role, role_payload

company = contract.company

MIXED_QUERY = "\x00\ue000_%R3"
CONTRACT_COLUMNS = ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount"]


def land_contracts(company: Company, *numbers: str) -> None:
    land_csv(
        company, "contracts", CONTRACT_COLUMNS,
        [(number, "C-01", "direct", "2026-05-01", 100) for number in numbers],
    )


@pytest.mark.parametrize("kind", [None, "contract"], ids=["aggregate", "contract-only"])
def test_mixed_zero_character_in_history_preserves_contract_filter_paging_and_detail(
    company: Company, kind: str | None,
) -> None:
    land_business(company, [("R3-ORDER", company.sales.id, company.sales_dept)], ["R3-BASE"])
    numbers = {f"R3-A-{MIXED_QUERY}", f"R3-B-{MIXED_QUERY}"}
    land_contracts(company, *sorted(numbers), "R3-ORDINARY-0_%R3")
    client, auth = company.client, company.boss.auth
    path = f"{API}/workspaces/{company.workspace}/history"
    mapping = client.get(path, headers=auth, params={"q": "对象映射版本"})
    assert_status(mapping, 200)
    assert [item["kind"] for item in mapping.json()["items"]] == ["mapping_version"]

    display = client.get(LEDGER, headers=auth, params={"q": MIXED_QUERY})
    assert_status(display, 200)
    ledger = {record["contract_no"]: record for record in display.json()}
    assert set(ledger) == numbers
    expect_hits(
        search(company, auth, MIXED_QUERY),
        *(hit("contract", number, record["id"]) for number, record in ledger.items()),
    )

    params = {"q": MIXED_QUERY}
    if kind is not None:
        params["kind"] = kind
    response = client.get(path, headers=auth, params=params)
    assert_status(response, 200)
    page = response.json()
    assert page["total"] == len(page["items"]) == 2
    assert {item["kind"] for item in page["items"]} == {"contract"}
    assert {item["title"] for item in page["items"]} == numbers
    for offset in range(3):
        paginated = client.get(path, headers=auth, params={**params, "limit": 1, "offset": offset})
        assert_status(paginated, 200)
        assert paginated.json() == {
            "items": page["items"][offset:offset + 1], "total": 2, "limit": 1, "offset": offset,
        }

    first = page["items"][0]
    detail = urlsplit(first["detail_url"])
    identifier = ledger[first["title"]]["id"]
    assert first["id"] == identifier
    assert detail.path == LEDGER and parse_qs(detail.query) == {"record_id": [identifier]}
    reopened = client.get(first["detail_url"], headers=auth)
    assert_status(reopened, 200)
    assert reopened.json() == [ledger[first["title"]]]

    for filters, count in (
        ({"status": "registered", "from": first["created_at"], "to": first["created_at"]}, 2),
        ({"status": "published"}, 0),
        ({"actor_id": company.boss.id}, 0),
        ({"from": "2999-01-01T00:00:00Z"}, 0),
    ):
        filtered = client.get(path, headers=auth, params={**params, **filters})
        assert_status(filtered, 200)
        assert filtered.json()["total"] == len(filtered.json()["items"]) == count

    if kind is None:
        outside_business = client.get(path, headers=auth, params={"q": MIXED_QUERY, "category": "mappings"})
        assert_status(outside_business, 200)
        assert outside_business.json()["total"] == 0 and outside_business.json()["items"] == []


@pytest.mark.parametrize("mapped", [True, False], ids=["no-contract-permission", "no-mapping"])
def test_zero_query_does_not_return_ordinary_history_without_visible_contracts(
    company: Company, mapped: bool,
) -> None:
    if mapped:
        land_business(company, [("R3-ORDER", company.sales.id, company.sales_dept)], ["R3-BASE"])
    land_contracts(company, f"R3-HT-{MIXED_QUERY}")
    permissions = ["ingestion:read"] if mapped else ["ingestion:read", "ontology:mapping:read"]
    payload = role_payload("ALL", permissions=permissions)
    payload.update(code="history-reader", name="合成历史阅读角色")
    role = create_role(company.client, company.admin, payload)
    reader = member(
        company.client, company.workspace, company.admin,
        "r3-history-reader", company.office, role["id"],
    )
    path = f"{API}/workspaces/{company.workspace}/history"
    ordinary = company.client.get(path, headers=reader.auth, params={"q": "contracts"})
    assert_status(ordinary, 200)
    assert ordinary.json()["total"] >= 1
    assert {item["kind"] for item in ordinary.json()["items"]} == {"batch"}

    response = company.client.get(path, headers=reader.auth, params={"q": MIXED_QUERY, "limit": 1})
    assert_status(response, 200)
    assert response.json() == {"items": [], "total": 0, "limit": 1, "offset": 0}


def test_settlement_contract_projection_keeps_frozen_stored_length_limit(company: Company) -> None:
    land_business(company, [("R3-ORDER", company.sales.id, company.sales_dept)], ["R3-BASE"])
    prefix = "R3-LENGTH-"
    ordinary = prefix + "A" * (120 - len(prefix))
    encoded = ordinary[:-1] + "\ue000"
    too_long = ordinary + "X"
    assert (len(ordinary), len(encoded), len(too_long)) == (120, 120, 121)
    land_contracts(company, ordinary, encoded, too_long, "R3-UNAFFECTED")

    ledger = company.client.get(LEDGER, headers=company.boss.auth, params={"q": prefix})
    assert_status(ledger, 200)
    assert {record["contract_no"] for record in ledger.json()} == {ordinary, encoded}

    app = company.client.app
    assert isinstance(app, FastAPI)
    with app.state.session_factory() as db:
        scope = background_web_context(db, int(company.workspace), int(company.boss.id))
        version = active_mapping(db, int(company.workspace))
        assert version is not None
        draft = Draft.model_validate(version.public_draft)
        storage = app.state.storage_provider
        with open_warehouse(db, storage, int(company.workspace), source_tables={"raw_contracts"}) as warehouse:
            candidates = contract_rows(warehouse, draft, settlement_scope=scope, settlement_day=date(2026, 6, 1))
            assert candidates is not None
            actual = set(db.scalars(select(candidates.c.number).where(candidates.c.number.startswith(prefix))))

    # 冻结规格的 SQL 条件是 length(存储号) <= 120。U+E000 的落仓形式占两个字符。
    stored = {ordinary, encoded + "1", too_long}
    assert sorted(map(len, stored)) == [120, 121, 121]
    assert actual == {number for number in stored if len(number) <= 120}
