"""双实例华兴公开入口及真实 PostgreSQL 批准取证。"""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from json import loads
from math import ceil
from os import environ
from pathlib import Path
from re import sub
from subprocess import run
from sys import executable
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.policy import background_web_context
from app.decision_ports import RiskFacts, RuleResult
from app.infra.raw_warehouse import RawWorkspace
from app.infra.worker_queue import Queue, Task, utc_now
from app.main import create_app
from app.modules.harness import assembly, sandbox, worker
from app.modules.harness.events import KIND
from app.modules.harness.models import HistoryEntry, Outbox, Proposal, Publication
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.ontology.facade import ontology_queries
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_service import contract_handoff, publish_validated_mapping
from app.modules.ontology.ruling_models import RulingCard
from app.modules.otc.models import Allocation, BankClaim, BankReceipt, Commitment
from app.modules.rule_assets import assembly as rule_assembly
from app.modules.sandbox import service as huaxing
from app.modules.system.audit import audit
from app.modules.system.models import AuditLog, DataScope, Role, RolePermission, User
from otc_domain_pack.mapping_schemas import Draft
from tests.test_system_contract import API, admin_token, assert_status, headers, login


class Rules:
    """冻结的 S1 接口替身。只评估服务端读回的真实业务事实。"""

    def __init__(self):
        self.grants = []
        self.revoked = set()

    def pending(self, *_args, **_paging):
        return [], 0

    def evaluate(self, _db: Session, facts: RiskFacts, *, now: datetime) -> RuleResult:
        if any(index not in self.revoked and item[:3] == (facts.workspace_id, facts.risk, facts.object_id)
               and item[5] >= now.astimezone(BUSINESS_TZ).date() for index, item in enumerate(self.grants, 1)):
            return RuleResult("exception", False, "high")
        if facts.risk == "receivable":
            amount, days = facts.metrics["amount_due"], facts.metrics["days_overdue"]
            matches = isinstance(amount, Decimal) and amount >= 100_000 and isinstance(days, Decimal) and days >= -3
        else:
            matches = facts.metrics["priority"] is True and (
                facts.metrics["promise_invalid"] is True or facts.metrics["days_late"] != 0
            )
        return RuleResult("industry", matches, "high", 1, 1)

    def grant_exception(self, db: Session, context, facts: RiskFacts, *,
                        proposal_id, expires_on, reason, propose_rule):
        assert db.in_transaction() and context.selected_workspace() == facts.workspace_id
        for index, match in enumerate(self.grants, 1):
            if match[3] == proposal_id:
                return index
        self.grants.append((facts.workspace_id, facts.risk, facts.object_id,
                            proposal_id, reason, expires_on, propose_rule))
        return len(self.grants)


@dataclass(frozen=True)
class Case:
    client: TestClient
    sessions: sessionmaker[Session]
    queue: Queue
    workspace: int
    chair: dict[str, str]
    other_chair: dict[str, str]
    sales: dict[str, str]
    sales_director: dict[str, str]
    finance: dict[str, str]
    finance_clerk: dict[str, str]
    drain: Callable[[], None]
    notices: list
    advance: Callable[[timedelta], None]
    native: bool

    @property
    def app(self) -> FastAPI:
        assert isinstance(self.client.app, FastAPI)
        return self.client.app


def changed_risks(events: list[Outbox]) -> set[str]:
    risks: set[str] = set()
    for entry in events:
        risk = entry.payload["risk"]
        assert isinstance(risk, str)
        risks.add(risk)
    return risks


@pytest.fixture
def case(isolated_env, monkeypatch) -> Iterator[Case]:
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    roles = {}
    for code, (name, department, scope, grants) in huaxing.ROLES.items():
        additional = []
        if code in ("chair", "finance-director", "sales-director"):
            additional.extend(("harness:read", "harness:decide"))
        if code in ("chair", "sales-director"):
            additional.append("otc:commitment:read")
        roles[code] = (name, department, scope, tuple(dict.fromkeys((*grants, *additional))))
    monkeypatch.setattr(huaxing, "ROLES", roles)
    app = create_app()
    native = hasattr(app.state, "harness")
    if not native:
        app = create_app(module_routers=assembly.ROUTERS, module_permissions=assembly.PERMISSIONS)
        assembly.install(app)
        original = huaxing.stage_otc_sandbox

        def stage(db, context, today, users, batches):
            original(db, context, today, users, batches)
            sandbox.stage(db, context, today, users, batches)

        monkeypatch.setattr(huaxing, "stage_otc_sandbox", stage)

    app.state.rule_assets = Rules()
    today = datetime.now(BUSINESS_TZ).date()
    now = datetime.combine(today, time(12), BUSINESS_TZ).astimezone(UTC)
    notices = []

    def clock() -> datetime:
        return now

    def advance(interval: timedelta) -> None:
        nonlocal now
        now += interval

    class Notices:
        def notify(self, notice) -> None:
            notices.append(notice)

    app.state.harness_clock = clock
    app.state.im = Notices()
    queue = Queue(app.state.session_factory, clock=clock)

    def drain() -> None:
        for _ in range(64):
            claim = queue.claim(kinds=(KIND,))
            if claim is None:
                return
            worker.execute(app, queue, claim)
            with queue.factory() as db:
                task = db.get_one(Task, claim.id)
                assert task.state == "SUCCEEDED", task.error
        pytest.fail("Harness 队列未收敛")

    with TestClient(app) as client:
        admin = admin_token(client, isolated_env)
        created = client.post(f"{API}/workspaces/sandbox/otc", headers=headers(admin), json={"code": "hx-harness"})
        assert created.status_code == 201, created.json().get("detail")
        workspace = created.json()["workspace"]["id"]
        accounts = {account["role"]: account for account in created.json()["accounts"]}

        def access(role: str) -> dict[str, str]:
            account = accounts[role]
            logged = login(client, account["username"], account["initial_password"])
            return headers(logged["access_token"], workspace)

        yield Case(
            client, app.state.session_factory, queue, workspace, access("老板"), access("老板"), access("销售专员"),
            access("销售总监"), access("财务总监"), access("财务专员"), drain, notices, advance, native,
        )


def proposals(case: Case, risk: str, auth: dict[str, str], **filters):
    response = case.client.get(f"{API}/harness/inbox", headers=auth, params={"kind": "proposal", "risk": risk, **filters})
    assert_status(response, 200)
    return response.json()


def decide(case: Case, card: dict, auth: dict[str, str], action: str, *, assistant: bool = False, **fields):
    segment = "/assistant" if assistant else ""
    return case.client.post(f"{API}/harness{segment}/proposals/{card['proposal_id']}/decisions", headers=auth, json={
        "action": action, "version": card["version"], "fact_version": card["fact_version"], **fields,
    })


def prepare_commitment(case: Case) -> dict:
    case.drain()
    (card,) = proposals(case, "commitment", case.chair)["items"]
    assert "SO-002" in card["facts"]["summary"]
    return card


@pytest.mark.slow
def test_source_transaction_to_both_inboxes_and_assistant_decision(case: Case):
    case.drain()
    (commitment,) = proposals(case, "commitment", case.chair)["items"]
    (cash,) = proposals(case, "receivable", case.finance)["items"]
    assert cash["impact"]["未收金额（元）"] == "180000.01"
    assert "SO-002" in commitment["facts"]["summary"]
    count = len(case.notices)
    (margin,) = proposals(case, "margin", case.finance)["items"]
    assert margin["object_id"] == "HX-SO-CASH-A"
    assert count == 3
    assert {notice.proposal_id for notice in case.notices} == {
        card["proposal_id"] for card in (cash, commitment, margin)
    }
    assert_status(case.client.post(f"{API}/harness/scan", headers=case.chair), 202)
    case.drain()
    assert proposals(case, "commitment", case.chair)["items"][0]["proposal_id"] == commitment["proposal_id"]
    assert len(case.notices) == count

    source = f"{API}/otc/commitments/{commitment['object_id']}"
    assert_status(case.client.patch(source, headers=case.sales, json={"priority": False}), 200)
    old = decide(case, commitment, case.chair, "approve")
    assert_status(old, 409)
    assert "重新核算" in old.json()["detail"]
    with case.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.resource_id == commitment["proposal_id"], AuditLog.action == "harness.decision.denied",
        )) == 1
        assert db.scalars(select(func.count()).select_from(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.event_type == "source.changed",
        )).one() >= 3

    case.drain()
    assert proposals(case, "commitment", case.chair)["items"] == []
    assert_status(case.client.patch(source, headers=case.sales, json={"priority": True}), 200)
    case.drain()
    (reopened,) = proposals(case, "commitment", case.chair)["items"]
    assert reopened["proposal_id"] == commitment["proposal_id"] and reopened["version"] > commitment["version"]
    with case.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.event_type == "proposal.created",
        )) == count
    approved = decide(case, cash, case.finance, "approve", assistant=True)
    assert_status(approved, 200)
    assert approved.json()["status"] == "approved"
    assert_status(decide(case, cash, case.finance, "approve"), 409)
    with case.sessions() as db:
        history = db.scalars(select(Outbox.event_id).where(
            Outbox.workspace_id == case.workspace, Outbox.proposal_id == cash["proposal_id"],
            Outbox.event_type == "proposal.approved",
        )).all()
        assert history == [approved.json()["event_id"]]


