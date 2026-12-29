"""#52 / AC-03：分摊回读、事务防重和锁等待后的授权复核。"""

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from threading import Event
from typing import Literal, cast

import pytest
from fastapi import FastAPI
from httpx2 import Response
from otc_commitments_claims_support import (
    AFFILIATE,
    CLAIM_READ,
    CLAIM_WRITE,
    FIRST,
    RECEIPTS,
    SECOND,
    Actor,
    OtcCase,
    another_workspace,
)
from otc_commitments_claims_support import (
    otc_case as shared_otc_case,  # noqa: F401 - 注册同一公开业务夹具
)
from sqlalchemy import event, text
from sqlalchemy.engine import Connection, Engine

from tests.raw_warehouse_support import wait_for_blocked_session
from tests.test_system_contract import API, ROLES, JsonObject, assert_status, role_payload


def receipt_form(case: OtcCase, *, amount: str = "500000.00") -> JsonObject:
    return {
        "bank_transaction_no": "AC03-BANK-500000",
        "received_on": case.day(-1),
        "received_amount": amount,
        "payer_name": AFFILIATE,
        "payer_relationship": "affiliated_company",
        "evidence_reference": "银行电子回单 AC03-BANK-500000",
    }


def import_receipt(case: OtcCase, actor: Actor, payload: JsonObject) -> str:
    created = case.client.post(RECEIPTS, headers=actor.auth, json=payload)
    assert_status(created, 201)
    return f"{RECEIPTS}/{created.json()['id']}"


def claim_form(case: OtcCase, evidence: str, *, second: str = "200000.00") -> JsonObject:
    return {
        "evidence_reference": evidence,
        "allocations": [
            {"contract_id": case.contracts[FIRST], "amount": "300000.00"},
            {"contract_id": case.contracts[SECOND], "amount": second},
        ],
    }


def finance_actor(
    case: OtcCase, username: str, *, department: int | None = None, scope: str = "ALL",
) -> Actor:
    return case.actor(
        username, case.finance if department is None else department,
        [CLAIM_READ, CLAIM_WRITE], scope=scope,
    )


def contract_postings(case: OtcCase, auth: dict[str, str], number: str) -> list[JsonObject]:
    response = case.client.get(
        f"{API}/otc/contracts/{case.contracts[number]}/claims", headers=auth,
    )
    assert_status(response, 200)
    return response.json()


def claim_history(case: OtcCase, auth: dict[str, str]) -> list[JsonObject]:
    response = case.client.get(
        f"{API}/workspaces/{case.workspace}/history", headers=auth,
        params={"category": "business", "kind": "otc_bank_claim", "status": "claimed", "limit": 20},
    )
    assert_status(response, 200)
    items = response.json()["items"]
    assert response.json()["total"] == len(items)
    return items


def assert_receipt(
    case: OtcCase, reader: Actor, url: str, *, received: str, claimed: str, status: str,
) -> None:
    response = case.client.get(url, headers=reader.auth)
    assert_status(response, 200)
    receipt = response.json()
    assert str(receipt["id"]) == url.rsplit("/", 1)[-1]
    assert receipt["bank_transaction_no"] == "AC03-BANK-500000"
    assert receipt["received_on"] == case.day(-1)
    assert receipt["payer_name"] == AFFILIATE
    assert receipt["payer_relationship"] == "affiliated_company"
    assert receipt["status"] == status
    assert Decimal(receipt["received_amount"]) == Decimal(received)
    assert Decimal(receipt["claimed_amount"]) == Decimal(claimed)
    assert Decimal(receipt["unallocated_amount"]) == Decimal(received) - Decimal(claimed)


def assert_unposted(case: OtcCase, reader: Actor, url: str, *, received: str = "500000.00") -> None:
    assert_receipt(case, reader, url, received=received, claimed="0.00", status="unclaimed")
    claims = case.client.get(f"{url}/claims", headers=reader.auth)
    assert_status(claims, 200)
    assert claims.json() == []
    assert contract_postings(case, reader.auth, FIRST) == []
    assert contract_postings(case, reader.auth, SECOND) == []
    assert claim_history(case, reader.auth) == []


