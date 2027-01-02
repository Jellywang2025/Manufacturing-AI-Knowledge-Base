"""华兴从票款正式入仓到原单重评，不改切片的受保护契约。"""

from sqlalchemy import func, select

from app.infra.worker_queue import Task
from app.modules.harness.models import Proposal
from app.modules.margin.models import Cost
from tests.test_ontology_mapping_contract import VERSIONS, activate, land_sheet
from tests.test_spec07_margin_protected import (  # noqa: F401
    DIRECTOR,
    EXPEDITE,
    MISSING,
    POLICY,
    Huaxing,
    huaxing_fixture,
    margin_work,
    read,
)
from tests.test_spec07_margin_repair3 import CONTRACT, INVOICE_FIELDS, PAYMENT_FIELDS
from tests.test_system_contract import assert_status


def watermark(site: Huaxing) -> int:
    with site.sessions() as db:
        return db.scalar(select(func.max(Task.id)).where(Task.workspace_id == site.workspace)) or 0


def posted(site: Huaxing, since: int) -> list[str]:
    with site.sessions() as db:
        jobs = db.scalars(select(Task).where(
            Task.workspace_id == site.workspace, Task.id > since,
            Task.kind.in_(("margin_recheck", "margin_policy_recheck")),
        ).order_by(Task.id))
        return [job.payload["order_no"] for job in jobs]


def test_import_rechecks_only_attributable_orders_and_retires_outdated_stop(huaxing: Huaxing) -> None:
    site = huaxing
    day = site.seed["business_date"]
    director = site.sign_in(DIRECTOR)
    policy = read(site, director, POLICY)
    assert_status(site.client.put(POLICY, headers=director, json={**policy, "basis": "invoice"}), 200)
    with site.sessions() as db:
        proposal = db.get_one(Cost, (site.workspace, EXPEDITE)).proposal_id
        assert proposal is not None and db.get_one(Proposal, proposal).status == "pending"
    since = watermark(site)
    land_sheet(site.client, site.admin, "invoices", INVOICE_FIELDS, [
        (None, CONTRACT, EXPEDITE, day, "110"),
        ("NO-ORDER-KEY", CONTRACT, None, day, "35"),
    ])
    assert posted(site, since) == [EXPEDITE]
    margin_work(site)
    with site.sessions() as db:
        assert db.get_one(Cost, (site.workspace, EXPEDITE)).proposal_id is None
        assert db.get_one(Proposal, proposal).status == "resolved"

    since = watermark(site)
    land_sheet(site.client, site.admin, "payments", PAYMENT_FIELDS, [
        ("P-MISSING-INVOICE", "NO-PROOF", CONTRACT, day, "27"),
    ])
    assert posted(site, since) == [EXPEDITE]
    since = watermark(site)
    land_sheet(site.client, site.admin, "payments", PAYMENT_FIELDS, [
        ("P-MISSING-INVOICE", None, "HX-HT-CASH-B", day, "29"),
    ])
    assert posted(site, since) == [EXPEDITE, MISSING]


def test_independent_detail_uses_order_and_contract_without_fanning_out(huaxing: Huaxing) -> None:
    site = huaxing
    day = site.seed["business_date"]
    name = "invoices_aux"
    for table in ("invoices", name):
        land_sheet(site.client, site.admin, table, INVOICE_FIELDS, [
            ("AUX-001", CONTRACT, EXPEDITE, day, "11"),
        ])
    draft = read(site, site.admin, f"{VERSIONS}/{site.seed['mapping_version_id']}")["draft"]
    draft["bindings"].append({
        "object": "invoices", "kind": "detail", "source": {"table_name": "raw_" + name},
        "fields": {key: key for key in INVOICE_FIELDS},
    })
    for key, table in (("sales_order_no", "raw_sales_orders"), ("invoice_no", "raw_invoices")):
        draft["joins"].append({"from_table": "raw_" + name, "from_column": key,
                               "to_table": table, "to_column": key})
    activate(site.client, site.admin, draft)
    since = watermark(site)
    land_sheet(site.client, site.admin, name, INVOICE_FIELDS, [
        ("AUX-001", "HX-HT-CASH-B", MISSING, day, "97"),
    ])
    assert posted(site, since) == [EXPEDITE, MISSING]
    since = watermark(site)
    land_sheet(site.client, site.admin, name, INVOICE_FIELDS, [
        ("AUX-002", CONTRACT, "NOT-YET-LANDED", day, "21"),
    ])
    assert posted(site, since) == [EXPEDITE]