@pytest.mark.slow
def test_rule_publication_marker_rolls_back_and_coalesces(case: Case):
    def publication_count() -> int:
        with case.sessions() as db:
            return db.scalar(select(func.count()).select_from(Outbox).where(
                Outbox.workspace_id == case.workspace, Outbox.event_type == "source.changed",
            )) or 0

    initial = publication_count()
    with case.sessions() as db:
        db.execute(select(Proposal.id).limit(1))
        db.info.setdefault("harness_rule_changes", set()).add((case.workspace, "commitment"))
        db.flush()
        db.rollback()
        with db.begin(), db.begin_nested() as nested:
            db.info.setdefault("harness_rule_changes", set()).add((case.workspace, "receivable"))
            nested.rollback()
    assert publication_count() == initial
    with case.sessions.begin() as db:
        for _ in range(2):
            db.info.setdefault("harness_rule_changes", set()).add((case.workspace, "receivable"))
            db.flush()
        db.info["harness_rule_changes"].add((case.workspace, "receivable", "a"))
    assert publication_count() == initial + 1
    with case.sessions.begin() as db:
        markers = db.info.setdefault("harness_rule_changes", set())
        markers.add((case.workspace, "receivable", "b"))
        with db.begin_nested() as nested:
            markers.add((case.workspace, "receivable"))
            nested.rollback()
        db.info["harness_rule_changes"].add((case.workspace, "receivable", "a"))
    with case.sessions() as db:
        keyed, broad = db.scalars(select(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.event_type == "source.changed",
        ).order_by(Outbox.id.desc()).limit(2)).all()
        assert broad.payload == {"risk": "receivable", "keys": None}
        assert keyed.payload == {"risk": "receivable", "keys": ["a", "b"]}


@pytest.mark.slow
def test_mapping_save_and_outbox_commit_or_rollback_together(case: Case):
    chair = case.client.get(f"{API}/auth/me", headers=case.chair).json()["user_id"]
    with case.sessions.begin() as db:
        role = db.scalar(select(Role.id).where(Role.workspace_id == case.workspace, Role.code == "chair"))
        db.add(RolePermission(role_id=role, permission_code="ontology:mapping:activate"))
        context = background_web_context(db, case.workspace, chair)
        mapping = ontology_queries(db, context).active_mapping()
        assert mapping is not None
        original_id, draft = mapping.id, mapping.public_draft
        publication = db.get_one(Publication, case.workspace)
        original_epochs = publication.revision, publication.cash_epoch, publication.delivery_epoch
        last_outbox = db.scalar(select(func.max(Outbox.id)).where(Outbox.workspace_id == case.workspace))
    assert last_outbox is not None

    def pending(db: Session) -> list[Outbox]:
        return list(db.scalars(select(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.id > last_outbox, Outbox.event_type == "source.changed",
        )))

    def fail_after_enqueue(db: Session) -> None:
        events = pending(db)
        if events:
            assert changed_risks(events) == {"receivable", "commitment"}
            raise HTTPException(409, "模拟映射事务在真正写入发件箱后回滚")

    with case.sessions.begin() as db, db.begin_nested() as savepoint:
        previous = db.get_one(MappingVersion, original_id)
        with ontology_queries(db, context).open_catalog() as warehouse:
            history = contract_handoff(warehouse, previous)
        publish_validated_mapping(db, context, Draft.model_validate(draft), previous.yaml, history, previous)
        savepoint.rollback()
    target = f"{API}/ontology/mappings/versions"
    event.listen(case.sessions, "before_commit", fail_after_enqueue)
    try:
        assert_status(case.client.post(target, headers=case.chair, json=draft), 409)
    finally:
        event.remove(case.sessions, "before_commit", fail_after_enqueue)
    with case.sessions() as db:
        assert pending(db) == []
        publication = db.get_one(Publication, case.workspace)
        assert (publication.revision, publication.cash_epoch, publication.delivery_epoch) == original_epochs
        mapping = ontology_queries(db, context).active_mapping()
        assert mapping is not None and mapping.id == original_id

    assert_status(case.client.post(target, headers=case.chair, json=draft), 201)
    with case.sessions() as db:
        events = pending(db)
        assert len(events) == 2 and changed_risks(events) == {"receivable", "commitment"}
        assert all(entry.task_id is not None and entry.payload["keys"] is None for entry in events)
        publication = db.get_one(Publication, case.workspace)
        assert (publication.revision, publication.cash_epoch, publication.delivery_epoch) == tuple(
            value + 1 for value in original_epochs
        )
        mapping = ontology_queries(db, context).active_mapping()
        assert mapping is not None and mapping.id != original_id


@pytest.mark.slow
def test_high_risk_clock_reminds_and_escalates_once(case: Case):
    prepare_commitment(case)
    case.advance(timedelta(hours=23, minutes=59))
    case.drain()
    assert [notice.kind for notice in case.notices] == ["created", "created", "created"]
    case.advance(timedelta(minutes=1))
    case.drain()
    assert sum(notice.kind == "reminder" for notice in case.notices) == 2
    case.advance(timedelta(hours=24))
    case.drain()
    case.drain()
    assert sum(notice.kind == "escalated" for notice in case.notices) == 1
    (escalated,) = proposals(case, "receivable", case.chair)["items"]
    assert escalated["actions"] == []
    assert_status(decide(case, escalated, case.chair, "approve"), 404)


