"""Spec-07 固定分母、最近秩分位和独立 PG 等锁观测。仅供显式验收入口使用。"""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from math import ceil
from pathlib import Path
from threading import Barrier
from time import perf_counter, sleep
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from tests.raw_warehouse_support import backend_pid

type Budget = tuple[float, float, float]
PAIR = (1.0, 1.5, 2.0)
WARM = 5
SAMPLES = 100
POLL_SECONDS = .005

# 后到的事务可能等待第一个元组锁申请者，须观测整条等待链。
WAITERS = text("""
    WITH RECURSIVE blocked(pid) AS (
        SELECT CAST(:holder AS integer)
        UNION
        SELECT a.pid FROM pg_stat_activity AS a
        JOIN blocked AS b ON b.pid = ANY(pg_blocking_pids(a.pid))
        WHERE a.datname = current_database() AND a.wait_event_type = 'Lock'
    )
    SELECT pid, pg_blocking_pids(pid) FROM blocked WHERE pid != :holder
""")


class Samples:
    def __init__(self, folder: Path, name: str, budgets: dict[str, Budget], *, smoke: bool) -> None:
        folder.mkdir(exist_ok=True, parents=True)
        self.path = folder / f"{name}.jsonl"
        self.budgets = budgets
        self.smoke = smoke
        self.count = 1 if smoke else WARM + SAMPLES
        self.values: dict[str, list[float]] = {label: [] for label in budgets}
        self.path.touch(exist_ok=False)

    @contextmanager
    def trial(self, index: int):
        values: dict[str, Any] = {"index": index, "warm": not self.smoke and index < WARM}
        try:
            yield values
            for key, (_, _, maximum) in self.budgets.items():
                assert values[key] >= 0
                if not values["warm"]:
                    # 逐笔中止，不能等整组分位计算时才发现第一笔已超硬上限。
                    assert values[key] <= maximum, (key, values[key], maximum)
            if not values["warm"]:
                for key in self.budgets:
                    self.values[key].append(values[key])
            values["ok"] = True
        except BaseException as error:
            # 异常上下文可能含请求身份，只留类型和已经量到的分段。
            values.update(ok=False, error=type(error).__name__)
            raise
        finally:
            with self.path.open("a", encoding="utf-8") as stream:
                print(json.dumps(values, ensure_ascii=False), file=stream)

    def check(self) -> None:
        failed = []
        for key, times in self.values.items():
            ordered = sorted(times)
            n = len(ordered)
            assert n == (1 if self.smoke else SAMPLES)
            observed = (ordered[ceil(n * .95) - 1], ordered[ceil(n * .99) - 1], ordered[-1])
            print(self.path.stem, key, "smoke" if self.smoke else "sample", n, "p95/p99/max", observed)
            if not self.smoke and any(x > limit for x, limit in zip(observed, self.budgets[key], strict=True)):
                failed.append(key)
        assert not failed, failed


def compete[T](
    sessions: sessionmaker[Session], sample: dict[str, Any], hold: Callable[[Session], None],
    *contenders: Callable[[], T], change: Callable[[Session], None] | None = None,
) -> list[tuple[T, float]]:
    """先让每个独立业务请求就绪，持锁后立即放行。观测到真实阻塞才提交锁内变更。"""
    assert contenders
    ready, go = Barrier(len(contenders) + 1, timeout=5), Barrier(len(contenders) + 1, timeout=5)

    def launch(call: Callable[[], T]) -> tuple[T, float]:
        ready.wait()
        go.wait()
        started = perf_counter()
        response = call()
        return response, perf_counter() - started

    with ThreadPoolExecutor(max_workers=len(contenders)) as pool, sessions() as observer:
        # 观测连接独占且每次都取新快照。预置锁窗口不含观测端建连和首次编译。
        setup = perf_counter()
        monitor = observer.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
        sample["observer"] = backend_pid(observer)
        with ExitStack() as clients:
            # 测试进程中的应用、持锁端与观测端可能共用一个连接池。
            for _ in range(len(contenders) + 1):
                clients.enter_context(sessions()).execute(text("SELECT 1"))
        sample["prepared"] = perf_counter() - setup
        futures = [pool.submit(launch, call) for call in contenders]
        ready.wait()
        with sessions.begin() as holder:
            pid = backend_pid(holder)
            assert pid != sample["observer"]
            query = {"holder": pid}
            assert not monitor.execute(WAITERS, query).all()
            sample["polls"] = 0
            started = perf_counter()
            hold(holder)
            sample["acquired"] = perf_counter() - started
            go.wait()
            while True:
                waits = monitor.execute(WAITERS, query).all()
                sample["polls"] += 1
                sample.setdefault("first_observation", perf_counter() - started)
                sample.update(holder=pid, waits=[list(row) for row in waits], held=perf_counter() - started)
                assert sample["held"] <= .250, sample
                if len(waits) == len(futures):
                    break
                for future in futures:
                    if future.done():
                        future.result()
                        raise AssertionError("业务请求未进入锁等待")
                # 让出观测端 CPU，避免连续扫描阻塞图。间隔计入原锁窗，见齐等待即释放。
                sleep(POLL_SECONDS)
            if change:
                change(holder)
            sample["before_commit"] = perf_counter() - started
        sample["released"] = perf_counter() - started
        assert sample["released"] <= .250, sample
        return [future.result(timeout=20) for future in futures]
