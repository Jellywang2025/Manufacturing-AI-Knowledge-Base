"""真实财务入口观察原仓更正、回滚和完整性缺口。"""

import pytest
from sqlalchemy import text

from app.infra.raw_warehouse import workspace_namespace
from tests.test_spec07_actions_perf import seed_ledgers
from tests.test_spec07_actions_protected_http import ROOT, Case, accepted, case, control, target
from tests.test_spec07_actions_slice import configured, install_when_isolated
from tests.test_system_contract import API

__all__ = ["case", "install_when_isolated", "target"]
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]


def test_ledger_after_gap_and_rollback(case: Case) -> None:
    _, steps = configured(case)
    chair, finance = case.login("老板"), case.login("财务专员")
    control(case, chair, "replay")
    original = accepted(case.submit(chair, "ledger-gap", steps), 202)
    profile = accepted(case.client.get(f"{API}/auth/me", headers=case.login("销售专员")), 200)
    sessions = case.app.state.session_factory
    seed_ledgers(sessions, case.site, case.foreign, profile, original["id"], rows=4)

    def page():
        result = case.client.get(f"{ROOT}/runs", headers=finance, params={"status": "completed"})
        body = accepted(result, 200)
        assert result.headers.get("X-Ledger-Source") == "warehouse"
        assert int(result.headers["X-Ledger-Sql-Count"]) > 0
        assert body["total"] == 4
        assert [row["order_no"] for row in body["items"]] == [
            "SA-S1-LOAD-000004", "SA-S1-LOAD-000003", "SA-S1-LOAD-000002", "SA-S1-LOAD-000001",
        ]
        return body

    expected = page()
    schema = workspace_namespace(case.site)
    with sessions() as db:
        assert db.execute(text(f"""
            DELETE FROM {schema}.raw_sales_orders WHERE sales_order_no = 'SA-S1-LOAD-000004'
        """)).rowcount == 1
        db.rollback()
    assert page() == expected
    # 失去原仓的完整性证据时，不能把残余三条当作完整结果返回。
    with sessions.begin() as db:
        assert db.execute(text(f"""
            DELETE FROM {schema}.raw_sales_orders WHERE sales_order_no = 'SA-S1-LOAD-000004'
        """)).rowcount == 1
    unavailable = case.client.get(f"{ROOT}/runs", headers=finance, params={"status": "completed"})
    assert unavailable.status_code == 503 and "items" not in unavailable.json()


def test_department_text_and_nullable_identity_after_corrections(case: Case) -> None:
    _, steps = configured(case)
    chair, finance = case.login("老板"), case.login("财务专员")
    control(case, chair, "replay")
    original = accepted(case.submit(chair, "ledger-identity", steps), 202)
    profile = accepted(case.client.get(f"{API}/auth/me", headers=case.login("销售专员")), 200)
    sessions = case.app.state.session_factory
    seed_ledgers(sessions, case.site, case.foreign, profile, original["id"], rows=4)
    schema = workspace_namespace(case.site)
    with sessions.begin() as db:
        # 1 仅有前导零，2 归属为空且动作也为空，3 单侧空，4 编号越界。
        assert db.execute(text(f"""
            UPDATE {schema}.raw_sales_orders SET
              department_id = CASE WHEN sales_order_no LIKE '%1' THEN '0' || department_id ELSE department_id END,
              owner_user_id = CASE WHEN sales_order_no LIKE '%4' THEN '2147483648'
                                   WHEN sales_order_no LIKE '%1' THEN owner_user_id ELSE NULL END
            WHERE sales_order_no BETWEEN 'SA-S1-LOAD-000001' AND 'SA-S1-LOAD-000004'
        """)).rowcount == 4
        db.execute(text("UPDATE external_run SET source_owner=NULL WHERE order_no='SA-S1-LOAD-000002'"))
    for auth, expected in ((chair, [2, 1]), (finance, [2])):
        result = case.client.get(f"{ROOT}/runs", headers=auth, params={"status": "completed"})
        body = accepted(result, 200)
        assert result.headers["X-Ledger-Source"] == "warehouse"
        assert body["total"] == len(expected)
        assert [row["order_no"] for row in body["items"]] == [f"SA-S1-LOAD-{i:06d}" for i in expected]