@pytest.mark.slow
@pytest.mark.parametrize("merge_before_retry", [False, True])
def test_department_supervisor_receives_readonly_escalation_until_scope_is_lost(
    case: Case, monkeypatch, merge_before_retry: bool,
):
    commitment = prepare_commitment(case)
    (cash,) = proposals(case, "receivable", case.finance)["items"]
    owner = case.client.get(f"{API}/auth/me", headers=case.sales_director).json()["user_id"]
    chair = commitment["assignee_id"]
    sales_dept = case.client.get(f"{API}/auth/me", headers=case.sales).json()["dept_id"]
    assert_status(decide(case, commitment, case.chair, "transfer", target_user_id=owner), 200)
    case.drain()
    with case.sessions.begin() as db:
        supervisor = db.get_one(User, chair)
        home = supervisor.dept_id
        assert home != sales_dept
        supervisor.dept_id = sales_dept
        db.scalars(select(Role).where(Role.workspace_id == case.workspace, Role.code == "chair")).one().data_scope = (
            DataScope.DEPT_ONLY
        )
    source = f"{API}/otc/commitments/{commitment['object_id']}"
    assert_status(case.client.get(source, headers=case.chair), 200)
    case.advance(timedelta(hours=47, minutes=59))
    case.drain()
    attempts = []

    class RetryNotice:
        def notify(self, notice) -> None:
            if notice.kind == "escalated" and notice.proposal_id == commitment["proposal_id"]:
                attempts.append(notice)
                if len(attempts) == 1:
                    if merge_before_retry:
                        raise ConnectionError("平台尚未收到升级通知")
                    case.notices.append(notice)
                    raise ConnectionError("模拟平台已登记，返回确认前断开")
                if merge_before_retry:
                    case.notices.append(notice)
                return
            case.notices.append(notice)

    app = case.app
    monkeypatch.setattr(app.state, "im", RetryNotice())
    case.advance(timedelta(minutes=1))
    for _ in range(8):
        claim = case.queue.claim(kinds=(KIND,))
        assert claim is not None
        try:
            worker.execute(app, case.queue, claim)
        except ConnectionError:
            assert case.queue.fail(claim, "模拟回执连接中断", retryable=True)
            break
    assert len(attempts) == 1
    if merge_before_retry:
        assert_status(case.client.put(f"{source}/segments/01", headers=case.sales, json={
            "shipped_quantity": 90, "signed_quantity": 1, "evidence_reference": "升级退避期间签收",
        }), 200)
        case.drain()
        assert len(attempts) == 1
    case.advance(timedelta(minutes=1))
    case.drain()
    assert [notice.event_id for notice in attempts] == [attempts[0].event_id] * 2
    card_path = f"{API}/harness/proposals/{commitment['proposal_id']}"
    escalations = [notice for notice in case.notices if (
        notice.kind == "escalated" and notice.proposal_id == commitment["proposal_id"]
    )]
    assert [notice.recipient_id for notice in escalations] == [chair]
    copied = case.client.get(card_path, headers=case.chair)
    assert_status(copied, 200)
    payload = copied.json()
    if merge_before_retry:
        assert payload["version"] > attempts[0].version
    assert escalations[0].version == payload["version"]
    assert payload["facts"]["订单号"] == "SO-002" and payload["actions"] == payload["options"] == []
    assert proposals(case, "commitment", case.chair)["items"][0]["facts"] == payload["facts"]
    assert_status(decide(case, payload, case.chair, "approve"), 404)

    cash_path = f"{API}/harness/proposals/{cash['proposal_id']}"
    original_cash = case.client.get(cash_path, headers=case.chair)
    assert_status(original_cash, 200)
    assert original_cash.json()["impact"]["未收金额（元）"] == "180000.01"
    record_private_claim(case, cash["object_id"])
    narrowed_cash = case.client.get(cash_path, headers=case.chair)
    assert_status(narrowed_cash, 200)
    assert narrowed_cash.json()["impact"] == {}
    assert set(narrowed_cash.json()["facts"]) == {"summary", "原单"}
    assert narrowed_cash.json()["actions"] == narrowed_cash.json()["options"] == []
    assert "180000.01" not in narrowed_cash.text
    with case.sessions() as db:
        escalation_id = db.scalar(select(HistoryEntry.id).where(
            HistoryEntry.proposal_id == cash["proposal_id"], HistoryEntry.action == "escalated",
        ))
    history = case.client.get(f"{cash_path}/history/{escalation_id}", headers=case.chair)
    assert_status(history, 200)
    assert {"事实", "影响范围"}.isdisjoint(history.json()["after"])

    with case.sessions.begin() as db:
        db.get_one(User, chair).dept_id = home
    assert_status(case.client.get(source, headers=case.chair), 404)
    assert_status(case.client.get(card_path, headers=case.chair), 404)
    assert proposals(case, "commitment", case.chair)["items"] == []
    case.drain()
    with case.sessions() as db:
        assert db.scalar(select(func.count()).select_from(HistoryEntry).where(
            HistoryEntry.proposal_id == commitment["proposal_id"], HistoryEntry.action == "escalated",
        )) == 1


@pytest.mark.slow
def test_transfer_snooze_reject_and_exception_through_the_same_gate(case: Case):
    card = prepare_commitment(case)
    current = case.queue.clock()
    direction = f"{API}/harness/proposals/{card['proposal_id']}"
    recipients = case.client.get(f"{direction}/recipients", headers=case.chair)
    assert_status(recipients, 200)
    (sales,) = recipients.json()
    assert_status(decide(case, card, case.chair, "transfer", target_user_id=sales["id"]), 200)
    assert_status(case.client.get(direction, headers=case.chair), 404)
    transferred = case.client.get(direction, headers=case.sales_director).json()
    assert transferred["assignee_id"] == sales["id"]
    remind = current + timedelta(minutes=30)
    assert_status(decide(case, transferred, case.sales_director, "snooze", remind_at=remind.isoformat()), 200)
    case.advance(timedelta(minutes=30))
    case.drain()
    after_snooze = case.client.get(direction, headers=case.sales_director).json()
    assert after_snooze["status"] == "pending"
    assert_status(decide(case, after_snooze, case.sales_director, "reject", reason="请重新核对签收凭证"), 200)
    case.drain()
    assert case.client.get(direction, headers=case.sales_director).json()["status"] == "rejected"
    (cash,) = proposals(case, "receivable", case.finance)["items"]
    expiry = current.astimezone(BUSINESS_TZ).date() + timedelta(days=19)
    assert_status(decide(case, cash, case.finance, "exception", reason="客户书面承诺分期",
                         expires_on=expiry.isoformat(), propose_rule=True), 200)
    rules = case.app.state.rule_assets
    assert rules.grants == [(
        case.workspace, "receivable", cash["object_id"], cash["proposal_id"], "客户书面承诺分期", expiry, True,
    )]


@pytest.mark.slow
def test_publication_updates_original_card_and_approval_creates_a_distinct_handoff(case: Case):
    commitment = prepare_commitment(case)
    path = f"{API}/otc/commitments/{commitment['object_id']}/segments/01"
    assert_status(case.client.put(path, headers=case.sales, json={
        "shipped_quantity": 90, "signed_quantity": 1, "evidence_reference": "华兴首件签收",
    }), 200)
    case.drain()
    (updated,) = proposals(case, "commitment", case.chair)["items"]
    assert updated["proposal_id"] == commitment["proposal_id"]
    assert updated["version"] > commitment["version"]
    sent = [notice for notice in case.notices if notice.proposal_id == updated["proposal_id"]]
    assert [(notice.kind, notice.version) for notice in sent] == [
        ("created", commitment["version"]), ("created", updated["version"]),
    ]
    (cash,) = proposals(case, "receivable", case.finance)["items"]
    assert_status(decide(case, updated, case.chair, "approve"), 200)
    assert_status(decide(case, cash, case.finance, "approve"), 200)
    case.drain()
    case.drain()
    received = case.client.get(f"{API}/harness/inbox", headers=case.sales, params={"kind": "followup"})
    assert_status(received, 200)
    records = received.json()["items"]
    assert {item["risk"] for item in records} == {"commitment", "receivable"}
    assert len(records) == 2
    assert all(item["kind"] == "followup" and item["url"].startswith("/") for item in records)
    action = f"{API}/harness/followups/{records[0]['id']}/complete"
    assert_status(case.client.post(action, headers=case.finance), 404)
    assert_status(case.client.post(action, headers=case.sales), 204)
    assert_status(case.client.post(action, headers=case.sales), 409)


@pytest.mark.slow
def test_revoked_exception_uses_a_new_proposal_even_during_cooldown(case: Case):
    case.drain()
    (cash,) = proposals(case, "receivable", case.finance)["items"]
    expiry = case.queue.clock().astimezone(BUSINESS_TZ).date() + timedelta(days=3)
    assert_status(decide(case, cash, case.finance, "exception", expires_on=expiry.isoformat()), 200)
    rules = case.app.state.rule_assets
    rules.revoked.add(1)
    with case.sessions.begin() as db:
        db.info.setdefault("harness_rule_changes", set()).add((case.workspace, "receivable"))
    case.drain()
    (next_card,) = proposals(case, "receivable", case.finance)["items"]
    assert next_card["proposal_id"] != cash["proposal_id"]
    assert_status(decide(case, next_card, case.finance, "exception", expires_on=expiry.isoformat()), 200)
    assert len(rules.grants) == 2


