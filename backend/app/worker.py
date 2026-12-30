"""生产 Worker 的独立入口，监督单个有界任务子进程。"""

import argparse
import logging
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from contextlib import nullcontext, suppress
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from cryptography.fernet import InvalidToken
from fastapi import FastAPI, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError

from app.infra import worker_health
from app.infra.db import migrate
from app.infra.worker_process import TaskChannel, TaskProcess
from app.infra.worker_queue import Claim, Presence, Queue, Task, announce, limit_lock_wait, ticks
from app.main import create_app
from app.modules.exploration import worker as exploration_worker
from app.modules.external_actions import worker as actions_worker
from app.modules.harness import worker as harness_worker
from app.modules.ingestion import schedule
from app.modules.knowledge import qa_index, recognition_dates, recognition_queue
from app.modules.margin import worker as margin_worker
from app.modules.system.models import Workspace
from app.modules.system.service import effective_model

logger = logging.getLogger("makb.worker")
LIMITS = {
    "recognize": 24_000,
    "index_recognition": 90,
    "date_pages": 300,
    "datasource_sync": 120,
    "harness_event": 60,
    "external_action": 120,
    "margin_recheck": 30,
    "margin_policy_recheck": 60,
    "exploration_monitor": 30,
    "backup": 3600,
}
INDEX_SHUTDOWN_DRAIN_SECONDS = 6
# 交互触发的跟进和单键复核复用隔离执行器。耗时的识别、备份等仍逐任务隔离。
INTERACTIVE_TASKS = frozenset({"harness_event", "external_action", *margin_worker.KINDS})


def execute(app: FastAPI, queue: Queue, claim: Claim, *, shutdown: Event | None = None) -> None:
    try:
        match claim.kind:
            case "recognize":
                recognition_queue.execute_recognition(app, queue, claim)
                recognition_queue.schedule_recognized_index(app, queue, claim)
            case "index_recognition":
                recognition_queue.execute_index(app, queue, claim, shutdown=shutdown)
            case "date_pages":
                recognition_dates.execute(app, queue, claim)
            case "datasource_sync":
                schedule.execute(app, queue, claim)
            case "harness_event":
                harness_worker.execute(app, queue, claim)
            case "external_action":
                actions_worker.execute(app, queue, claim)
            case "margin_recheck" | "margin_policy_recheck":
                margin_worker.execute(app, queue, claim)
            case "exploration_monitor":
                exploration_worker.execute(app, queue, claim)
            case "backup":
                from app.infra.online_backup import execute_backup

                execute_backup(app.state.settings, queue, claim)
            case _:
                queue.fail(claim, "未知任务类型", retryable=False)
    except HTTPException as error:
        queue.fail(claim, f"任务当前条件未满足，状态码 {error.status_code}", retryable=False)
    except Exception as error:  # noqa: BLE001 - 故障记录只使用类型，避免外发敏感输入。
        logger.error("任务 %s 执行失败 id=%d kind=%s", claim.kind, claim.id, type(error).__name__)
        queue.fail(claim, f"任务执行失败 {type(error).__name__}", retryable=True)


def run_child(
    app: FastAPI, queue: Queue, task_id: int, token: str, *, shutdown: Event | None = None,
    kinds: frozenset[str] | None = None,
) -> None:
    with queue.factory() as db:
        task = db.scalar(
            select(Task).where(
                Task.id == task_id,
                Task.state == "RUNNING",
                Task.token == token,
                Task.lease_until > ticks(queue.clock()),
            )
        )
        if task is None or (kinds is not None and task.kind not in kinds):
            return
        claim = Claim(
            task.id, task.workspace_id, task.kind, task.payload, task.attempt, token, task.deadline
        )
    execute(app, queue, claim, shutdown=shutdown)


def serve_harness(channel: TaskChannel) -> None:
    """仅接收调度器已领取的任务；每次执行前用独立会话复核类型、状态和租约。"""
    logging.basicConfig(level=logging.INFO)
    app = create_app()
    queue = Queue(app.state.session_factory)
    try:
        with channel:
            while True:
                try:
                    task_id, token = channel.recv_bytes(96).decode("ascii").split()
                except EOFError:
                    return
                run_child(app, queue, int(task_id), token, kinds=INTERACTIVE_TASKS)
                channel.send_bytes(b"done")
    finally:
        app.state.model_gateway.close_observations()
        app.state.database_engine.dispose()


def receive_shutdown(shutdown: Event) -> None:
    # 直接读文件描述符，避免后台线程在解释器关闭前持有 stdin 缓冲锁。
    with suppress(OSError):
        if os.read(sys.stdin.fileno(), 1) == b"1":
            shutdown.set()


