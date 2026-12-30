"""按公司业务日通过既有队列重查有效监控卡，不使用原会话令牌或执行命令。"""

from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from app.infra.worker_queue import Claim, Queue, enqueue, finish
from app.modules.exploration.asset_paths import next_business_day, saved_input
from app.modules.exploration.models import ExplorationAsset
from app.modules.exploration.planning import READ, SAVE
from app.modules.exploration.reads import expired
from app.modules.exploration.service import Exploration
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.system.audit import audit
from app.web_authority import WebAuthority

KIND = "exploration_monitor"
AUDIT_ACTION = "exploration.monitor.run"


def schedule(app: FastAPI, queue: Queue) -> None:
    now = queue.clock()
    with queue.factory.begin() as db:
        due = db.scalars(select(ExplorationAsset).where(
            ExplorationAsset.kind == "monitor", ExplorationAsset.status == "active",
            ExplorationAsset.next_run_at <= now,
        ).order_by(ExplorationAsset.next_run_at, ExplorationAsset.id).limit(50).with_for_update(skip_locked=True))
        for row in due:
            enqueue(db, row.workspace_id, KIND, {"asset": row.id, "version": row.version}, now=now)
            row.next_run_at = next_business_day(now)


async def check_monitor(app: FastAPI, queue: Queue, claim: Claim) -> None:
    asset_id, version = claim.payload.get("asset"), claim.payload.get("version")
    if not isinstance(asset_id, int) or not isinstance(version, int):
        queue.fail(claim, "INVALID_MONITOR", retryable=False)
        return
    now = queue.clock()
    status = "restricted"
    prepared = None
    with queue.factory() as db:
        row = db.get(ExplorationAsset, asset_id)
        if not current_asset(row, claim, version):
            queue.succeed(claim)
            return
        assert row is not None
        try:
            authority = WebAuthority.model_validate(row.path.get("authority"))
            if authority.workspace_id != row.workspace_id or authority.user_id != row.actor_id:
                raise HTTPException(403, "当前监控授权无效")
            context = authority.recheck(db)
            if not context.allows(READ) or not context.allows(SAVE):
                raise HTTPException(403, "经营监控授权已变化")
            form, plan = saved_input(row, now.astimezone(BUSINESS_TZ).date())
        except (HTTPException, ValueError):
            pass
        else:
            prepared = (authority, context, form, plan)
    if prepared is not None:
        authority, context, form, plan = prepared
        try:
            exploration: Exploration = app.state.exploration
            callback = await exploration.prepare(context, form, recheck=authority.recheck, saved_plan=plan)
            with queue.factory() as db:
                value = callback(db)
                status = str(value["status"])
        except HTTPException as error:
            status = "restricted" if error.status_code in {401, 403, 404} else "changed"
        except Exception as error:
            if not expired(error):
                raise
            status = "timeout"
    with queue.factory.begin() as db:
        task = queue.owned(db, claim)
        if task is None:
            return
        row = db.get(ExplorationAsset, asset_id, with_for_update=True)
        if row is not None and current_asset(row, claim, version):
            row.last_run_at = now
            row.last_run_status = status
            audit(db, row.actor_id, row.workspace_id, AUDIT_ACTION, row.id, after={"status": status})
        finish(task, "SUCCEEDED")


def current_asset(row: ExplorationAsset | None, claim: Claim, version: int) -> bool:
    return bool(row and row.workspace_id == claim.workspace_id and row.kind == "monitor"
                and row.status == "active" and row.version == version)


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    from anyio import run

    run(check_monitor, app, queue, claim)
