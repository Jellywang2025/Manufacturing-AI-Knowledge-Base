"""工单 #46 AC-05，从真实工作台 HTTP 验证聚合快搜与沙箱创建权限。"""

from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from knowledge_qa_support import recognized, upload_original
from test_contract_link_transfer_contract import CUSTOMER, contract_pdf
from test_knowledge_library_contract import (
    ORIGINAL,
    Member,
    create_space,
    document_url,
    member,
    user_access,
)

from tests.sqlite_case_template import PreparedAdminClient
from tests.test_ontology_mapping_contract import (
    LandedSources,
    Rows,
    activate,
    land_sheet,
    mapping_draft,
)
from tests.test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    ROLES,
    JsonObject,
    ObjectId,
    assert_status,
    create_department,
    create_role,
    create_workspace,
    headers,
    login,
    role_payload,
)

pytestmark = pytest.mark.slow

LEDGER = f"{API}/knowledge/contracts"
OVERVIEW = f"{API}/analysis/overview"
SANDBOX = f"{API}/workspaces/sandbox/otc"
VIEW_ORDERS = "analytics:overview:read"
VIEW_LEDGER = "ontology:mapping:read"
READ_DOCS = "knowledge:read"
PREFIX = "QS46-"
OWN = f"{PREFIX}SO-OWN"
PEER = f"{PREFIX}SO-PEER"
BOSS_ORDER = f"{PREFIX}SO-BOSS"
REGISTERED = f"{PREFIX}HT-OPEN"
CONFIDENTIAL = f"{PREFIX}HT-SECRET"
FILE_ONLY = f"{PREFIX}HT-RAW"


@dataclass(frozen=True)
class Company:
    client: TestClient
    workspace: ObjectId
    admin: dict[str, str] = field(repr=False)
    boss: Member
    sales: Member
    peer: Member
    boss_role: ObjectId
    sales_branch: ObjectId
    sales_dept: ObjectId
    office: ObjectId
    space: ObjectId


def create_company(client: TestClient, token: str, code: str) -> Company:
    workspace = create_workspace(client, token, code, "快搜合成企业")["id"]
    admin = headers(token, workspace)
    branch = create_department(client, admin, "销售大区")["id"]
    department = create_department(client, admin, "销售小组", branch)["id"]
    office = create_department(client, admin, "管理部")["id"]
    boss_role = create_role(
        client, admin, role_payload("ALL", permissions=[VIEW_ORDERS, VIEW_LEDGER, READ_DOCS])
    )["id"]
    sales_role = create_role(
        client, admin, role_payload("SELF_ONLY", permissions=[VIEW_ORDERS, VIEW_LEDGER, READ_DOCS])
    )["id"]
    boss = member(client, workspace, admin, f"{code}-boss", office, boss_role)
    sales = member(client, workspace, admin, f"{code}-sales", department, sales_role)
    peer = member(
        client, workspace, admin, f"{code}-peer", department, sales_role, sign_in=False
    )
    space = create_space(client, admin, "快搜合成资料空间", [boss, sales])
    return Company(
        client, workspace, admin, boss, sales, peer, boss_role, branch, department, office, space
    )


@pytest.fixture
def company(prepared_admin_client: PreparedAdminClient) -> Iterator[Company]:
    with prepared_admin_client() as (client, token):
        yield create_company(client, token, "qs46-a")


