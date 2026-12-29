"""为高频短任务复用一个隔离进程。调度、租约、退避均由原队列负责。"""

import multiprocessing
import sys
from collections.abc import Callable
from multiprocessing.process import BaseProcess
from threading import Event
from time import monotonic

from app.infra import worker_health
from app.infra.worker_queue import Claim, Queue

if sys.platform == "win32":
    from multiprocessing.connection import PipeConnection as TaskChannel
else:
    from multiprocessing.connection import Connection as TaskChannel


class TaskProcess:
    """仅由 Worker 调度线程串行调用，管道一次只传一个已领取任务的标识。"""

    def __init__(self, serve: Callable[[TaskChannel], None]) -> None:
        self.serve = serve
        self.process: BaseProcess | None = None
        self.channel: TaskChannel | None = None

    def connect(self) -> TaskChannel:
        if self.channel is not None and self.process is not None and self.process.is_alive():
            return self.channel
        self.close()
        # 独立解释器，避免继承调度进程的连接池、锁和后台线程。
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        process = context.Process(target=self.serve, args=(child,), name="harness-executor")
        try:
            process.start()
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        self.channel, self.process = parent, process
        return parent

    def close(self, *, interrupt: bool = False) -> None:
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        if self.process is not None:
            if not interrupt:
                self.process.join(timeout=2)
            if self.process.is_alive():
                self.process.kill()
            self.process.join()
            self.process.close()
            self.process = None

    def run(
        self, queue: Queue, claim: Claim, shutdown: Event, maintenance: Callable[[], None], *, timeout: int,
    ) -> None:
        if shutdown.is_set():
            queue.fail(claim, "Worker 结束，执行进程已中断", retryable=True)
            return
        try:
            reason = self._execute(queue, claim, shutdown, maintenance, timeout)
        except (EOFError, BrokenPipeError, ConnectionResetError):
            reason = "执行进程意外中断"
        except BaseException:
            self.close(interrupt=True)
            raise
        if reason is not None:
            self.close(interrupt=True)
            queue.fail(claim, reason, retryable=True)

    def _execute(
        self, queue: Queue, claim: Claim, shutdown: Event, maintenance: Callable[[], None], timeout: int,
    ) -> str | None:
        started = monotonic()
        deadline = started + timeout
        lease_deadline = started + queue.lease_ms / 1000
        next_renewal = started + 1
        channel = self.connect()
        channel.send_bytes(f"{claim.id} {claim.token}".encode("ascii"))
        while not shutdown.is_set():
            if channel.poll(0.1):
                return None if channel.recv_bytes(8) == b"done" else "执行进程回执异常"
            now = monotonic()
            if now >= deadline:
                return "执行进程超时，已终止"
            if now < next_renewal:
                continue
            renewed = queue.renew(claim)
            if renewed is False or (renewed is None and monotonic() >= lease_deadline):
                # 任务若刚好完成并释放租约，允许读走对应回执；其余情况立即隔离旧执行进程。
                if channel.poll(0.1) and channel.recv_bytes(8) == b"done":
                    return None
                self.close(interrupt=True)
                return None
            if renewed:
                lease_deadline = monotonic() + queue.lease_ms / 1000
            maintenance()
            worker_health.pulse()
            next_renewal = monotonic() + 1
        return "Worker 结束，执行进程已中断"
