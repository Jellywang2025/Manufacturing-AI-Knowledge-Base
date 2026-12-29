"""工单 #12 的公开 HTTP 契约，覆盖 AC-02 和 AC-09 的计算方法日志。"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.sqlite_case_template import SqliteCaseRestore, SqliteCaseTemplates, prepared_sqlite_case
from tests.test_ingestion_raw_contract import Auth
from tests.test_ontology_mapping_contract import MAPPINGS, activate, land_sheet, landed_mapping
from tests.test_system_contract import (
    API,
    CHANGED_PASSWORD,
    EMPLOYEE_PASSWORD,
    ROLES,
    JsonObject,
    ObjectId,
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

RULINGS = f"{API}/ontology/rulings"
RULING_PERMISSIONS = {"ontology:ruling:read", "ontology:ruling:create", "ontology:ruling:confirm"}
CARD_NAME = "客户交付数量"
OWNER = "交付负责人林岚"
SHIP = "shipped_quantity"
SIGN = "signed_quantity"
FIRST_DAY = "2026-05-01"
UNPUBLISHED_BEFORE_SWITCH = "2026-05-14"
BEFORE_SWITCH = "2026-05-15"
SWITCH_DAY = "2026-05-16"
AFTER_SWITCH = "2026-05-17"
DISPATCH_SHEET = "ruling_dispatch"
DISPATCH_FIELDS = {
    "shipment_no": "出库单据",
    "sales_order_no": "对应订单",
    "shipped_quantity": "出库件数",
    "shipped_date": "出库日",
    "customer_signed_at": "客户回单日",
    "signed_quantity": "客户实收件数",
}


@dataclass(frozen=True)
class RulingCase:
    client: TestClient
    admin: Auth
    clerk: Auth
    owner: Auth
    ungranted: Auth
    outsider: Auth
    workspace_id: ObjectId
    role_id: ObjectId
    card_input: JsonObject
    batch: JsonObject


@dataclass(frozen=True)
class RulingIdentity:
    username: str
    id: ObjectId
    workspace: ObjectId
    permissions: frozenset[str]

    def login(self, client: TestClient) -> Auth:
        access_token = login(client, self.username, EMPLOYEE_PASSWORD)["access_token"]
        session = headers(access_token, self.workspace)
        profile = client.get(f"{API}/auth/me", headers=session)
        assert_status(profile, 200)
        assert profile.json()["user_id"] == self.id
        assert profile.json()["workspace_id"] == self.workspace
        assert profile.json()["data_scope"] == "ALL"
        assert set(profile.json()["permissions"]) == self.permissions
        return session


@dataclass(frozen=True)
class RulingSeed:
    clerk: RulingIdentity
    owner: RulingIdentity
    ungranted: RulingIdentity
    outsider: RulingIdentity
    role_id: ObjectId
    sales: ObjectId
    warehouse: ObjectId
    mapping_id: ObjectId
    batch_id: ObjectId


@dataclass(frozen=True)
class RulingSetup:
    client: TestClient
    seed: RulingSeed
    admin: Auth | None = None

    def open(self, environment: dict[str, str]) -> RulingCase:
        seed = self.seed
        workspace = seed.owner.workspace
        admin = self.admin
        if admin is None:
            session = login(self.client, environment["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
            admin = headers(session["access_token"], workspace)
        clerk, owner, ungranted, outsider = (
            actor.login(self.client) for actor in (seed.clerk, seed.owner, seed.ungranted, seed.outsider)
        )
        response = self.client.get(f"{API}/ingestion/batches/{seed.batch_id}", headers=admin)
        assert_status(response, 200)
        batch = response.json()
        assert (batch["status"], batch["row_count"], batch["sheet_name"]) == (
            "completed", 3, DISPATCH_SHEET,
        )
        card_input = {
            "name": CARD_NAME,
            "metric_code": "delivered_quantity",
            "owner_user_id": seed.owner.id,
            "mapping_version_id": seed.mapping_id,
            "batch_id": batch["batch_id"],
            "positions": [
                {"department_id": seed.sales, "method": SHIP},
                {"department_id": seed.warehouse, "method": SIGN},
            ],
        }
        return RulingCase(
            self.client, admin, clerk, owner, ungranted, outsider, workspace, seed.role_id,
            card_input, batch,
        )


def land_delivery_batch(client: TestClient, auth: Auth) -> tuple[ObjectId, ObjectId]:
    draft = landed_mapping(client, auth, merged=False)
    order_batch = land_sheet(
        client,
        auth,
        "ruling_orders",
        ["sales_order_no", "contract_no", "product_code", "order_quantity", "order_amount"],
        [
            ("0007", "HT-01", "P-01", 30, 600),
            ("0012", "HT-01", "P-01", 45, 990),
            ("0019", "HT-01", "P-01", 55, 1_375),
        ],
    )
    dispatch_batch = land_sheet(
        client,
        auth,
        DISPATCH_SHEET,
        list(DISPATCH_FIELDS.values()),
        [
            ("SH-101", "0007", 30, "2026-05-12", "2026-05-13", 25),
            ("SH-102", "0012", 45, "2026-05-12", "2026-05-14", 40),
            ("SH-103", "0019", 55, "2026-05-13", None, None),
        ],
    )
    for binding in draft["bindings"]:
        if binding["source"]["table_name"] == "raw_sales_orders":
            binding["source"] = {
                "table_name": "raw_ruling_orders",
                "sheet_name": "ruling_orders",
                "batch_id": order_batch,
            }
            binding["fields"] = {
                field: field
                for field in (
                    "sales_order_no",
                    "contract_no",
                    "product_code",
                    "order_quantity",
                    "order_amount",
                )
            }
        if binding["object"] == "shipments":
            binding["source"] = {
                "table_name": f"raw_{DISPATCH_SHEET}",
                "sheet_name": DISPATCH_SHEET,
                "batch_id": dispatch_batch,
            }
            binding["fields"] = DISPATCH_FIELDS
    for join in draft["joins"]:
        for side in ("from_table", "to_table"):
            if join[side] == "raw_sales_orders":
                join[side] = "raw_ruling_orders"
    draft["joins"].append(
        {
            "from_table": f"raw_{DISPATCH_SHEET}",
            "from_column": "对应订单",
            "to_table": "raw_ruling_orders",
            "to_column": "sales_order_no",
        }
    )
    mapping = activate(client, auth, draft)
    return mapping["id"], dispatch_batch


def provision_actor(
    client: TestClient,
    auth: Auth,
    workspace_id: ObjectId,
    username: str,
    department_id: ObjectId,
    role: JsonObject,
) -> RulingIdentity:
    user = create_employee(client, auth, employee_payload(username, department_id, role["id"]))
    return RulingIdentity(username, user["id"], workspace_id, frozenset(role["permissions"]))


def provision_ruling_setup(client: TestClient, isolated_env: dict[str, str]) -> RulingSetup:
    token = admin_token(client, isolated_env)
    workspace = create_workspace(client, token, "ruling-factory", "交付口径工厂")["id"]
    other_workspace = create_workspace(client, token, "other-factory", "另一家工厂")["id"]
    admin = headers(token, workspace)
    other_admin = headers(token, other_workspace)
    sales = create_department(client, admin, "销售部")["id"]
    warehouse = create_department(client, admin, "仓库部")["id"]
    other_warehouse = create_department(client, other_admin, "交付部")["id"]
    permissions = client.get(f"{API}/system/permissions", headers=admin)
    assert_status(permissions, 200)
    # 旧基线尚无裁决权限点。按公开字典发放已登记的权限，使红灯落在裁决入口。
    registered = {item["code"] for item in permissions.json()}
    granted = sorted((RULING_PERMISSIONS | {"system:dept:read"}) & registered)
    role = create_role(client, admin, role_payload("ALL", permissions=granted))
    other_role = create_role(client, other_admin, role_payload("ALL", permissions=granted))
    ungranted_role = create_role(
        client,
        admin,
        {
            **role_payload("ALL"),
            "code": "no-ruling-access",
            "name": "无裁决权限",
        },
    )
    clerk = provision_actor(client, admin, workspace, "销售经办陈敏", sales, role)
    owner = provision_actor(client, admin, workspace, OWNER, warehouse, role)
    ungranted = provision_actor(client, admin, workspace, "同厂无权人员", sales, ungranted_role)
    outsider = provision_actor(
        client,
        other_admin,
        other_workspace,
        "他厂交付负责人",
        other_warehouse,
        other_role,
    )
    mapping_id, batch_id = land_delivery_batch(client, admin)
    seed = RulingSeed(
        clerk, owner, ungranted, outsider, role["id"], sales, warehouse, mapping_id, batch_id,
    )
    return RulingSetup(client, seed, admin)


def provision_ruling_case(client: TestClient, isolated_env: dict[str, str]) -> RulingCase:
    return provision_ruling_setup(client, isolated_env).open(isolated_env)


def ruling_seed(setup: RulingSetup) -> RulingSeed:
    return setup.seed


@contextmanager
def prepared_ruling_case(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[RulingCase]:
    with prepared_sqlite_case(
        request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates, "ruling",
        lambda client: provision_ruling_setup(client, isolated_env), ruling_seed, RulingSetup,
    ) as prepared:
        # 模板只保存业务数据和身份编号。员工登录及权限断言发生在每次恢复之后。
        yield prepared.open(isolated_env)


@pytest.fixture
def ruling_case(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[RulingCase]:
    with prepared_ruling_case(
        request, open_client, isolated_env, sqlite_case_restore, sqlite_case_templates,
    ) as prepared:
        yield prepared


@pytest.fixture
def fresh_ruling_case(open_client: OpenClient, isolated_env: dict[str, str]) -> Iterator[RulingCase]:
    with open_client() as client:
        yield provision_ruling_case(client, isolated_env)


def create_card(case: RulingCase) -> str:
    response = case.client.post(RULINGS, headers=case.clerk, json=case.card_input)
    assert_status(response, 201)
    return f"{RULINGS}/{response.json()['id']}"


def read(client: TestClient, auth: Auth, path: str) -> Response:
    response = client.get(path, headers=auth)
    assert_status(response, 200)
    return response


def confirm(case: RulingCase, card: str, method: str, date: str) -> JsonObject:
    response = case.client.post(
        f"{card}/versions",
        headers=case.owner,
        json={
            "method": method,
            "effective_on": date,
        },
    )
    assert_status(response, 201)
    return response.json()


def snapshot(case: RulingCase, card: str, date: str, *, method: str | None = None) -> JsonObject:
    payload = {"business_date": date}
    if method is not None:
        payload.update(mode="recalculated", method=method)
    response = case.client.post(f"{card}/snapshots", headers=case.clerk, json=payload)
    assert_status(response, 200, 201)
    return response.json()


def test_batch_and_active_mapping_are_ready_in_the_public_baseline(
    fresh_ruling_case: RulingCase,
) -> None:
    case = fresh_ruling_case
    sources = read(case.client, case.admin, f"{MAPPINGS}/sources").json()
    source = next(item for item in sources if item["table_name"] == case.batch["target_table"])
    assert set(source["columns"]) >= set(DISPATCH_FIELDS.values())
    assert any(item["batch_id"] == case.card_input["batch_id"] for item in source["excel_sources"])
    assert read(case.client, case.clerk, f"{API}/system/depts").json()


def test_ac02_clerk_can_create_and_trace_a_same_batch_comparison(ruling_case: RulingCase) -> None:
    case = ruling_case
    # AC-01 经过真实宿主注入查询批次、数据所有者和组织身份。
    choices = read(case.client, case.clerk, f"{RULINGS}/creation-options").json()
    assert case.card_input["owner_user_id"] in {owner["user_id"] for owner in choices["owners"]}
    assert {item["department_id"] for item in case.card_input["positions"]} <= {
        department["id"] for department in choices["departments"]
    }
    assert (case.card_input["batch_id"], case.card_input["mapping_version_id"]) in {
        (source["batch_id"], source["mapping_version_id"]) for source in choices["sources"]
    }
    card = create_card(case)
    detail = read(case.client, case.clerk, card).json()
    assert detail["name"] == CARD_NAME
    assert detail["owner"]["user_id"] == case.card_input["owner_user_id"]
    cards = read(case.client, case.owner, RULINGS).json()
    assert any(item["id"] == detail["id"] and item["name"] == CARD_NAME for item in cards)

    source = detail["provenance"]
    for key in ("batch_id", "source_system", "filename", "sheet_name", "created_at"):
        assert source[key] == case.batch[key]
    assert source["mapping_version_id"] == case.card_input["mapping_version_id"]
    assert set(source["raw_doc_nos"]) == {"SH-101", "SH-102", "SH-103"}
    comparisons = {item["method"]: item for item in detail["comparison"]}
    assert set(comparisons) == {SHIP, SIGN}
    for method, value, department in ((SHIP, 130, "销售部"), (SIGN, 65, "仓库部")):
        item = comparisons[method]
        assert item["department_name"] == department
        assert Decimal(str(item["value"])) == value and item["unit"] == "件"
    assert "发货" in comparisons[SHIP]["definition"]
    assert "签收" in comparisons[SIGN]["definition"]


def test_ac02_only_designated_owner_can_confirm_even_with_shared_role(
    ruling_case: RulingCase,
) -> None:
    case = ruling_case
    card = create_card(case)
    payload = {"method": SHIP, "effective_on": FIRST_DAY}
    assert_status(case.client.post(f"{card}/versions", headers=case.clerk, json=payload), 403)
    forged = {**payload, "confirmed_by": case.card_input["owner_user_id"]}
    assert_status(case.client.post(f"{card}/versions", headers=case.clerk, json=forged), 403, 422)
    assert read(case.client, case.clerk, f"{card}/versions").json() == []
    lower = datetime.now(UTC) - timedelta(seconds=1)
    version = confirm(case, card, SHIP, FIRST_DAY)
    confirmed_at = datetime.fromisoformat(version["confirmed_at"])
    assert confirmed_at.tzinfo is not None
    assert lower <= confirmed_at <= datetime.now(UTC)
    assert version["confirmed_by"] == case.card_input["owner_user_id"]
    assert version["method"] == SHIP and version["effective_on"] == FIRST_DAY
    assert version["version"] == 1


def test_ac02_effective_date_history_and_explicit_recalculation_survive_restart(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> None:
    with prepared_ruling_case(
        request, open_client, isolated_env, sqlite_case_restore, sqlite_case_templates,
    ) as case:
        client = case.client
        card = create_card(case)
        original = confirm(case, card, SHIP, FIRST_DAY)
        published = snapshot(case, card, BEFORE_SWITCH)
        # 同表又落一批已签收 900 件的数据。旧卡复算应继续使用其当时的批次。
        land_sheet(
            client,
            case.admin,
            DISPATCH_SHEET,
            list(DISPATCH_FIELDS.values()),
            [
                ("SH-901", "0007", 900, "2026-05-13", "2026-05-14", 900),
            ],
        )
        revised = confirm(case, card, SIGN, SWITCH_DAY)
        assert revised["id"] != original["id"] and revised["version"] == original["version"] + 1
        old_version = f"{card}/versions/{original['id']}"
        assert_status(
            client.patch(
                old_version,
                headers=case.owner,
                json={
                    "method": SIGN,
                    "effective_on": FIRST_DAY,
                },
            ),
            403,
            404,
            405,
            409,
        )
        assert_status(client.delete(old_version, headers=case.owner), 403, 404, 405, 409)

        for day in (SWITCH_DAY, AFTER_SWITCH):
            current = snapshot(case, card, day)
            assert current["version_id"] == revised["id"] and current["business_date"] == day
            assert current["method"] == SIGN and Decimal(str(current["value"])) == 65
        unissued = snapshot(case, card, UNPUBLISHED_BEFORE_SWITCH)
        assert unissued["version_id"] == original["id"] and unissued["method"] == SHIP
        assert Decimal(str(unissued["value"])) == 130
        trace = read(client, case.clerk, card).json()["provenance"]
        assert trace["batch_id"] == case.card_input["batch_id"]
        assert set(trace["raw_doc_nos"]) == {"SH-101", "SH-102", "SH-103"}
        historical = snapshot(case, card, BEFORE_SWITCH, method=SIGN)
        assert historical["id"] != published["id"]
        assert historical["business_date"] == published["business_date"] == BEFORE_SWITCH
        assert historical["mode"] == "recalculated" and historical["method"] == SIGN
        assert historical["version_id"] == revised["id"]
        assert Decimal(str(historical["value"])) == 65 and historical["unit"] == "件"
        assert published["mode"] == "published" and published["method"] == SHIP
        assert Decimal(str(published["value"])) == 130 and published["unit"] == "件"
        assert published["version_id"] == original["id"]

    with open_client() as reopened:
        versions = read(reopened, case.clerk, f"{card}/versions").json()
        assert {item["id"]: item for item in versions} == {
            original["id"]: original,
            revised["id"]: revised,
        }
        snapshots = read(reopened, case.clerk, f"{card}/snapshots").json()
        by_id = {item["id"]: item for item in snapshots}
        assert by_id[published["id"]] == published and by_id[historical["id"]] == historical
        log = read(reopened, case.clerk, f"{card}/audit-logs").json()
        assert any(
            entry["old_value"] == original["definition"]
            and entry["new_value"] == revised["definition"]
            for entry in log
        )
        # 生效日切换后，通过正式入口重新查看旧业务日仍使用旧规则。
        checked = reopened.post(
            f"{card}/snapshots",
            headers=case.clerk,
            json={
                "business_date": BEFORE_SWITCH,
            },
        )
        assert_status(checked, 200, 201)
        result = checked.json()
        assert result["version_id"] == original["id"] and result["method"] == SHIP
        assert Decimal(str(result["value"])) == 130


def test_ac09_method_log_tracks_each_change_and_obeys_current_access(
    ruling_case: RulingCase,
) -> None:
    case = ruling_case
    assert read(case.client, case.clerk, RULINGS).json() == []
    card = create_card(case)
    first = confirm(case, card, SHIP, FIRST_DAY)
    second = confirm(case, card, SIGN, SWITCH_DAY)
    logs = f"{card}/audit-logs"
    entries = read(case.client, case.clerk, logs).json()
    changes = [entry for entry in entries if entry["field"] == "method" and entry["old_value"]]
    assert len(changes) == 1
    change = changes[0]
    assert change["old_value"] == first["definition"] and "发货" in change["old_value"]
    assert change["new_value"] == second["definition"] and "签收" in change["new_value"]
    assert (change["confirmed_by"], change["confirmed_by_name"]) == (
        case.card_input["owner_user_id"],
        OWNER,
    )
    assert datetime.fromisoformat(change["confirmed_at"]) == datetime.fromisoformat(
        second["confirmed_at"]
    )
    assert change["effective_on"] == SWITCH_DAY

    foreign_target = {**case.outsider, "X-Workspace-Id": str(case.workspace_id)}
    protected_values = (CARD_NAME, OWNER, "SH-101", first["definition"], second["definition"])
    assert read(case.client, case.outsider, RULINGS).json() == []
    for auth in (case.ungranted, case.outsider, foreign_target):
        for path in (card, logs, f"{card}/versions", f"{card}/snapshots"):
            denied = case.client.get(path, headers=auth)
            assert_status(denied, 403, 404)
            assert all(value not in denied.text for value in protected_values)
        assert_status(
            case.client.post(
                f"{card}/versions",
                headers=auth,
                json={
                    "method": SHIP,
                    "effective_on": AFTER_SWITCH,
                },
            ),
            403,
            404,
        )
    denied_creation = case.client.post(RULINGS, headers=case.ungranted, json=case.card_input)
    assert_status(denied_creation, 403, 404)
    assert read(case.client, case.clerk, logs).json() == entries

    # 收回裁决访问权后，先验证旧会话失效，再核对新会话的查看权限。
    clerk = read(case.client, case.clerk, f"{API}/auth/me").json()
    updated = case.client.put(
        f"{ROLES}/{case.role_id}",
        headers=case.admin,
        json=role_payload("ALL", permissions=["system:dept:read"]),
    )
    assert_status(updated, 200)
    revoked = case.client.get(logs, headers=case.clerk)
    assert_status(revoked, 401)
    assert all(value not in revoked.text for value in protected_values)

    auth = headers(
        login(case.client, clerk["username"], EMPLOYEE_PASSWORD)["access_token"], case.workspace_id
    )
    profile = read(case.client, auth, f"{API}/auth/me").json()
    assert (profile["user_id"], profile["workspace_id"]) == (clerk["user_id"], case.workspace_id)
    denied = case.client.get(logs, headers=auth)
    assert_status(denied, 403, 404)
    assert all(value not in denied.text for value in protected_values)
