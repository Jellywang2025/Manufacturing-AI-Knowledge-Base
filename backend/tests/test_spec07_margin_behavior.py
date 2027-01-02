"""补充毛利公开出口、只读事务和十万单复用夹具。"""

from collections.abc import Iterable
from copy import deepcopy
from datetime import date
from decimal import Decimal
from math import ceil
from time import perf_counter

import pytest
from fastapi import FastAPI
from sqlalchemy import delete, event, insert, literal, select, text
from sqlalchemy.orm import Session

from app.core.policy import background_web_context
from app.infra.raw_warehouse import RawWorkspace
from app.infra.worker_queue import Queue
from app.modules.ingestion.models import IngestionBatch
from app.modules.margin.models import Cost, RevenueSource
from app.modules.margin.service import MarginStopSource
from app.modules.margin.worker import execute as execute_margin
from app.modules.margin.worker import schedule_assignee_changes
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.system.models import User, UserRole, utc_now
from app.spec07_ports import MarginPort, MarginQuery
from margin_domain_pack import COST_CODE, MARGIN_PACK
from ontology_core.registry import Capability, CapabilityRegistry
from otc_domain_pack.mapping_templates import OTC_PACK
from tests.test_ontology_mapping_contract import VERSIONS, activate, land_sheet
from tests.test_spec07_margin_protected import (  # noqa: F401
    CHAIR,
    CLERK,
    DIRECTOR,
    EXPEDITE,
    ORDERS,
    QUERY,
    Huaxing,
    create_huaxing,
    huaxing_fixture,
)
from tests.test_system_contract import assert_status


def add_invoice(case: Huaxing, number: str, order: str, contract: str, value: str) -> None:
    land_sheet(case.client, case.admin, "invoices", [
        "invoice_no", "contract_no", "sales_order_no", "invoice_date", "invoice_amount",
    ], [(number, contract, order, case.seed["business_date"], value)])


def test_receipt_ownership_is_independent_of_requested_order(huaxing: Huaxing) -> None:
    clerk = huaxing.sign_in(CLERK)
    add_invoice(huaxing, "HX-INV-AC03-2", "HX-SO-CASH-B", "HX-HT-CASH-A", "500")
    response = huaxing.client.post(QUERY, headers=clerk, json={"order_no": EXPEDITE, "basis": "received"})
    assert_status(response, 200)
    assert response.json()["items"][0]["status"] == "missing_basis"
    assert response.json()["items"][0]["revenue"] is None


def test_new_negative_invoice_invalidates_saved_red_alignment(huaxing: Huaxing) -> None:
    clerk = huaxing.sign_in(CLERK)
    initial = huaxing.client.get(f"{ORDERS}/{EXPEDITE}", headers=clerk).json()
    assert initial["status"] == "valid"
    add_invoice(huaxing, "NEW-CREDIT-REPAIR1", EXPEDITE, "HX-HT-CASH-A", "-10000")
    response = huaxing.client.get(f"{ORDERS}/{EXPEDITE}", headers=clerk)
    assert_status(response, 200)
    assert response.json()["status"] == "missing_basis"
    assert response.json()["fact_version"] != initial["fact_version"]
    assert response.json()["proposal_id"] is None