@pytest.mark.slow
def test_proposal_history_counts_only_current_originals_before_paging(case: Case):
    card = prepare_commitment(case)
    sales = case.client.get(f"{API}/auth/me", headers=case.sales).json()
    with case.sessions.begin() as db:
        original = db.get_one(Proposal, card["proposal_id"])
        actor = db.get_one(User, original.assignee_id)
        original_dept = actor.dept_id
        assert original_dept != sales["dept_id"]
        actor.dept_id = sales["dept_id"]
        db.scalars(select(Role).where(Role.workspace_id == case.workspace, Role.code == "chair")).one().data_scope = (
            DataScope.DEPT_ONLY
        )
        # 多版历史指向同一原单。最新两条分别错配承诺键和订单号，都不能占据页首或计入总数。
        mismatches = []
        fields = {column.name: getattr(original, column.name) for column in Proposal.__table__.columns
                  if column.name not in ("id", "object_id", "status")}
        for index in range(37):
            proposal = Proposal(**fields, object_id="2147483647" if index == 35 else original.object_id,
                                status="approved")
            if index == 36:
                # 真实承诺键和历史订单号必须指向同一原单，换版批量重验也不能只匹配其中一列。
                proposal.source_label = "SO-002-OTHER"
            db.add(proposal)
            db.flush()
            entry = HistoryEntry(proposal_id=proposal.id, actor_id=actor.id, action="approve", status="approved",
                                 at=case.queue.clock() + timedelta(seconds=index), after={})
            db.add(entry)
            if index >= 35:
                db.flush()
                mismatches.append(f"{API}/harness/proposals/{proposal.id}/history/{entry.id}")

    path = f"{API}/workspaces/{case.workspace}/history"
    params = {"category": "business", "kind": "harness_proposal", "status": "approved", "q": "SO-002"}

    def page(offset: int) -> dict:
        response = case.client.get(path, headers=case.chair, params={**params, "offset": offset})
        assert_status(response, 200)
        return response.json()

    first, last = page(0), page(20)
    assert first["total"] == last["total"] == 35
    assert len(first["items"]) == 20 and len(last["items"]) == 15
    assert len({row["id"] for row in first["items"] + last["items"]}) == 35
    detail = first["items"][0]["detail_url"]
    assert_status(case.client.get(detail, headers=case.chair), 200)
    for mismatch in mismatches:
        assert_status(case.client.get(mismatch, headers=case.chair), 404)
    with case.sessions.begin() as db:
        db.get_one(User, card["assignee_id"]).dept_id = original_dept
    assert page(0)["total"] == 0
    assert page(20)["items"] == []
    assert_status(case.client.get(detail, headers=case.chair), 404)


@pytest.mark.slow
def test_scope_narrowing_hides_persisted_receivable_amounts(case: Case):
    case.drain()
    (cash,) = proposals(case, "receivable", case.finance)["items"]
    sales = case.client.get(f"{API}/auth/me", headers=case.sales).json()
    with case.sessions() as db:
        current = background_web_context(db, case.workspace, cash["assignee_id"])
        assert current.data_scope == DataScope.ALL
        narrower = replace(current, data_scope=DataScope.DEPT_ONLY, allowed_dept_ids=(sales["dept_id"],), include_self=False)
        with pytest.raises(HTTPException) as denied:
            case.app.state.harness.get(db, narrower, cash["proposal_id"])
        assert denied.value.status_code == 404


def record_private_claim(case: Case, source: str) -> None:
    actor = case.client.get(f"{API}/auth/me", headers=case.finance_clerk).json()
    with case.sessions.begin() as db:
        allocation = BankReceipt(
            workspace_id=case.workspace, owner_id=actor["user_id"], department_id=actor["dept_id"],
            bank_transaction_no="HX-HARNESS-CHECK", received_on=case.queue.clock().astimezone(BUSINESS_TZ).date(),
            received_cents=1000, claimed_cents=1000, payer_name="合成银行回单",
            payer_relationship="signing_customer", original_evidence_reference="华兴合成凭据",
            evidence_reference="华兴合成凭据", status="claimed",
        )
        db.add(allocation)
        db.flush()
        claim = BankClaim(receipt_id=allocation.id, actor_id=actor["user_id"], evidence_reference="华兴合成凭据")
        db.add(claim)
        db.flush()
        db.add(Allocation(
            claim_id=claim.id, contract_id=source, contract_no="HX-HT002",
            source_batch_id=db.scalar(select(IngestionBatch.id).where(
                IngestionBatch.workspace_id == case.workspace, IngestionBatch.target_table == "raw_contracts",
            )),
            source_record_no="HX-HT002", amount_cents=1000,
        ))


@pytest.mark.slow
def test_hidden_bank_receipt_invalidates_cash_card_and_history(case: Case):
    case.drain()
    (cash,) = proposals(case, "receivable", case.finance)["items"]
    with case.sessions() as db:
        history = db.scalar(select(HistoryEntry.id).where(HistoryEntry.proposal_id == cash["proposal_id"]))
    endpoint = f"{API}/harness/proposals/{cash['proposal_id']}"
    allowed = case.client.get(f"{endpoint}/history/{history}", headers=case.finance)
    assert_status(allowed, 200)
    assert allowed.json()["after"]["影响范围"]["未收金额（元）"] == "180000.01"
    record_private_claim(case, cash["object_id"])
    for _ in range(2):
        assert_status(case.client.get(endpoint, headers=case.finance), 404)
        entry = case.client.get(f"{endpoint}/history/{history}", headers=case.finance)
        assert_status(entry, 200)
        assert {"事实", "影响范围"}.isdisjoint(entry.json()["after"])
        assert proposals(case, "receivable", case.finance)["items"] == []
        case.drain()


@pytest.mark.slow
def test_settled_receivable_remains_in_authorised_history(case: Case):
    case.drain()
    (cash,) = proposals(case, "receivable", case.finance)["items"]
    assert_status(decide(case, cash, case.finance, "approve"), 200)
    with case.sessions.begin() as db:
        history = db.scalar(select(HistoryEntry.id).where(
            HistoryEntry.proposal_id == cash["proposal_id"], HistoryEntry.action == "approve",
        ))
        batch = IngestionBatch(
            workspace_id=case.workspace, source_system="华兴到账确认", target_table="raw_payments",
            row_count=1, status="completed", sheet_name="hx_payments",
        )
        db.add(batch)
        db.flush()
        now = case.queue.clock()
        RawWorkspace(db.connection(), case.workspace).land(
            batch.target_table, ("payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount"),
            batch.id, batch.source_system, now,
            [(("HX-R2-SETTLED", "HX-INV02", "HX-HT002", now.date().isoformat(), "180000.01"), "HX-R2-SETTLED")],
        )
    case.drain()
    assert proposals(case, "receivable", case.finance)["items"] == []
    response = case.client.get(f"{API}/harness/proposals/{cash['proposal_id']}/history/{history}", headers=case.finance)
    assert_status(response, 200)
    assert response.json()["status"] == "approved"
    assert response.json()["after"]["影响范围"]["未收金额（元）"] == "180000.01"


@pytest.mark.slow
def test_followup_without_current_recipient_is_visible_and_reassignable(case: Case):
    case.drain()
    (cash,) = proposals(case, "receivable", case.finance)["items"]
    assert_status(decide(case, cash, case.finance, "approve"), 200)
    with case.sessions.begin() as db:
        roles = select(Role.id).where(Role.workspace_id == case.workspace)
        db.execute(delete(RolePermission).where(
            RolePermission.role_id.in_(roles), RolePermission.permission_code == "analytics:overview:read",
        ))
    case.drain()
    query = {"kind": "followup"}
    inbox = f"{API}/harness/inbox"
    response = case.client.get(inbox, headers=case.finance, params=query)
    assert_status(response, 200)
    (unassigned,) = response.json()["items"]
    assert unassigned["status"] == "unassigned"
    assert "receivable_id=" in unassigned["url"]
    reassignment = f"{API}/harness/followups/{unassigned['id']}/reassign"
    assert_status(case.client.post(reassignment, headers=case.finance), 409)
    with case.sessions.begin() as db:
        sales_role = db.scalar(select(Role.id).where(Role.workspace_id == case.workspace, Role.code == "sales-clerk"))
        db.add(RolePermission(role_id=sales_role, permission_code="analytics:overview:read"))
    assert_status(case.client.post(reassignment, headers=case.finance), 204)
    receipt = case.client.get(inbox, headers=case.sales, params=query)
    assert_status(receipt, 200)
    assert [item["id"] for item in receipt.json()["items"]] == [unassigned["id"]]


