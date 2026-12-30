"""按公司业务日通过既有队列重查有效监控卡，不使用原会话令牌或执行命令。"""

from time import perf_counter

from anyio import run
from fastapi import FastAPI, HTTPException
from sqlalchemy import select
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
    observe,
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

KIND = "exploration_monitor"


def schedule(app: FastAPI, queue: Queue) -> None:
    deadline = perf_counter() + ROUND_SECONDS
    now = queue.clock()

    def stage(db: Session) -> None:
        due = db.scalars(select(ExplorationAsset).where(
            ExplorationAsset.kind == "monitor", ExplorationAsset.status == "active",
            ExplorationAsset.next_run_at <= now,
        ).order_by(ExplorationAsset.next_run_at, ExplorationAsset.id).limit(50).with_for_update(skip_locked=True))
        for row in due:
            enqueue(db, row.workspace_id, KIND, {"asset": row.id, "version": row.version}, now=now)
            expiry = authorization_expiry(row)
            row.next_run_at = next_business_day(now) if row.originating_session_id else (
                min(next_business_day(now), expiry) if expiry is not None and expiry > now else None
            )
        commit_with_budget(db, deadline)

    run(bounded_database, queue.factory, deadline, stage)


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
            return monitor_actor(db, current, at=queue.clock())

        callback = await exploration.prepare(context, form, recheck=recheck, saved_plan=plan,
                                             permission=SAVE, deadline=valid_until)

    def publish(db: Session) -> None:
        task = queue.owned(db, claim)
        if task is None:
            return
        lock_contract_confirmation(db, claim.workspace_id)
        row = db.get(ExplorationAsset, asset_id, with_for_update=True)
        valid_until = None
        if row is not None and current_asset(row, claim, version):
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
            observe(db, row, now, status, value)
        finish(task, "SUCCEEDED")
        commit_with_budget(db, valid_until if valid_until is not None else deadline)

    await bounded_database(queue.factory, deadline, publish)


def current_asset(row: ExplorationAsset | None, claim: Claim, version: int) -> bool:
    return bool(row and row.workspace_id == claim.workspace_id and row.kind == "monitor"
                and row.status == "active" and row.version == version)


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    run(check_monitor, app, queue, claim)