def test_form_can_confirm_credit_only_after_current_original_invoice_is_linked(huaxing: Huaxing) -> None:
    clerk = huaxing.sign_in(CLERK)
    director = huaxing.sign_in(DIRECTOR)
    land_sheet(huaxing.client, huaxing.admin, "invoices", [
        "invoice_no", "contract_no", "sales_order_no", "invoice_date", "invoice_amount", "original_invoice",
    ], [("LINKED-CREDIT-71", "HX-HT-CASH-A", EXPEDITE, huaxing.seed["business_date"], "-1000", "HX-INV-AC03-2")])
    path = ORDERS.removesuffix("/orders") + "/revenue-sources"
    sources = huaxing.client.get(path, headers=director).json()
    assert_status(huaxing.client.put(path, headers=director, json={
        "mapping_id": sources["mapping_id"], "basis": "invoice", "table_name": "raw_invoices", "revision": 1,
        "amount_field": "invoice_amount", "red_reference_field": "original_invoice", "reference": "原票字段财务核查",
    }), 200)
    row_path = f"{ORDERS}/{EXPEDITE}"
    pending = huaxing.client.get(row_path, headers=clerk).json()
    assert pending["status"] == "missing_basis"
    repaired = huaxing.client.put(row_path + "/costs", headers=clerk, json={
        "fact_version": pending["fact_version"], "cost": "240000", "expedite": "48000", "freight": "9135.27",
        "discount": "6000", "red_aligned": True, "evidence": "核平当前红字及原票",
    })
    assert_status(repaired, 200)
    assert repaired.json()["status"] == "valid"
    scoped = huaxing.client.post(QUERY, headers=clerk, json={"order_no": EXPEDITE, "basis": "invoice"}).json()
    assert Decimal(scoped["items"][0]["revenue"]) == Decimal(299000)
    evidence = huaxing.client.get(row_path + "/evidence", headers=director, params={
        "fact_version": repaired.json()["fact_version"], "kind": "red",
    })
    assert_status(evidence, 200)
    credit = evidence.json()["items"][0]
    assert credit["record_id"] == "LINKED-CREDIT-71" and credit["value"] == "-1000.00"
    assert credit["original"]["record_id"] == "HX-INV-AC03-2" and credit["original"]["value"] == "300000.00"
    assert credit["position"] and credit["original"]["batch"] and credit["original"]["position"]
    assert credit["approval"]["revision"] == 2 and credit["approval"]["reference"] == "原票字段财务核查"
    public = huaxing.client.get(row_path + "/evidence", headers=clerk, params={
        "fact_version": repaired.json()["fact_version"], "kind": "red",
    }).json()
    assert public["items"][0]["approval"]["revision"] == 2
    assert "reference" not in public["items"][0]["approval"]

    add_invoice(huaxing, "NEW-UNLINKED-CREDIT-71", EXPEDITE, "HX-HT-CASH-A", "-20")
    assert huaxing.client.get(row_path, headers=clerk).json()["status"] == "missing_basis"


def test_invoice_detail_evidence_can_recover_all_contributing_entries(huaxing: Huaxing) -> None:
    clerk = huaxing.sign_in(CLERK)
    add_invoice(huaxing, "EXTRA-INVOICE-REPAIR1", EXPEDITE, "HX-HT-CASH-A", "540.00")
    result = huaxing.client.post(QUERY, headers=clerk, json={"basis": "invoice", "order_no": EXPEDITE})
    assert_status(result, 200)
    item = result.json()["items"][0]
    evidence = huaxing.client.get(f"{ORDERS}/{EXPEDITE}/evidence", headers=clerk, params={
        "basis": "invoice", "fact_version": item["fact_version"], "limit": 1,
    })
    assert_status(evidence, 200)
    assert evidence.json()["total"] == 2


def test_generic_amount_needs_an_authorized_tax_basis(huaxing: Huaxing) -> None:
    clerk = huaxing.sign_in(CLERK)
    director = huaxing.sign_in(DIRECTOR)
    path = ORDERS.removesuffix("/orders") + "/revenue-sources"
    with huaxing.sessions.begin() as db:
        db.execute(delete(RevenueSource).where(
            RevenueSource.workspace_id == huaxing.workspace, RevenueSource.basis == "contract",
        ))
    before = huaxing.client.get(f"{ORDERS}/{EXPEDITE}", headers=clerk)
    assert_status(before, 200)
    assert before.json()["revenue"] is None and before.json()["margin"] is None
    registry = huaxing.client.get(path, headers=director).json()
    command = {"mapping_id": registry["mapping_id"], "basis": "contract", "table_name": "raw_sales_orders",
               "amount_field": "order_amount", "revision": 0, "reference": "独立核对销售单价为不含税金额"}
    assert_status(huaxing.client.put(path, headers=clerk, json=command), 403)
    assert_status(huaxing.client.put(path, headers=director, json=command), 200)
    after = huaxing.client.get(f"{ORDERS}/{EXPEDITE}", headers=clerk).json()
    assert Decimal(after["margin"]) == Decimal(6000)
    assert after["fact_version"] != before.json()["fact_version"]