def stop_child(child: subprocess.Popen) -> None:
    if os.name == "posix":
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            child.wait()
            return
    elif child.poll() is None:
        subprocess.run(
            ["taskkill", "/PID", str(child.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        if child.poll() is None:
            child.terminate()
    try:
        child.wait(timeout=3)
    except subprocess.TimeoutExpired:
        child.kill()
    finally:
        if os.name == "posix":
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait()


def supervise(queue: Queue, claim: Claim, shutdown: Event, maintenance: Callable[[], None]) -> None:
    deadline = monotonic() + LIMITS.get(claim.kind, 30)
    lease_deadline = monotonic() + queue.lease_ms / 1000
    command = [sys.executable, "-m", "app.worker", "--task", str(claim.id), "--token", claim.token]
    controls_index = claim.kind == "index_recognition"
    if controls_index:
        command.append("--shutdown-stdin")
    child = subprocess.Popen(
        command,
        stdin=subprocess.PIPE if controls_index else None,
        start_new_session=os.name == "posix",
    )
    timed_out = False
    try:
        while child.poll() is None and not shutdown.wait(1):
            if monotonic() >= deadline:
                timed_out = True
                break
            renewed = queue.renew(claim)
            if renewed is False or (renewed is None and monotonic() >= lease_deadline):
                return
            if renewed:
                lease_deadline = monotonic() + queue.lease_ms / 1000
            maintenance()
            worker_health.pulse()
        if shutdown.is_set() and not timed_out and child.stdin is not None:
            # 仅正常停机时协作取消模型请求并排空观测，仍遵守任务截止和租约。
            remaining = min(deadline, lease_deadline) - monotonic()
            if remaining > 0 and child.poll() is None:
                with suppress(OSError):
                    child.stdin.write(b"1")
                    child.stdin.flush()
                try:
                    child.wait(timeout=min(remaining, INDEX_SHUTDOWN_DRAIN_SECONDS))
                except subprocess.TimeoutExpired:
                    logger.warning("问答索引停机等待超时 id=%d", claim.id)
    finally:
        if child.stdin is not None:
            with suppress(OSError):
                child.stdin.close()
        stop_child(child)
        if shutdown.is_set():
            queue.fail(claim, "Worker 结束，执行进程已中断", retryable=True)
        elif timed_out:
            queue.fail(claim, "执行进程超时，已终止", retryable=True)
        elif child.returncode:
            queue.fail(claim, f"执行进程退出 exit={child.returncode}", retryable=True)


def run(app: FastAPI, queue: Queue) -> None:
    from app.infra.online_backup import queue_backup

    shutdown = Event()

    def stop(_signum: int, _frame: object) -> None:
        shutdown.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    migrate(app.state.database_engine)
    identifier = uuid4().hex
    provider = app.state.ocr_provider
    offline = (
        app.state.settings.worker_offline_ocr
        and provider.python is not None
        and provider.python.is_file()
        and provider.models is not None
        and provider.models.is_dir()
    )
    kinds = tuple(kind for kind in LIMITS if offline or kind != "date_pages")
    last_maintenance = 0.0

    def maintenance() -> None:
        nonlocal last_maintenance
        if monotonic() - last_maintenance >= 2:
            announce(queue, identifier, offline_ocr=offline)
            schedule.queue_due(queue)
            harness_worker.queue_due(app, queue)
            exploration_worker.schedule(app, queue)
            queue_backup(queue, app.state.settings.worker_backup_interval_seconds)
            recognition_dates.reap_expired(queue)
            last_maintenance = monotonic()

    backfill = Thread(
        target=run_qa_backfill, args=(app, queue, shutdown), name="qa-backfill", daemon=True
    )
    backfill.start()
    harness_process = TaskProcess(serve_harness)
    try:
        while not shutdown.is_set():
            try:
                maintenance()
                claim = queue.claim(kinds=kinds)
                worker_health.pulse()
                if claim is not None:
                    if claim.kind in INTERACTIVE_TASKS:
                        harness_process.run(queue, claim, shutdown, maintenance, timeout=LIMITS[claim.kind])
                    else:
                        supervise(queue, claim, shutdown, maintenance)
                    continue
            except Exception as error:  # noqa: BLE001 - 短暂数据库故障允许重连。
                logger.warning("调度暂时不可用 kind=%s", type(error).__name__)
            shutdown.wait(0.35)
    finally:
        shutdown.set()
        harness_process.close()
        backfill.join(timeout=2)
        with queue.factory.begin() as db:
            db.execute(delete(Presence).where(Presence.id == identifier))


def run_qa_backfill(app: FastAPI, queue: Queue, shutdown: Event) -> None:
    while not shutdown.is_set():
        try:
            queue_qa_backfill(app, queue, shutdown)
        except SQLAlchemyError as error:
            logger.warning("问答补索引暂不可用 kind=%s", type(error).__name__)
        shutdown.wait(2)


def queue_qa_backfill(app: FastAPI, queue: Queue, shutdown: Event) -> None:
    gateway = app.state.model_gateway
    cipher = app.state.credential_cipher
    with queue.factory() as db:
        workspaces = db.scalars(select(Workspace.id).order_by(Workspace.id)).all()
    for workspace in workspaces:
        if shutdown.is_set():
            return
        try:
            with queue.factory.begin() as db:
                limit_lock_wait(db)
                qa_index.expire_ineligible_indexes(db, workspace)
                config, _ = effective_model(db, workspace, cipher, gateway)
                if gateway.embedding_available(config) or gateway.mock_mode:
                    qa_index.queue_missing(
                        db, workspace, gateway.embedding_revision(config), limit=4
                    )
        except (HTTPException, InvalidToken, SQLAlchemyError, ValueError) as error:
            logger.warning(
                "工作空间问答补索引暂不可用 workspace=%d kind=%s", workspace, type(error).__name__
            )


def embeddings_lifetime(app: FastAPI):
    if not app.state.settings.worker_embedding_enabled:
        return nullcontext()
    from app.infra.embed_service import serve_embeddings

    return serve_embeddings(app.state.settings)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", type=int)
    parser.add_argument("--token")
    parser.add_argument("--shutdown-stdin", action="store_true")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    app = create_app()
    queue = Queue(app.state.session_factory)
    try:
        if options.task is None:
            with embeddings_lifetime(app):
                run(app, queue)
        elif options.token:
            shutdown = Event() if options.shutdown_stdin else None
            if shutdown is not None:
                Thread(target=receive_shutdown, args=(shutdown,), name="worker-shutdown", daemon=True).start()
            run_child(app, queue, options.task, options.token, shutdown=shutdown)
        else:
            parser.error("任务需要相应的租约")
    finally:
        app.state.model_gateway.close_observations()
        app.state.database_engine.dispose()


if __name__ == "__main__":
    main()