@pytest.mark.slow
def test_followup_reopens_authorised_receivable_outside_overview_warning_window(case: Case, monkeypatch):
    case.drain()
    rules = case.app.state.rule_assets
    default = rules.evaluate
    number = "HX-COLLECTION-20D"
    monkeypatch.setattr(rules, "evaluate", lambda db, inputs, *, now: (
        RuleResult("factory", True, "high", 3, 1) if inputs.risk == "receivable"
        and inputs.metrics["days_overdue"] == Decimal(-20) else default(db, inputs, now=now)
    ))
    sales = case.client.get(f"{API}/auth/me", headers=case.sales).json()
    now = case.queue.clock()
    day = now.astimezone(BUSINESS_TZ).date()
    due = (day + timedelta(days=20)).isoformat()
    earlier = (day - timedelta(days=10)).isoformat()
    contract_columns = (
        "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
        "contract_quantity", "payment_node", "payment_trigger_date", "payment_due_date",
        "receivable_amount", "owner_user_id", "department_id",
    )
    contract_values = (
        number, "HX-C02", "direct", earlier, "198500.77", "90", "验收后30天", earlier, due,
        "198500.77", str(sales["user_id"]), str(sales["dept_id"]),
    )
    with case.sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.workspace)
        for sheet, columns, values in (
            ("contracts", contract_columns, contract_values),
            ("payments", ("payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount"),
             ("HX-PAY-COLLECTION-20D", "", number, earlier, "0")),
        ):
            table = f"raw_{sheet}"
            batch = IngestionBatch(workspace_id=case.workspace, source_system="华兴真实口径回归",
                                   target_table=table, row_count=1, status="completed", sheet_name=f"hx_{sheet}")
            db.add(batch)
            db.flush()
            raw.land(table, columns, batch.id, batch.source_system, now, [(values, str(values[0]))])
    case.drain()
    (card,) = proposals(case, "receivable", case.finance, q=number)["items"]
    assert_status(decide(case, card, case.finance, "approve"), 200)
    case.drain()
    followup = case.client.get(f"{API}/harness/inbox", headers=case.sales, params={"kind": "followup", "q": number})
    assert_status(followup, 200)
    (task,) = followup.json()["items"]
    query = parse_qs(urlsplit(task["url"]).query)
    assert query == {"workspace": [str(case.workspace)], "receivable_id": [card["object_id"]]}

    endpoint = f"{API}/analysis/overview"
    plain = case.client.get(endpoint, headers=case.sales)
    assert_status(plain, 200)
    assert plain.json()["warning_days"] == 7
    assert all(row["id"] != card["object_id"] for field in ("receivables", "monitored_receivables")
               for row in plain.json()[field])
    response = case.client.get(endpoint, headers=case.sales, params={"receivable_id": card["object_id"]})
    assert_status(response, 200)
    body = response.json()
    selected = body.pop("target_receivable")
    assert selected["id"] == card["object_id"] and selected["due_date"] == due
    assert selected["outstanding_amount"] == "198500.77" and selected["status"] is None
    assert body == plain.json()

    for viewer, key in (
        (case.finance_clerk, card["object_id"]),
        (case.sales, card["object_id"] + "-过期"),
    ):
        hidden = case.client.get(endpoint, headers=viewer, params={"receivable_id": key})
        assert_status(hidden, 200)
        assert hidden.json().get("target_receivable") is None
        assert "198500.77" not in hidden.text
    foreign = {**case.sales, "X-Workspace-Id": str(case.workspace + 1000)}
    assert_status(case.client.get(endpoint, headers=foreign, params={"receivable_id": card["object_id"]}), 403, 404)

    with case.sessions.begin() as db:
        batch = IngestionBatch(
            workspace_id=case.workspace, source_system="华兴同号对照", target_table="raw_contracts",
            row_count=1, status="completed", sheet_name="hx_contracts",
        )
        db.add(batch)
        db.flush()
        second_due = (day + timedelta(days=22)).isoformat()
        duplicate = (*contract_values[:8], second_due, *contract_values[9:])
        RawWorkspace(db.connection(), case.workspace).land(
            batch.target_table, contract_columns, batch.id, batch.source_system, now,
            [(duplicate, "HX-COLLECTION-20D-B")],
        )
    overview = case.client.get(endpoint, headers=case.sales)
    assert_status(overview, 200)
    same_number = {row["id"]: row["due_date"] for row in overview.json()["receivables"] if row["contract_no"] == number}
    assert set(same_number.values()) == {due, second_due}
    for identifier, own_due in same_number.items():
        comparison = case.client.get(endpoint, headers=case.sales, params={"receivable_id": identifier})
        assert_status(comparison, 200)
        own = comparison.json()["target_receivable"]
        assert own["id"] == identifier and own["due_date"] == own_due
        assert own["paid_amount"] is None and own["outstanding_amount"] is None

    with case.sessions.begin() as db:
        sales_role = db.scalar(select(Role.id).where(Role.workspace_id == case.workspace, Role.code == "sales-clerk"))
        db.execute(delete(RolePermission).where(
            RolePermission.role_id == sales_role, RolePermission.permission_code == "analytics:overview:read",
        ))
    assert_status(case.client.get(endpoint, headers=case.sales, params={"receivable_id": card["object_id"]}), 403)


@pytest.mark.slow
def test_legacy_ruling_pending_link_cannot_create_a_second_version(case: Case):
    with case.sessions.begin() as db:
        original = db.scalars(select(RulingCard).where(RulingCard.workspace_id == case.workspace)).one()
        pending = RulingCard(
            workspace_id=original.workspace_id, owner_user_id=original.owner_user_id, owner_name=original.owner_name,
            mapping_version_id=original.mapping_version_id, batch_id=original.batch_id,
            name="华兴待办的首次口径确认", request_fingerprint="pending-inbox-regression",
            provenance=original.provenance, comparison=original.comparison,
        )
        db.add(pending)
        db.flush()
        key = pending.id
        audit(db, pending.owner_user_id, case.workspace, "ontology.ruling.create", key)
    inbox = f"{API}/harness/inbox?kind=ruling"
    pending_url = f"/data/metrics?workspace={case.workspace}&ruling={key}"
    for actor, visible in ((case.chair, True), (case.sales_director, False)):
        rows = case.client.get(inbox, headers=actor)
        assert_status(rows, 200)
        assert any(row["url"] == pending_url for row in rows.json()["items"]) == visible
    target = f"{API}/ontology/rulings/{key}/versions"
    for auth in (case.chair, case.other_chair):
        current = case.client.get(target, headers=auth)
        assert_status(current, 200)
        assert current.json() == []
    day = case.queue.clock().astimezone(BUSINESS_TZ).date()
    first = {"method": "signed_quantity", "effective_on": day.isoformat(), "first_confirmation_only": True}
    assert_status(case.client.post(target, headers=case.chair, json=first), 201)
    rows = case.client.get(inbox, headers=case.chair)
    assert_status(rows, 200)
    assert all(row["url"] != pending_url for row in rows.json()["items"])
    stale = {**first, "effective_on": (day + timedelta(days=1)).isoformat()}
    assert_status(case.client.post(target, headers=case.other_chair, json=stale), 409)
    assert_status(case.client.post(target, headers=case.other_chair, json=stale), 409)
    stale.pop("first_confirmation_only")
    assert_status(case.client.post(target, headers=case.other_chair, json=stale), 201)
    with case.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.workspace_id == case.workspace, AuditLog.resource_id == key,
            AuditLog.action == "ontology.ruling.confirm.denied",
        )) == 2


@pytest.mark.slow
def test_workspace_scan_continues_via_existing_queue(case: Case, monkeypatch):
    card = prepare_commitment(case)
    with case.sessions() as db:
        size = db.scalar(select(func.count()).select_from(Commitment).where(Commitment.workspace_id == case.workspace))
    assert size is not None and size > 1
    monkeypatch.setattr(worker, "COMMITMENT_PAGE_SIZE", 1)
    assert_status(case.client.post(f"{API}/harness/scan", headers=case.chair), 202)
    case.drain()
    with case.sessions() as db:
        pages = db.scalars(select(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.event_type == "source.commitment_page",
        )).all()
        assert len(pages) == size - 1
        assert all(page.completed_at is not None and page.task_id is not None for page in pages)
        cursors: set[int] = set()
        for page in pages:
            cursor = page.payload["cursor"]
            assert isinstance(cursor, int)
            cursors.add(cursor)
        assert len(cursors) == size - 1
    assert proposals(case, "commitment", case.chair)["items"][0]["proposal_id"] == card["proposal_id"]


