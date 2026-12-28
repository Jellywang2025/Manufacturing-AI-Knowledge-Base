"""#43 就绪读接口的修复目标契约，使用真实授权、落仓和口径确认。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.modules.mcp_server import readiness_service, router_fde
from app.modules.system.models import Role, RolePermission, User
from tests import test_mcp_enterprise_contract as contract
from tests.test_analytics_overview_contract import VIEW, account
from tests.test_data_gap_contract import GAPS, RECEIPT, gap_payload
from tests.test_mcp_enterprise_contract import (
    GAP_READ,
    GAP_SHIPMENT,
    ORD,
    PUBLISH_PERMISSION,
    READINESS,
    Case,
    Landed,
    confirm_ruling,
    land_warehouse,
    readiness,
    register_gap,
    warning_revision,
)
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import (
    activate,
    land_mapping_sources,
    land_sheet,
    mapping_draft,
)
from tests.test_system_contract import ROLES, assert_status, create_role, role_payload

case = contract.case
local_model = contract.local_model


def test_fde_token_list_rechecks_web_session_at_delivery(
    case: Case, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "/api/v1/services/mcp/fde/tokens"
    created = case.client.post(path, headers=case.admin, json={
        "name": "治理读回核对", "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
    })
    assert_status(created, 201)
    token_view = router_fde.token_view
    factory = case.client.app.state.session_factory  # type: ignore[union-attr]

    def revoke_on_read(row):
        db = Session.object_session(row)
        assert db is not None

        def invalidate(session):
            user = session.get(User, row.user_id)
            assert user is not None
            user.auth_version += 1
            session.flush()

        if db.connection().dialect.name == "postgresql":
            with factory.begin() as other:
                invalidate(other)
        else:
            invalidate(db)
        return token_view(row)

    monkeypatch.setattr(router_fde, "token_view", revoke_on_read)
    response = case.client.get(path, headers=case.admin)
    assert_status(response, 401)
    assert "治理读回核对" not in response.text


@pytest.mark.parametrize("change", ["logout", "publish", "narrow", "delivery"])
def test_readiness_uses_current_authority_after_publisher_dependency(
    case: Case, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    register_gap(case)
    role = create_role(case.client, case.admin, role_payload(
        "ALL", permissions=[PUBLISH_PERMISSION, GAP_READ, VIEW],
    ) | {"code": "reviewed-publication", "name": "就绪核对"})
    actor = account(case.client, case.admin, "reviewed_publisher", case.sales, [role["id"]])
    before = readiness(case, actor.auth)
    assert before["gap_basis"] and GAP_SHIPMENT in str(before["repair_targets"])
    factory = case.client.app.state.session_factory  # type: ignore[union-attr]
    reached = False

    def change_access(db: Session) -> None:
        if change == "logout":
            user = db.get(User, actor.id)
            assert user is not None
            user.auth_version += 1
        else:
            permission = PUBLISH_PERMISSION if change == "publish" else GAP_READ
            db.execute(delete(RolePermission).where(
                RolePermission.role_id == role["id"], RolePermission.permission_code == permission,
            ))
            narrowed_role = db.get(Role, role["id"])
            assert narrowed_role is not None
            narrowed_role.data_scope = "SELF_ONLY"
        db.flush()

    boundary = "warning_orders" if change == "delivery" else "evaluate"
    original = getattr(readiness_service, boundary)

    def intercept(db, *args, **kwargs):
        nonlocal reached
        if not reached:
            reached = True
            if db.connection().dialect.name == "postgresql":
                with factory.begin() as other:
                    change_access(other)
            else:
                change_access(db)
        return original(db, *args, **kwargs)

    monkeypatch.setattr(readiness_service, boundary, intercept)
    response = case.client.get(READINESS, headers=actor.auth)
    assert reached
    assert_status(response, {"logout": 401, "publish": 403}.get(change, 200))
    assert GAP_SHIPMENT not in response.text
    if response.status_code == 200:
        result = response.json()
        assert result["gap_basis"] == [] and "repair_targets" not in result
        assert result["warning_revision"] == before["warning_revision"]
    else:
        assert "gap_basis" not in response.json()


def test_mcp_repair_targets_follow_current_workspace_facts_and_permissions(case: Case) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    result = case.client.get(READINESS, headers=case.admin)
    assert_status(result, 200)
    assert result.headers["Cache-Control"] == "no-store"
    fact_only = result.json()
    revision = warning_revision(fact_only)
    (receipt,) = fact_only["repair_targets"]
    assert receipt["code"] == RECEIPT
    assert receipt["gap_ids"] == []
    (fact,) = receipt["facts"]
    assert fact == {
        "ref": fact["ref"],
        "sales_order_no": f"{ORD}1",
        "shipment_no": GAP_SHIPMENT,
    }
    assert fact["ref"] and GAP_SHIPMENT not in fact["ref"] and f"{ORD}1" not in fact["ref"]
    assert readiness(case)["repair_targets"] == fact_only["repair_targets"]
    assert warning_revision(readiness(case)) == revision

    saved = register_gap(case)
    second_saved = register_gap(case)
    custom = case.client.post(GAPS, headers=case.admin, json=gap_payload("custom"))
    assert_status(custom, 201)
    with_registration = readiness(case)
    targets = {group["code"]: group for group in with_registration["repair_targets"]}
    assert len(targets) == len(with_registration["repair_targets"]) == 2
    assert targets["custom"] == {"code": "custom", "gap_ids": [custom.json()["id"]], "facts": []}
    assert sorted(targets[RECEIPT]["gap_ids"]) == sorted([saved["id"], second_saved["id"]])
    assert targets[RECEIPT]["facts"] == [fact]
    assert {row["id"] for row in with_registration["gap_basis"]} == {
        saved["id"], second_saved["id"], custom.json()["id"],
    }

    permissions = [PUBLISH_PERMISSION, GAP_READ, VIEW]
    role = create_role(case.client, case.admin, role_payload("ALL", permissions=permissions) | {
        "code": "yellow-repair", "name": "黄灯核对员",
    })
    actor = account(case.client, case.admin, "ac02_repair_user", case.sales, [role["id"]])
    assert readiness(case, actor.auth)["repair_targets"] == with_registration["repair_targets"]
    assert_status(case.client.get(READINESS, headers={
        **actor.auth, "X-Workspace-Id": str(case.other_workspace),
    }), 403)

    for remaining, scope in ((permissions, "SELF_ONLY"), ([PUBLISH_PERMISSION], "ALL")):
        updated = case.client.put(
            f"{ROLES}/{role['id']}", headers=case.admin,
            json=role_payload(scope, permissions=remaining) | {"code": role["code"], "name": role["name"]},
        )
        assert_status(updated, 200)
        assert_status(case.client.get(READINESS, headers=actor.auth), 401)
        actor = actor.identity.enter(case.client)
        narrowed = readiness(case, actor.auth)
        assert warning_revision(narrowed) == warning_revision(with_registration)
        assert all(group["facts"] == [] for group in narrowed.get("repair_targets") or [])
        assert GAP_SHIPMENT not in str(narrowed["warnings"])
        if scope == "SELF_ONLY":
            assert {group["code"] for group in narrowed["repair_targets"]} == {"custom", RECEIPT}
            assert narrowed["gap_basis"] == with_registration["gap_basis"]
        else:
            assert not narrowed.get("repair_targets")
            assert narrowed["gap_basis"] == []
            assert GAP_SHIPMENT not in str(narrowed)
    expired = case.client.patch(f"{GAPS}/{saved['id']}", headers=case.admin, json={"status": "RESOLVED"})
    assert_status(expired, 200)
    remaining = {row["code"]: row for row in readiness(case)["repair_targets"]}
    assert remaining[RECEIPT]["gap_ids"] == [second_saved["id"]]
    assert remaining[RECEIPT]["facts"] == [fact]



def test_same_shipment_number_on_another_order_cannot_reuse_a_receipt_target(case: Case) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    captured = readiness(case)["repair_targets"][0]["facts"][0]
    assert captured["sales_order_no"] == f"{ORD}1"

    land_sheet(case.client, case.admin, "mcp_shipments", [
        "shipment_no", "sales_order_no", "shipped_quantity", "shipped_date",
        "customer_signed_at", "signed_quantity",
    ], [(GAP_SHIPMENT, f"{ORD}2", 5, case.day(-7), None, None)])
    current = readiness(case)
    assert not [
        fact for group in current.get("repair_targets") or [] for fact in group["facts"]
        if fact.get("shipment_no") == GAP_SHIPMENT or fact["ref"] == captured["ref"]
    ]


def test_allocation_targets_are_only_exposed_to_the_full_analytics_scope(case: Case) -> None:
    sources = land_mapping_sources(case.client, case.admin, merged=True)
    draft = mapping_draft(sources, merged=True)
    shipment_fields = [
        "shipment_no", "sales_order_no", "shipped_quantity", "shipped_date",
        "customer_signed_at", "signed_quantity",
    ]
    shipment_batch = land_sheet(case.client, case.admin, "mcp_repair_merged_shipments", shipment_fields, [
        ("SH-MERGED", "0007", 30, case.day(-7), case.day(-6), 30),
    ])
    shipment = next(binding for binding in draft["bindings"] if binding["object"] == "shipments")
    shipment["source"] = {"table_name": "raw_mcp_repair_merged_shipments"}
    shipment["fields"] = {key: key for key in shipment_fields}
    mapping = activate(case.client, case.admin, draft)
    owner = case.users["ALL"]
    card = case.client.post(RULINGS, headers=owner.auth, json={
        "name": "合成出库口径",
        "metric_code": "delivered_quantity",
        "owner_user_id": owner.id,
        "mapping_version_id": mapping["id"],
        "batch_id": shipment_batch,
        "positions": [
            {"department_id": case.sales, "method": SHIP},
            {"department_id": case.owners[2][1], "method": SIGN},
        ],
    })
    assert_status(card, 201)
    confirm_ruling(case, Landed(draft, mapping["id"], card.json()["id"], [], []))
    code = "missing_production_allocation"
    (group,) = [row for row in readiness(case)["repair_targets"] if row["code"] == code]
    assert group["gap_ids"] == []
    assert {item["work_order_no"] for item in group["facts"]} == {"WO-01", "WO-02"}
    assert len({item["ref"] for item in group["facts"]}) == 2
    role = create_role(case.client, case.admin, role_payload(
        "SELF_ONLY", permissions=[PUBLISH_PERMISSION, VIEW],
    ) | {"code": "yellow-repair-self", "name": "本人黄灯核对"})
    scoped = account(case.client, case.admin, "ac02_repair_scoped", case.sales, [role["id"]])
    assert all(row["code"] != code for row in readiness(case, scoped.auth).get("repair_targets") or [])