def test_nonseed_order_cost_uses_ordinary_form_and_explicit_region(huaxing: Huaxing) -> None:
    clerk = huaxing.sign_in(CLERK)
    owner = huaxing.account(CLERK)["user_id"]
    profile = huaxing.client.get("/api/v1/auth/me", headers=clerk).json()
    land_sheet(huaxing.client, huaxing.admin, "sales_orders", [
        "sales_order_no", "contract_no", "order_quantity", "order_amount", "owner_user_id", "department_id",
    ], [("REPAIR-NONSEED-71", "HX-HT-CASH-A", 4, "1800.45", owner, profile["dept_id"])])
    path = f"{ORDERS}/REPAIR-NONSEED-71"
    missing = huaxing.client.get(path, headers=clerk)
    assert_status(missing, 200)
    assert missing.json()["status"] == "missing_basis"
    written = huaxing.client.put(path + "/costs", headers=clerk, json={
        "fact_version": missing.json()["fact_version"], "cost": "1000.40", "expedite": "200.01",
        "freight": "190.00", "discount": "99.04", "red_aligned": True,
        "region": "西南", "evidence": "新增非种子订单的分摊登记",
    })
    assert_status(written, 200)
    assert Decimal(written.json()["margin"]) == Decimal("501.00")
    report = huaxing.client.post(QUERY, headers=clerk, json={"region": "西南"}).json()
    assert [item["order_no"] for item in report["items"]] == ["REPAIR-NONSEED-71"]


def test_mapped_order_lines_sum_once_until_a_line_key_is_duplicated(huaxing: Huaxing) -> None:
    clerk = huaxing.sign_in(CLERK)
    director = huaxing.sign_in(DIRECTOR)
    owner = huaxing.account(CLERK)["user_id"]
    profile = huaxing.client.get("/api/v1/auth/me", headers=clerk).json()
    department = profile["dept_id"]
    number = "REPAIR-MULTILINE-71"
    columns = ["sales_order_no", "line_no", "contract_no", "order_quantity", "order_amount",
               "owner_user_id", "department_id"]
    land_sheet(huaxing.client, huaxing.admin, "sales_orders", columns, [
        (number, "LINE-1", "HX-HT-CASH-A", 1, "1000", owner, department),
    ])
    previous = huaxing.client.get(f"{VERSIONS}/{huaxing.seed['mapping_version_id']}", headers=huaxing.admin)
    assert_status(previous, 200)
    draft = previous.json()["draft"]
    sale = next(binding for binding in draft["bindings"] if binding["object"] == "sales_orders")
    sale["fields"]["line_no"] = "line_no"
    mapping = activate(huaxing.client, huaxing.admin, draft)
    source = ORDERS.removesuffix("/orders") + "/revenue-sources"
    assert_status(huaxing.client.put(source, headers=director, json={
        "mapping_id": mapping["id"], "basis": "contract", "table_name": "raw_sales_orders",
        "amount_field": "order_amount", "revision": 0, "reference": "多明细分摊金额已核",
    }), 200)
    land_sheet(huaxing.client, huaxing.admin, "sales_orders", columns, [
        (number, "LINE-2", "HX-HT-CASH-A", 1, "25.45", owner, department),
    ])
    path = ORDERS + "/" + number
    order = huaxing.client.get(path, headers=clerk).json()
    assert Decimal(order["revenue"]) == Decimal("1025.45")
    assert_status(huaxing.client.put(path + "/costs", headers=clerk, json={
        "fact_version": order["fact_version"], "cost": "500.45", "expedite": "0", "freight": "100",
        "discount": "25", "red_aligned": True, "evidence": "两条明细成本合计",
    }), 200)
    assert Decimal(huaxing.client.get(path, headers=clerk).json()["margin"]) == 500
    land_sheet(huaxing.client, huaxing.admin, "sales_orders", columns, [
        (number, "LINE-2", "HX-HT-CASH-A", 1, "8.90", owner, department),
    ])
    ambiguous = huaxing.client.get(path, headers=clerk).json()
    assert ambiguous["margin"] is None and "销售订单、明细或合同归属有歧义" in ambiguous["reasons"]


