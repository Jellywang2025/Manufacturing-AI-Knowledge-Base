"""只读数据源计划及真实落仓入口。"""

from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import CredentialCipher
from app.core.policy import PermissionContext, background_web_context, require_fresh_web_authority
from app.infra.worker_queue import Claim, Queue, Task, enqueue, finish, ticks, utc_now
from app.modules.ingestion import connectors_bitable as bitable
from app.modules.ingestion import datasources as sources
from app.modules.ingestion.loader_raw import land_scheduled_batch
from app.modules.ingestion.models import DatasourceSchedule
from app.modules.ingestion.schemas import ScheduleInput, ScheduleView, SyncInput
from app.modules.system.service import audit, lock_organization

CONFIGURE = "ingestion:datasource:create"
SYNC = "ingestion:datasource:sync"


def require_schedule_permissions(context: PermissionContext) -> None:
    if context.credential_type != "web" or not all(context.allows(p) for p in (CONFIGURE, SYNC)):
        raise HTTPException(403, "配置同步计划须同时具备数据源配置与同步权限")


def view(
    db: Session, cipher: CredentialCipher, plan: DatasourceSchedule,
) -> ScheduleView:
    last = db.get(Task, plan.last_task_id) if plan.last_task_id is not None else None
    return ScheduleView(
        enabled=plan.enabled,
        interval_seconds=plan.interval_seconds,
        sync=SyncInput.model_validate_json(cipher.decrypt(plan.sync_encrypted)),
        version=plan.version,
        next_run_at=datetime.fromtimestamp(plan.next_run_at / 1000, UTC) if plan.next_run_at is not None else None,
        last_run_status=last.state if last else None,
        last_batch_id=int(last.result["batch_id"]) if last and last.result else None,
    )


def get(
    db: Session, context: PermissionContext, cipher: CredentialCipher, datasource_id: int,
) -> ScheduleView:
    require_schedule_permissions(context)
    workspace = context.selected_workspace()
    sources.source_for(db, workspace, datasource_id)
    plan = db.scalar(select(DatasourceSchedule).where(
        DatasourceSchedule.workspace_id == workspace, DatasourceSchedule.datasource_id == datasource_id,
    ))
    if plan is None:
        raise HTTPException(404, "同步计划不存在")
    return view(db, cipher, plan)


def configure(
    db: Session, context: PermissionContext, cipher: CredentialCipher,
    datasource_id: int, payload: ScheduleInput,
) -> ScheduleView:
    require_schedule_permissions(context)
    workspace = context.selected_workspace()
    lock_organization(db, workspace)
    actor = require_fresh_web_authority(db, context, CONFIGURE)
    require_schedule_permissions(background_web_context(
        db, workspace, actor.id, auth_version=context.web_auth_version,
    ))
    source = sources.source_for(db, workspace, datasource_id, lock=True)
    try:
        sources.validate_sync(sources.snapshot(source, cipher), payload.sync)
    except ValueError:
        raise HTTPException(422, "请检查只读查询、落仓目标和源库配置") from None
    plan = db.get(DatasourceSchedule, source.id, with_for_update=True)
    before = None
    if plan is None:
        plan = DatasourceSchedule(datasource_id=source.id, workspace_id=workspace, version=0)
        db.add(plan)
    else:
        before = {
            "enabled": plan.enabled, "interval_seconds": plan.interval_seconds,
            "version": plan.version, "actor_id": plan.actor_id,
        }
        if all((
            plan.actor_id == actor.id,
            plan.enabled == payload.enabled,
            plan.interval_seconds == payload.interval_seconds,
            SyncInput.model_validate_json(cipher.decrypt(plan.sync_encrypted)) == payload.sync,
        )):
            return view(db, cipher, plan)
    plan.actor_id = actor.id
    plan.sync_encrypted = cipher.encrypt(payload.sync.model_dump_json())
    plan.enabled = payload.enabled
    plan.interval_seconds = payload.interval_seconds
    plan.version += 1
    plan.next_run_at = (
        ticks(utc_now()) + payload.interval_seconds * 1000 if payload.enabled else None
    )
    audit(db, actor.id, workspace, "ingestion.datasource.schedule.update", source.id, before=before,
          after={
              "enabled": plan.enabled, "interval_seconds": plan.interval_seconds,
              "version": plan.version, "actor_id": plan.actor_id,
          })
    db.commit()
    return view(db, cipher, plan)


