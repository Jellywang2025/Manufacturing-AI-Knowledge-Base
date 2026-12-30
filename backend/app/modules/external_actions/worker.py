"""消费已提交的外发记录。登记、网络、落回执是三个有界阶段。"""

import asyncio
from datetime import timedelta

from fastapi import FastAPI, HTTPException
from sqlalchemy.orm import Session

from app.infra.worker_queue import Claim, Queue, finish, ticks, utc_now
from app.modules.external_actions.access import compensation_owner
from app.modules.external_actions.models import Run, Step
from app.modules.external_actions.policy import release_step
from app.modules.external_actions.state import (
    TASK_KIND,
    control,
    encode_target,
    open_stop,
    operation,
    record,
    run_row,
    run_steps,
)
from app.modules.external_actions.transport import BUDGET, Result, invoke
from app.modules.system.audit import audit


def apply_receipt(db: Session, run: Run, steps: list[Step], step: Step, result: Result) -> None:
    step.status = result.status
    step.receipt_no = result.receipt
    step.error = result.error
    step.modified_at = result.modified_at
    step.fields = result.fields
    step.dispatch_until = None
    if result.status == "succeeded":
        step.owner_id = None
        step.owner_name = None
        if all(item.status == "succeeded" for item in steps):
            run.status = "completed"
            run.task_id = None
    else:
        run.status = "compensation"
        run.task_id = None
        owner = compensation_owner(db, run.workspace_id, run.source_department, run.source_owner)
        step.owner_id, step.owner_name = owner if owner is not None else (None, None)


def key(claim: Claim) -> tuple[int, str] | None:
    run_id, order_no = claim.payload.get("run_id"), claim.payload.get("order_no")
    if (
        claim.kind == TASK_KIND
        and type(run_id) is int
        and 0 < run_id <= 2_147_483_647
        and isinstance(order_no, str)
        and 0 < len(order_no.strip()) <= 120
    ):
        return run_id, order_no
    return None


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    event = key(claim)
    if event is None:
        with queue.factory.begin() as db:
            task = queue.owned(db, claim)
            if task is not None:
                audit(db, None, claim.workspace_id, "external.denied")
                finish(task, "FAILED", "外发事件缺少空间或原单键")
        return
    identifier, number = event
    while True:
        with queue.factory.begin() as db:
            task = queue.owned(db, claim)
            if task is None:
                return
            try:
                run = run_row(db, claim.workspace_id, identifier, lock=True)
            except HTTPException:
                audit(db, None, claim.workspace_id, "external.denied", identifier)
                finish(task, "FAILED", "外发事件原单不存在")
                return
            if run.order_no != number:
                audit(db, None, claim.workspace_id, "external.denied", identifier)
                finish(task, "FAILED", "外发事件原单不匹配")
                return
            if run.task_id != claim.id or run.status not in {"queued", "running"}:
                finish(task, "SUCCEEDED")
                return
            steps = run_steps(db, run)
            active = next((entry for entry in steps if entry.status == "dispatching"), None)
            if active is not None:
                apply_receipt(
                    db, run, steps, active, Result("unknown", error="派发进程中断，待按单核对")
                )
                run.version += 1
                record(db, run, steps, "interrupted", None, active)
                finish(task, "SUCCEEDED")
                return
            step = next((entry for entry in steps if entry.status == "pending"), None)
            if step is None:
                finish(task, "FAILED", "找不到可派发步骤")
                return
            try:
                current = control(db, run.workspace_id, lock=True)
                target, binding_version = release_step(db, app, current, run, step)
            except HTTPException:
                run.version += 1
                open_stop(db, app.state.stops, run, steps, "原会话、订单、目标授权或控制配置已变化")
                record(db, run, steps, "stopped", None, step)
                finish(task, "SUCCEEDED")
                return
            step_id = step.id
            step.status = "dispatching"
            step.attempt += 1
            attempt = step.attempt
            step.dispatch_until = utc_now() + timedelta(seconds=BUDGET + 5)
            step.target_snapshot = encode_target(app.state.credential_cipher, target)
            if binding_version is not None:
                source = target.settings["datasource_id"]
                assert isinstance(source, int)
                step.datasource_id, step.datasource_version = source, binding_version
                step.fingerprint = target.fingerprint
            run.status = "running"
            run.version += 1
            task.lease_until = ticks(queue.clock()) + max(queue.lease_ms, int((BUDGET + 2) * 1000))
            record(db, run, steps, "dispatching", None, step)
            outbound = operation(run, step)

        def fence(step_id: int = step_id, attempt: int = attempt) -> None:
            # 令牌和只读能力准备可能耗时。在真正 POST 之前再次跨事务核对。
            with queue.factory.begin() as db:
                if queue.owned(db, claim) is None:
                    raise HTTPException(409, "派发租约已失效")
                row = run_row(db, claim.workspace_id, identifier, lock=True)
                entry = db.get_one(Step, step_id, populate_existing=True)
                if (
                    row.task_id != claim.id
                    or entry.attempt != attempt
                    or entry.status != "dispatching"
                ):
                    raise HTTPException(409, "派发登记已变更")
                current = control(db, row.workspace_id, lock=True)
                release_step(db, app, current, row, entry)

        try:
            result = asyncio.run(invoke(app, target, "send", outbound, before_send=fence))
        except HTTPException:
            result = None

        with queue.factory.begin() as db:
            task = queue.owned(db, claim)
            if task is None:
                # 续领者会把尚未确认的派发变为 unknown，禁止重送。
                return
            run = run_row(db, claim.workspace_id, identifier, lock=True)
            steps = run_steps(db, run)
            step = next(entry for entry in steps if entry.id == step_id)
            if run.task_id != claim.id or step.status != "dispatching" or step.attempt != attempt:
                finish(task, "FAILED", "外发登记已更新")
                return
            run.version += 1
            if result is None:
                step.status = "pending"
                step.dispatch_until = None
                open_stop(db, app.state.stops, run, steps, "外发前复查未通过，未发出当前步骤")
                record(db, run, steps, "stopped", None, step)
            else:
                apply_receipt(db, run, steps, step, result)
                record(db, run, steps, "receipt", None, step)
            if run.status != "running":
                finish(task, "SUCCEEDED")
                return
