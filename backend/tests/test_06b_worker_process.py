"""只复用进程，领取、续租和任务提交仍各自独立。"""

from threading import Event
from time import sleep
from unittest.mock import Mock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI

from app.core.crypto import CredentialCipher
from app.infra.worker_process import TaskChannel, TaskProcess
from app.infra.worker_queue import Claim, Queue
from app.worker import execute


@pytest.mark.parametrize("authority", [None, "invalid"])
def test_date_reader_does_not_retry_missing_or_invalid_session_snapshot(authority: str | None) -> None:
    app = FastAPI()
    app.state.credential_cipher = CredentialCipher(Fernet.generate_key().decode())
    app.state.ocr_provider = Mock()
    queue = Mock(spec=Queue, factory=Mock())
    payload = {"user": 7, "auth_version": 1, "document_id": 4}
    claim = Claim(1, 1, "date_pages", payload, 1, "lease", None)
    if authority is not None:
        claim.payload["authority"] = authority
    execute(app, queue, claim)
    queue.fail.assert_called_once_with(claim, "日期补读授权已失效，请重新发起", retryable=False)
    queue.factory.assert_not_called()
    app.state.ocr_provider.recognize_pages.assert_not_called()


def process_commands(channel: TaskChannel) -> None:
    with channel:
        for expected in (1, 2):
            if channel.recv_bytes() != f"{expected} lease-{expected}".encode():
                return
            channel.send_bytes(b"done")
        if channel.recv_bytes() == b"3 lease-3":
            sleep(30)


def task(key: int) -> Claim:
    return Claim(key, 1, "harness_event", {}, 1, f"lease-{key}", None)


@pytest.mark.slow
def test_one_process_serves_two_leases_then_is_reaped_on_stall() -> None:
    queue = Mock(spec=Queue, lease_ms=15_000)
    queue.renew.return_value = True
    runner = TaskProcess(process_commands)
    try:
        for key in (1, 2):
            runner.run(queue, task(key), Event(), lambda: None, timeout=20)
        queue.fail.assert_not_called()
        runner.run(queue, task(3), Event(), lambda: None, timeout=1)
        queue.fail.assert_called_once_with(task(3), "执行进程超时，已终止", retryable=True)
        runner.run(queue, task(1), Event(), lambda: None, timeout=20)
        assert queue.fail.call_count == 1
    finally:
        runner.close()


def test_shutdown_before_dispatch_never_starts_a_child() -> None:
    shutdown = Event()
    shutdown.set()
    runner = TaskProcess(process_commands)
    queue = Mock(spec=Queue, lease_ms=15_000)
    runner.run(queue, task(1), shutdown, lambda: None, timeout=10)
    queue.renew.assert_not_called()
    queue.fail.assert_called_once_with(task(1), "Worker 结束，执行进程已中断", retryable=True)


@pytest.mark.parametrize("renewed", [False, None])
def test_loss_of_lease_fences_process_without_completing_another_attempt(renewed: bool | None) -> None:
    queue = Mock(spec=Queue, lease_ms=15_000)
    queue.renew.return_value = renewed
    runner = TaskProcess(process_commands)
    channel = Mock()
    channel.poll.return_value = False
    process = Mock()
    runner.channel, runner.process = channel, process
    with patch("app.infra.worker_process.monotonic", side_effect=[0.0, 14.9, 15.1]):
        runner.run(queue, task(1), Event(), lambda: None, timeout=60)
    queue.renew.assert_called_once_with(task(1))
    process.kill.assert_called_once()
    channel.close.assert_called_once()
    queue.fail.assert_not_called()
    queue.succeed.assert_not_called()
