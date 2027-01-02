"""使用公开落仓、期间封存和证据入口复现复审的财务边界。"""

from datetime import date
from decimal import Decimal

from sqlalchemy import literal, select

from app.core.policy import background_web_context
from app.modules.margin.service import MarginStopSource, recipient_context
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.system.models import DataScope, Department, Role, RolePermission, User, UserRole
from tests.test_ontology_mapping_contract import VERSIONS, activate, land_sheet
from tests.test_spec07_margin_protected import (  # noqa: F401
    CHAIR,
    CLERK,
    DIRECTOR,
    EXPEDITE,
    ORDERS,
    QUERY,
    Huaxing,
    huaxing_fixture,
)
from tests.test_system_contract import assert_status


def test_sparse_signed_net_credit_and_missing_number_block_all_bases(huaxing: Huaxing) -> None:
    director = huaxing.sign_in(DIRECTOR)
    path = ORDERS.removesuffix("/orders") + "/revenue-sources"
    contracts = "HX-HT-CASH-A"
    columns = ["invoice_no", "contract_no", "sales_order_no", "invoice_date", "invoice_amount", "net_amount"]
    today = huaxing.seed["business_date"]
    land_sheet(huaxing.client, huaxing.admin, "invoices", columns, [
        ("NEW-BLUE", contracts, EXPEDITE, today, "1130", "1000"),
        ("NEW-CREDIT", contracts, EXPEDITE, today, None, "-25"),
        (None, contracts, EXPEDITE, today, None, "-10"),
    ])
    sources = huaxing.client.get(path, headers=director).json()
    assert_status(huaxing.client.put(path, headers=director, json={
        "mapping_id": sources["mapping_id"], "basis": "invoice", "table_name": "raw_invoices", "revision": 1,
        "amount_field": "net_amount", "reference": "合成财务净额签认",
    }), 200)
    for basis in ("contract", "invoice", "received"):
        result = huaxing.client.post(QUERY, headers=director, json={"basis": basis, "order_no": EXPEDITE})
        row = result.json()["items"][0]
        assert row["margin"] is None and row["status"] == "missing_basis"
        assert any(point["source"] == "margin_red_basis" and not point["originals_matched"]
                   for point in row["evidence"])


def test_final_stop_sql_rechecks_active_mapping(huaxing: Huaxing) -> None:
    with huaxing.sessions.begin() as db:
        actor = background_web_context(db, huaxing.workspace, huaxing.account(DIRECTOR)["user_id"])
        source = MarginStopSource()
        statement = select(source.visible(actor, literal(EXPEDITE), db=db))
        assert db.scalar(statement) is True
        last = db.scalar(select(MappingVersion).where(MappingVersion.workspace_id == huaxing.workspace)
                         .order_by(MappingVersion.id.desc()).limit(1))
        assert last is not None
        db.add(MappingVersion(workspace_id=last.workspace_id, created_by=last.created_by,
                              draft=last.draft, yaml=last.yaml))
        db.flush()
        assert db.scalar(statement) is False


def test_closed_month_is_not_reused_as_submonth_and_historic_evidence_is_physical(huaxing: Huaxing) -> None:
    auth = huaxing.sign_in(CLERK)
    month = date.fromisoformat(huaxing.seed["business_date"]).replace(day=1)
    previous = date(month.year - (month.month == 1), (month.month - 2) % 12 + 1, 1)
    filters = {"order_no": EXPEDITE, "period": previous.isoformat(), "basis": "invoice"}
    result = huaxing.client.get(ORDERS, headers=auth, params=filters).json()
    item = result["items"][0]
    assert Decimal(item["revenue"]) == Decimal(300000)
    path = f"{ORDERS}/{EXPEDITE}/evidence"
    evidence = huaxing.client.get(path, headers=auth, params={
        "period": filters["period"], "basis": "invoice", "fact_version": item["fact_version"],
    })
    assert_status(evidence, 200)
    assert any(row.get("value") == "300000.00" and row.get("batch") and row.get("position")
               for row in evidence.json()["items"])
    assert_status(huaxing.client.get(ORDERS, headers=auth, params={**filters, "from": previous.isoformat(),
                                                                  "to": previous.isoformat()}), 422)