def land_business(
    company: Company, owners: list[tuple[str, ObjectId, ObjectId]], contracts: list[str],
) -> None:
    first_order = owners[0][0]
    first_contract = contracts[0]
    sheets: dict[str, tuple[str, Rows]] = {
        "customers": ("customer_no customer_name", [("C-01", CUSTOMER)]),
        "contracts": (
            "contract_no customer_no contract_type signed_date contract_amount",
            [(number, "C-01", "direct", "2026-05-01", 100) for number in contracts],
        ),
        "sales_orders": (
            "sales_order_no contract_no product_code order_quantity owner_user_id department_id",
            [(number, first_contract, "P-01", 10, owner, dept) for number, owner, dept in owners],
        ),
        "work_orders": (
            "work_order_no production_mode 销售单号 product_code completed_quantity",
            [("WO-01", "make_to_order", first_order, "P-01", 10)],
        ),
        "shipments": ("shipment_no sales_order_no shipped_quantity", [("SH-01", first_order, 2)]),
        "invoices": ("invoice_no contract_no invoice_amount", [("INV-01", first_contract, 20)]),
        "payments": ("payment_no contract_no payment_amount", [("PAY-01", first_contract, 10)]),
    }
    sources: LandedSources = tuple(
        (name, tuple(columns.split()), land_sheet(company.client, company.admin, name, columns.split(), rows))
        for name, (columns, rows) in sheets.items()
    )
    draft = mapping_draft(sources, merged=False)
    # 没有从表或商机来源。映射助手也用于含这些表的公开接口测试。
    draft["joins"] = [
        join for join in draft["joins"]
        if join["from_table"] in {"raw_sales_orders", "raw_work_orders"}
    ]
    activate(company.client, company.admin, draft)


@pytest.fixture
def mapped(company: Company) -> Company:
    land_business(company, [
        (OWN, company.sales.id, company.sales_dept),
        (PEER, company.peer.id, company.sales_dept),
        (BOSS_ORDER, company.boss.id, company.office),
    ], [REGISTERED, CONFIDENTIAL])
    return company


def quick_path(workspace: ObjectId) -> str:
    return f"{API}/workspaces/{workspace}/quick-search"


def search(company: Company, auth: dict[str, str], query: str) -> Response:
    return company.client.get(quick_path(company.workspace), headers=auth, params={"q": query})


def hit(kind: str, label: str, id_: ObjectId | str) -> dict[str, str]:
    return {"kind": kind, "id": str(id_), "label": label}


def expect_hits(response: Response, *expected: dict[str, str]) -> None:
    assert_status(response, 200)
    payload = response.json()
    assert payload.keys() == {"items"}
    assert isinstance(payload["items"], list)
    assert sorted(payload["items"], key=lambda item: (item["kind"], item["id"])) == sorted(
        expected, key=lambda item: (item["kind"], item["id"])
    )
    if "X-Total-Count" in response.headers:
        assert response.headers["X-Total-Count"] == str(len(expected))
    assert "no-store" in response.headers.get("Cache-Control", "").lower()


def order_numbers(company: Company, auth: dict[str, str]) -> set[str]:
    response = company.client.get(OVERVIEW, headers=auth)
    assert_status(response, 200)
    return {row["sales_order_no"] for row in response.json()["orders"]}


def contracts_for(company: Company, auth: dict[str, str], query: str) -> list[JsonObject]:
    response = company.client.get(LEDGER, headers=auth, params={"q": query})
    assert_status(response, 200)
    return response.json()


def fde_read_grant(company: Company) -> JsonObject:
    profile = company.client.get(f"{API}/auth/me", headers=company.admin)
    assert_status(profile, 200)
    return {"user_id": profile.json()["user_id"], "access": "READ"}


def document_hit(
    company: Company, filename: str, scope: str, *,
    auth: dict[str, str] | None = None,
    space: ObjectId | None = None,
    original: bytes = ORIGINAL,
    **grants: object,
) -> dict[str, str]:
    id_ = upload_original(
        company.client, auth or company.admin, company.space if space is None else space,
        filename, original, scope_type=scope, **grants,
    )
    return hit("document", filename, id_)


def check_read(
    company: Company, auth: dict[str, str], doc: dict[str, str], *, allowed: bool,
) -> None:
    id_ = int(doc["id"])
    detail = company.client.get(document_url(id_), headers=auth)
    preview = company.client.get(document_url(id_, "preview"), headers=auth)
    if allowed:
        assert_status(detail, 200)
        assert detail.json()["filename"] == doc["label"]
        assert detail.json()["can_read"] is True
        assert_status(preview, 200)
        assert preview.headers["content-type"] == "image/png" and preview.content
    else:
        assert_status(detail, 200, 403, 404)
        assert_status(preview, 403, 404)
        assert doc["label"] not in preview.text
        if detail.is_success:
            assert detail.json()["can_read"] is False
        else:
            assert doc["label"] not in detail.text


