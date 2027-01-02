"""受控 HTTPS 通知网关验收。与四容器同网段的协议服务只记录合成订单，断连不落业务。"""

import json
import os
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter, sleep

import pytest
from httpx import Client, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.modules.external_actions.state import EXTERNAL_KEY_LOCK
from app.modules.external_actions.versions import stamp
from tests.spec07_ledger_environment import ORIGIN, IsolationError, ledger_candidate, verify_stack
from tests.spec07_production import Auth, Case
from tests.spec07_production_locks import Lab, lab, one_effect, sample_orders  # noqa: F401
from tests.spec07_samples import PAIR, Samples, compete
from tests.test_spec07_actions_perf import LEDGER_BUDGET, assert_ledger_headers, seed_ledgers
from tests.test_system_contract import API, assert_status, headers

ROOT = f"{API}/external-actions"
CONTROL, RUNS, CONNECTORS = (f"{ROOT}/{name}" for name in ("control", "runs", "connectors"))
CALL = (3., 5., 10.)
ENQUEUE = (.6, .8, 1.)


def configure(site: Lab, workspace: int, chair: Auth, token: str) -> Case:
    fde = headers(site.admin, workspace)
    created = site.client.post(CONNECTORS, headers=fde, json={
        "code": "lab07-notify", "kind": "webhook", "name": "受控通知网关",
        "settings": {"base_url": ORIGIN, "target_id": "sales", "field_map": {"order_no": "order", "amount": "amount"}},
        "credentials": {"token": token},
    })
    assert_status(created, 201)
    entry = created.json()
    assert not entry["verified"] and not entry["enabled"]
    checked = site.client.post(f"{CONNECTORS}/{entry['id']}/verify", headers=fde, json={"version": entry["version"]})
    assert_status(checked, 200)
    target = checked.json()
    assert target["verified"] and target["enabled"]
    control = site.get(CONTROL, chair)
    response = site.client.put(CONTROL, headers=chair, json={
        "version": control["version"], "mode": "controlled", "halted": False,
    })
    assert_status(response, 200)
    step = {"connector_id": target["id"], "connector_version": target["version"], "action": "webhook_notify"}
    grant = site.client.post(f"{ROOT}/grants", headers=chair, json={
        **step, "object_type": "sales_order", "max_amount": "300000",
        "expires_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat(),
    })
    assert_status(grant, 201)
    return step


def wait_result(site: Lab, run: int, auth: Auth) -> Case:
    deadline = perf_counter() + 180
    while True:
        current = site.get(f"{RUNS}/{run}", auth)
        if current["status"] in {"compensation", "completed", "stop"}:
            return current
        assert perf_counter() < deadline, (run, current["status"])
        sleep(.04 if current["status"] == "running" else .15)


def settle(site: Lab, sample: Case, run: Case, finance: Auth) -> Case:
    key = run["id"]
    (step,) = run["steps"]
    assert run["status"] == "compensation" and step["status"] == "unknown"
    path = f"{RUNS}/{key}/steps/{step['id']}/reconcile"
    check = site.client.post(path, headers=finance, json={"action": "check", "version": run["version"]})
    assert_status(check, 200)
    verified = check.json()
    assert verified["status"] == "compensation" and verified["steps"][0]["can_retry"]

    def hold(db: Session) -> None:
        assert db.scalar(text("SELECT id FROM external_run WHERE id=:id FOR UPDATE"), {"id": key}) == key

    def resend() -> Response:
        return site.client.post(path, headers=finance, json={"action": "retry", "version": verified["version"]})

    review: Case = {}
    sample["review"] = review
    receipt = one_effect(compete(site.db, review, hold, resend, resend), review)
    sample.update(retry=review["winner"], retry_rejected=review["conflict"])
    assert receipt["status"] == "completed"
    return receipt