def assert_posted(
    case: OtcCase, reader: Actor, url: str, winner: Response, *, actor: Actor,
    evidence: str, second: str = "200000.00", received: str = "500000.00",
) -> None:
    assert_status(winner, 201)
    claim_id = winner.json()["id"]
    assert_receipt(case, reader, url, received=received, claimed=received, status="claimed")
    response = case.client.get(f"{url}/claims", headers=reader.auth)
    assert_status(response, 200)
    (claim,) = response.json()
    assert claim["id"] == claim_id
    assert str(claim["receipt_id"]) == url.rsplit("/", 1)[-1]
    assert winner.json()["receipt_id"] == claim["receipt_id"]
    assert claim["evidence_reference"] == evidence
    assert len(claim["allocations"]) == 2
    expected = {case.contracts[FIRST]: Decimal("300000.00"), case.contracts[SECOND]: Decimal(second)}
    assert {
        entry["contract_id"]: Decimal(entry["amount"]) for entry in claim["allocations"]
    } == expected
    for number in (FIRST, SECOND):
        (posting,) = contract_postings(case, reader.auth, number)
        assert posting["claim_id"] == claim_id
        assert posting["receipt_id"] == claim["receipt_id"]
        assert posting["contract_id"] == case.contracts[number]
        assert Decimal(posting["amount"]) == expected[case.contracts[number]]

    (entry,) = claim_history(case, reader.auth)
    assert entry["id"] == claim_id
    assert entry["parent_id"] == claim["receipt_id"]
    assert entry["actor_id"] == actor.id
    assert entry["detail_url"] == f"{url}/claims"


def test_ac03_third_party_claim_reads_back_300000_and_200000_and_rejects_replays(
    otc_case: tuple[OtcCase, Actor],
) -> None:
    case, ledger = otc_case
    case.require_public_entry(RECEIPTS, ledger, CLAIM_READ, CLAIM_WRITE)
    finance = finance_actor(case, "s3-finance")
    reader = case.actor("s3-cash-reader", case.finance, [CLAIM_READ])
    payload = receipt_form(case)
    url = import_receipt(case, finance, payload)
    saved = case.client.get(url, headers=reader.auth)
    assert_status(saved, 200)
    assert saved.json()["evidence_reference"] == payload["evidence_reference"]
    assert_unposted(case, reader, url)

    evidence = "关联公司代付书 AC03-委托-01"
    form = claim_form(case, evidence)
    assert_status(case.client.post(f"{url}/claims", headers=reader.auth, json=form), 403)
    winner = case.client.post(f"{url}/claims", headers=finance.auth, json=form)
    assert_posted(case, reader, url, winner, actor=finance, evidence=evidence)

    assert_status(case.client.post(RECEIPTS, headers=finance.auth, json={
        **payload, "received_amount": "500001.00", "evidence_reference": "重复流水另一回单",
    }), 409)
    for duplicate in (form, {**form, "evidence_reference": "重复认领另一委托"}):
        assert_status(case.client.post(f"{url}/claims", headers=finance.auth, json=duplicate), 409)
    assert_posted(case, reader, url, winner, actor=finance, evidence=evidence)
    reread = case.client.get(url, headers=reader.auth)
    assert_status(reread, 200)
    assert reread.json()["evidence_reference"] == payload["evidence_reference"]
    receipts = case.client.get(RECEIPTS, headers=reader.auth, params={
        "bank_transaction_no": payload["bank_transaction_no"], "limit": 1, "offset": 0,
    })
    assert_status(receipts, 200)
    assert receipts.headers["X-Total-Count"] == "1"
    assert [row["id"] for row in receipts.json()] == [winner.json()["receipt_id"]]


def test_ac03_one_cent_over_receipt_rolls_back_both_allocations_and_allows_corrected_claim(
    otc_case: tuple[OtcCase, Actor],
) -> None:
    case, ledger = otc_case
    case.require_public_entry(RECEIPTS, ledger, CLAIM_READ, CLAIM_WRITE)
    finance = finance_actor(case, "s3-finance")
    reader = case.actor("s3-cash-reader", case.finance, [CLAIM_READ])
    received = "499999.99"
    url = import_receipt(case, finance, receipt_form(case, amount=received))
    assert_unposted(case, reader, url, received=received)
    evidence = "关联公司代付书 AC03-分差修正"

    assert_status(case.client.post(
        f"{url}/claims", headers=finance.auth, json=claim_form(case, evidence),
    ), 409)
    assert_unposted(case, reader, url, received=received)
    winner = case.client.post(
        f"{url}/claims", headers=finance.auth, json=claim_form(case, evidence, second="199999.99"),
    )
    assert_posted(
        case, reader, url, winner, actor=finance, evidence=evidence,
        second="199999.99", received=received,
    )