@pytest.mark.parametrize("actor", ["sales", "boss", "fde"])
def test_ac05_aggregates_exactly_the_authorized_business_hits(mapped: Company, actor: str) -> None:
    client = mapped.client
    boss, sales, fde = mapped.boss.auth, mapped.sales.auth, mapped.admin
    shared = document_hit(mapped, f"{PREFIX}DOC-SHARED.pdf", "COMPANY")
    secret = document_hit(
        mapped, f"{PREFIX}DOC-SECRET.pdf", "USER",
        user_grants=[user_access(mapped.boss), fde_read_grant(mapped)],
    )

    all_orders = {OWN, PEER, BOSS_ORDER}
    assert order_numbers(mapped, sales) == {OWN}
    assert order_numbers(mapped, boss) == order_numbers(mapped, fde) == all_orders
    rows = contracts_for(mapped, boss, PREFIX)
    assert {row["contract_no"] for row in rows} == {REGISTERED, CONFIDENTIAL}
    confidential = next(row for row in rows if row["contract_no"] == CONFIDENTIAL)
    link = client.put(
        document_url(int(secret["id"]), "contract-link"), headers=fde,
        json={"record_id": confidential["id"]},
    )
    assert_status(link, 200)
    assert link.json()["record_id"] == confidential["id"]
    fde_rows = contracts_for(mapped, fde, PREFIX)
    assert {(r["id"], r["contract_no"]) for r in fde_rows} == {
        (r["id"], r["contract_no"]) for r in rows
    }
    assert_status(client.get(LEDGER, headers=sales, params={"q": PREFIX}), 403)

    auth, orders, documents, denied = {
        "sales": (sales, {OWN}, [shared], [secret]),
        "boss": (boss, all_orders, [shared, secret], []),
        "fde": (fde, all_orders, [secret], [shared]),
    }[actor]
    for doc in documents:
        check_read(mapped, auth, doc, allowed=True)
    for doc in denied:
        check_read(mapped, auth, doc, allowed=False)
    ledger_hits = [] if actor == "sales" else [
        hit("contract", row["contract_no"], row["id"]) for row in rows
    ]
    expect_hits(
        search(mapped, auth, PREFIX),
        *(hit("order", number, number) for number in orders),
        *ledger_hits,
        *documents,
    )


def test_ac05_independent_ledger_access_does_not_expose_private_original(mapped: Company) -> None:
    boss, fde, client = mapped.boss.auth, mapped.admin, mapped.client
    private = document_hit(
        mapped, f"{CONFIDENTIAL}-ORIGINAL.pdf", "USER",
        user_grants=[user_access(mapped.sales), fde_read_grant(mapped)],
    )
    orphan = document_hit(
        mapped, f"{FILE_ONLY}.pdf", "USER", user_grants=[user_access(mapped.sales)],
        original=contract_pdf(FILE_ONLY, CUSTOMER),
    )
    check_read(mapped, mapped.sales.auth, private, allowed=True)
    check_read(mapped, mapped.sales.auth, orphan, allowed=True)
    recognized_orphan = recognized(client, mapped.sales.auth, int(orphan["id"]))
    assert f"合同编号：{FILE_ONLY}" in {
        line["text"] for page in recognized_orphan["pages"] for line in page["lines"]
    }
    (fde_row,) = contracts_for(mapped, fde, CONFIDENTIAL)
    link = client.put(
        document_url(int(private["id"]), "contract-link"), headers=fde,
        json={"record_id": fde_row["id"]},
    )
    assert_status(link, 200)
    (fde_linked,) = contracts_for(mapped, fde, CONFIDENTIAL)
    assert [str(doc["id"]) for doc in fde_linked["documents"]] == [private["id"]]
    check_read(mapped, boss, private, allowed=False)
    check_read(mapped, boss, orphan, allowed=False)
    (row,) = contracts_for(mapped, boss, CONFIDENTIAL)
    assert row["contract_no"] == CONFIDENTIAL and row["documents"] == []
    assert contracts_for(mapped, fde, FILE_ONLY) == []
    ledger = search(mapped, boss, CONFIDENTIAL)
    file_only_for_boss = search(mapped, boss, FILE_ONLY)
    file_only_for_sales = search(mapped, mapped.sales.auth, FILE_ONLY)
    expect_hits(ledger, hit("contract", CONFIDENTIAL, row["id"]))
    expect_hits(file_only_for_boss)
    expect_hits(file_only_for_sales, orphan)


