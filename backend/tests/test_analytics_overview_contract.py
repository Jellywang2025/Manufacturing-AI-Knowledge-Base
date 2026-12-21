"""工单 #20，AC-01 / AC-02。通过工作台 HTTP 接口验证经营预警。

下列分析路由、权限编码、映射扩展、请求与回执的线协议均为拟定；业务断言来自 Spec。
现有登录、权限目录、上传、映射、裁决、合同台账与审计接口直接使用冻结基线。
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.infra.raw_warehouse import RawFilter
from tests.raw_warehouse_support import raw_at, rows_at
from tests.sqlite_case_template import SqliteCaseRestore, SqliteCaseTemplates, prepared_sqlite_case
from tests.test_ingestion_raw_contract import Auth
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import MAPPINGS, Rows, activate, land_sheet, validate
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    CHANGED_PASSWORD,
    EMPLOYEE_PASSWORD,
    JsonObject,
    ObjectId,
    OpenClient,
    PublicResponse,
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

# 拟定公开入口与操作权限编码。
OVERVIEW = f"{API}/analysis/overview"
SETTINGS = f"{OVERVIEW}/settings"
PREFERENCE = f"{OVERVIEW}/preference"
VIEW = "analytics:overview:read"
SUPPLEMENT = "analytics:settlement:supplement"
SUPPLEMENT_AUDIT = "analytics.settlement.supplement"

# 拟定回执中的状态值与缺项值。金额及数量比较允许 JSON 数字或十进制字符串。
DELAYED, SHORT, DIFFERENT, UNSIGNED = "已确认延期", "临期未发齐", "发收有差异", "缺签收凭据"
OVERDUE, UPCOMING, INSUFFICIENT, PAID = "已确认逾期", "即将到期", "资料不足·待补依据", "已结清"
ORDER_FIRST, PAYMENT_FIRST = "order_first", "receivables_first"
TERM, CONFLICT, TRIGGER = "payment_term", "amount_conflict", "trigger_date"
MANUAL = "人工补录说明"
DAYS = (7, 8, 12, 13, 15, 16, 30, 31, 60, 61, 90, 91)
BUSINESS_TZ = timezone(timedelta(hours=8))
OVERVIEW_ROLES = ("reader", "editor", "outsider", "scoped")

# 拟定新增可选映射。异名原始列用来验证读取来自已生效映射。
OWNERSHIP = {"owner_user_id": "责任人编号", "department_id": "责任部门编号"}
LETTER = {
    "reference_letter_no": "征询函编号",
    "reference_delivery_date": "征询拟交期",
    "reference_letter_effective": "补充协议是否签署",
}
TERMS = {
    "payment_node": "付款节点",
    "payment_trigger_date": "实际触发日期",
    "payment_due_date": "正式到期日",
    "receivable_amount": "结算台账金额",
    "prepayment_amount": "合同约定预付款",
}


def read(client: TestClient, auth: Auth, url: str) -> JsonObject:
    response = client.get(url, headers=auth)
    checked(response, 200)
    value = response.json()
    assert isinstance(value, dict), f"{url} 应返回一个对象"
    return value


def read_list(client: TestClient, auth: Auth, url: str) -> list[JsonObject]:
    response = client.get(url, headers=auth)
    checked(response, 200)
    value = response.json()
    assert isinstance(value, list), f"{url} 应返回列表"
    return value


def checked(response: PublicResponse, *expected: int) -> None:
    assert response.status_code in expected, (
        f"{response.request.method} {response.request.url.path} HTTP {response.status_code}，"
        f"预期 {expected}；{response.text[:200]}"
    )


@dataclass(frozen=True)
class Account:
    username: str
    id: ObjectId
    workspace: ObjectId
    _auth: Auth | None = field(repr=False)

    @property
    def auth(self) -> Auth:
        assert self._auth is not None, f"用例准备阶段未登录 {self.username}"
        return self._auth

    @property
    def identity(self) -> "AccountIdentity":
        return AccountIdentity(self.username, self.id, self.workspace)

    def sign_in(self, client: TestClient) -> Auth:
        return headers(
            login(client, self.username, EMPLOYEE_PASSWORD)["access_token"], self.workspace
        )


@dataclass(frozen=True)
class AccountIdentity:
    username: str
    id: ObjectId
    workspace: ObjectId

    def without_session(self) -> Account:
        return Account(self.username, self.id, self.workspace, None)

    def enter(self, client: TestClient) -> Account:
        auth = headers(login(client, self.username, EMPLOYEE_PASSWORD)["access_token"], self.workspace)
        profile = read(client, auth, f"{API}/auth/me")
        assert (profile["user_id"], profile["workspace_id"]) == (self.id, self.workspace)
        return Account(self.username, self.id, self.workspace, auth)


def case_account_logins(request: pytest.FixtureRequest, roles: tuple[str, ...]) -> frozenset[str]:
    marker = request.node.get_closest_marker("case_account_logins")
    logins = frozenset(marker.args if marker is not None else roles)
    assert logins <= set(roles), "业务夹具标记包含未知角色"
    return logins


def restore_accounts(
    client: TestClient, roles: tuple[str, ...], identities: tuple[AccountIdentity, ...],
    logins: frozenset[str],
) -> tuple[Account, ...]:
    return tuple(
        actor.enter(client) if role in logins else actor.without_session()
        for role, actor in zip(roles, identities, strict=True)
    )


def account(
    client: TestClient,
    admin: Auth,
    name: str,
    dept: ObjectId,
    role_ids: list[ObjectId],
) -> Account:
    user = create_employee(
        client,
        admin,
        {**employee_payload(name, dept, role_ids[0]), "role_ids": role_ids},
    )
    workspace = int(admin["X-Workspace-Id"])
    return AccountIdentity(name, user["id"], workspace).enter(client)


@dataclass(frozen=True)
class Case:
    client: TestClient
    admin: Auth
    other_admin: Auth
    reader: Account
    editor: Account
    outsider: Account
    scoped: Account
    today: date
    fields: dict[str, set[str]]
    mapping_id: ObjectId
    shipment_batch: ObjectId
    ruling_id: ObjectId

    def day(self, offset: int) -> str:
        return (self.today + timedelta(days=offset)).isoformat()

    def require_mapped(self, object_name: str, fields: dict[str, str]) -> None:
        missing = set(fields) - self.fields[object_name]
        assert not missing, f"{object_name} 尚未提供可选映射，后续行为待测：{sorted(missing)}"


def land_case(
    client: TestClient,
    auth: Auth,
    today: date,
    owners: list[tuple[ObjectId, ObjectId]],
) -> tuple[JsonObject, dict[str, set[str]], ObjectId]:
    first, second, own, hidden = owners

    def day(offset: int) -> str:
        return (today + timedelta(days=offset)).isoformat()

    contracts: Rows = [
        ("HT-01", "C-01", "framework", day(-30), 1_100, None, None, None, None, None, *first),
        ("HT-77", "C-01", "framework", day(-30), 1_000, None, day(-20), None, 1_000, 300, *first),
        ("HT-88", "C-01", "framework", day(-30), 1_200, None, day(-20), None, 1_300, None, *second),
        (
            "HT-TODAY",
            "C-01",
            "framework",
            day(-30),
            600,
            "验收后付款",
            day(-10),
            day(0),
            600,
            None,
            *own,
        ),
        (
            "HT-LATE",
            "C-01",
            "framework",
            day(-30),
            700,
            "验收后付款",
            day(-11),
            day(-1),
            700,
            None,
            *first,
        ),
        (
            "HT-SOON",
            "C-01",
            "framework",
            day(-30),
            800,
            "验收后付款",
            day(-8),
            day(2),
            800,
            None,
            *first,
        ),
        (
            "HT-TRIGGER",
            "C-01",
            "framework",
            day(-30),
            900,
            "验收后付款",
            None,
            day(-2),
            900,
            None,
            *hidden,
        ),
        (
            "HT-PAID",
            "C-01",
            "framework",
            day(-30),
            500,
            "验收后付款",
            day(-10),
            day(0),
            500,
            None,
            *first,
        ),
    ]
    sales: Rows = [
        ("0007", "HT-01", "CRM-01", "P-01", 60, 600, day(-3), *first, "LF-01", day(20), "否"),
        ("0012", "HT-01", "CRM-01", "P-01", 50, 500, day(5), *second, None, None, None),
        ("0019", "HT-01", "CRM-01", "P-01", 55, 550, day(-3), *own, None, None, None),
        ("0030", "HT-01", "CRM-01", "P-01", 10, 100, day(2), *hidden, None, None, None),
    ] + [
        (f"ORD-{n:02}", "HT-01", "CRM-01", "P-02", 10, 100, day(n), *first, None, None, None)
        for n in DAYS
    ]
    sheets: dict[str, tuple[str, dict[str, str], Rows]] = {
        "customers": ("customer_no customer_name", {}, [("C-01", "脱敏客户甲")]),
        "contracts": (
            "contract_no customer_no contract_type signed_date contract_amount",
            TERMS | OWNERSHIP,
            contracts,
        ),
        "opportunities": (
            "opportunity_no customer_no contract_no",
            {},
            [("CRM-01", "C-01", "HT-01")],
        ),
        "sales_orders": (
            "sales_order_no contract_no opportunity_no product_code order_quantity order_amount promised_date",
            OWNERSHIP | LETTER,
            sales,
        ),
        "work_orders": (
            "work_order_no production_mode product_code completed_quantity completed_date",
            {},
            [("WO-01", "merged", "P-01", 100, day(-10))],
        ),
        "production_allocations": (
            "allocation_no work_order_no sales_order_no allocated_quantity",
            {},
            [("AL-01", "WO-01", "0007", 60), ("AL-02", "WO-01", "0012", 30)],
        ),
        "shipments": (
            "shipment_no sales_order_no shipped_quantity shipped_date customer_signed_at signed_quantity",
            {},
            [
                ("SH-101", "0007", 30, day(-6), day(-5), 25),
                ("SH-102", "0012", 45, day(-6), day(-5), 40),
                ("SH-103", "0019", 55, day(-6), None, None),
            ],
        ),
        "invoices": (
            "invoice_no contract_no invoice_date invoice_amount",
            {},
            [
                ("INV-77", "HT-77", day(-26), 1_000),
                ("INV-88", "HT-88", day(-26), 1_200),
            ],
        ),
        "payments": (
            "payment_no invoice_no contract_no payment_date payment_amount",
            {},
            [
                ("PAY-PRE-77", "INV-77", "HT-77", day(-25), 300),
                ("PAY-88", "INV-88", "HT-88", day(-24), 50),
                ("PAY-LATE", None, "HT-LATE", day(-5), 250),
                ("PAY-CLOSED", None, "HT-PAID", day(-5), 500),
            ],
        ),
    }
    templates = read(client, auth, f"{MAPPINGS}/templates")
    published = {
        item["code"]: {field["code"] for field in item["fields"]} for item in templates["objects"]
    }
    bindings: list[JsonObject] = []
    batches: dict[str, ObjectId] = {}
    fields: dict[str, set[str]] = {}
    for obj, (base, optional, rows) in sheets.items():
        sheet_name = f"overview_{obj}"
        base_columns = base.split()
        batch = land_sheet(client, auth, sheet_name, base_columns + list(optional.values()), rows)
        batches[obj] = batch
        mapped = {column: column for column in base_columns}
        mapped.update({key: column for key, column in optional.items() if key in published[obj]})
        fields[obj] = set(mapped)
        bindings.append(
            {
                "object": obj,
                "kind": "bridge" if obj == "production_allocations" else "main",
                "source": {
                    "table_name": f"raw_{sheet_name}",
                    "sheet_name": sheet_name,
                    "batch_id": batch,
                },
                "fields": mapped,
            }
        )
    draft = {
        "enabled_paths": ["framework", "merged"],
        "bindings": bindings,
        "joins": [
            {
                "from_table": f"raw_overview_{source}",
                "from_column": key,
                "to_table": f"raw_overview_{target}",
                "to_column": key,
            }
            for source, key, target in (
                ("opportunities", "contract_no", "contracts"),
                ("sales_orders", "contract_no", "contracts"),
                ("sales_orders", "opportunity_no", "opportunities"),
                ("production_allocations", "work_order_no", "work_orders"),
                ("production_allocations", "sales_order_no", "sales_orders"),
                ("shipments", "sales_order_no", "sales_orders"),
                ("invoices", "contract_no", "contracts"),
                ("payments", "contract_no", "contracts"),
            )
        ],
    }
    preview = validate(client, auth, draft)
    assert preview["valid"], preview["issues"]
    (work,) = preview["allocation_preview"]
    assert (work["work_order_no"], work["completed_quantity"], work["unallocated_quantity"]) == (
        "WO-01",
        100,
        10,
    )
    assert {row["sales_order_no"]: row["allocated_quantity"] for row in work["allocations"]} == {
        "0007": 60,
        "0012": 30,
    }
    mapping = activate(client, auth, draft)
    assert read_list(client, auth, f"{MAPPINGS}/versions")[0]["id"] == mapping["id"]
    return mapping, fields, batches["shipments"]


@dataclass(frozen=True)
class OverviewSeed:
    users: tuple[AccountIdentity, AccountIdentity, AccountIdentity, AccountIdentity]
    today: date
    fields: tuple[tuple[str, frozenset[str]], ...]
    mapping_id: ObjectId
    shipment_batch: ObjectId
    ruling_id: ObjectId

    @classmethod
    def capture(cls, fixture: Case) -> "OverviewSeed":
        return cls(
            (
                fixture.reader.identity, fixture.editor.identity,
                fixture.outsider.identity, fixture.scoped.identity,
            ),
            fixture.today,
            tuple((name, frozenset(fields)) for name, fields in fixture.fields.items()),
            fixture.mapping_id,
            fixture.shipment_batch,
            fixture.ruling_id,
        )

    def open(
        self, client: TestClient, environment: dict[str, str], logins: frozenset[str],
    ) -> Case:
        reader, editor, outsider, scoped = restore_accounts(client, OVERVIEW_ROLES, self.users, logins)
        token = login(client, environment["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
        return Case(
            client, headers(token["access_token"], reader.workspace),
            headers(token["access_token"], outsider.workspace), reader, editor, outsider, scoped,
            self.today, {name: set(fields) for name, fields in self.fields},
            self.mapping_id, self.shipment_batch, self.ruling_id,
        )


@pytest.fixture
def case(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[Case]:
    today = datetime.now(BUSINESS_TZ).date()
    logins = case_account_logins(request, OVERVIEW_ROLES)

    def provision(client: TestClient) -> Case:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "overview-pump", "脱敏泵业")
        other = create_workspace(client, token, "overview-other", "脱敏异厂")
        admin, other_admin = headers(token, workspace["id"]), headers(token, other["id"])
        sales = create_department(client, admin, "销售部")["id"]
        finance = create_department(client, admin, "财务部")["id"]
        planning = create_department(client, admin, "计划部")["id"]
        other_dept = create_department(client, other_admin, "异厂财务部")["id"]
        registered = {row["code"] for row in read_list(client, admin, f"{API}/system/permissions")}
        view = sorted({VIEW} & registered)
        ruling = sorted(
            {"ontology:ruling:read", "ontology:ruling:create", "ontology:ruling:confirm"}
        )
        read_role = create_role(client, admin, role_payload("ALL", permissions=view))
        edit_role = create_role(
            client,
            admin,
            {
                **role_payload(
                    "ALL", permissions=view + ruling + sorted({SUPPLEMENT} & registered)
                ),
                "code": "finance-editor",
                "name": "财务负责人",
            },
        )
        custom_role = create_role(
            client,
            admin,
            role_payload(
                "CUSTOM_DEPT",
                custom_dept_ids=[sales],
                permissions=view,
            ),
        )
        self_role = create_role(
            client,
            admin,
            role_payload(
                "SELF_ONLY",
                permissions=view + sorted({SUPPLEMENT} & registered),
            ),
        )
        outside_role = create_role(client, other_admin, role_payload("ALL", permissions=view))
        reader = account(client, admin, "overview_sales", sales, [read_role["id"]])
        editor = account(client, admin, "overview_finance", finance, [edit_role["id"]])
        outsider = account(
            client, other_admin, "overview_outside", other_dept, [outside_role["id"]]
        )
        scoped = account(
            client, admin, "overview_planning", planning, [custom_role["id"], self_role["id"]]
        )
        mapping, fields, batch = land_case(
            client,
            admin,
            today,
            [
                (reader.id, sales),
                (editor.id, finance),
                (scoped.id, finance),
                (editor.id, planning),
            ],
        )
        card = client.post(
            RULINGS,
            headers=editor.auth,
            json={
                "name": "经营预警交付数量",
                "metric_code": "delivered_quantity",
                "owner_user_id": editor.id,
                "mapping_version_id": mapping["id"],
                "batch_id": batch,
                "positions": [
                    {"department_id": sales, "method": SHIP},
                    {"department_id": finance, "method": SIGN},
                ],
            },
        )
        assert_status(card, 201)
        card_path = f"{RULINGS}/{card.json()['id']}"
        # 后续版本已确认但尚未生效，概览应引用当前正式口径。
        version = client.post(
            f"{card_path}/versions",
            headers=editor.auth,
            json={
                "method": SHIP,
                "effective_on": (today - timedelta(days=20)).isoformat(),
            },
        )
        assert_status(version, 201)
        future = client.post(
            f"{card_path}/versions",
            headers=editor.auth,
            json={
                "method": SIGN,
                "effective_on": (today + timedelta(days=10)).isoformat(),
            },
        )
        assert_status(future, 201)
        snapshot = client.post(
            f"{card_path}/snapshots", headers=editor.auth, json={"business_date": today.isoformat()}
        )
        assert_status(snapshot, 200, 201)
        assert snapshot.json()["version_id"] == version.json()["id"]
        assert Decimal(snapshot.json()["value"]) == 130
        card_detail = read(client, editor.auth, card_path)
        assert set(card_detail["provenance"]["raw_doc_nos"]) == {"SH-101", "SH-102", "SH-103"}
        return Case(
            client,
            admin,
            other_admin,
            reader,
            editor,
            outsider,
            scoped,
            today,
            fields,
            mapping["id"],
            batch,
            version.json()["id"],
        )

    with prepared_sqlite_case(
        request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates, today,
        provision,
        OverviewSeed.capture,
        lambda client, seed: seed.open(client, isolated_env, logins),
    ) as prepared:
        yield prepared


@pytest.mark.case_account_logins()
def test_public_prerequisites_and_source_documents(
    case: Case, isolated_env: dict[str, str]
) -> None:
    batch = read(case.client, case.admin, f"{API}/ingestion/batches/{case.shipment_batch}")
    assert (batch["status"], batch["row_count"]) == ("completed", 3)
    # 台账已走公开上传；这里只读核对原单，避免把错用夹具误报为经营红灯。
    workspace = case.reader.workspace
    with raw_at(isolated_env, workspace) as raw:
        assert rows_at(raw, "raw_overview_shipments", (
            "raw_doc_no", "sales_order_no", "shipped_quantity", "customer_signed_at", "signed_quantity",
        )) == [
            ("SH-101", "0007", "30", case.day(-5), "25"),
            ("SH-102", "0012", "45", case.day(-5), "40"),
            ("SH-103", "0019", "55", None, None),
        ]
        assert rows_at(raw, "raw_overview_sales_orders", (
            "order_quantity", "promised_date", "征询函编号", "征询拟交期", "补充协议是否签署",
        ), relation=RawFilter("raw_doc_no", ("0007",))) == [
            ("60", case.day(-3), "LF-01", case.day(20), "否"),
        ]
        assert rows_at(raw, "raw_overview_contracts", (
            "raw_doc_no", "contract_amount", "合同约定预付款", "付款节点", "正式到期日", "结算台账金额",
        ), relation=RawFilter("raw_doc_no", ("HT-77", "HT-88"))) == [
            ("HT-77", "1000", "300", None, None, "1000"),
            ("HT-88", "1200", None, None, None, "1300"),
        ]
        assert rows_at(raw, "raw_overview_payments", ("raw_doc_no", "payment_amount"),
                       relation=RawFilter("contract_no", ("HT-77",))) == [("PAY-PRE-77", "300")]


def orders(data: JsonObject) -> dict[str, JsonObject]:
    # 拟定回执字段 orders、sales_order_no。
    return {row["sales_order_no"]: row for row in data["orders"]}


def receivables(data: JsonObject) -> dict[str, JsonObject]:
    # 拟定回执字段 receivables、contract_no。
    return {row["contract_no"]: row for row in data["receivables"]}


def test_ac01_each_account_keeps_its_own_priority_after_fresh_login(case: Case) -> None:
    client, a, b = case.client, case.reader, case.editor
    # 拟定字段 priority。验证新登录和重复读回所见顺序，不假定存在哪一层。
    for auth in (a.auth, b.auth):
        assert read(client, auth, OVERVIEW)["priority"] == ORDER_FIRST
    checked(client.put(PREFERENCE, headers=a.auth, json={"priority": PAYMENT_FIRST}), 200, 204)
    assert read(client, b.auth, OVERVIEW)["priority"] == ORDER_FIRST
    checked(client.put(PREFERENCE, headers=b.auth, json={"priority": PAYMENT_FIRST}), 200, 204)
    checked(client.put(PREFERENCE, headers=a.auth, json={"priority": ORDER_FIRST}), 200, 204)
    assert read(client, a.sign_in(client), OVERVIEW)["priority"] == ORDER_FIRST
    assert read(client, b.sign_in(client), OVERVIEW)["priority"] == PAYMENT_FIRST
    assert read(client, case.outsider.auth, OVERVIEW)["priority"] == ORDER_FIRST


def test_ac01_warning_days_change_both_lists_and_are_isolated_by_workspace(case: Case) -> None:
    client = case.client

    def verify(days: int) -> None:
        # 拟定字段 warning_days、labels、status。
        data = read(client, case.reader.auth, OVERVIEW)
        assert data["warning_days"] == days
        hourglass = orders(data)
        observed = {
            number
            for number, row in hourglass.items()
            if number.startswith("ORD-") and SHORT in row["labels"]
        }
        assert observed == {f"ORD-{n:02}" for n in DAYS if n <= days}

    verify(7)
    for days in (15, 30, 60, 90, 12, 1, 7):
        checked(client.put(SETTINGS, headers=case.admin, json={"warning_days": days}), 200, 204)
        assert read(client, case.other_admin, OVERVIEW)["warning_days"] == 7
        verify(days)
    for invalid in (0, -1, 1.5, False):
        checked(client.put(SETTINGS, headers=case.admin, json={"warning_days": invalid}), 400, 422)
    verify(7)
    # 另一个测试独立验证四档，本用例还要求回款清单响应同一工作空间设置。
    case.require_mapped("contracts", TERMS)
    assert receivables(read(client, case.reader.auth, OVERVIEW))["HT-SOON"]["status"] == UPCOMING
    checked(client.put(SETTINGS, headers=case.admin, json={"warning_days": 1}), 200, 204)
    short_window = receivables(read(client, case.reader.auth, OVERVIEW))
    assert short_window.get("HT-SOON", {}).get("status") != UPCOMING
    assert short_window["HT-TODAY"]["status"] == UPCOMING


@pytest.mark.case_account_logins()
def test_ac01_order_labels_and_amounts_preserve_the_shipment_evidence(case: Case) -> None:
    data = read(case.client, case.admin, OVERVIEW)
    data_orders = orders(data)
    # 拟定字段 mapping_version_id、ruling_version_id、labels、promised_date、
    # unshipped_quantity、shipments、shipment_no、difference_quantity。
    assert (data["mapping_version_id"], data["ruling_version_id"]) == (
        case.mapping_id,
        case.ruling_id,
    )
    scenarios = [
        ("0007", "SH-101", {DELAYED, DIFFERENT}, 30, 5),
        ("0012", "SH-102", {SHORT, DIFFERENT}, 5, 5),
        ("0019", "SH-103", {UNSIGNED}, 0, None),
    ]
    for order_no, shipment_no, labels, unshipped, difference in scenarios:
        item = data_orders[order_no]
        assert set(item["labels"]) == labels
        assert Decimal(str(item["unshipped_quantity"])) == unshipped
        (shipment,) = item["shipments"]
        assert shipment["shipment_no"] == shipment_no
        amount = shipment["difference_quantity"]
        if difference is None:
            assert amount is None
        else:
            assert Decimal(str(amount)) == difference
    assert data_orders["0007"]["promised_date"] == case.day(-3)


@pytest.mark.case_account_logins()
def test_ac01_unconfirmed_letter_is_reference_and_merged_residual_is_unallocated(
    case: Case,
) -> None:
    data = read(case.client, case.admin, OVERVIEW)
    # 拟定字段 work_orders、work_order_no、completed_quantity、allocations、allocated_quantity、
    # unallocated_quantity、unallocated_label、reference_letters、reference_no、proposed_date、label。
    (work,) = [row for row in data["work_orders"] if row["work_order_no"] == "WO-01"]
    assert Decimal(str(work["completed_quantity"])) == 100
    assert {
        row["sales_order_no"]: Decimal(str(row["allocated_quantity"]))
        for row in work["allocations"]
    } == {"0007": 60, "0012": 30}
    assert Decimal(str(work["unallocated_quantity"])) == 10
    assert work["unallocated_label"] == "分配待定"
    case.require_mapped("sales_orders", LETTER)
    order = orders(data)["0007"]
    assert order["promised_date"] == case.day(-3) and DELAYED in order["labels"]
    reference = next(row for row in order["reference_letters"] if row["reference_no"] == "LF-01")
    assert reference["proposed_date"] == case.day(20)
    assert reference["label"] == "未生效参考函件"


@pytest.mark.case_account_logins()
def test_ac02_receivables_use_due_day_and_complete_evidence(case: Case) -> None:
    data = read(case.client, case.admin, OVERVIEW)
    case.require_mapped("contracts", TERMS)
    rows = receivables(data)
    # 拟定字段 status、outstanding_amount、missing_items、due_date、paid_amount、prepayment_status。
    expected = {
        "HT-TODAY": UPCOMING,
        "HT-LATE": OVERDUE,
        "HT-SOON": UPCOMING,
        "HT-TRIGGER": INSUFFICIENT,
        "HT-PAID": PAID,
        "HT-77": INSUFFICIENT,
        "HT-88": INSUFFICIENT,
    }
    assert {number: rows[number]["status"] for number in expected} == expected
    assert rows["HT-TODAY"]["due_date"] == case.day(0)
    assert rows["HT-LATE"]["due_date"] == case.day(-1)
    assert Decimal(str(rows["HT-LATE"]["outstanding_amount"])) == 450
    assert Decimal(str(rows["HT-PAID"]["outstanding_amount"])) == 0
    assert TRIGGER in rows["HT-TRIGGER"]["missing_items"]
    assert rows["HT-77"]["prepayment_status"] == PAID
    assert Decimal(str(rows["HT-77"]["paid_amount"])) == 300
    assert Decimal(str(rows["HT-77"]["outstanding_amount"])) == 700
    assert TERM in rows["HT-77"]["missing_items"] and rows["HT-77"]["due_date"] is None
    assert {TERM, CONFLICT} <= set(rows["HT-88"]["missing_items"])


def record(case: Case, contract_no: str) -> JsonObject:
    # 既有合同台账公开入口用于取得映射记录身份，避免按显示单号直接写入。
    (row,) = read_list(
        case.client, case.admin, f"{API}/knowledge/contracts?contract_no={contract_no}"
    )
    return row


def supplement_path(row: JsonObject) -> str:
    # 拟定：使用既有合同台账 record id，补录某一条业务记录。
    return f"{OVERVIEW}/receivables/{row['id']}/supplement"


def test_ac02_all_data_scope_alone_cannot_save_a_supplement(case: Case) -> None:
    row = record(case, "HT-77")
    payload = {"due_date": case.day(-2), "explanation": "双方已核对余款到账日。"}  # 拟定字段
    assert read(case.client, case.reader.auth, f"{API}/auth/me")["data_scope"] == "ALL"
    checked(case.client.put(supplement_path(row), headers=case.reader.auth, json=payload), 403)
    checked(
        case.client.put(supplement_path(row), headers=case.outsider.auth, json=payload), 403, 404
    )


def test_ac02_authorized_supplement_reclassifies_while_preserving_history_and_audit(
    case: Case,
) -> None:
    client, auth = case.client, case.editor.auth
    before = receivables(read(client, auth, OVERVIEW))
    case.require_mapped("contracts", TERMS)
    assert before["HT-77"]["status"] == before["HT-88"]["status"] == INSUFFICIENT
    profile = read(client, auth, f"{API}/auth/me")
    assert not profile["is_fde_admin"] and SUPPLEMENT in profile["permissions"]
    row77, row88 = record(case, "HT-77"), record(case, "HT-88")
    path77, path88 = supplement_path(row77), supplement_path(row88)
    audit_before = {row["id"] for row in read_list(client, case.admin, AUDIT_LOGS)}
    # 拟定字段 due_date、payment_node、confirmed_amount、explanation；请求省略附件字段。
    checked(client.put(path77, headers=auth, json={"due_date": case.day(-2)}), 400, 422)
    checked(
        client.put(path77, headers=auth, json={"due_date": case.day(-2), "explanation": "  "}),
        400,
        422,
    )
    assert receivables(read(client, auth, OVERVIEW))["HT-77"]["status"] == INSUFFICIENT
    first = {"due_date": case.day(-2), "explanation": "与财务核对，余款按约定到期。"}
    checked(client.put(path77, headers=auth, json=first), 200, 201, 204)
    after = receivables(read(client, case.reader.auth, OVERVIEW))["HT-77"]
    assert after["status"] == OVERDUE and Decimal(str(after["outstanding_amount"])) == 700
    # 拟定回执字段 source、label、user_id、username、created_at。
    source = after["source"]
    assert (source["label"], source["user_id"], source["username"]) == (
        MANUAL,
        case.editor.id,
        case.editor.username,
    )
    saved_at = datetime.fromisoformat(source["created_at"])
    assert saved_at.tzinfo is not None and saved_at.astimezone(BUSINESS_TZ).date() == case.today

    corrected = {"due_date": case.day(3), "explanation": "客户已确认余款截止日更正。"}
    checked(client.put(path77, headers=auth, json=corrected), 200, 201, 204)
    resolved = {
        "payment_node": "验收后付款",
        "due_date": case.day(-1),
        "confirmed_amount": "1200",
        "explanation": "核对双方结算台账后以确认金额为准。",
    }
    checked(client.put(path88, headers=auth, json=resolved), 200, 201, 204)
    refreshed = receivables(read(client, case.editor.sign_in(client), OVERVIEW))
    assert refreshed["HT-77"]["status"] == UPCOMING and refreshed["HT-77"]["due_date"] == case.day(
        3
    )
    assert refreshed["HT-88"]["status"] == OVERDUE
    assert Decimal(str(refreshed["HT-88"]["outstanding_amount"])) == 1150
    assert not refreshed["HT-88"]["missing_items"]

    # 拟定历史 GET、id、version、explanation、due_date、attachment_ids；审计沿用已存在公开接口。
    revisions = sorted(
        read_list(client, auth, f"{path77}/history"), key=lambda item: item["version"]
    )
    assert len(revisions) == 2 and revisions[0]["version"] < revisions[1]["version"]
    for saved, original in zip(revisions, (first, corrected), strict=True):
        assert {key: saved[key] for key in original} == original
        assert saved["attachment_ids"] == []
    (resolved_revision,) = read_list(client, auth, f"{path88}/history")
    audit = [
        entry
        for entry in read_list(client, case.admin, AUDIT_LOGS)
        if entry["id"] not in audit_before and entry["action"] == SUPPLEMENT_AUDIT
    ]
    assert {row["resource_id"] for row in audit} == {
        revisions[0]["id"],
        revisions[1]["id"],
        resolved_revision["id"],
    }
    assert len(audit) == 3 and {row["user_id"] for row in audit} == {case.editor.id}
    assert record(case, "HT-77")["contract_amount"] == row77["contract_amount"]
    assert record(case, "HT-88")["contract_amount"] == row88["contract_amount"]


def test_ac01_ac02_overview_respects_union_scope_and_workspace(case: Case) -> None:
    client = case.client
    data = read(client, case.scoped.auth, OVERVIEW)
    case.require_mapped("sales_orders", OWNERSHIP)
    case.require_mapped("contracts", OWNERSHIP)
    assert (set(orders(data)) & {"0007", "0012", "0019", "0030"}) == {"0007", "0019"}
    assert (set(receivables(data)) & {"HT-77", "HT-88", "HT-TODAY", "HT-TRIGGER"}) == {
        "HT-77",
        "HT-TODAY",
    }
    checked(
        client.put(
            supplement_path(record(case, "HT-88")),
            headers=case.scoped.auth,
            json={"due_date": case.day(2), "explanation": "核对付款日。"},
        ),
        403,
        404,
    )
    other = read(client, case.outsider.auth, OVERVIEW)
    assert "0007" not in orders(other) and "HT-77" not in receivables(other)
    wrong_space = {**case.outsider.auth, "X-Workspace-Id": str(case.reader.workspace)}
    checked(client.get(OVERVIEW, headers=wrong_space), 403)


@pytest.mark.case_account_logins("scoped", "outsider")
def test_risk_kpis_follow_authorized_overview_rows(case: Case) -> None:
    data = read(case.client, case.admin, OVERVIEW)
    kpis = data["kpis"]
    assert kpis["confirmed_delayed_order_count"] == 1
    assert Decimal(kpis["confirmed_overdue_amount"]) == Decimal(450)
    assert Decimal(kpis["unallocated_production_quantity"]) == 10
    known_missing = [
        Decimal(row["outstanding_amount"])
        for row in data["receivables"]
        if row["status"] == INSUFFICIENT and row["outstanding_amount"] is not None
    ]
    assert Decimal(kpis["insufficient_evidence_amount"]) == sum(known_missing)
    scoped = read(case.client, case.scoped.auth, OVERVIEW)
    assert Decimal(scoped["kpis"]["unallocated_production_quantity"]) == 0
    other = read(case.client, case.outsider.auth, OVERVIEW)
    assert other["kpis"]["confirmed_delayed_order_count"] == 0
    assert Decimal(other["kpis"]["confirmed_overdue_amount"]) == 0