def test_ac03_claim_checks_all_linked_contracts_and_isolates_workspace_and_history(
    otc_case: tuple[OtcCase, Actor],
) -> None:
    case, ledger = otc_case
    case.require_public_entry(RECEIPTS, ledger, CLAIM_READ, CLAIM_WRITE)
    scoped = finance_actor(case, "s3-finance-limited", scope="DEPT_ONLY")
    finance = finance_actor(case, "s3-finance")
    outside = finance_actor(
        case, "s3-finance-outside", department=case.other_department, scope="DEPT_ONLY",
    )
    payload = receipt_form(case)
    url = import_receipt(case, scoped, payload)
    assert_receipt(case, scoped, url, received="500000.00", claimed="0.00", status="unclaimed")
    assert contract_postings(case, scoped.auth, FIRST) == []
    assert_status(case.client.get(
        f"{API}/otc/contracts/{case.contracts[SECOND]}/claims", headers=scoped.auth,
    ), 404)
    evidence = "关联公司代付书 AC03-授权对照"
    form = claim_form(case, evidence)
    assert_status(case.client.post(f"{url}/claims", headers=scoped.auth, json=form), 404)

    other_admin = another_workspace(case, finance)
    external = case.client.post(RECEIPTS, headers=other_admin, json=payload)
    assert_status(external, 201)
    external_url = f"{RECEIPTS}/{external.json()['id']}"
    assert external_url != url
    assert_status(case.client.get(external_url, headers=other_admin), 200)
    assert_status(case.client.get(external_url, headers=finance.auth), 404)
    assert_status(case.client.post(f"{external_url}/claims", headers=finance.auth, json=form), 404)
    wrong = {**finance.auth, "X-Workspace-Id": other_admin["X-Workspace-Id"]}
    assert_status(case.client.post(f"{url}/claims", headers=wrong, json=form), 403)
    assert_status(case.client.get(url, headers=outside.auth), 404)
    assert_unposted(case, finance, url)

    winner = case.client.post(f"{url}/claims", headers=finance.auth, json=form)
    assert_posted(case, finance, url, winner, actor=finance, evidence=evidence)
    assert claim_history(case, outside.auth) == []
    other_claims = case.client.get(f"{external_url}/claims", headers=other_admin)
    assert_status(other_claims, 200)
    assert other_claims.json() == []


def test_ac03_disabling_unclaimed_receipt_keeps_its_duplicate_guard(
    otc_case: tuple[OtcCase, Actor],
) -> None:
    case, ledger = otc_case
    case.require_public_entry(RECEIPTS, ledger, CLAIM_READ, CLAIM_WRITE)
    finance = finance_actor(case, "s3-finance")
    payload = receipt_form(case)
    url = import_receipt(case, finance, payload)
    assert_status(case.client.post(f"{url}/disable", headers=finance.auth), 204)
    assert_status(case.client.post(RECEIPTS, headers=finance.auth, json=payload), 409)
    assert_status(case.client.post(
        f"{url}/claims", headers=finance.auth, json=claim_form(case, "已停用的凭据"),
    ), 409)
    assert contract_postings(case, finance.auth, FIRST) == []
    assert contract_postings(case, finance.auth, SECOND) == []
    assert claim_history(case, finance.auth) == []


@contextmanager
def pause_next_postgres_commit(
    engine: Engine,
) -> Iterator[tuple[ThreadPoolExecutor, Callable[[Future[Response], int], int], Event]]:
    """暂缓真正的 DBAPI commit，保留应用自己取得的锁。"""
    assert engine.dialect.name == "postgresql"
    reached, release = Event(), Event()
    blocker_pid: int | None = None

    def before_commit(connection: Connection) -> None:
        nonlocal blocker_pid
        if reached.is_set():
            return
        blocker_pid = connection.scalar(text("SELECT pg_backend_pid()"))
        reached.set()
        assert release.wait(20), "测试未按时释放 PostgreSQL 事务"

    def await_commit(pending: Future[Response], expected_status: int) -> int:
        if not reached.wait(8):
            if pending.done():
                assert_status(pending.result(), expected_status)
            pytest.fail("公开写请求未到达 PostgreSQL commit")
        assert blocker_pid is not None
        return blocker_pid

    event.listen(engine, "commit", before_commit)
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                yield pool, await_commit, release
            finally:
                release.set()
    finally:
        event.remove(engine, "commit", before_commit)