@pytest.mark.slow
def test_approval_samples_clock_after_publication_lock(case: Case, monkeypatch):
    from app.modules.harness import service

    card = prepare_commitment(case)
    rules = case.app.state.rule_assets
    original = rules.evaluate
    moment = case.queue.clock() + timedelta(minutes=1)

    def expiring_rule(db, facts, *, now):
        if now >= moment:
            return RuleResult("none", False, "normal")
        return original(db, facts, now=now)

    lock = service.lock_publication

    def acquired(db, workspace, *, write=False):
        publication = lock(db, workspace, write=write)
        case.advance(timedelta(minutes=2))
        return publication

    monkeypatch.setattr(service, "lock_publication", acquired)
    monkeypatch.setattr(rules, "evaluate", expiring_rule)
    assert_status(decide(case, card, case.chair, "approve"), 409)


@pytest.mark.slow
def test_configured_mock_mq_with_independent_worker(case: Case, monkeypatch, tmp_path: Path):
    if not case.native:
        pytest.skip("独立 Worker 路由需父会话生产装配")
    # 先消费沙箱在业务日中午创建的模拟事件。跨进程领取和租约均使用系统时钟。
    case.drain()
    monkeypatch.setattr(case.app.state, "harness_clock", utc_now)
    assert_status(case.client.post(f"{API}/harness/scan", headers=case.chair), 202)
    monkeypatch.setenv("HARNESS_EVENT_TRANSPORT", "mock")
    monkeypatch.setenv("HARNESS_MOCK_MQ_DIR", str(tmp_path / "broker"))
    claim = Queue(case.sessions, lease_seconds=45).claim(kinds=(KIND,))
    assert claim is not None
    result = run(
        [executable, "-B", "-m", "app.worker", "--task", str(claim.id), "--token", claim.token],
        cwd=Path(__file__).resolve().parents[1], timeout=40, capture_output=True, check=False,
        env={key: value for key, value in environ.items() if not key.upper().startswith("ORCA_")},
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    with case.sessions() as db:
        task = db.get_one(Task, claim.id)
        assert task.state == "SUCCEEDED", task.error
        event = db.get_one(Outbox, claim.payload["outbox_id"])
        assert event.event_type == "source.manual"
        assert event.completed_at is not None and event.payload["broker_sent"] is True
        (message,) = (tmp_path / "broker" / str(case.workspace)).glob("*.json")
        body = loads(message.read_text(encoding="utf-8"))
        assert body["event_id"] == event.event_id and body["workspace_id"] == case.workspace


@pytest.mark.slow
def test_worker_retries_after_mock_broker_persisted_event(case: Case, tmp_path: Path, monkeypatch):
    from app.modules.harness.transports import MockTransport, configured_transport

    monkeypatch.setenv("HARNESS_EVENT_TRANSPORT", "mock")
    monkeypatch.setenv("HARNESS_MOCK_MQ_DIR", str(tmp_path / "broker"))
    transport = configured_transport()
    assert isinstance(transport, MockTransport)
    app = case.app
    app.state.harness_transport = transport
    initial = transport.publish
    first = True

    def disconnect(**envelope):
        nonlocal first
        initial(**envelope)
        if first:
            first = False
            raise ConnectionError("模拟代理已收件，确认前连接中断")

    monkeypatch.setattr(transport, "publish", disconnect)
    claim = case.queue.claim(kinds=(KIND,))
    assert claim is not None
    with pytest.raises(ConnectionError):
        worker.execute(app, case.queue, claim)
    assert case.queue.fail(claim, "模拟代理确认中断", retryable=True)
    case.advance(timedelta(seconds=1))
    case.drain()
    messages = [loads(item.read_text(encoding="utf-8")) for item in (
        tmp_path / "broker" / str(case.workspace)
    ).glob("*.json")]
    with case.sessions() as db:
        source = db.get_one(Outbox, claim.payload["outbox_id"])
        assert source.completed_at is not None and source.payload["broker_sent"] is True
        assert sum(message["event_id"] == source.event_id for message in messages) == 1
    assert len(proposals(case, "commitment", case.chair)["items"]) == 1
    assert len(proposals(case, "receivable", case.finance)["items"]) == 1


def wait_for_proposal_lock(case: Case, holder: int, relation: str = "harness_proposal") -> None:
    expires = monotonic() + 4
    while monotonic() < expires:
        with case.sessions() as witness:
            if witness.scalar(text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_stat_activity
                    WHERE datname = current_database() AND query LIKE :relation
                    AND :holder = ANY(pg_blocking_pids(pid))
                )
            """), {"holder": holder, "relation": f"%{relation}%"}):
                return
        sleep(0.02)
    pytest.fail("未观测到 PostgreSQL 真正等待同一卡行锁")


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("amend_source", [False, True])
def test_postgres_proposal_wait_reloads_source_or_conflicts(case: Case, amend_source: bool):
    if case.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("使用项目 PostgreSQL 插件提供独占服务")
    card = prepare_commitment(case)
    with ThreadPoolExecutor(max_workers=2) as requests:
        with case.sessions.begin() as holder:
            locked = holder.scalar(select(Proposal).where(
                Proposal.workspace_id == case.workspace, Proposal.id == card["proposal_id"],
            ).with_for_update())
            assert locked is not None
            pid = holder.scalar(text("SELECT pg_backend_pid()"))
            second = requests.submit(decide, case, card, case.other_chair, "approve")
            wait_for_proposal_lock(case, pid)
            if amend_source:
                assert_status(case.client.patch(
                    f"{API}/otc/commitments/{card['object_id']}", headers=case.sales, json={"priority": False},
                ), 200)
            else:
                # 首事务持有同一张卡的行锁，使用实际处置端口完成首个提交。
                from app.core.policy import background_web_context
                from app.decision_ports import DecisionCommand

                service = case.app.state.harness
                current = background_web_context(holder, case.workspace, card["assignee_id"])
                service.decide(holder, current, card["proposal_id"], DecisionCommand(
                    action="approve", version=card["version"], fact_version=card["fact_version"],
                ), channel="web")
        assert_status(second.result(timeout=5), 409)
    with case.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.proposal_id == card["proposal_id"],
            Outbox.event_type == "proposal.approved",
        )) == (0 if amend_source else 1)


@pytest.mark.slow
@pytest.mark.system_postgres
def test_postgres_publication_wait_observes_new_rule_time(case: Case, monkeypatch):
    if case.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("使用项目 PostgreSQL 插件提供独占服务")
    card = prepare_commitment(case)
    rules = case.app.state.rule_assets
    prior = rules.evaluate
    changed = case.queue.clock() + timedelta(minutes=1)
    monkeypatch.setattr(rules, "evaluate", lambda db, facts, *, now:
                        RuleResult("none", False, "normal") if now >= changed else prior(db, facts, now=now))
    with ThreadPoolExecutor(max_workers=2) as requests:
        with case.sessions.begin() as holder:
            assert holder.get(Publication, case.workspace, with_for_update=True) is not None
            pid = holder.scalar(text("SELECT pg_backend_pid()"))
            pending = requests.submit(decide, case, card, case.other_chair, "approve")
            wait_for_proposal_lock(case, pid, "harness_publication")
            case.advance(timedelta(minutes=2))
            holder.info.setdefault("harness_rule_changes", set()).add((case.workspace, "commitment"))
        assert_status(pending.result(timeout=5), 409)


def seed_performance_originals(case: Case, card: dict, *, seed_proposals: bool = True) -> None:
    sales = case.client.get(f"{API}/auth/me", headers=case.sales).json()
    assert sales["dept_id"] is not None
    size = 100_000
    prefix = "SO-PERF-"
    with case.sessions.begin() as db:
        original = db.get_one(Commitment, int(card["object_id"]))
        prior_batch = db.get_one(IngestionBatch, original.order_batch_id)
        batch = IngestionBatch(
            workspace_id=case.workspace, source_system=prior_batch.source_system, target_table=prior_batch.target_table,
            sheet_name=prior_batch.sheet_name, status="completed", row_count=size,
        )
        db.add(batch)
        db.flush()
        raw = RawWorkspace(db.connection(), case.workspace)
        reference = {
            "contract_no": original.contract_no, "customer_no": "HX-C02", "product_code": "HX-P01",
            "order_quantity": "90", "order_amount": "180000.01",
            "promised_date": original.customer_promised_receipt_date.isoformat(),
            "owner_user_id": str(sales["user_id"]), "department_id": str(sales["dept_id"]),
        }
        columns = tuple(raw.columns(batch.target_table))
        raw.land(
            batch.target_table, columns, batch.id, batch.source_system, case.queue.clock(),
            ((tuple(key if column == "sales_order_no" else reference.get(column) for column in columns), key)
             for key in (f"{prefix}{index}" for index in range(1, size + 1))),
        )
        db.execute(text("""
            INSERT INTO otc_commitment (
                workspace_id, contract_id, contract_no, source_batch_id, source_record_no, sales_order_no,
                order_batch_id, order_source_record_no, order_source_position, signing_customer_name, payer_name,
                payer_relationship, customer_promised_receipt_date, priority, status, created_at
            )
            SELECT workspace_id, contract_id, contract_no, source_batch_id, source_record_no, :pref || i,
                   :batch, :pref || i, i, signing_customer_name, payer_name,
                   payer_relationship,
                   CASE WHEN :seed_proposals OR i >= :size - 1
                       THEN customer_promised_receipt_date ELSE customer_promised_receipt_date + 30 END,
                   (:seed_proposals OR i <> :size - 1), status, created_at
            FROM otc_commitment, generate_series(1, :size) AS seed(i)
            WHERE otc_commitment.id = :original
        """), {"pref": prefix, "batch": batch.id, "size": size, "original": original.id,
               "seed_proposals": seed_proposals})

    with case.sessions.begin() as db:
        db.execute(text("""
            INSERT INTO otc_commitment_segment (
                commitment_id, segment_no, planned_quantity, shipped_quantity, signed_quantity
            )
            SELECT id, '01', 90, 90, 0 FROM otc_commitment
            WHERE workspace_id = :workspace AND sales_order_no LIKE 'SO-PERF-%'
        """), {"workspace": case.workspace})
        assert db.scalar(select(func.count(func.distinct(Commitment.sales_order_no))).where(
            Commitment.workspace_id == case.workspace, Commitment.sales_order_no.like("SO-PERF-%"),
        )) == size
        if not seed_proposals:
            return
        source = db.get_one(Proposal, card["proposal_id"])
        source.source_epoch = db.get_one(Publication, case.workspace).delivery_epoch
        db.flush()
        db.execute(text("""
            INSERT INTO harness_proposal (
                workspace_id, risk, object_id, source_label, assignee_id, escalation_id,
                source_epoch, source_scope, source_needs_claim, version, fact_version, rule,
                status, level, facts, impact, options, created_at, updated_at, reminder_cycle
            )
            SELECT p.workspace_id, p.risk, cast(c.id as text), c.sales_order_no, p.assignee_id, p.escalation_id,
                p.source_epoch, p.source_scope, p.source_needs_claim, p.version, p.fact_version, p.rule,
                CASE WHEN c.order_source_position % 2 = 0 THEN 'pending' ELSE 'approved' END,
                p.level, (p.facts::jsonb || jsonb_build_object(
                  'summary', '订单 ' || c.sales_order_no || ' 承诺收货未完成',
                  '订单号', c.sales_order_no, '来源单据', c.order_source_record_no, '来源批次', c.order_batch_id,
                  '原单', '/analysis/commitments?workspace=' || p.workspace_id || '&commitment=' || c.id))::json,
                p.impact, p.options, p.created_at - make_interval(secs => c.order_source_position::int),
                p.updated_at - make_interval(secs => c.order_source_position::int), 1
            FROM harness_proposal p JOIN otc_commitment c ON c.workspace_id = p.workspace_id
            WHERE p.id = :proposal AND c.sales_order_no LIKE 'SO-PERF-%'
        """), {"proposal": card["proposal_id"]})
        db.execute(text("ANALYZE harness_proposal"))
        distinct = db.scalar(select(func.count(func.distinct(Proposal.object_id))).where(
            Proposal.workspace_id == case.workspace, Proposal.risk == "commitment",
        ))
        assert distinct == size + 1


def explain_for_statement(bind, label: str, statement: str, parameters) -> None:
    with bind.connect() as db:
        plan = "\n".join(db.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS) " + statement, parameters).scalars())
    plan = sub(r"(?i)\b[0-9a-f]{64}\b", "[已隐去授权指纹]", plan)
    plan = sub(r"\{\d+(?:,\d+){20,}\}", "{批量承诺键}", plan)
    print(f"PG {label} 查询计划\n" + plan)


@pytest.mark.slow
@pytest.mark.system_postgres
def test_postgres_history_100000_distinct_orders(case: Case):
    bind = case.sessions.kw["bind"]
    if bind.dialect.name != "postgresql":
        pytest.skip("使用项目 PostgreSQL 插件提供独占服务")
    seed_performance_originals(case, prepare_commitment(case))
    with case.sessions.begin() as db:
        db.execute(text("""
            INSERT INTO harness_decision (proposal_id, actor_id, at, status, action, after)
            SELECT id, assignee_id, updated_at, status, 'created', '{}'::json
            FROM harness_proposal WHERE workspace_id=:workspace AND source_label LIKE 'SO-PERF-%'
        """), {"workspace": case.workspace})
        db.execute(text("ANALYZE harness_decision"))

    calls = 0
    queries = {}

    def trace(_conn, _cursor, sql, params, _context, _many):
        nonlocal calls
        calls += 1
        if "harness_proposal" in sql:
            label = "计数分页" if "_page_total" in sql else "原单范围"
            queries[label] = (sql, params)

    # 批次刚入库，原单统计信息尚未刷新时也要能查看无关键词首屏和下一页。
    first: set[int] = set()
    for offset, keyword in ((0, None), (20, None), (0, "SO-PERF-2"), (0, "SO-PERF-"), (2000, "SO-PERF-")):
        if offset == 2000:
            # 来源换版但原单仍有效。即使旧证明不能复用，授权计数和深页也要准确。
            with case.sessions.begin() as db:
                db.get_one(Publication, case.workspace).delivery_epoch += 1
        calls = 0
        queries.clear()
        event.listen(bind, "before_cursor_execute", trace)
        try:
            start = monotonic()
            response = case.client.get(f"{API}/workspaces/{case.workspace}/history", headers=case.chair, params={
                "category": "business", "kind": "harness_proposal", "offset": offset,
                **({"q": keyword} if keyword else {}),
            })
            elapsed = monotonic() - start
        finally:
            event.remove(bind, "before_cursor_execute", trace)
        print(f"历史 offset={offset} q={keyword} HTTP={elapsed:.3f}s SQL={calls}")
        with bind.connect() as connection:
            for label, (sql, params) in queries.items():
                plan = connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params).scalar_one()[0]
                print(f"{label} execution={plan['Execution Time']}ms")
                nodes = [plan["Plan"]]
                while nodes:
                    node = nodes.pop()
                    if node["Actual Rows"] * node["Actual Loops"] >= 1000 or node["Actual Total Time"] >= 5:
                        print(node["Node Type"], node.get("Relation Name", ""), node["Plan Rows"],
                              node["Actual Rows"], node["Actual Loops"], node["Shared Hit Blocks"],
                              node["Actual Total Time"])
                    nodes.extend(node.get("Plans", ()))
        assert_status(response, 200)
        page = response.json()
        assert len(page["items"]) == 20
        if keyword is None:
            assert page["total"] >= 100_000
            if offset == 0:
                first = {item["id"] for item in page["items"]}
            else:
                assert first.isdisjoint(item["id"] for item in page["items"])
        elif keyword == "SO-PERF-2":
            assert page["total"] == 11_111
            assert all(item["title"].startswith(keyword) for item in page["items"])
        else:
            assert page["total"] == 100_000
            assert page["items"][0]["title"] == f"SO-PERF-{offset + 1}"
        assert elapsed <= 2.0, "仅提案历史 HTTP 段已超单笔上限"


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("risk", ["commitment", "receivable"])
def test_exception_rechecks_only_its_original(case: Case, risk: str):
    rule_assembly.install(case.app)
    case.drain()
    actor = case.chair if risk == "commitment" else case.finance
    (card,) = proposals(case, risk, actor)["items"]
    bind = case.sessions.kw["bind"]
    large = risk == "commitment" and bind.dialect.name == "postgresql"
    other = None
    if large:
        # 历史基线单独落库，避免把造数批次的全量发布混入待观测的两个正式业务事务。
        seed_performance_originals(replace(case, sessions=sessionmaker(bind=bind)), card)
        with case.sessions() as db:
            other = db.scalar(select(Commitment.id).where(
                Commitment.workspace_id == case.workspace, Commitment.sales_order_no == "SO-PERF-100000",
            ))
        assert other is not None
        assert_status(case.client.patch(
            f"{API}/otc/commitments/{other}", headers=case.sales, json={"priority": False},
        ), 200)
        case.drain()

    changes = select(Outbox).where(
        Outbox.workspace_id == case.workspace, Outbox.event_type.like("source.%"), Outbox.completed_at.is_(None),
    ).order_by(Outbox.id)

    def pending_sources() -> list[dict]:
        with case.sessions() as db:
            return [row.payload for row in db.scalars(changes)]

    assert pending_sources() == []
    expiry = case.queue.clock().astimezone(BUSINESS_TZ).date() + timedelta(days=7)
    assert_status(decide(case, card, actor, "exception", expires_on=expiry.isoformat()), 200)
    expected = {"risk": risk, "keys": [card["object_id"]]}
    assert pending_sources() == [expected]
    notice_count = len(case.notices)
    started = monotonic()
    if other is not None:
        assert_status(case.client.patch(
            f"{API}/otc/commitments/{other}", headers=case.sales, json={"priority": True},
        ), 200)
        assert pending_sources() == [expected, {"risk": risk, "keys": [str(other)]}]
    case.drain()
    if other is not None:
        (reopened,) = proposals(case, risk, case.chair, q="SO-PERF-100000")["items"]
        delay = monotonic() - started
        assert reopened["object_id"] == str(other)
        assert any(n.proposal_id == reopened["proposal_id"] for n in case.notices[notice_count:])
        print(f"PG 十万订单本单特批紧跟另一原单 PATCH 发起至入箱 {delay:.3f}s")
        assert delay <= 5
    with case.sessions() as db:
        assert db.scalar(select(Proposal.id).where(Proposal.prior_proposal_id == card["proposal_id"])) is None
    ledger = f"{API}/knowledge/rule-assets/exceptions"
    (entry,) = case.client.get(ledger, headers=case.chair).json()["items"]
    assert_status(case.client.post(f"{ledger}/{entry['id']}/revoke", headers=case.chair, json={}), 200)
    assert pending_sources() == [expected]
    case.drain()
    with case.sessions() as db:
        prior = db.get_one(Proposal, card["proposal_id"])
        assert prior.status == "excepted"
        successor = db.scalars(select(Proposal).where(Proposal.prior_proposal_id == prior.id)).one()
        assert successor.object_id == prior.object_id and successor.status == "pending"
        assert db.scalar(select(Outbox.id).where(Outbox.event_type == "source.commitment_page")) is None


@pytest.mark.slow
@pytest.mark.system_postgres
def test_postgres_commitment_workspace_rescan_and_single_source_intake(case: Case):
    bind = case.sessions.kw["bind"]
    if bind.dialect.name != "postgresql":
        pytest.skip("使用项目 PostgreSQL 插件提供独占服务")
    card = prepare_commitment(case)
    seed_performance_originals(case, card, seed_proposals=False)
    statements = {}

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if "otc_commitment_segment" in statement and " = ANY " in statement:
            statements.setdefault("分段原单键", (statement, parameters))
        if "FROM otc_commitment " in statement and "ORDER BY otc_commitment.id" in statement and "LIMIT" in statement:
            statements.setdefault("原单游标", (statement, parameters))

    event.listen(bind, "before_cursor_execute", capture)
    try:
        started = monotonic()
        case.drain()
        tail = proposals(case, "commitment", case.chair, q="SO-PERF-100000")
        workspace_duration = monotonic() - started
    finally:
        event.remove(bind, "before_cursor_execute", capture)
    assert tail["total"] == 1
    assert tail["items"][0]["facts"]["订单号"] == "SO-PERF-100000"
    with case.sessions() as db:
        sequels = db.scalars(select(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.event_type == "source.commitment_page",
        )).all()
        assert len(sequels) >= (100_000 - 1) // worker.COMMITMENT_PAGE_SIZE
        assert all(event.completed_at is not None for event in sequels)
        original = db.scalar(select(Commitment.id).where(
            Commitment.workspace_id == case.workspace, Commitment.sales_order_no == "SO-PERF-99999",
        ))
        latest_event = db.scalar(select(func.max(Outbox.id)).where(Outbox.workspace_id == case.workspace))
    assert original is not None and latest_event is not None
    print(f"PG 全量重扫 100000 个不同源订单，续投 {len(sequels)} 页，到尾单入箱 {workspace_duration:.3f}s")
    assert statements.keys() == {"分段原单键", "原单游标"}
    for label, (statement, parameters) in statements.items():
        explain_for_statement(bind, label, statement, parameters)

    changed = case.client.patch(f"{API}/otc/commitments/{original}", headers=case.sales, json={"priority": True})
    started = monotonic()
    assert_status(changed, 200)
    case.drain()
    point = proposals(case, "commitment", case.chair, q="SO-PERF-99999")
    delay = monotonic() - started
    assert point["total"] == 1 and point["items"][0]["object_id"] == str(original)
    with case.sessions() as db:
        (source_event,) = db.scalars(select(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.id > latest_event, Outbox.event_type.like("source.%"),
        )).all()
        assert source_event.event_type == "source.changed" and source_event.payload["keys"] == [str(original)]
    print(f"PG 单张订单源提交回执至对应提案入箱，仅一条源事件 {delay:.3f}s")
    assert delay <= 5.0


@pytest.mark.slow
@pytest.mark.system_postgres
def test_postgres_inbox_100000_rows_timing(case: Case):
    if case.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("使用项目 PostgreSQL 插件提供独占服务")
    card = prepare_commitment(case)
    seed_performance_originals(case, card)
    example = proposals(case, "commitment", case.chair, q="SO-PERF-100000")["items"][0]
    assert "SO-PERF-100000" in example["facts"]["summary"]
    response = case.client.get(f"{API}/otc/commitments/{example['object_id']}", headers=case.sales)
    assert_status(response, 200)
    assert response.json()["sales_order_no"] == "SO-PERF-100000"

    bind = case.sessions.kw["bind"]
    statements = []

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if "harness_proposal" in statement and "_page_total" in statement:
            statements.append((statement, parameters))

    over_budget = []
    for label, filters, total in (
        ("筛选", {"q": "SO-PERF", "status": "approved", "offset": 0}, 50_000),
        ("翻页", {"offset": 2000}, 50_001),
    ):
        statements.clear()
        event.listen(bind, "before_cursor_execute", capture)
        try:
            assert proposals(case, "commitment", case.chair, **filters)["total"] == total
        finally:
            event.remove(bind, "before_cursor_execute", capture)
        samples = []
        # 采集 SQL 的请求就是第一笔预热。查询计划在计时组之后执行。
        for iteration in range(104):
            started = monotonic()
            payload = proposals(case, "commitment", case.chair, **filters)
            duration = monotonic() - started
            assert payload["total"] == total and len(payload["items"]) == 20
            if iteration >= 4:
                samples.append(duration)
        scores = sorted(samples)
        p95, p99, maximum = scores[ceil(len(scores) * 0.95) - 1], scores[ceil(len(scores) * 0.99) - 1], scores[-1]
        print(
            f"PG HTTP {label} 样本={len(scores)} P95={p95:.3f}s P99={p99:.3f}s 最大={maximum:.3f}s",
        )
        (statement, parameters), = statements
        explain_for_statement(bind, f"{label}的授权与取页", statement, parameters)
        if p95 > 1.0 or p99 > 1.5 or maximum > 2.0:
            over_budget.append(label)
    assert not over_budget, f"仅 HTTP 段已超时：{', '.join(over_budget)}"
