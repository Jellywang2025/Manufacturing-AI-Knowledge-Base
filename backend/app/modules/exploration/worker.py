"""按公司业务日通过既有队列重查有效监控卡，不使用原会话令牌或执行命令。"""

from datetime import datetime
from functools import partial
from time import perf_counter

from anyio import run
from fastapi import FastAPI, HTTPException
from sqlalchemy import false, select
from sqlalchemy.orm import Session

from app.infra.worker_queue import Claim, Queue, enqueue, finish
from app.modules.exploration.asset_paths import next_business_day, saved_input
from app.modules.exploration.authority import bounded_database
from app.modules.exploration.models import ExplorationAsset
from app.modules.exploration.monitor import (
    AUTH_REQUIRED,
    authority_deadline,
    authorization_expiry,
    monitor_actor,
    record_scheduled_run,
    require_monitor_sources,
    require_source_readers,
    scheduled_sources_readable,
)
from app.modules.exploration.planning import SAVE
from app.modules.exploration.reads import (
    ROUND_SECONDS,
    commit_with_budget,
    expired,
    statement_budget,
)
from app.modules.exploration.service import Exploration
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.knowledge.contract_projection_service import lock_contract_confirmation
from app.modules.ontology.locks import lock_sqlite
from app.modules.system.models import Workspace

KIND = "exploration_monitor"


def due_monitors(now: datetime):
    return select(ExplorationAsset).where(
        ExplorationAsset.kind == "monitor", ExplorationAsset.status == "active",
        ~ExplorationAsset.deferred, ExplorationAsset.next_run_at <= now,
    )


def schedule(app: FastAPI, queue: Queue) -> None:
    deadline = perf_counter() + ROUND_SECONDS
    now = queue.clock()

    def candidates(db: Session):
        return db.execute(due_monitors(now).with_only_columns(
            ExplorationAsset.id, ExplorationAsset.workspace_id,
        ).order_by(ExplorationAsset.next_run_at, ExplorationAsset.id).limit(50)).all()

    def stage(db: Session, asset_id: int, workspace_id: int) -> None:
        if db.get_bind().dialect.name == "postgresql":
            # 与交付相同，先锁工厂、再锁资产和原件，每张卡独立提交。
            workspace = db.scalar(select(Workspace.id).where(
                Workspace.id == workspace_id,
            ).with_for_update(key_share=True, skip_locked=True))
            if workspace is None:
                return
        else:
            lock_sqlite(db, Workspace, (false(),), busy_status=503)
        row = db.scalar(due_monitors(now).where(
            ExplorationAsset.id == asset_id, ExplorationAsset.workspace_id == workspace_id,
        ).with_for_update(skip_locked=True))
        if row is None:
            return
        if scheduled_sources_readable(db, row, lock=True):
            enqueue(db, row.workspace_id, KIND, {"asset": row.id, "version": row.version}, now=now)
        expiry = authorization_expiry(row)
        next_day = next_business_day(now)
        row.next_run_at = next_day if row.originating_session_id else (
            min(next_day, expiry) if expiry is not None and expiry > now else None
        )
        commit_with_budget(db, deadline)

    async def dispatch() -> None:
        for asset_id, workspace_id in await bounded_database(queue.factory, deadline, candidates):
            await bounded_database(
                queue.factory, deadline, partial(stage, asset_id=asset_id, workspace_id=workspace_id),
            )

    run(dispatch)


async def check_monitor(app: FastAPI, queue: Queue, claim: Claim) -> None:
    deadline = perf_counter() + ROUND_SECONDS
    asset_id, version = claim.payload.get("asset"), claim.payload.get("version")
    if not isinstance(asset_id, int) or not isinstance(version, int):
        def reject(db: Session) -> None:
            task = queue.owned(db, claim)
            if task is not None:
                finish(task, "FAILED", "INVALID_MONITOR")
                commit_with_budget(db, deadline)

        await bounded_database(queue.factory, deadline, reject)
        return
    now = queue.clock()
    callback = None

    def load(db: Session):
        row = db.get(ExplorationAsset, asset_id)
        if not current_asset(row, claim, version):
            return
        assert row is not None
        try:
            context = monitor_actor(db, row, at=now)
            require_monitor_sources(db, row)
            require_source_readers(db, row, context)
            valid_until = authority_deadline(row, deadline, at=now)
            form, plan = saved_input(row, now.astimezone(BUSINESS_TZ).date())
        except (HTTPException, ValueError):
            pass
        else:
            return context, form, plan, valid_until

    prepared = await bounded_database(queue.factory, deadline, load)
    if prepared is not None:
        context, form, plan, valid_until = prepared
        exploration: Exploration = app.state.exploration

        def recheck(db):
            current = db.get(ExplorationAsset, asset_id, populate_existing=True)
            if current is None or not current_asset(current, claim, version):
                raise HTTPException(409, "监控卡片已更新")
            actor = monitor_actor(db, current, at=queue.clock())
            require_source_readers(db, current, actor)
            return actor

        callback = await exploration.prepare(context, form, recheck=recheck, saved_plan=plan,
                                             permission=SAVE, deadline=valid_until)

    def publish(db: Session) -> None:
        if db.get_bind().dialect.name == "sqlite":
            lock_sqlite(db, Workspace, (false(),), busy_status=503)
        task = queue.owned(db, claim)
        if task is None:
            return
        lock_contract_confirmation(db, claim.workspace_id)
        row = db.get(ExplorationAsset, asset_id, with_for_update=True)
        valid_until = None
        if row is not None and current_asset(row, claim, version) and scheduled_sources_readable(
            db, row, lock=True,
        ):
            value = None
            status = AUTH_REQUIRED
            if callback is not None:
                try:
                    with db.begin_nested(), statement_budget(db, deadline):
                        monitor_actor(db, row, at=queue.clock(), lock=True)
                        value = callback(db)
                        monitor_actor(db, row, at=queue.clock())
                        valid_until = authority_deadline(row, deadline, at=queue.clock())
                        status = str(value["status"])
                except HTTPException as error:
                    if error.status_code not in {401, 403, 404}:
                        status = "changed"
                except Exception as error:
                    if not expired(error):
                        raise
                    status = "timeout"
            if scheduled_sources_readable(db, row):
                record_scheduled_run(db, row, now, queue.clock(), status, value)
            else:
                valid_until = None
        finish(task, "SUCCEEDED")
        commit_with_budget(db, valid_until if valid_until is not None else deadline)

    await bounded_database(queue.factory, deadline, publish)


def current_asset(row: ExplorationAsset | None, claim: Claim, version: int) -> bool:
    return bool(row and row.workspace_id == claim.workspace_id and row.kind == "monitor"
                and row.status == "active" and row.version == version and not row.deferred)


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    run(check_monitor, app, queue, claim)
