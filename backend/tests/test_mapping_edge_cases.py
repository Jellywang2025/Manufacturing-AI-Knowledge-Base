from decimal import Decimal

from tests import test_ontology_mapping_contract as mapping_contract
from tests.test_ontology_mapping_contract import (
    MAPPINGS,
    Factories,
    land_sheet,
    landed_mapping,
    validate,
)
from tests.test_system_contract import (
    EMPLOYEE_PASSWORD,
    assert_status,
    create_department,
    create_employee,
    create_role,
    employee_payload,
    headers,
    login,
    role_payload,
)

factories = mapping_contract.factories


def test_excel_batch_does_not_inherit_columns_from_another_upload(factories: Factories) -> None:
    client, auth, _ = factories
    draft = landed_mapping(client, auth, merged=False)
    batch = land_sheet(client, auth, "contracts", ["contract_no"], [("HT-02",)])
    binding = next(item for item in draft["bindings"] if item["object"] == "contracts")
    binding["source"].update(batch_id=batch, sheet_name="contracts")

    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("contract_amount" in issue["message"] for issue in checked["issues"])


def test_fractional_allocations_conserve_the_exact_completed_quantity(factories: Factories) -> None:
    client, _, auth = factories
    draft = landed_mapping(client, auth, merged=True)
    batch = land_sheet(
        client,
        auth,
        "production_allocations",
        ["allocation_no", "分货工单号", "分货订单号", "分配件数"],
        [("AL-03", "WO-01", "0007", "60.123456789012345678"), ("AL-04", "WO-01", "0012", 30)],
    )
    bridge = next(item for item in draft["bindings"] if item["kind"] == "bridge")
    bridge["source"]["batch_id"] = batch

    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    work = next(item for item in checked["allocation_preview"] if item["work_order_no"] == "WO-01")
    assert work["allocations"][0]["allocated_quantity"] == "60.123456789012345678"
    assert work["unallocated_quantity"] == "9.876543210987654322"
    assert (
        sum(Decimal(row["allocated_quantity"]) for row in work["allocations"])
        + Decimal(work["unallocated_quantity"])
        == 100
    )


def test_mapping_role_requires_company_data_scope_and_separate_activation(
    factories: Factories,
) -> None:
    client, auth, _ = factories
    department = create_department(client, auth, "计划部")
    for scope, expected in (("DEPT_ONLY", 403), ("ALL", 200)):
        role = create_role(client, auth, role_payload(scope, permissions=["ontology:mapping:read"]))
        username = f"mapper-{scope.lower()}"
        create_employee(client, auth, employee_payload(username, department["id"], role["id"]))
        employee = headers(
            login(client, username, EMPLOYEE_PASSWORD)["access_token"], auth["X-Workspace-Id"]
        )
        assert_status(client.get(f"{MAPPINGS}/sources", headers=employee), expected)
        assert_status(client.get(f"{MAPPINGS}/versions", headers=employee), expected)
        assert_status(client.post(f"{MAPPINGS}/versions", headers=employee, json={}), 403)
