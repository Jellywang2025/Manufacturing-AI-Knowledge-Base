"""显式对真实四服务的独立空间装载 10 万行，核验授权总数、筛选、次序与安装版 Chrome 渲染。"""

import os
import re
import subprocess
from time import perf_counter

from sqlalchemy import func, select

from app.modules.system.models import User
from app.modules.transfer_pack.models import Transfer
from tests.spec07_production import FRONTEND
from tests.spec07_production_locks import Lab, lab  # noqa: F401
from tests.spec07_samples import Samples
from tests.test_spec07_margin_behavior import land_margin_sample
from tests.test_spec07_margin_protected import CLERK, ORDERS, SALES
from tests.test_spec07_transfer_behavior import stage_transfer_history_sample
from tests.test_spec07_transfer_protected import HISTORY
from tests.test_system_contract import assert_status, headers

LIST = (.8, .95, 1.)


def test_margin_and_transfer_pages(lab: Lab) -> None:  # noqa: F811
    seed = lab.seed()
    workspace = seed["workspace"]["id"]
    roles = {row["role"]: row for row in seed["accounts"]}
    other = lab.seed()
    foreign = other["workspace"]["id"]
    with lab.db.begin() as db:
        for data, scope, count in ((seed, workspace, 100_000), (other, foreign, 10)):
            actors = {row["role"]: db.get_one(User, row["user_id"]) for row in data["accounts"]
                      if row["role"] in (CLERK, SALES)}
            land_margin_sample(db, scope, actors[CLERK], actors[SALES], count=count)
            stage_transfer_history_sample(db, scope, actors[CLERK].id)
        newest = db.scalar(select(func.max(Transfer.id)).filter_by(workspace_id=workspace))
        assert newest is not None
    chair = lab.as_role(seed, CLERK)
    admin = headers(lab.admin, workspace)
    for label, offset, filters, expected in (
        ("first", 0, {}, 50_000), ("region", 0, {"region": "华东"}, 25_000),
        ("page", 1000, {}, 50_000),
    ):
        group = Samples(lab.folder, "margin-" + label, {"page": LIST}, smoke=lab.smoke)
        for index in range(group.count):
            with group.trial(index) as row:
                started = perf_counter()
                response = lab.client.get(ORDERS, headers=chair, params={
                    "limit": 20, "offset": offset, "q": "PERF-", **filters,
                })
                row.update(workspace=workspace, page=perf_counter() - started)
                assert_status(response, 200)
                page = response.json()
                assert page["total"] == expected
                assert [order["order_no"] for order in page["items"]] == [
                    f"PERF-{number * 4:06}" for number in range(offset, offset + 20)
                ]
        group.check()
    for label, offset, filters in (
        ("first", 0, {}), ("status", 0, {"status": "exported", "from": "2026-01-01T00:00:00Z",
                                         "to": "2026-01-03T00:00:00Z"}), ("page", 20_000, {}),
    ):
        group = Samples(lab.folder, "transfer-history-" + label, {"page": LIST}, smoke=lab.smoke)
        for index in range(group.count):
            with group.trial(index) as row:
                started = perf_counter()
                response = lab.client.get(HISTORY, headers=admin, params={"limit": 20, "offset": offset, **filters})
                row.update(workspace=workspace, page=perf_counter() - started)
                assert_status(response, 200)
                page = response.json()
                assert page["total"] == 100_000
                assert [entry["id"] for entry in page["items"]] == list(range(newest-offset, newest-offset-20, -1))
        group.check()
    html = lab.client.get("/").raise_for_status().text
    entry = re.search(r'<script[^>]+src="(/assets/[^/"]+\.js)"', html)
    assert entry
    for key in ("CHROME", "PLAYWRIGHT", "ARTIFACTS"):
        os.environ["MAKB_MARGIN_" + key] = os.environ["MAKB_07_" + key]
    os.environ.update(MAKB_MARGIN_ORIGIN=os.environ["MAKB_07_URL"], MAKB_MARGIN_WORKSPACE=str(workspace),
                      MAKB_MARGIN_USER=roles[CLERK]["username"], MAKB_MARGIN_BUILD_ENTRY=entry[1])
    os.environ["MAKB_MARGIN_PASSWORD"] = roles[CLERK]["initial_password"]
    try:
        subprocess.run(["node", str(FRONTEND.with_name("spec07-margin-performance.mjs"))],
                       check=True, timeout=180 if lab.smoke else 1200)
    finally:
        del os.environ["MAKB_MARGIN_PASSWORD"]
