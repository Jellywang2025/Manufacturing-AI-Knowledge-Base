"""消费已提交的外发记录。登记、网络、落回执是三个有界阶段。"""

import asyncio
from datetime import timedelta

from fastapi import FastAPI, HTTPException
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.infra.worker_queue import (
    Claim,
    Queue,
    Task,
    finish,
    limit_lock_wait,
    lock_timed_out,
    ticks,
    utc_now,
)
from app.modules.external_actions.access import compensation_owner, short_fence
from app.modules.external_actions.connector_service import verification_failed
from app.modules.external_actions.models import Run, Step
from app.modules.external_actions.policy import release_step
from app.modules.external_actions.state import (
    TASK_KIND,
    clear_absence,
    encode_target,
    hold_stop,
    mirror_audit,
    operation,
    record,
    run_row,
    run_steps,
)
from app.modules.external_actions.transport import (
    BUDGET,
    Result,
    Target,
    invoke,
)
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.system.models import as_utc


def apply_receipt(db: Session, run: Run, steps: list[Step], step: Step, result: Result) -> None:
    step.status = result.status
    step.receipt_no = result.receipt
    step.error = result.error
    step.modified_at = result.modified_at
    step.fields = result.fields
    step.dispatch_until = None
    clear_absence(step)
    if not any(item.status in {"failed", "unknown"} for item in steps):
        run.m6_review_required = False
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