def test_closed_month_uses_its_attested_amount_after_late_posting(huaxing: Huaxing) -> None:
    director = huaxing.sign_in(DIRECTOR)
    number = "AUDIT-SEALED-ORDER"
    invoice = "AUDIT-SEALED-INVOICE"
    contract = "HX-HT001"
    path = ORDERS + "/" + number
    month = date.fromisoformat(huaxing.seed["business_date"]).replace(day=1)
    previous = date(month.year - (month.month == 1), (month.month - 2) % 12 + 1, 1)
    owner = huaxing.account(CLERK)["user_id"]
    with huaxing.sessions() as db:
        department = db.get_one(User, owner).dept_id
    land_sheet(huaxing.client, huaxing.admin, "sales_orders", [
        "sales_order_no", "contract_no", "order_quantity", "order_amount", "owner_user_id", "department_id",
    ], [(number, contract, 1, "1200000", owner, department)])
    invoice_columns = ["invoice_no", "contract_no", "sales_order_no", "invoice_date", "invoice_amount"]
    land_sheet(huaxing.client, huaxing.admin, "invoices", invoice_columns, [
        (invoice, contract, number, previous.isoformat(), "750000"),
    ])
    land_sheet(huaxing.client, huaxing.admin, "payments", [
        "payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount",
    ], [("AUDIT-SEALED-RECEIPT", invoice, contract, previous.isoformat(), "0")])
    current = huaxing.client.get(path, headers=director).json()
    form = {
        "period": previous.isoformat(), "fact_version": current["fact_version"],
        "contract": None, "invoice": "750000", "received": "0", "cost": "500000",
        "expedite": "10000", "freight": "540", "discount": "40000", "red_aligned": True,
        "region": "华北", "evidence": "隔离月末财务对账表",
    }
    assert_status(huaxing.client.post(path + "/snapshots", headers=director, json={**form, "invoice": "750001"}), 422)
    assert_status(huaxing.client.post(path + "/snapshots", headers=director, json=form), 201)
    query = {"order_no": number, "basis": "invoice", "period": previous.isoformat()}
    before = huaxing.client.post(QUERY, headers=director, json=query).json()["items"][0]
    land_sheet(huaxing.client, huaxing.admin, "invoices", invoice_columns, [
        ("REPAIR-LATE-PAYMENT", contract, number, previous.isoformat(), "125000"),
    ])

    replacement = land_sheet(huaxing.client, huaxing.admin, "audit_orders_reopened", [
        "sales_order_no", "contract_no", "order_quantity", "order_amount", "owner_user_id", "department_id",
    ], [(number, contract, 1, "1100000", owner, department)])
    with huaxing.sessions.begin() as db:
        mapping = db.scalar(select(MappingVersion).where(MappingVersion.workspace_id == huaxing.workspace)
                            .order_by(MappingVersion.id.desc()).limit(1))
        assert mapping is not None
        mapping_id = mapping.id
        draft = deepcopy(mapping.draft)
        assert isinstance(draft["bindings"], list) and isinstance(draft["joins"], list)
        sale = next(binding for binding in draft["bindings"] if binding["object"] == "sales_orders")
        previous_source = sale["source"]["table_name"]
        sale["source"] = {"table_name": "raw_audit_orders_reopened", "batch_id": replacement}
        for join in draft["joins"]:
            for side in ("from_table", "to_table"):
                if join[side] == previous_source:
                    join[side] = "raw_audit_orders_reopened"
        db.add(MappingVersion(workspace_id=mapping.workspace_id, created_by=mapping.created_by,
                              draft=draft, yaml=mapping.yaml))
    live = huaxing.client.get(path, headers=director)
    assert_status(live, 200)
    assert any(point.get("batch") == replacement for point in live.json()["evidence"])
    response = huaxing.client.post(QUERY, headers=director, json=query)
    assert_status(response, 200)
    after = response.json()["items"][0]
    assert before == after
    assert Decimal(after["margin"]) == Decimal(200000)
    evidence = huaxing.client.get(path + "/evidence", headers=director,
                                  params={"basis": "invoice", "period": previous.isoformat(), "fact_version": after["fact_version"]})
    assert_status(evidence, 200)
    point = next(row for row in evidence.json()["items"] if row["record_id"] == invoice)
    assert point["value"] == "750000.00" and point["batch"] and point["position"]
    assert point["approval"]["mapping_id"] == mapping_id