@pytest.mark.slow
def test_ac03_postgres_two_authorized_sessions_contend_and_only_one_claim_posts(
    otc_case: tuple[OtcCase, Actor],
) -> None:
    case, ledger = otc_case
    case.require_public_entry(RECEIPTS, ledger, CLAIM_READ, CLAIM_WRITE)
    first = finance_actor(case, "s3-finance-first")
    second = finance_actor(case, "s3-finance-second")
    reader = case.actor("s3-cash-reader", case.finance, [CLAIM_READ])
    assert first.id != second.id and first.auth != second.auth
    url = import_receipt(case, first, receipt_form(case))
    assert_unposted(case, reader, url)
    state = cast(FastAPI, case.client.app).state

    with pause_next_postgres_commit(state.database_engine) as (pool, at_commit, release):
        winner = pool.submit(case.client.post, f"{url}/claims", headers=first.auth,
                             json=claim_form(case, "并发 A 的委托书"))
        blocker = at_commit(winner, 201)
        contender = pool.submit(case.client.post, f"{url}/claims", headers=second.auth,
                                json=claim_form(case, "并发 B 的委托书"))
        wait_for_blocked_session(state.session_factory, blocker)
        assert not contender.done(), "第二笔必须曾等待第一笔持有的 PostgreSQL 锁"
        release.set()
        result = winner.result(timeout=10)
        assert_status(contender.result(timeout=10), 409)

    assert_posted(case, reader, url, result, actor=first, evidence="并发 A 的委托书")


@pytest.mark.slow
@pytest.mark.parametrize("withdrawal", ["permission", "session"])
def test_ac03_postgres_claim_rechecks_authority_revoked_while_waiting(
    otc_case: tuple[OtcCase, Actor], withdrawal: Literal["permission", "session"],
) -> None:
    case, ledger = otc_case
    case.require_public_entry(RECEIPTS, ledger, CLAIM_READ, CLAIM_WRITE)
    updater = finance_actor(case, "s3-bank-editor")
    claimant = finance_actor(case, "s3-claimant")
    assert updater.id != claimant.id
    url = import_receipt(case, updater, receipt_form(case))
    assert_unposted(case, updater, url)
    state = cast(FastAPI, case.client.app).state
    form = claim_form(case, "等待期间撤权的委托")

    with pause_next_postgres_commit(state.database_engine) as (pool, at_commit, release):
        edit = pool.submit(
            case.client.patch, url, headers=updater.auth,
            json={"evidence_reference": "流水的补充银行回单"},
        )
        blocker = at_commit(edit, 200)
        pending = pool.submit(case.client.post, f"{url}/claims", headers=claimant.auth, json=form)
        wait_for_blocked_session(state.session_factory, blocker)
        if withdrawal == "permission":
            revoked = pool.submit(
                case.client.put, f"{ROLES}/{claimant.role_id}", headers=case.admin,
                json={**role_payload("ALL", permissions=[CLAIM_READ]), "code": claimant.username},
            )
            assert_status(revoked.result(timeout=8), 200)
        else:
            revoked = pool.submit(case.client.post, f"{API}/auth/logout", headers=claimant.auth)
            assert_status(revoked.result(timeout=8), 204)
        assert_status(case.client.get(f"{API}/auth/me", headers=claimant.auth), 401)
        assert not pending.done(), "公开撤权必须在该写请求仍等待时完成"
        release.set()
        assert_status(edit.result(timeout=10), 200)
        assert_status(pending.result(timeout=10), 401)

    assert_unposted(case, updater, url)
    saved = case.client.get(url, headers=updater.auth)
    assert_status(saved, 200)
    assert saved.json()["evidence_reference"] == "流水的补充银行回单"
    fresh = case.sign_in(claimant.username)
    if withdrawal == "permission":
        assert_status(case.client.get(f"{url}/claims", headers=fresh), 200)
        assert_status(case.client.post(f"{url}/claims", headers=fresh, json=form), 403)
        assert_unposted(case, updater, url)
        fresh, claimant = updater.auth, updater
    winner = case.client.post(f"{url}/claims", headers=fresh, json=form)
    assert_posted(case, updater, url, winner, actor=claimant, evidence=form["evidence_reference"])