def owns_event(task: Task | None, claim: Claim, run_id: int, order_no: str) -> bool:
    return (
        task is not None
        and task.workspace_id == claim.workspace_id
        and task.kind == TASK_KIND
        and task.payload.get("run_id") == run_id
        and task.payload.get("order_no") == order_no
    )


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    event = key(claim)
    if event is None:
        with queue.factory.begin() as db:
            limit_lock_wait(db)
            task = queue.owned(db, claim)
            if task is not None:
                finish(task, "FAILED", "外发事件缺少空间或原单键")
                mirror_audit(db, None, claim.workspace_id, "external.denied")
        return
    identifier, number = event
    while True:
        with queue.factory.begin() as db:
            limit_lock_wait(db)
            task = queue.owned(db, claim)
            if task is None:
                return
            if not owns_event(task, claim, identifier, number):
                finish(task, "FAILED", "外发事件登记已变化")
                return
            try:
                run = run_row(db, claim.workspace_id, identifier, lock=True)
            except HTTPException:
                finish(task, "FAILED", "外发事件原单不存在")
                mirror_audit(db, None, claim.workspace_id, "external.denied", identifier)
                return
            if run.order_no != number:
                finish(task, "FAILED", "外发事件原单不匹配")
                mirror_audit(db, None, claim.workspace_id, "external.denied", identifier)
                return
            if run.task_id != claim.id or run.status not in {"queued", "running"}:
                finish(task, "SUCCEEDED")
                return
            steps = run_steps(db, run)
            active = next((entry for entry in steps if entry.status == "dispatching"), None)
            if active is not None:
                run.version += 1
                if active.target_snapshot is None:
                    active.status, active.dispatch_until = "pending", None
                    hold_stop(db, app.state.stops, run, steps, "派发许可未登记，当前步骤未发出")
                else:
                    apply_receipt(
                        db, run, steps, active, Result("unknown", error="派发进程中断，待按单核对")
                    )
                record(db, run, steps, "interrupted", None, active)
                finish(task, "SUCCEEDED")
                return
            step = next((entry for entry in steps if entry.status == "pending"), None)
            if step is None:
                finish(task, "FAILED", "找不到可派发步骤")
                return
            try:
                with db.begin_nested():
                    target, binding_version = release_step(db, app, run, step)
            except (HTTPException, OperationalError) as error:
                if isinstance(error, OperationalError) and not lock_timed_out(error):
                    raise
                run.version += 1
                reason = (
                    "业务原单或目标暂被占用，当前步骤未派发"
                    if isinstance(error, OperationalError)
                    else "原会话、订单、目标授权或控制配置已变化"
                )
                hold_stop(db, app.state.stops, run, steps, reason)
                record(db, run, steps, "stopped", None, step)
                finish(task, "SUCCEEDED")
                return
            step_id = step.id
            step.status = "dispatching"
            step.attempt += 1
            attempt = step.attempt
            step.dispatch_until = utc_now() + timedelta(seconds=BUDGET + 5)
            step.target_snapshot = None
            if binding_version is not None:
                source = target.settings["datasource_id"]
                assert isinstance(source, int)
                step.datasource_id, step.datasource_version = source, binding_version
                step.fingerprint = target.fingerprint
            run.status = "running"
            run.version += 1
            version = run.version
            task.lease_until = ticks(queue.clock()) + max(queue.lease_ms, int((BUDGET + 2) * 1000))
            record(db, run, steps, "dispatching", None, step)
            outbound = operation(run, step)

        def fence(
            destination: Target,
            step_id: int = step_id,
            attempt: int = attempt,
            reserved=target,
            reserved_binding=binding_version,
            expected_version: int = version,
            expected_outbound=outbound,
        ) -> None:
            # 令牌和只读能力准备可能耗时。在真正 POST 之前再次跨事务核对。
            def check(db: Session) -> None:
                if not owns_event(queue.owned(db, claim), claim, identifier, number):
                    raise HTTPException(409, "派发租约已失效")
                row = run_row(db, claim.workspace_id, identifier, lock=True)
                entry = db.get(Step, step_id, populate_existing=True)
                if (
                    entry is None
                    or row.task_id != claim.id
                    or row.order_no != number
                    or row.status != "running"
                    or row.version != expected_version
                    or entry.run_id != row.id
                    or entry.workspace_id != row.workspace_id
                    or entry.attempt != attempt
                    or entry.status != "dispatching"
                    or entry.target_snapshot is not None
                    or entry.dispatch_until is None
                    or operation(row, entry) != expected_outbound
                ):
                    raise HTTPException(409, "派发登记已变更")
                latest, latest_binding = release_step(db, app, row, entry)
                if (latest, latest_binding) != (reserved, reserved_binding) or destination != latest:
                    raise HTTPException(409, "目标授权已变化，请重新核验")
                if (
                    as_utc(entry.dispatch_until) <= utc_now()
                    or not owns_event(queue.owned(db, claim), claim, identifier, number)
                ):
                    raise HTTPException(409, "派发租约已失效")
                entry.target_snapshot = encode_target(app.state.credential_cipher, destination)

            short_fence(app, check)

        try:
            result = asyncio.run(invoke(app, target, "send", outbound, before_dispatch=fence))
        except HTTPException:
            result = None

        with queue.factory.begin() as db:
            limit_lock_wait(db)
            task = queue.owned(db, claim)
            if task is None or not owns_event(task, claim, identifier, number):
                # 续领者会把尚未确认的派发变为 unknown，禁止重送。
                return
            run = run_row(db, claim.workspace_id, identifier, lock=True)
            steps = run_steps(db, run)
            step = next((entry for entry in steps if entry.id == step_id), None)
            if (
                step is None or run.task_id != claim.id or run.status != "running"
                or run.version != version or step.status != "dispatching" or step.attempt != attempt
                or step.workspace_id != run.workspace_id or operation(run, step) != outbound
            ):
                finish(task, "FAILED", "外发登记已更新")
                return
            run.version += 1
            if result is None or step.target_snapshot is None:
                if result is not None:
                    try:
                        with db.begin_nested():
                            lock_mapping(db, run.workspace_id)
                            verification_failed(
                                db, step.connector_id, step.connector_version, run.workspace_id
                            )
                    except OperationalError as error:
                        if not lock_timed_out(error):
                            raise
                step.status = "pending"
                step.dispatch_until = None
                hold_stop(db, app.state.stops, run, steps, "外发前复查未通过，未发出当前步骤")
                record(db, run, steps, "stopped", None, step)
            else:
                apply_receipt(db, run, steps, step, result)
                record(db, run, steps, "receipt", None, step)
            if run.status != "running":
                finish(task, "SUCCEEDED")
                return