def test_recipient_ranks_only_after_all_lines_and_effective_grants(huaxing: Huaxing) -> None:
    first = huaxing.account(DIRECTOR)["user_id"]
    owner = huaxing.account(CLERK)["user_id"]
    number = "AUDIT-MULTISCOPE-ORDER"
    with huaxing.sessions.begin() as db:
        director = db.get_one(User, first)
        group = Department(workspace_id=huaxing.workspace, name="财务中心", ancestors="0")
        db.add(group)
        db.flush()
        for title in ("成本财务", "工厂财务"):
            db.add(Department(workspace_id=huaxing.workspace, name=title, parent_id=group.id,
                              ancestors=f"0,{group.id}"))
        db.flush()
        daughter, sister = db.scalars(select(Department.id).where(Department.parent_id == group.id)
                                     .order_by(Department.id)).all()
        director.dept_id = daughter
        duty = db.scalar(select(Role).where(Role.workspace_id == huaxing.workspace, Role.code == "finance-director"))
        assert duty is not None
        duty.data_scope = DataScope.DEPT_AND_CHILD
        last = User(workspace_id=huaxing.workspace, dept_id=group.id, username="audit-second-director",
                    password_hash=director.password_hash)
        split = Role(workspace_id=huaxing.workspace, code="audit-read-approval", name="协作待办",
                     data_scope=DataScope.SELF_ONLY)
        db.add_all([last, split])
        db.flush()
        db.add_all([UserRole(user_id=last.id, role_id=duty.id), UserRole(user_id=last.id, role_id=split.id),
                    RolePermission(role_id=split.id, permission_code="harness:read")])
        original = db.get_one(RolePermission, (duty.id, "harness:read"))
        db.delete(original)
        # 同岗第一位也具备完整操作权，唯一不足是未获另一部门的原单行。
        db.add(UserRole(user_id=first, role_id=split.id))
        second = last.id
    columns = [
        "sales_order_no", "line_no", "contract_no", "order_quantity", "order_amount", "owner_user_id", "department_id",
    ]
    land_sheet(huaxing.client, huaxing.admin, "sales_orders", columns, [
        (number, "A", "HX-HT-CASH-A", 1, "600", owner, daughter),
    ])
    previous = huaxing.client.get(f"{VERSIONS}/{huaxing.seed['mapping_version_id']}", headers=huaxing.admin)
    assert_status(previous, 200)
    draft = previous.json()["draft"]
    next(binding for binding in draft["bindings"] if binding["object"] == "sales_orders")["fields"]["line_no"] = "line_no"
    activate(huaxing.client, huaxing.admin, draft)
    land_sheet(huaxing.client, huaxing.admin, "sales_orders", columns, [
        (number, "B", "HX-HT-CASH-A", 1, "400", owner, sister),
    ])
    with huaxing.sessions.begin() as db:
        initial = background_web_context(db, huaxing.workspace, first)
        nominee = recipient_context(db, initial, number)
        assert nominee is not None and nominee.user_id == second
        # 撤销授权并保留同岗另一位。其范围仍须覆盖全部明细，随后才由老板后备。
        db.delete(db.get_one(UserRole, (second, nominee.role_ids[-1])))
        db.flush()
        fallback = recipient_context(db, initial, number)
        assert fallback is not None and fallback.user_id == huaxing.account(CHAIR)["user_id"]
        chair_duty = db.scalar(select(Role.id).where(Role.workspace_id == huaxing.workspace, Role.code == "chair"))
        assert chair_duty is not None
        db.delete(db.get_one(UserRole, (fallback.user_id, chair_duty)))
        db.flush()
        assert recipient_context(db, initial, number) is None
