"""双实例华兴公开入口及真实 PostgreSQL 批准取证。"""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from json import loads
from math import ceil
from pathlib import Path
from subprocess import run
from sys import executable
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.decision_ports import RiskFacts, RuleResult
from app.infra.worker_queue import Queue, Task
from app.main import create_app
from app.modules.harness import assembly, sandbox, worker
from app.modules.harness.events import KIND
from app.modules.harness.models import Outbox, Proposal
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.sandbox import service as huaxing
from app.modules.system.models import AuditLog
from tests.test_system_contract import API, admin_token, assert_status, headers, login


class Rules:
    """冻结的 S1 接口替身。只评估服务端读回的真实业务事实。"""

    def __init__(self):
        self.grants = []

    def pending(self, *_args, **_paging):
        return [], 0

    def evaluate(self, _db: Session, facts: RiskFacts, *, now: datetime) -> RuleResult:
        if any(item[:3] == (facts.workspace_id, facts.risk, facts.object_id)
               and item[5] >= now.astimezone(BUSINESS_TZ).date() for item in self.grants):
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
    drain: Callable[[], None]
    notices: list
    advance: Callable[[timedelta], None]
    native: bool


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
            access("销售总监"), access("财务总监"), drain, notices, advance, native,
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
    assert count == 2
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
        assert db.scalar(select(func.count()).select_from(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.event_type == "source.changed",
        )) >= 3

    case.drain()
    assert proposals(case, "commitment", case.chair)["items"] == []
    assert_status(case.client.patch(source, headers=case.sales, json={"priority": True}), 200)
    case.drain()
    (reopened,) = proposals(case, "commitment", case.chair)["items"]
    assert reopened["proposal_id"] == commitment["proposal_id"] and reopened["version"] > commitment["version"]
    assert sum(notice.kind == "created" for notice in case.notices) == count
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
    assert publication_count() == initial + 1


@pytest.mark.slow
def test_high_risk_clock_reminds_and_escalates_once(case: Case):
    prepare_commitment(case)
    case.advance(timedelta(hours=23, minutes=59))
    case.drain()
    assert [notice.kind for notice in case.notices] == ["created", "created"]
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
    rules = case.client.app.state.rule_assets
    assert rules.grants == [(
        case.workspace, "receivable", cash["object_id"], cash["proposal_id"], "客户书面承诺分期", expiry, True,
    )]


@pytest.mark.slow
def test_configured_mock_mq_with_independent_worker(case: Case, monkeypatch, tmp_path: Path):
    if not case.native:
        pytest.skip("独立 Worker 路由需父会话生产装配")
    monkeypatch.setenv("HARNESS_EVENT_TRANSPORT", "mock")
    monkeypatch.setenv("HARNESS_MOCK_MQ_DIR", str(tmp_path / "broker"))
    claim = Queue(case.sessions, lease_seconds=45).claim(kinds=(KIND,))
    assert claim is not None
    result = run(
        [executable, "-B", "-m", "app.worker", "--task", str(claim.id), "--token", claim.token],
        cwd=Path(__file__).resolve().parents[1], timeout=40, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    with case.sessions() as db:
        task = db.get_one(Task, claim.id)
        assert task.state == "SUCCEEDED", task.error
        event = db.get_one(Outbox, claim.payload["outbox_id"])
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
    app = case.client.app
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


def wait_for_proposal_lock(case: Case, holder: int) -> None:
    expires = monotonic() + 4
    while monotonic() < expires:
        with case.sessions() as witness:
            if witness.scalar(text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_stat_activity
                    WHERE datname = current_database() AND query LIKE '%harness_proposal%'
                    AND :holder = ANY(pg_blocking_pids(pid))
                )
            """), {"holder": holder}):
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

                service = case.client.app.state.harness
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
def test_postgres_inbox_100000_rows_timing(case: Case):
    if case.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("使用项目 PostgreSQL 插件提供独占服务")
    card = prepare_commitment(case)
    # 按华兴真实可见原单构造同范围的待办和历史，仅此负载组做 10 万行合成。
    with case.sessions.begin() as db:
        db.execute(text("""
            INSERT INTO harness_proposal (
                workspace_id, risk, object_id, source_label, assignee_id, escalation_id,
                version, fact_version, rule, status, level, facts, impact, options, created_at,
                updated_at, closed_at, remind_at, reminder_cycle
            )
            SELECT workspace_id, risk, object_id, source_label, assignee_id, escalation_id,
                version, fact_version, rule, CASE WHEN i % 2 = 0 THEN 'pending' ELSE 'approved' END,
                level, facts, impact, options, created_at - make_interval(secs => i),
                updated_at - make_interval(secs => i), NULL, NULL, 1
            FROM harness_proposal, generate_series(1, 100000) AS seed(i)
            WHERE harness_proposal.id = :proposal
        """), {"proposal": card["proposal_id"]})
        db.execute(text("ANALYZE harness_proposal"))

    for label, filters, total in (
        ("筛选", {"q": "SO-002", "status": "approved", "offset": 0}, 50_000),
        ("翻页", {"offset": 2000}, 50_001),
    ):
        samples = []
        for iteration in range(105):
            started = monotonic()
            payload = proposals(case, "commitment", case.chair, **filters)
            duration = monotonic() - started
            assert payload["total"] == total and len(payload["items"]) == 20
            if iteration >= 5:
                samples.append(duration)
        scores = sorted(samples)
        print(
            f"PG HTTP {label} 样本={len(scores)} P95={scores[ceil(len(scores) * 0.95) - 1]:.3f}s "
            f"P99={scores[ceil(len(scores) * 0.99) - 1]:.3f}s 最大={scores[-1]:.3f}s"
        )