def test_ac05_file_acl_modes_and_space_membership(company: Company) -> None:
    sales, boss = company.sales.auth, company.boss.auth
    company_doc = document_hit(company, f"{PREFIX}COMPANY.pdf", "COMPANY")
    reader_role = create_role(
        company.client, company.admin, role_payload("DEPT_ONLY", permissions=[READ_DOCS])
    )["id"]
    parent_reader = member(
        company.client, company.workspace, company.admin, "qs46-parent",
        company.sales_branch, reader_role,
    )
    parent_space = create_space(
        company.client, company.admin, "销售资料", [parent_reader, company.sales, company.boss]
    )
    parent_proof = document_hit(
        company, f"{PREFIX}PARENT-PROOF.pdf", "DEPT", space=parent_space,
        department_grants=[{"dept_id": company.sales_branch, "include_children": False}],
    )
    with_children = document_hit(
        company, f"{PREFIX}CHILD.pdf", "DEPT",
        department_grants=[{"dept_id": company.sales_branch, "include_children": True}],
    )
    user_doc = document_hit(
        company, f"{PREFIX}USER.pdf", "USER", user_grants=[user_access(company.sales)],
    )
    combined = document_hit(
        company, f"{PREFIX}COMBINED.pdf", "COMBINED", space=parent_space,
        department_grants=[{"dept_id": company.sales_branch, "include_children": True}],
        user_grants=[user_access(company.sales, "DENY"), user_access(company.boss)],
    )
    private_space = create_space(company.client, company.admin, "仅老板资料空间", [company.boss])
    private = document_hit(company, f"{PREFIX}SPACE.pdf", "COMPANY", space=private_space)
    for positive in (parent_proof, combined):
        check_read(company, parent_reader.auth, positive, allowed=True)
    for positive in (company_doc, with_children, user_doc):
        check_read(company, sales, positive, allowed=True)
    for negative in (parent_proof, combined, private):
        check_read(company, sales, negative, allowed=False)
    for positive in (company_doc, combined, private):
        check_read(company, boss, positive, allowed=True)
    sales_result = search(company, sales, PREFIX)
    boss_result = search(company, boss, PREFIX)
    parent_result = search(company, parent_reader.auth, PREFIX)
    expect_hits(sales_result, company_doc, with_children, user_doc)
    expect_hits(boss_result, company_doc, combined, private)
    expect_hits(parent_result, parent_proof, combined)


def test_ac05_revoked_file_read_and_upload_only_cannot_disclose_titles(company: Company) -> None:
    client, sales, boss = company.client, company.sales.auth, company.boss.auth
    granted = document_hit(
        company, f"{PREFIX}REVOKE.pdf", "USER",
        user_grants=[user_access(company.sales), user_access(company.boss)],
    )
    check_read(company, sales, granted, allowed=True)
    before = search(company, sales, PREFIX)
    path = document_url(int(granted["id"]), "acl")
    discover = {
        "scope_type": "USER", "user_grants": [
            user_access(company.sales, "DISCOVER"), user_access(company.boss)
        ],
    }
    assert_status(client.put(path, headers=company.admin, json=discover), 204)
    detail = client.get(document_url(int(granted["id"])), headers=sales)
    assert_status(detail, 200)
    assert detail.json()["filename"] == granted["label"] and detail.json()["can_read"] is False
    check_read(company, sales, granted, allowed=False)
    discovery_only = search(company, sales, PREFIX)
    assert_status(client.put(path, headers=company.admin, json={
        "scope_type": "USER", "user_grants": [user_access(company.boss)],
    }), 204)
    check_read(company, sales, granted, allowed=False)
    check_read(company, boss, granted, allowed=True)
    after = search(company, sales, PREFIX)

    upload_role = create_role(
        client, company.admin, role_payload("DEPT_AND_CHILD", permissions=["knowledge:upload"])
    )["id"]
    uploader = member(
        client, company.workspace, company.admin, "qs46-uploader", company.sales_dept, upload_role
    )
    upload_space = create_space(client, company.admin, "上传控制资料空间", [uploader, company.boss])
    uploaded = document_hit(
        company, f"{PREFIX}UPLOADED.pdf", "COMPANY", auth=uploader.auth, space=upload_space
    )
    check_read(company, boss, uploaded, allowed=True)
    check_read(company, uploader.auth, uploaded, allowed=False)
    from_uploader = search(company, uploader.auth, PREFIX)
    from_boss = search(company, boss, PREFIX)

    expect_hits(before, granted)
    expect_hits(discovery_only)
    expect_hits(after)
    expect_hits(from_uploader)
    expect_hits(from_boss, uploaded, granted)


