"""AC-03 的公开 HTTP 准备与授权对照。"""

from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from knowledge_qa_support import qa_database

from tests.test_ontology_mapping_contract import activate, land_sheet, validate
from tests.test_system_contract import (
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

COMMITMENTS = f"{API}/otc/commitments"
RECEIPTS = f"{API}/otc/bank-receipts"
COMMITMENT_READ, COMMITMENT_WRITE = "otc:commitment:read", "otc:commitment:write"
CLAIM_READ, CLAIM_WRITE = "otc:claim:read", "otc:claim:write"
CONTRACTS = f"{API}/knowledge/contracts"

FRAMEWORK = "AC03-FRAMEWORK"
FIRST = "AC03-DIRECT-30"
SECOND = "AC03-DIRECT-20"
CUSTOMER = "合成交付签约客户"
AFFILIATE = "合成关联付款公司"


@dataclass(frozen=True)
class Actor:
    username: str
    id: int
    role_id: int
    auth: dict[str, str] = field(repr=False)


@dataclass(frozen=True)
class OtcCase:
    client: TestClient
    workspace: int
    admin: dict[str, str] = field(repr=False)
    finance: int
    other_department: int
    sales: int
    contracts: dict[str, str]
    today: date

    def day(self, offset: int) -> str:
        return (self.today + timedelta(days=offset)).isoformat()

    def sign_in(self, username: str) -> dict[str, str]:
        session = login(self.client, username, EMPLOYEE_PASSWORD)
        return headers(session["access_token"], self.workspace)

    def actor(
        self, username: str, department: int, permissions: list[str], *, scope: str = "ALL",
    ) -> Actor:
        role = create_role(
            self.client, self.admin, {
                **role_payload(scope, permissions=permissions),
                "code": username,
            },
        )
        user = create_employee(
            self.client, self.admin, employee_payload(username, department, role["id"]),
        )
        auth = self.sign_in(username)
        profile = self.client.get(f"{API}/auth/me", headers=auth)
        assert_status(profile, 200)
        assert profile.json()["workspace_id"] == self.workspace
        assert profile.json()["user_id"] == user["id"]
        assert profile.json()["data_scope"] == scope
        assert set(profile.json()["permissions"]) == set(permissions)
        return Actor(username, user["id"], role["id"], auth)

    def require_public_entry(self, resource: str, actor: Actor, *permissions: str) -> None:
        catalog = self.client.get(f"{API}/system/permissions", headers=self.admin)
        assert_status(catalog, 200)
        missing = set(permissions) - {entry["code"] for entry in catalog.json()}
        # 先经过公开路由的否定对照，再为其他案例建立细分账号。
        assert_status(self.client.get(resource, headers=actor.auth), 403)
        assert not missing, f"AC-03 权限目录缺少 {sorted(missing)}"


def land_contract_facts(
    client: TestClient, auth: dict[str, str], today: date, sales: int, finance: int, other: int,
) -> None:
    signed = (today - timedelta(days=60)).isoformat()
    sheets = {
        "customers": ("customer_no customer_name", [("C-AC03", CUSTOMER)]),
        "contracts": (
            (
                "contract_no customer_no contract_type signed_date contract_amount "
                "contract_quantity receivable_amount department_id"
            ),
            [
                (FRAMEWORK, "C-AC03", "framework", signed, 400000, 180, 400000, sales),
                (FIRST, "C-AC03", "direct", signed, 300000, 20, 300000, finance),
                (SECOND, "C-AC03", "direct", signed, 200000, 10, 200000, other),
            ],
        ),
        "opportunities": (
            "opportunity_no customer_no contract_no opportunity_status",
            [("CRM-AC03", "C-AC03", FRAMEWORK, "已签约")],
        ),
        "sales_orders": (
            "sales_order_no contract_no opportunity_no product_code order_quantity department_id",
            [
                ("AC03-ORDER-A", FRAMEWORK, "CRM-AC03", "P1", 100, sales),
                ("AC03-ORDER-B", FRAMEWORK, "CRM-AC03", "P2", 80, other),
            ],
        ),
        "work_orders": (
            "work_order_no product_code completed_quantity production_mode sales_order_no",
            [("AC03-WORK", "P2", 80, "make_to_order", "AC03-ORDER-B")],
        ),
        "shipments": (
            "shipment_no sales_order_no shipped_quantity", [("AC03-SHIP", "AC03-ORDER-B", 20)],
        ),
        "invoices": (
            "invoice_no contract_no invoice_amount",
            [("AC03-INV-A", FIRST, 300000), ("AC03-INV-B", SECOND, 200000)],
        ),
        "payments": (
            "payment_no contract_no payment_amount",
            [("AC03-PAY-A", FIRST, 0), ("AC03-PAY-B", SECOND, 0)],
        ),
    }
    bindings = []
    for name, (headings, rows) in sheets.items():
        columns = headings.split()
        batch = land_sheet(client, auth, name, columns, rows)
        source: JsonObject = {"table_name": f"raw_{name}"}
        if name == "opportunities":
            source.update(batch_id=batch, sheet_name=name)
        bindings.append({
            "object": name, "kind": "main", "source": source,
            "fields": {column: column for column in columns},
        })
    joins = [
        {
            "from_table": "raw_sales_orders", "from_column": key,
            "to_table": target, "to_column": key,
        }
        for key, target in (
            ("contract_no", "raw_contracts"), ("opportunity_no", "raw_opportunities"),
        )
    ]
    joins.append({
        "from_table": "raw_work_orders", "from_column": "sales_order_no",
        "to_table": "raw_sales_orders", "to_column": "sales_order_no",
    })
    mapping = {
        "enabled_paths": ["framework", "direct", "make_to_order"],
        "bindings": bindings,
        "joins": joins,
    }
    validation = validate(client, auth, mapping)
    assert validation["valid"], validation["issues"]
    activate(client, auth, mapping)


@pytest.fixture(name="otc_case")
def otc_case(
    open_client: OpenClient, isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> Iterator[tuple[OtcCase, Actor]]:
    postgres = request.node.get_closest_marker("slow") is not None
    with (qa_database() if postgres else nullcontext()) as url:
        if url is not None:
            monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "s3-contract", "AC-03 合成工厂")["id"]
            admin = headers(token, workspace)
            finance, other, sales = (
                create_department(client, admin, name)["id"]
                for name in ("财务一部", "异地事业部", "销售计划部")
            )
            today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
            land_contract_facts(client, admin, today, sales, finance, other)
            case = OtcCase(client, workspace, admin, finance, other, sales, {}, today)
            control = case.actor("s3-ledger", finance, ["ontology:mapping:read"])
            for number, amount in ((FRAMEWORK, "400000"), (FIRST, "300000"), (SECOND, "200000")):
                response = client.get(CONTRACTS, headers=control.auth, params={"contract_no": number})
                assert_status(response, 200)
                assert response.headers["X-Total-Count"] == "1"
                (contract,) = response.json()
                assert contract["contract_no"] == number
                assert contract["customer_name"] == CUSTOMER
                assert contract["contract_amount"] == amount
                case.contracts[number] = contract["id"]
            assert len(set(case.contracts.values())) == 3
            yield case, control


def another_workspace(case: OtcCase, control: Actor) -> dict[str, str]:
    root_token = case.admin["Authorization"].split(" ", 1)[1]
    other = create_workspace(case.client, root_token, "s3-other", "AC-03 跨空间对照")["id"]
    wrong_space = {**control.auth, "X-Workspace-Id": str(other)}
    assert_status(case.client.get(f"{API}/auth/me", headers=wrong_space), 403)
    return headers(root_token, other)