def test_stop_source_reselects_after_role_removal_and_hides_ambiguous_original(huaxing: Huaxing) -> None:
    app = huaxing.client.app
    assert isinstance(app, FastAPI)
    director = huaxing.account(DIRECTOR)["user_id"]
    chair = huaxing.account(CHAIR)["user_id"]
    stop: MarginStopSource = app.state.stop_sources["margin"]
    with huaxing.sessions.begin() as db:
        user = background_web_context(db, huaxing.workspace, director)
        before = stop.load(db, user, EXPEDITE, lock=False)
        assert before is not None
        assert db.scalar(select(stop.visible(user, literal(EXPEDITE), db=db))) is True
        db.execute(delete(UserRole).where(UserRole.user_id == director))
        assert schedule_assignee_changes(db, huaxing.workspace, {director}) == 1
    queue = Queue(huaxing.sessions)
    claim = queue.claim(kinds=("margin_recheck",))
    assert claim is not None
    execute_margin(app, queue, claim)
    with huaxing.sessions.begin() as db:
        user = background_web_context(db, huaxing.workspace, chair)
        after = stop.load(db, user, EXPEDITE, lock=False)
        assert after is not None and before.fact_version != after.fact_version
        assert db.scalar(select(stop.visible(user, literal(EXPEDITE), db=db))) is True
    owner_id = huaxing.account(CLERK)["user_id"]
    with huaxing.sessions() as db:
        department = db.get_one(User, owner_id).dept_id
    land_sheet(huaxing.client, huaxing.admin, "sales_orders", [
        "sales_order_no", "contract_no", "order_quantity", "order_amount", "owner_user_id", "department_id",
    ], [(EXPEDITE, "HX-HT-CASH-A", 1, "2700", owner_id, department)])
    with huaxing.sessions() as db:
        user = background_web_context(db, huaxing.workspace, chair)
        assert db.scalar(select(stop.visible(user, literal(EXPEDITE), db=db))) is False
        assert stop.load(db, user, EXPEDITE, lock=False) is None


def test_two_industry_packs_register_distinct_objects_and_capabilities() -> None:
    registry = CapabilityRegistry()
    registry.register(OTC_PACK)
    registry.register(MARGIN_PACK)
    assert Capability.CommitmentTrackable in registry.for_object("otc", "1", "sales_orders")
    assert Capability.Supplementable in registry.for_object("margin", "1", COST_CODE)


def test_ac04_list_orders_has_filters_and_complete_previous_period_evidence(huaxing: Huaxing) -> None:
    finance = huaxing.sign_in(DIRECTOR)
    result = huaxing.client.get(ORDERS, headers=finance, params={
        "region": "华东", "q": "CASH-A", "include_expedite": "false", "status": "valid", "limit": 1,
    })
    assert_status(result, 200)
    page = result.json()
    assert page["total"] == 1
    assert page["items"][0]["order_no"] == EXPEDITE
    assert Decimal(page["margin"]) == Decimal(54000)
    day = date.fromisoformat(huaxing.seed["business_date"])
    last = date(day.year - (day.month == 1), (day.month - 2) % 12 + 1, 1)
    result = huaxing.client.get(ORDERS, headers=finance, params={
        "region": "华东", "period": last.isoformat(), "metric": "margin_change",
    })
    assert_status(result, 200)
    history = result.json()
    breakdown = {item["code"]: item["value"] for item in history["breakdown"]}
    assert Decimal(breakdown["margin_change"]) == Decimal(-45000)
    assert Decimal(breakdown["expedite_change"]) == Decimal(45000)
    assert {point["record_id"] for point in history["evidence"] if point["source"] == "margin_snapshot"} == {
        f"{EXPEDITE}@{last:%Y-%m}", f"{EXPEDITE}@{date(last.year - (last.month == 1), (last.month - 2) % 12 + 1, 1):%Y-%m}",
    }
    for candidate, expected in (("verified_cost", "240000.00"), ("expedite_cost", "48000.00")):
        result = huaxing.client.get(ORDERS.removesuffix("/orders") + "/cost-metric", headers=finance,
                                   params={"period": last.isoformat(), "candidate": candidate, "order_no": EXPEDITE})
        assert_status(result, 200)
        assert result.json()["items"] == [{"period": last.isoformat(), "value": expected, "evidence_count": 1}]


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac04_margin_port_executes_inside_pg_read_only_transaction(huaxing: Huaxing) -> None:
    with huaxing.sessions.begin() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("通过仓库独占 PostgreSQL 插件运行")
        db.execute(text("SET TRANSACTION READ ONLY"))
        clerk = huaxing.account(CLERK)["user_id"]
        context = background_web_context(db, huaxing.workspace, clerk)
        app = huaxing.client.app
        assert isinstance(app, FastAPI)
        service: MarginPort = app.state.margin
        result = service.query(db, context, MarginQuery(order_no=EXPEDITE))
        assert result.total == 1 and result.margin == Decimal("6000.00")


ORDER_COLUMNS = (
    "sales_order_no", "contract_no", "customer_no", "product_code", "order_quantity",
    "order_amount", "promised_date", "owner_user_id", "department_id",
)