@pytest.mark.parametrize(
    "new_scope, keep_operations, remaining_orders",
    [
        pytest.param("SELF_ONLY", True, {BOSS_ORDER}, id="self"),
        pytest.param("CUSTOM_DEPT", True, {OWN, PEER}, id="custom-department"),
        pytest.param("ALL", False, set(), id="operation-revoked-with-all-scope"),
    ],
)
def test_ac05_role_downgrade_revokes_old_session_and_rechecks_fresh_scope(
    mapped: Company, new_scope: str, keep_operations: bool, remaining_orders: set[str],
) -> None:
    client, old = mapped.client, mapped.boss.auth
    shared = document_hit(mapped, f"{PREFIX}ROLE.pdf", "COMPANY")
    check_read(mapped, old, shared, allowed=True)
    assert order_numbers(mapped, old) == {OWN, PEER, BOSS_ORDER}
    rows = contracts_for(mapped, old, PREFIX)
    assert {row["contract_no"] for row in rows} == {REGISTERED, CONFIDENTIAL}
    before = search(mapped, old, PREFIX)

    permissions = [VIEW_ORDERS, VIEW_LEDGER, READ_DOCS] if keep_operations else [READ_DOCS]
    selected_depts = [mapped.sales_dept] if new_scope == "CUSTOM_DEPT" else []
    changed = client.put(
        f"{ROLES}/{mapped.boss_role}", headers=mapped.admin,
        json={
            **role_payload(new_scope, permissions=permissions, custom_dept_ids=selected_depts),
            "code": "all", "name": "企业角色 ALL",
        },
    )
    assert_status(changed, 200)
    assert changed.json()["data_scope"] == new_scope
    stale_session = client.get(f"{API}/auth/me", headers=old)
    assert_status(stale_session, 401)
    stale = search(mapped, old, PREFIX)
    session = login(client, mapped.boss.username, EMPLOYEE_PASSWORD)
    fresh = headers(session["access_token"], mapped.workspace)
    if keep_operations:
        assert order_numbers(mapped, fresh) == remaining_orders
    else:
        assert_status(client.get(OVERVIEW, headers=fresh), 403)
    assert_status(client.get(LEDGER, headers=fresh, params={"q": PREFIX}), 403)
    check_read(mapped, fresh, shared, allowed=True)
    after = search(mapped, fresh, PREFIX)

    expect_hits(
        before, shared, *(hit("order", number, number) for number in (OWN, PEER, BOSS_ORDER)),
        *(hit("contract", row["contract_no"], row["id"]) for row in rows),
    )
    assert_status(stale, 401)
    assert stale.json() == stale_session.json()
    for label in (OWN, PEER, BOSS_ORDER, REGISTERED, CONFIDENTIAL, shared["label"]):
        assert label not in stale.text
    expect_hits(after, shared, *(hit("order", number, number) for number in remaining_orders))


