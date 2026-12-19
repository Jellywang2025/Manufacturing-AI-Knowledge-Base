import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, event, false, select, text, update
from sqlalchemy.engine import make_url

from app.core.config import DatabaseSettings
from app.infra.db import make_engine, make_session_factory, migrate
from app.infra.worker_queue import Lane, Queue, Task, enqueue
from app.modules.knowledge.ocr_process import peak_memory_bytes
from app.modules.knowledge.recognition import OcrChildError, run_ocr_child
from tests.raw_warehouse_support import backend_pid, isolated_raw_database, wait_for_blocked_session


def test_worker_claim_prefers_other_workspace_and_fences_expired_attempt(tmp_path: Path) -> None:
    engine = make_engine(
        DatabaseSettings(database_url=SecretStr(f"sqlite:///{(tmp_path / 'queue.db').as_posix()}"))
    )
    try:
        migrate(engine)
        factory = make_session_factory(engine)
        now = datetime.now(UTC)
        queue = Queue(factory, lease_seconds=10, clock=lambda: now)
        with factory.begin() as db:
            first = enqueue(db, 1, "recognize", {"document_id": 7}, now=now)
            second = enqueue(db, 1, "recognize", {"document_id": 8}, now=now)
            elsewhere = enqueue(db, 2, "datasource_sync", {"plan_id": 9}, now=now)
        claim = queue.claim()
        assert claim is not None and claim.id == first
        other = queue.claim()
        assert other is not None and other.id == elsewhere
        assert queue.claim() is None
        assert queue.succeed(other)

        now += timedelta(seconds=11)
        recovered = queue.claim()
        assert recovered is not None and recovered.id == first and recovered.attempt == 2
        assert not queue.succeed(claim)
        assert queue.succeed(recovered)
        following = queue.claim()
        assert following is not None and following.id == second
    finally:
        engine.dispose()


def test_native_ocr_process_failure_is_bounded_and_dead_letters_at_three(tmp_path: Path) -> None:
    engine = make_engine(
        DatabaseSettings(database_url=SecretStr(f"sqlite:///{(tmp_path / 'queue.db').as_posix()}"))
    )
    try:
        migrate(engine)
        factory = make_session_factory(engine)
        now = datetime.now(UTC)
        queue = Queue(factory, clock=lambda: now)
        with factory.begin() as db:
            poison = enqueue(db, 1, "recognize", {"document_id": 7}, now=now)
            other = enqueue(db, 2, "recognize", {"document_id": 9}, now=now)
        crash = (
            "import sys; sys.stderr.write('fixture-sensitive ' * 800 + 'MemoryError'); "
            "sys.exit(137)"
        )
        for attempt in (1, 2, 3):
            claim = queue.claim()
            assert claim is not None and claim.id == poison and claim.attempt == attempt
            with pytest.raises(OcrChildError) as failure:
                run_ocr_child(
                    [sys.executable, "-c", crash],
                    os.environ, tmp_path, 1,
                )
            message = failure.value.diagnostic
            assert "MemoryError" in message and "exit=137" in message
            assert len(message) < 256 and "fixture-sensitive" not in message
            assert queue.fail(claim, message, retryable=True)
            if attempt == 1:
                healthy = queue.claim()
                assert healthy is not None and healthy.id == other and queue.succeed(healthy)
            now += timedelta(seconds=2)
        assert queue.claim() is None
        with factory() as db:
            dead = db.get_one(Task, poison)
            assert dead.state == "DEAD_LETTER" and dead.error == message
        if os.name == "nt":
            assert peak_memory_bytes() is None
    finally:
        engine.dispose()


def test_idle_sqlite_worker_does_not_take_write_lock(tmp_path: Path) -> None:
    settings = DatabaseSettings(database_url=SecretStr(f"sqlite:///{(tmp_path / 'queue.db').as_posix()}"))
    engine = make_engine(settings)
    writer = make_engine(settings)
    try:
        migrate(engine)
        queue = Queue(make_session_factory(engine))
        with writer.begin() as connection:
            connection.execute(update(Lane).where(false()).values(last_claim=0))
            assert queue.claim() is None
    finally:
        writer.dispose()
        engine.dispose()