@pytest.mark.parametrize("delayed", [False, True], ids=["ack", "timeout"])
def test_external_gateway(lab: Lab, delayed: bool) -> None:  # noqa: F811
    edge = Path(os.environ["MAKB_07_EDGE"])
    token = (edge / "wire.bearer").read_text(encoding="ascii").strip()
    context = ssl.create_default_context(cafile=str(edge / "wire.pem"))
    seed = lab.seed()
    ws = seed["workspace"]["id"]
    chair, finance = lab.as_role(seed, "老板"), lab.as_role(seed, "财务专员")
    step = configure(lab, ws, chair, token)
    budgets = {"winner": ENQUEUE, "conflict": PAIR}
    if delayed:
        budgets.update(cancel=(10, 10, 10), visible=ENQUEUE, retry=PAIR, retry_rejected=PAIR)
    else:
        budgets.update(ack=CALL)
    samples = Samples(lab.folder, "timeout" if delayed else "normal", budgets, smoke=lab.smoke)
    # 财务专员仅有本部门原单权限，查证和补办均使用其当前可见的原单。
    numbers = sample_orders(lab, seed, samples.count, "WAIT" if delayed else "SEND", owner="财务专员")

    def hold(db: Session) -> None:
        identity = int(stamp([ws, "request", number])[:8], 16) - 2**31
        db.execute(text("SELECT pg_advisory_xact_lock(:ns, :id)"), {"ns": EXTERNAL_KEY_LOCK, "id": identity})

    def send() -> Response:
        return lab.client.post(RUNS, headers=chair, json={
            "order_no": number, "idempotency_key": number, "steps": [step],
        })

    with Client(base_url="https://127.0.0.1:17407", verify=context, trust_env=False,
                headers={"Authorization": f"Bearer {token}"}) as observer:
        for index, number in enumerate(numbers):
            with samples.trial(index) as sample:
                winner = one_effect(compete(lab.db, sample, hold, send, send), sample, 202)
                assert winner["status"] == "queued"
                identifier = winner["id"]
                sample.update(workspace=ws, order=number, run=identifier)
                run = wait_result(lab, identifier, finance)
                observation = f"/observations/{run['steps'][0]['external_no']}"
                if delayed:
                    page = lab.get(f"{ROOT}/compensations", finance)
                    assert [item["id"] for item in page["items"]] == [identifier]
                result = observer.get(observation).raise_for_status().json()
                assert result["order"] == number and result["posts"] == 1
                if delayed:
                    sample.update(cancel=result["elapsed"], visible=result["observed"] - result["cancelled"])
                    assert 0 < sample["cancel"] and 0 < sample["visible"] and result["created"] == 0
                    run = settle(lab, sample, run, finance)
                    result = observer.get(observation).raise_for_status().json()
                    assert result["posts"] == 2
                else:
                    sample.update(ack=result["observed"] - result["start"])
                    assert 0 < sample["ack"]
                assert result["created"] == 1 and run["status"] == "completed"
                assert run["steps"][0]["receipt_no"] == "wire-" + run["steps"][0]["external_no"]
    samples.check()


def test_external_ledger_pages(request: pytest.FixtureRequest) -> None:
    """用真实回放单的映射和部门建样，另外混入同号空间与不可见部门。"""
    try:
        facts = verify_stack(os.environ["MAKB_07_URL"], *ledger_candidate())
        edge_token = (Path(os.environ["MAKB_07_EDGE"]) / "wire.bearer").read_text(encoding="ascii").strip()
        if not edge_token:
            pytest.fail("受控 HTTPS 替身缺少专用令牌", pytrace=False)
        folder = Path(os.environ["MAKB_07_ARTIFACTS"])
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "ledger-http-isolation.json").open("x", encoding="utf-8") as output:
            json.dump(facts, output, indent=2)
    except IsolationError as error:
        pytest.fail(str(error), pytrace=False)
    except (KeyError, OSError, ValueError) as error:
        pytest.fail(f"独立 HTTP 台账环境无法核实（{type(error).__name__}）", pytrace=False)
    site: Lab = request.getfixturevalue("lab")
    seed = site.seed()
    ws = seed["workspace"]["id"]
    foreign = site.seed()["workspace"]["id"]
    chair = site.as_role(seed, "老板")
    finance = site.as_role(seed, "财务专员")
    sales = site.get(f"{API}/auth/me", site.as_role(seed, "销售专员"))
    profile = site.get(f"{API}/auth/me", finance)
    assert profile["workspace_id"] == ws and profile["is_fde_admin"] is False
    assert profile["role_names"] == ["财务专员"] and profile["data_scope"] == "DEPT_ONLY"
    assert profile["dept_id"] > 0 and profile["dept_id"] != sales["dept_id"]
    assert "external:read" in profile["permissions"]
    step = configure(site, ws, chair, edge_token)
    control = site.get(CONTROL, chair)
    changed = site.client.put(CONTROL, headers=chair, json={
        "version": control["version"], "mode": "replay", "halted": False,
    })
    assert_status(changed, 200)
    response = site.client.post(RUNS, headers=chair, json={
        "order_no": "HX-SO-CASH-A", "idempotency_key": "ledger-seed", "steps": [step],
    })
    assert_status(response, 202)
    seed_ledgers(site.db, ws, foreign, sales, response.json()["id"])
    measure_ledger_pages(site, ws, finance)


