"""按公司业务日通过既有队列重查有效监控卡，不使用原会话令牌或执行命令。"""

from time import perf_counter

from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from app.infra.worker_queue import Claim, Queue, enqueue, finish
from app.modules.exploration.asset_paths import next_business_day, saved_input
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
    now = queue.clock()
    with queue.factory.begin() as db:
        due = db.scalars(select(ExplorationAsset).where(
            ExplorationAsset.kind == "monitor", ExplorationAsset.status == "active",
            ExplorationAsset.next_run_at <= now,
        ).order_by(ExplorationAsset.next_run_at, ExplorationAsset.id).limit(50).with_for_update(skip_locked=True))
        for row in due:
            enqueue(db, row.workspace_id, KIND, {"asset": row.id, "version": row.version}, now=now)
            expiry = authorization_expiry(row)
            row.next_run_at = min(next_business_day(now), expiry) if expiry is not None and expiry > now else None


async def check_monitor(app: FastAPI, queue: Queue, claim: Claim) -> None:
    asset_id, version = claim.payload.get("asset"), claim.payload.get("version")
    if not isinstance(asset_id, int) or not isinstance(version, int):
        queue.fail(claim, "INVALID_MONITOR", retryable=False)
        return
    now = queue.clock()
    deadline = perf_counter() + ROUND_SECONDS
    callback = None
    prepared = None
    with queue.factory() as db:
        row = db.get(ExplorationAsset, asset_id)
        if not current_asset(row, claim, version):
            queue.succeed(claim)
            return
        assert row is not None
        try:
            context = monitor_actor(db, row, at=now)
            deadline = authority_deadline(row, deadline, at=now)
            form, plan = saved_input(row, now.astimezone(BUSINESS_TZ).date())
        except (HTTPException, ValueError):
            pass
        else:
            prepared = (context, form, plan)
    if prepared is not None:
        context, form, plan = prepared
        exploration: Exploration = app.state.exploration

        def recheck(db):
            current = db.get(ExplorationAsset, asset_id, populate_existing=True)
            if current is None or not current_asset(current, claim, version):
                raise HTTPException(409, "监控卡片已更新")
            return monitor_actor(db, current, at=queue.clock())

        callback = await exploration.prepare(context, form, recheck=recheck, saved_plan=plan,
                                             permission=SAVE, deadline=deadline)
    with queue.factory.begin() as db:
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
                        monitor_actor(db, row, at=queue.clock())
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
        if valid_until is not None:
            with statement_budget(db, valid_until):
                commit_with_budget(db, valid_until)


def current_asset(row: ExplorationAsset | None, claim: Claim, version: int) -> bool:
    return bool(row and row.workspace_id == claim.workspace_id and row.kind == "monitor"
                and row.status == "active" and row.version == version)


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    from anyio import run

    run(check_monitor, app, queue, claim)
