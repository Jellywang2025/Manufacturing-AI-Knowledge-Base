"""跨 Worker 共用的短事务队列。任务处理期间不持有数据库连接。"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Index,
    String,
    case,
    cast,
    delete,
    false,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Mapped, Session, mapped_column, sessionmaker

from app.infra.db import Base

MAX_ATTEMPTS = 3
PG_CLAIM_SCANS = 3
PRESENCE_TTL_MS = 8000


def limit_lock_wait(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '750ms'"))


def lock_timed_out(error: OperationalError) -> bool:
    return getattr(error.orig, "sqlstate", None) == "55P03"


def utc_now() -> datetime:
    return datetime.now(UTC)


def ticks(timestamp: datetime) -> int:
    return int(timestamp.timestamp() * 1000)


class Lane(Base):
    __tablename__ = "worker_lane"

    workspace_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    last_claim: Mapped[int] = mapped_column(BigInteger)


class Task(Base):
    __tablename__ = "worker_task"
    __table_args__ = (
        Index("ix_worker_task_lane", "workspace_id", "state", "available_at", "id"),
        Index("ix_worker_task_deadline", "deadline"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int]
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(16))
    attempt: Mapped[int]
    available_at: Mapped[int] = mapped_column(BigInteger)
    lease_until: Mapped[int | None] = mapped_column(BigInteger)
    token: Mapped[str | None] = mapped_column(String(32))
    deadline: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(String(2048))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)


_FOLLOW_UP = "_queue_after"
_FIRST_CLAIM = (Task.state == "QUEUED") & (Task.attempt == 0)
_AFTER_PARENT = Task.payload[_FOLLOW_UP]
_TASK_ORDER = (
    func.coalesce(
        case((_FIRST_CLAIM, cast(_AFTER_PARENT["available_at"].as_string(), BigInteger))),
        Task.available_at,
    ),
    func.coalesce(case((_FIRST_CLAIM, _AFTER_PARENT["id"].as_integer())), Task.id),
    Task.id,
)


class Timer(Base):
    __tablename__ = "worker_timer"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    interval_seconds: Mapped[int]
    next_run_at: Mapped[int] = mapped_column(BigInteger)
    last_task_id: Mapped[int | None]


class Presence(Base):
    __tablename__ = "worker_presence"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)
    offline_ocr: Mapped[bool]


@dataclass(frozen=True)
class Claim:
    id: int
    workspace_id: int
    kind: str
    payload: dict[str, Any]
    attempt: int
    token: str
    deadline: int | None


def enqueue(
    db: Session,
    workspace_id: int,
    kind: str,
    payload: dict[str, Any],
    *,
    now: datetime | None = None,
    deadline: int | None = None,
    after: Task | None = None,
) -> int:
    if _FOLLOW_UP in payload:
        raise ValueError("队列顺位由后继入队参数指定")
    if after is not None:
        # 仅供调用方在持有父任务租约时，于成功的同一事务中派生一个后继。
        if after.workspace_id != workspace_id or after.state != "RUNNING":
            raise ValueError("后继任务必须和当前运行的父任务在同一工作空间")
        payload = {**payload, _FOLLOW_UP: {"available_at": after.available_at, "id": after.id}}
    _ensure_lane(db, workspace_id)
    task = Task(
        workspace_id=workspace_id,
        kind=kind,
        payload=payload,
        state="QUEUED",
        attempt=0,
        available_at=ticks(now or utc_now()),
        deadline=deadline,
    )
    db.add(task)
    db.flush()
    return task.id


def _ensure_lane(db: Session, workspace_id: int) -> None:
    # 常见路径不更新工作空间槽位，避免业务提交与调度领取争用同一行。
    create = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(create(Lane).values(workspace_id=workspace_id, last_claim=0).on_conflict_do_nothing())


def enqueue_many(db: Session, workspace_id: int, kind: str, payloads: Iterable[dict[str, Any]]) -> None:
    """同一事务内按块创建独立任务，不逐单获取序号或争用调度槽位。"""
    now = ticks(utc_now())
    for index, page in enumerate(batched(payloads, 500)):
        if any(_FOLLOW_UP in payload for payload in page):
            raise ValueError("队列顺位由后继入队参数指定")
        if not index:
            _ensure_lane(db, workspace_id)
        db.execute(insert(Task), [
            {"workspace_id": workspace_id, "kind": kind, "payload": payload,
             "state": "QUEUED", "attempt": 0, "available_at": now}
            for payload in page
        ])


class Queue:
    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        lease_seconds: int = 15,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.factory = factory
        self.lease_ms = lease_seconds * 1000
        self.clock = clock
        self._sqlite = factory.kw["bind"].dialect.name == "sqlite"

    def claim(self, *, kinds: tuple[str, ...] | None = None) -> Claim | None:
        skipped: list[int] = []
        for _ in range(1 if self._sqlite else PG_CLAIM_SCANS):
            result = self._claim_once(kinds, skipped)
            if not isinstance(result, int):
                return result
            skipped.append(result)
        return None

    def _claim_once(self, kinds: tuple[str, ...] | None, skipped: list[int]) -> Claim | int | None:
        """在短事务内领取，槽位失效时返回需跳过的工作空间 ID。"""
        now = ticks(self.clock())
        runnable = [
            or_(
                (Task.state == "QUEUED") & (Task.available_at <= now),
                (Task.state == "RUNNING") & (Task.lease_until <= now),
            ),
            or_(Task.deadline.is_(None), Task.deadline > now),
        ]
        if kinds is not None:
            runnable.append(Task.kind.in_(kinds))
        if self._sqlite:
            # 空轮询保持只读，避免 SQLite 正常 API 的读取事务升级写入时争锁。
            with self.factory() as db:
                if db.scalar(select(Task.id).where(*runnable).limit(1)) is None:
                    return None
        with self.factory.begin() as db:
            if self._sqlite:
                # 本机 SQLite 没有 SKIP LOCKED，先取得 SQLite 写权限再读取候选。
                db.execute(update(Lane).where(false()).values(last_claim=0))
            pending = (
                select(Task.id)
                .where(Task.workspace_id == Lane.workspace_id, *runnable)
                .correlate(Lane)
            )
            leased = (
                select(Task.id)
                .where(
                    Task.workspace_id == Lane.workspace_id,
                    Task.state == "RUNNING",
                    Task.lease_until > now,
                )
                .correlate(Lane)
            )
            eligible = select(Lane).where(pending.exists(), ~leased.exists())
            if skipped:
                eligible = eligible.where(Lane.workspace_id.not_in(skipped))
            lane = db.scalar(
                eligible.order_by(Lane.last_claim, Lane.workspace_id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if lane is None:
                return None
            # 新语句复核租约。若槽位已失效，结束事务释放行锁再选其他空间。
            current_lease = db.scalar(leased.where(Lane.workspace_id == lane.workspace_id).limit(1))
            if current_lease is not None:
                return lane.workspace_id
            task_id = db.scalar(
                pending.where(Lane.workspace_id == lane.workspace_id)
                # 首领沿用父任务顺位，原可领取时间、失败退避及工作空间顺序保持独立。
                .order_by(*_TASK_ORDER)
                .limit(1)
                .with_for_update(of=Task, skip_locked=True)
            )
            if task_id is None:
                return lane.workspace_id
            task = db.get_one(Task, task_id)
            lane.last_claim = now
            if task.attempt >= MAX_ATTEMPTS:
                task.state = "DEAD_LETTER"
                task.error = task.error or "任务执行进程中断，租约未续期"
                task.token = task.lease_until = None
                return None
            task.state = "RUNNING"
            task.attempt += 1
            token = task.token = uuid4().hex
            task.lease_until = now + self.lease_ms
            return Claim(
                task.id, task.workspace_id, task.kind, task.payload, task.attempt,
                token, task.deadline,
            )

    def owned(self, db: Session, claim: Claim) -> Task | None:
        task = db.scalar(
            select(Task)
            .where(
                Task.id == claim.id,
                Task.state == "RUNNING",
                Task.token == claim.token,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        now = ticks(self.clock())
        if (
            task is None or task.lease_until is None or task.lease_until <= now
            or (task.deadline is not None and task.deadline <= now)
        ):
            return None
        return task

    def renew(self, claim: Claim) -> bool | None:
        try:
            with self.factory.begin() as db:
                limit_lock_wait(db)
                task = self.owned(db, claim)
                if task is None:
                    return False
                task.lease_until = ticks(self.clock()) + self.lease_ms
                return True
        except OperationalError as error:
            if not lock_timed_out(error):
                raise
            return None

    def succeed(self, claim: Claim) -> bool:
        with self.factory.begin() as db:
            task = self.owned(db, claim)
            if task is None:
                return False
            finish(task, "SUCCEEDED")
            return True

    def fail(self, claim: Claim, error: str, *, retryable: bool) -> bool:
        with self.factory.begin() as db:
            limit_lock_wait(db)
            task = self.owned(db, claim)
            if task is None:
                return False
            if retryable and task.attempt < MAX_ATTEMPTS:
                finish(task, "QUEUED", error)
                task.available_at = ticks(self.clock()) + 500 * task.attempt
            else:
                finish(task, "DEAD_LETTER" if retryable else "FAILED", error)
            return True


def finish(task: Task, state: str, error: str | None = None) -> None:
    task.state = state
    task.error = error[:2048] if error else None
    task.lease_until = None
    task.token = None


def announce(queue: Queue, identifier: str, *, offline_ocr: bool) -> None:
    now = ticks(queue.clock())
    with queue.factory.begin() as db:
        if db.get_bind().dialect.name != "postgresql":
            return
        statement = pg_insert(Presence).values(
            id=identifier, expires_at=now + PRESENCE_TTL_MS, offline_ocr=offline_ocr,
        )
        db.execute(statement.on_conflict_do_update(
            index_elements=[Presence.id], set_={"expires_at": statement.excluded.expires_at},
        ))
        expired = select(Presence.id).where(
            Presence.expires_at <= now,
        ).limit(50).with_for_update(skip_locked=True)
        db.execute(delete(Presence).where(Presence.id.in_(expired)))


def offline_worker_available(db: Session, now: int) -> bool:
    return db.scalar(select(Presence.id).where(
        Presence.expires_at > now, Presence.offline_ocr,
    ).limit(1)) is not None