@pytest.mark.slow
def test_postgres_worker_replicas_each_claim_one_workspace() -> None:
    isolated = os.environ.get("MAKB_RAW_TEST_POSTGRES_URL")
    if not isolated:
        pytest.skip("需要独占 PostgreSQL 验收实例")
    url = make_url(isolated)
    control = create_engine(url, isolation_level="AUTOCOMMIT", hide_parameters=True)
    name = "makb_worker_test_" + uuid4().hex
    with control.connect() as connection:
        connection.exec_driver_sql(f"CREATE DATABASE {name}")
    engine = make_engine(
        DatabaseSettings(database_url=SecretStr(url.set(database=name).render_as_string(hide_password=False)))
    )
    try:
        migrate(engine)
        factory = make_session_factory(engine)
        queue = Queue(factory)
        with factory.begin() as db:
            first = enqueue(db, 1, "recognize", {"document_id": 7})
            second = enqueue(db, 1, "recognize", {"document_id": 8})
            elsewhere = enqueue(db, 2, "datasource_sync", {"datasource_id": 9})
        ready = Barrier(2, timeout=10)

        def grab():
            ready.wait()
            return Queue(factory).claim()

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(grab), pool.submit(grab)
            left, right = a.result(timeout=12), b.result(timeout=12)
        assert left is not None and right is not None
        claims = left, right
        assert {claim.id for claim in claims} == {first, elsewhere}
        assert queue.claim() is None
        for claim in claims:
            assert queue.succeed(claim)
        following = queue.claim()
        assert following is not None and following.id == second
        assert queue.succeed(following)

        clock = datetime.now(UTC)
        expiring = Queue(factory, lease_seconds=10, clock=lambda: clock)
        with factory.begin() as db:
            task_id = enqueue(db, 3, "recognize", {"document_id": 10}, now=clock)
        held = expiring.claim()
        assert held is not None and held.id == task_id
        with ThreadPoolExecutor(max_workers=1) as pool:
            with factory.begin() as holder:
                blocker = backend_pid(holder)
                holder.scalar(select(Task).where(Task.id == task_id).with_for_update())
                refresh = pool.submit(expiring.renew, held)
                assert refresh.result(timeout=4) is None
                late = pool.submit(expiring.succeed, held)
                wait_for_blocked_session(factory, blocker)
                clock += timedelta(seconds=11)
            assert late.result(timeout=5) is False
    finally:
        engine.dispose()
        with control.connect() as connection:
            connection.exec_driver_sql(f"DROP DATABASE {name}")
        control.dispose()


@pytest.mark.slow
@pytest.mark.parametrize("finished", [False, True], ids=["leased_lane", "empty_lane"])
def test_postgres_worker_claim_skips_stale_lane(finished: bool) -> None:
    isolated = os.environ.get("MAKB_RAW_TEST_POSTGRES_URL")
    if not isolated:
        pytest.skip("需要独占 PostgreSQL 验收实例")
    with isolated_raw_database(isolated) as url:
        settings = DatabaseSettings(database_url=SecretStr(url))
        engine = make_engine(settings)
        paused_engine = make_engine(settings)
        try:
            migrate(engine)
            factory = make_session_factory(engine)
            now = datetime.now(UTC)
            queue = Queue(factory, clock=lambda: now)
            with factory.begin() as db:
                first = enqueue(db, 1, "recognize", {}, now=now)
                elsewhere = enqueue(db, 2, "datasource_sync", {}, now=now)
                following = None if finished else enqueue(db, 1, "recognize", {}, now=now)

            gate = 42929  # 用例独占数据库内的同步门闩。
            gated = False

            @event.listens_for(paused_engine, "before_cursor_execute", retval=True)
            def pause_first_lane_query(_conn, _cursor, statement, parameters, _context, _many):
                nonlocal gated
                if not gated and statement.startswith("SELECT worker_lane."):
                    query, lock, suffix = statement.partition(" FOR UPDATE")
                    assert lock and "SKIP LOCKED" in suffix
                    gated = True
                    # OFFSET 在 PostgreSQL 已建立语句快照后、锁定行前求值。
                    statement = f"{query} OFFSET (SELECT 0 FROM pg_advisory_xact_lock({gate})){lock}{suffix}"
                return statement, parameters

            paused = Queue(make_session_factory(paused_engine), clock=lambda: now)
            with ThreadPoolExecutor(max_workers=1) as pool:
                with factory.begin() as holder:
                    blocker = backend_pid(holder)
                    holder.execute(text("SELECT pg_advisory_xact_lock(:gate)"), {"gate": gate})
                    waiting = pool.submit(paused.claim)
                    wait_for_blocked_session(factory, blocker)
                    claimed = queue.claim()
                    assert claimed is not None and claimed.id == first
                    if finished:
                        assert queue.succeed(claimed)
                    assert not waiting.done()
                other = waiting.result(timeout=5)
            assert other is not None and other.id == elsewhere
            assert queue.claim() is None
            assert queue.succeed(other)
            if not finished:
                assert queue.succeed(claimed)
                next_claim = queue.claim()
                assert next_claim is not None and next_claim.id == following
                assert queue.succeed(next_claim)
        finally:
            paused_engine.dispose()
            engine.dispose()


@pytest.mark.slow
def test_postgres_worker_claim_skips_lane_with_locked_task() -> None:
    isolated = os.environ.get("MAKB_RAW_TEST_POSTGRES_URL")
    if not isolated:
        pytest.skip("需要独占 PostgreSQL 验收实例")
    with isolated_raw_database(isolated) as url:
        engine = make_engine(DatabaseSettings(database_url=SecretStr(url)))
        try:
            migrate(engine)
            factory = make_session_factory(engine)
            queue = Queue(factory)
            with factory.begin() as db:
                first = enqueue(db, 1, "recognize", {})
                elsewhere = enqueue(db, 2, "recognize", {})
            with ThreadPoolExecutor(max_workers=1) as pool, factory.begin() as holder:
                holder.scalar(select(Task).where(Task.id == first).with_for_update())
                other = pool.submit(queue.claim).result(timeout=5)
                assert other is not None and other.id == elsewhere
            next_claim = queue.claim()
            assert next_claim is not None and next_claim.id == first
            assert queue.succeed(next_claim) and queue.succeed(other)
        finally:
            engine.dispose()
