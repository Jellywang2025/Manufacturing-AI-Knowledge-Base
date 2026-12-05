import json

import duckdb
import pytest

from app.core.policy import PermissionContext
from app.modules.analytics.sql_guard import QueryAccess, checked_select
from app.modules.system.models import DataScope
from tests.test_analytics_overview_contract import (
    OVERVIEW,
    SETTINGS,
    Case,
    case,  # noqa: F401 - 注册共享业务夹具
    checked,
    read,
    read_list,
    record,
    supplement_path,
)


@pytest.mark.parametrize(
    ("scope", "departments", "include_self", "expected"),
    [
        (DataScope.ALL, set(), False, [1, 2, 3, 4]),
        (DataScope.CUSTOM_DEPT, {2}, False, [3]),
        (DataScope.DEPT_AND_CHILD, {1, 2}, False, [1, 2, 3]),
        (DataScope.DEPT_ONLY, {1}, False, [1, 2]),
        (DataScope.SELF_ONLY, set(), True, [1, 4]),
        (DataScope.CUSTOM_DEPT, {2}, True, [1, 3, 4]),
        (DataScope.SELF_ONLY, set(), False, []),
    ],
)
def test_business_scope_pre_filters_duckdb(
    scope: DataScope, departments: set[int], include_self: bool, expected: list[int]
) -> None:
    context = PermissionContext(
        1,
        11,
        False,
        (),
        1,
        frozenset({2}),
        scope,
        frozenset(),
        frozenset(departments),
        include_self,
        "web",
    )
    with duckdb.connect() as warehouse:
        warehouse.execute(
            "CREATE TABLE facts (id INT, dept VARCHAR, actor VARCHAR, ingest_batch_id INT)"
        )
        warehouse.execute(
            "INSERT INTO facts VALUES (1,'1','11',7),(2,'1','12',7),"
            "(3,'2','12',7),(4,'3','11',7),(5,'1','11',8)"
        )
        access = QueryAccess(1, "facts", frozenset({"id"}), (7,), "dept", "actor")
        sql = checked_select("SELECT id FROM main.facts", access, context)
        assert sorted(value for (value,) in warehouse.execute(sql).fetchall()) == expected
        for statement in (
            "CREATE TABLE example (id INT)",
            "SELECT * FROM main.facts",
            "SELECT actor FROM main.facts",
            "SELECT id FROM main.other_table",
            "SELECT id FROM main.facts; SELECT id FROM main.facts",
        ):
            with pytest.raises(ValueError):
                checked_select(statement, access, context)


def test_settings_history_and_attachment_use_current_record_scope(case: Case) -> None:  # noqa: F811
    client = case.client
    checked(client.put(SETTINGS, headers=case.reader.auth, json={"warning_days": 15}), 403)
    assert read(client, case.reader.auth, OVERVIEW)["warning_days"] == 7
    hidden_work = read(client, case.scoped.auth, OVERVIEW)["work_orders"]
    assert hidden_work == []

    target = supplement_path(record(case, "HT-88"))
    body = {
        "due_date": case.day(30),
        "confirmed_amount": "1200",
        "payment_node": "验收后付款",
        "explanation": "已核对双方结算日。",
    }
    content = b"%PDF-1.4\n% Test document\n%%EOF"
    checked(
        client.post(
            target,
            headers=case.editor.auth,
            data={"basis": json.dumps(body)},
            files=[("attachments", ("结算单.pdf", content, "application/pdf"))],
        ),
        204,
    )
    (saved,) = read_list(client, case.reader.auth, f"{target}/history")
    (attachment,) = saved["attachments"]
    assert attachment["filename"] == "结算单.pdf"
    url = f"{target}/attachments/{attachment['id']}"
    downloaded = client.get(url, headers=case.reader.auth)
    checked(downloaded, 200)
    assert downloaded.content == content
    assert downloaded.headers["cache-control"] == "no-store"
    for auth in (case.scoped.auth, case.outsider.auth):
        checked(client.get(f"{target}/history", headers=auth), 404)
        checked(client.get(url, headers=auth), 404)

    other_record = supplement_path(record(case, "HT-77"))
    checked(
        client.put(
            other_record,
            headers=case.editor.auth,
            json={**body, "attachment_ids": [attachment["id"]]},
        ),
        422,
    )
    checked(
        client.put(
            target,
            headers=case.editor.auth,
            json={"trigger_date": case.day(-21), "explanation": "已核对实际验收日。"},
        ),
        204,
    )
    latest, before = read_list(client, case.reader.auth, f"{target}/history")
    assert latest["attachment_ids"] == []
    assert latest["confirmed_amount"] == "1200" and latest["due_date"] == body["due_date"]
    assert before["attachment_ids"] == [attachment["id"]]
    assert client.get(url, headers=case.reader.auth).content == content
    overview = read(client, case.editor.auth, OVERVIEW)
    assert all(row["contract_no"] != "HT-88" for row in overview["receivables"])
    (monitored,) = overview["monitored_receivables"]
    assert monitored["contract_no"] == "HT-88" and monitored["can_supplement"]
    assert overview["delivered_quantity_method"] == "shipped_quantity"
    assert {entry["ruling_version_id"] for entry in overview["metric_dictionary"]} == {
        case.ruling_id
    }
