"""通过公开事件端口和共用队列核验事务、恢复及回放行为。"""

import gc
from datetime import UTC, datetime
from decimal import Decimal
from weakref import ref

from sqlalchemy import Table, create_engine, select
from sqlalchemy.orm import sessionmaker

from app.decision_ports import RiskFacts, RuleResult


def test_transaction_listeners_release_closed_application(open_client):
    with open_client() as client:
        application = ref(client.app)
        sessions = ref(client.app.state.session_factory)
    del client
    gc.collect()
    assert application() is None
    assert sessions() is None


def test_source_outbox_and_queue_share_commit(tmp_path):
    from app.infra.worker_queue import Lane, Queue, Task
    from app.modules.harness.events import PgEventBus
    from app.modules.harness.models import Outbox

    engine = create_engine(f"sqlite:///{tmp_path / 'harness.db'}")
    for model in (Lane, Task, Outbox):
        table = model.__table__
        assert isinstance(table, Table)
        table.create(engine)
    factory = sessionmaker(engine)
    clock = lambda: datetime(2026, 12, 29, tzinfo=UTC)
    bus = PgEventBus()
    with factory() as db:
        bus.emit(db, 1, "source.changed", "batch-1", {"risk": "receivable"}, now=clock())
        db.rollback()
    queue = Queue(factory, clock=clock)
    assert queue.claim(kinds=("harness_event",)) is None

    with factory.begin() as db:
        assert bus.emit(db, 1, "source.changed", "batch-1", {"risk": "receivable"}, now=clock())
        assert not bus.emit(db, 1, "source.changed", "batch-1", {"risk": "receivable"}, now=clock())
    claim = queue.claim(kinds=("harness_event",))
    assert claim is not None
    with factory() as db:
        assert db.scalar(select(Outbox.event_id)) == "batch-1"
    assert queue.succeed(claim)
    assert queue.claim(kinds=("harness_event",)) is None


def test_shadow_and_worker_share_fail_closed_risk_decision():
    from app.modules.harness.replay import assess

    matches = RuleResult("industry", True, "high", 1, 1)
    paid = RiskFacts(1, "receivable", "cash", "r1", {
        "amount_due": Decimal(0), "days_overdue": Decimal(5),
    })
    overdue = RiskFacts(1, "receivable", "cash", "r2", {
        "amount_due": Decimal(1200000), "days_overdue": Decimal(5),
    })
    signed_late = RiskFacts(1, "commitment", "9", "r1", {
        "priority": True, "days_late": Decimal(3), "promise_invalid": True,
    })
    nonpriority = RiskFacts(1, "commitment", "9", "r2", {
        "priority": False, "days_late": Decimal(3), "promise_invalid": True,
    })
    assert assess(paid, matches) is None
    assert assess(nonpriority, matches) is None
    assert assess(overdue, RuleResult("exception", False, "high")) is None
    assert assess(overdue, matches) == assess(signed_late, matches) == "approve"