def queue_due(queue: Queue) -> None:
    clock = queue.clock()
    now = ticks(clock)
    with queue.factory.begin() as db:
        plans = db.scalars(
            select(DatasourceSchedule)
            .outerjoin(Task, Task.id == DatasourceSchedule.last_task_id)
            .where(
                DatasourceSchedule.enabled, DatasourceSchedule.next_run_at <= now,
                (Task.id.is_(None) | Task.state.not_in(("QUEUED", "RUNNING"))),
            ).order_by(DatasourceSchedule.next_run_at, DatasourceSchedule.datasource_id)
            .limit(16).with_for_update(of=DatasourceSchedule, skip_locked=True)
        ).all()
        for plan in plans:
            last = db.get(Task, plan.last_task_id) if plan.last_task_id is not None else None
            if last is not None and last.state in {"QUEUED", "RUNNING"}:
                continue
            plan.last_task_id = enqueue(db, plan.workspace_id, "datasource_sync", {
                "datasource_id": plan.datasource_id, "version": plan.version,
                "due_at": plan.next_run_at,
            }, now=clock)
            plan.next_run_at = now + plan.interval_seconds * 1000


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    datasource_id = int(claim.payload["datasource_id"])
    workspace = claim.workspace_id
    cipher: CredentialCipher = app.state.credential_cipher

    def current(db: Session, *, lock: bool = False) -> tuple[DatasourceSchedule, PermissionContext]:
        if lock:
            lock_organization(db, workspace)
        query = select(DatasourceSchedule).where(
            DatasourceSchedule.workspace_id == workspace,
            DatasourceSchedule.datasource_id == datasource_id,
            DatasourceSchedule.enabled,
            DatasourceSchedule.version == claim.payload["version"],
            DatasourceSchedule.last_task_id == claim.id,
        ).execution_options(populate_existing=True)
        plan = db.scalar(query.with_for_update(read=True) if lock else query)
        if plan is None:
            raise HTTPException(409, "同步计划已失效")
        context = background_web_context(db, workspace, plan.actor_id)
        if lock:
            require_fresh_web_authority(db, context, SYNC)
        require_schedule_permissions(context)
        return plan, context

    with queue.factory() as db:
        plan, context = current(db)
        source = sources.snapshot(sources.source_for(db, workspace, datasource_id), cipher)
        config = SyncInput.model_validate_json(cipher.decrypt(plan.sync_encrypted))
        start = sources.cursor_for(source, config)
    try:
        grid, advance = sources.read_source(
            app.state.settings, source, config, start, local_fixture=context.is_fde_admin,
        )
    except ValueError:
        queue.fail(claim, "只读源查询失败，请检查数据源和查询配置", retryable=True)
        return
    with queue.factory.begin() as db:
        current(db, lock=True)
        sources.check_source_write(db, source, config, start, advance, publish=False)
        batch = sources.make_batch(source, config, start, cipher, end=advance)

        def authorize_write() -> None:
            current(db, lock=True)
            sources.check_source_write(db, source, config, start, advance)
            task = queue.owned(db, claim)
            if task is None:
                raise HTTPException(409, "同步任务租约已失效")
            task.result = {"batch_id": batch.id}
            finish(task, "SUCCEEDED")

        land_scheduled_batch(
            db, context, batch, grid, config.doc_no_column or (
                "feishu_record_id" if source.options else None
            ), authorize_write, writer=bitable.land if source.options else None,
        )