def measure_ledger_pages(site: Lab, ws: int, finance: Auth) -> None:
    """新建与保留的隔离数据集共用同一组请求、计时和行域断言。"""
    for route, start, status in (("runs", 100_000, "completed"), ("compensations", 200_000, "compensation")):
        for name, offset, keyword in (("first", 0, ""), ("page", 50_000, ""), ("query", 0, "SA-S1-LOAD-")):
            group = Samples(site.folder, f"{route}-{name}", {"page": LEDGER_BUDGET}, smoke=site.smoke)
            for index in range(group.count):
                with group.trial(index) as sample:
                    begin = perf_counter()
                    result = site.client.get(f"{ROOT}/{route}", headers=finance, params={
                        "q": keyword, "status": status, "limit": 20, "offset": offset,
                    })
                    sample.update(http_status=result.status_code, workspace=ws, source=result.headers.get("X-Ledger-Source"),
                                  sql=result.headers.get("X-Ledger-Sql-Count"),
                                  server_timing=result.headers.get("Server-Timing"))
                    assert_status(result, 200)
                    page = result.json()
                    sample.update(page=perf_counter() - begin, total=page["total"])
                    assert sample["page"] <= LEDGER_BUDGET[2], (route, name, index, sample["page"])
                    assert_ledger_headers(result)
                    assert (page["total"], page["limit"], page["offset"]) == (100_000, 20, offset)
                    assert [item["order_no"] for item in page["items"]] == [
                        f"SA-S1-LOAD-{number:06d}" for number in range(start-offset, start-offset-20, -1)
                    ]
                    for item in page["items"]:
                        assert item["status"] == status
                        (step,) = item["steps"]
                        assert (step["action"], step["status"], step["receipt_no"], step["owner_id"]) == (
                            "webhook_notify", "succeeded", f"fixture-{item['id']}", None,
                        )
            group.check()


def test_breaker_while_submitting(lab: Lab) -> None:  # noqa: F811
    seed = lab.seed()
    ws = seed["workspace"]["id"]
    chair = lab.as_role(seed, "老板")
    edge = Path(os.environ["MAKB_07_EDGE"])
    step = configure(lab, ws, chair, (edge / "wire.bearer").read_text(encoding="ascii").strip())
    pairs = Samples(lab.folder, "breaker", {"denied": PAIR}, smoke=lab.smoke)

    def set_halt(version: int, halted: bool) -> Case:
        response = lab.client.put(CONTROL, headers=chair, json={
            "version": version, "mode": "controlled", "halted": halted,
        })
        assert_status(response, 200)
        result = response.json()
        assert result["halted"] is halted and result["version"] > version
        return result

    def hold(db: Session) -> None:
        identity = int(stamp([ws, "request", key])[:8], 16) - 2**31
        db.execute(text("SELECT pg_advisory_xact_lock(:ns, :id)"), {"ns": EXTERNAL_KEY_LOCK, "id": identity})

    def submit() -> Response:
        return lab.client.post(RUNS, headers=chair, json={
            "idempotency_key": key, "order_no": "HX-SO-CASH-A", "steps": [step],
        })

    def halt(_holder: Session) -> None:
        nonlocal control
        control = set_halt(control["version"], True)

    control = lab.get(CONTROL, chair)
    for index in range(pairs.count):
        key = f"breaker-{index}"
        with pairs.trial(index) as sample:
            (denied, elapsed), = compete(lab.db, sample, hold, submit, change=halt)
            sample.update(workspace=ws, denied=elapsed, response=denied.status_code, version=control["version"])
            assert_status(denied, 409)
            assert lab.get(RUNS, chair)["total"] == 0
            control = set_halt(control["version"], False)
    pairs.check()