def land_margin_sample(
    db: Session, workspace: int, visible: User, hidden: User, *, count: int = 100_000,
) -> None:
    """实际走原始层落仓，加入已核和缺成本订单，偶数归财务、奇数归销售。"""
    today = utc_now()
    batch = IngestionBatch(
        workspace_id=workspace, source_system="毛利性能合成台账", target_table="raw_sales_orders",
        sheet_name="margin_performance", status="completed", row_count=count,
    )
    db.add(batch)
    db.flush()
    raw = RawWorkspace(db.connection(), workspace)
    written = raw.land_records("raw_sales_orders", ORDER_COLUMNS, batch.id, (
        ("毛利性能合成台账", f"PERF-{index:06}", today, (
            f"PERF-{index:06}", "HX-HT-CASH-A", "HX-C02", "HX-P01", "1",
            "10000", "2026-06-01", str(user.id), str(user.dept_id),
        ))
        for index in range(count) for user in (visible if index % 2 == 0 else hidden,)
    ))
    assert written == count
    mapping = db.scalar(text(
        "SELECT max(id) FROM ontology_mapping_version WHERE workspace_id = :space",
    ), {"space": workspace})
    db.execute(insert(Cost), [
        {"workspace_id": workspace, "order_no": f"PERF-{index:06}", "version": 1,
         "source_batch": batch.id, "source_position": index + 1, "source_table": "raw_sales_orders",
         "mapping_id": mapping, "owner_id": user.id, "department_id": user.dept_id,
         "region": "华东" if index % 4 == 0 else "华北",
         "cost": 800_000 if index % 4 == 0 else None, "expedite": 10_000,
         "freight": 7_000, "discount": 0, "red_aligned": True, "evidence": "合成完工成本核对"}
        for index in range(count) for user in (visible if index % 2 == 0 else hidden,)
    ])


def sampling_log(
    label: str, values: Iterable[float], *, budgets: tuple[float, float, float] | None = None,
) -> None:
    samples = sorted(values)
    p95, p99, maximum = samples[ceil(len(samples) * .95) - 1], samples[ceil(len(samples) * .99) - 1], samples[-1]
    print(f"{label} n={len(samples)} p95={p95:.4f}s p99={p99:.4f}s max={maximum:.4f}s")
    if budgets:
        assert all(value <= upper for value, upper in zip((p95, p99, maximum), budgets, strict=True))


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac04_pg_margin_list_sample(huaxing: Huaxing) -> None:
    if huaxing.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("通过仓库独占 PostgreSQL 插件运行")
    outside = create_huaxing(huaxing.client, huaxing.token, "hx-perf-outside")
    with huaxing.sessions.begin() as db:
        visible = db.get_one(User, huaxing.account(CLERK)["user_id"])
        hidden = db.get_one(User, huaxing.account("销售专员")["user_id"])
        land_margin_sample(db, huaxing.workspace, visible, hidden)
        other_finance = db.get_one(User, outside.account(CLERK)["user_id"])
        other_sales = db.get_one(User, outside.account("销售专员")["user_id"])
        land_margin_sample(db, outside.workspace, other_finance, other_sales, count=10)
    auth = huaxing.sign_in(CLERK)
    engine = huaxing.sessions.kw["bind"]
    calls: list[int] = []

    def observed(*_args: object) -> None:
        calls.append(1)

    event.listen(engine, "before_cursor_execute", observed)
    try:
        for label, filters, count in (
            ("首屏", {"q": "PERF-", "limit": 20}, 50_000),
            ("区域筛选", {"q": "PERF-", "limit": 20, "region": "华东"}, 25_000),
            ("翻页", {"q": "PERF-", "limit": 20, "offset": 1000}, 50_000),
        ):
            times, complexity = [], []
            for index in range(105):
                calls.clear()
                start = perf_counter()
                response = huaxing.client.get(ORDERS, headers=auth, params=filters)
                elapsed = perf_counter() - start
                assert_status(response, 200)
                result = response.json()
                assert result["total"] == count and len(result["items"]) == 20
                offset = filters.get("offset", 0)
                assert [row["order_no"] for row in result["items"]] == [
                    f"PERF-{number * 4:06}" for number in range(int(offset), int(offset) + 20)
                ]
                if index >= 5:
                    times.append(elapsed)
                    complexity.append(len(calls))
            assert max(complexity) <= 25
            sampling_log(label + f" SQL={min(complexity)}..{max(complexity)}", times, budgets=(0.8, 0.95, 1))
    finally:
        event.remove(engine, "before_cursor_execute", observed)