def test_ac05_workspace_and_target_sources_cannot_reveal_foreign_records(mapped: Company) -> None:
    client = mapped.client
    token = mapped.admin["Authorization"].removeprefix("Bearer ")
    other = create_company(client, token, "qs46-b")
    number, contract = f"{PREFIX}B-SO", f"{PREFIX}B-HT"
    land_business(other, [(number, other.sales.id, other.sales_dept)], [contract])
    foreign = document_hit(other, f"{PREFIX}B-DOC.pdf", "COMPANY")
    assert order_numbers(other, other.boss.auth) == {number}
    (row,) = contracts_for(other, other.boss.auth, contract)
    assert row["contract_no"] == contract
    check_read(other, other.boss.auth, foreign, allowed=True)
    assert order_numbers(mapped, mapped.sales.auth) == {OWN}
    other_path, current_path = quick_path(other.workspace), quick_path(mapped.workspace)
    sales = mapped.sales.auth
    rejected = []
    for path, auth, target in (
        (other_path, {"Authorization": sales["Authorization"]}, {}),
        (other_path, {**sales, "X-Workspace-Id": str(other.workspace)}, {"workspace_id": other.workspace}),
        (other_path, sales, {}),
        (current_path, {**sales, "X-Workspace-Id": str(other.workspace)}, {}),
        (current_path, sales, {"workspace_id": other.workspace}),
        (current_path, mapped.admin, {"workspace_id": other.workspace}),
    ):
        history = client.get(path.removesuffix("quick-search") + "history", headers=auth, params=target)
        assert_status(history, 403)
        quick = client.get(path, headers=auth, params={**target, "q": PREFIX})
        rejected.append((quick, history))
    other_result = search(other, other.boss.auth, PREFIX)
    own = client.get(
        current_path, headers=sales, params={"q": PREFIX, "workspace_id": mapped.workspace}
    )
    path_only = client.get(
        current_path, headers={"Authorization": sales["Authorization"]}, params={"q": PREFIX}
    )
    fde_local = search(mapped, mapped.admin, f"{PREFIX}B-")
    for result, history in rejected:
        assert_status(result, 403)
        assert result.json() == history.json()
        for label in (OWN, PEER, number, contract, foreign["label"], row["id"]):
            assert label not in result.text
    expect_hits(other_result, hit("order", number, number), hit("contract", contract, row["id"]), foreign)
    expect_hits(own, hit("order", OWN, OWN))
    expect_hits(path_only, hit("order", OWN, OWN))
    expect_hits(fde_local)


def test_ac05_authentication_and_literal_query(company: Company) -> None:
    client, boss = company.client, company.boss.auth
    literal = document_hit(company, f"{PREFIX}LIT_01.pdf", "COMPANY")
    adjacent = document_hit(company, f"{PREFIX}LITX01.pdf", "COMPANY")
    check_read(company, boss, literal, allowed=True)
    check_read(company, boss, adjacent, allowed=True)
    unauthenticated_detail = client.get(document_url(int(literal["id"])))
    assert_status(unauthenticated_detail, 401)
    url = quick_path(company.workspace)
    anonymous = client.get(url, params={"q": PREFIX})
    invalid_queries = [client.get(url, headers=boss, params=params) for params in (
        {}, {"q": ""}, {"q": "   "},
    )]
    exact = search(company, boss, f"  {PREFIX}LIT_01  ")
    wildcard = search(company, boss, f"{PREFIX}%")
    assert_status(anonymous, 401)
    assert anonymous.headers.get("WWW-Authenticate") == "Bearer"
    assert anonymous.json() == unauthenticated_detail.json()
    assert PREFIX not in anonymous.text
    for invalid in invalid_queries:
        assert_status(invalid, 400, 422)
        assert "items" not in invalid.json() and PREFIX not in invalid.text
    expect_hits(exact, literal)
    expect_hits(wildcard)


def test_ac05_sandbox_creation_control_requires_fde(company: Company) -> None:
    client = company.client
    form = {"code": "qs46-sandbox-control"}
    for actor in (company.sales, company.boss):
        refused = client.post(SANDBOX, headers=actor.auth, json=form)
        assert_status(refused, 403)
        assert refused.json().keys() == {"detail"}
    # 复用被拒请求的编码，正向创建也证明拒绝时没有建出同名空间。
    fde = {"Authorization": company.admin["Authorization"]}
    created = client.post(SANDBOX, headers=fde, json=form)
    assert_status(created, 201)
    workspace = created.json()["workspace"]
    assert workspace["name"] == "华兴精密机械有限公司"
    assert workspace["id"] != company.workspace
