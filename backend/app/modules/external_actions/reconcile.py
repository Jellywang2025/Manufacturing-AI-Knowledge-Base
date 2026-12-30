"""M6 财务按单查证与安全单步补办。"""

from asyncio import timeout
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.db import Database
from app.infra.worker_queue import utc_now
from app.modules.external_actions.access import RECONCILE, Reconciler, actor, denied
from app.modules.external_actions.connector_service import version_is
from app.modules.external_actions.models import Run, Step
from app.modules.external_actions.policy import release_step
from app.modules.external_actions.schemas import ReconcileInput
from app.modules.external_actions.state import (
    control,
    decode_target,
    open_stop,
    operation,
    record,
    run_order,
    run_row,
    run_steps,
    run_view,
)
from app.modules.external_actions.transport import BUDGET, Result, invoke
from app.modules.external_actions.worker import apply_receipt
from app.modules.system.models import as_utc
from app.modules.system.schemas import Id
from app.spec07_ports import JsonObject

router = APIRouter(prefix="/external-actions", tags=["受控外部动作"])


def locked_step(
    db: Session,
    context: PermissionContext,
    run_id: int,
    step_id: int,
) -> tuple[Run, list[Step], Step, PermissionContext]:
    run = run_row(db, context.selected_workspace(), run_id, lock=True)
    current = actor(db, context, RECONCILE)
    run_order(db, run, current, same_fact=False)
    steps = run_steps(db, run)
    step = next((entry for entry in steps if entry.id == step_id), None)
    if step is None:
        raise HTTPException(404, "找不到该动作的步骤")
    return run, steps, step, current


@router.post("/runs/{run_id}/steps/{step_id}/reconcile")
async def reconcile(
    run_id: Id,
    step_id: Id,
    form: ReconcileInput,
    request: Request,
    db: Database,
    context: Reconciler,
) -> JsonObject:
    app = request.app
    try:
        run, steps, step, current = locked_step(db, context, run_id, step_id)
        version_is(run.version, form.version)
        if (
            run.status != "compensation"
            or step.status not in {"failed", "unknown"}
            or not step.target_snapshot
        ):
            raise HTTPException(409, "此步骤当前不在待核平状态")
        if step.dispatch_until is not None and as_utc(step.dispatch_until) > utc_now():
            raise HTTPException(409, "此步骤正在核查，请刷新后重试")
        target = decode_target(app.state.credential_cipher, step.target_snapshot)
        # 过期的人工派发登记可能意味着进程在发送后中断。此时只允许读回。
        retryable = (
            form.action == "retry"
            and step.status == "failed"
            and step.dispatch_until is None
            and step.action in {"kingdee_draft", "bitable_write"}
        )
        if retryable:
            release_step(db, app, control(db, run.workspace_id, lock=True), run, step)
        if step.dispatch_until is not None:
            step.status = "unknown"
        step.dispatch_until = utc_now() + timedelta(seconds=BUDGET + 5)
        run.version += 1
        reservation = run.version
        record(db, run, steps, "rechecking", current.user_id, step)
        outbound = operation(run, step)
        db.commit()

        resent = False
        gated = False
        try:
            async with timeout(BUDGET):
                result = await invoke(app, target, "check", outbound)
                resent = retryable and result.status == "empty"
                if resent:

                    def fence() -> None:
                        with app.state.session_factory.begin() as session:
                            row, _, entry, _ = locked_step(session, context, run_id, step_id)
                            version_is(row.version, reservation)
                            current_control = control(session, row.workspace_id, lock=True)
                            release_step(session, app, current_control, row, entry)

                    try:
                        result = await invoke(app, target, "send", outbound, before_send=fence)
                    except HTTPException:
                        # 发送前撤权或熔断，保留原步骤结论。
                        gated = True
        except TimeoutError:
            result = Result("unknown", error="核查超时取消，待按单核对")

        # 最终提交复查原会话、岗位交集、原单行域和操作版本。
        run, steps, step, current = locked_step(db, context, run_id, step_id)
        version_is(run.version, reservation)
        if result.status == "succeeded" or (resent and not gated):
            apply_receipt(db, run, steps, step, result)
            if resent and not gated:
                step.attempt += 1
        else:
            step.dispatch_until = None
            step.error = result.error
        run.version += 1
        if result.status == "succeeded" and any(entry.status == "pending" for entry in steps):
            open_stop(db, app.state.stops, run, steps, "异常步骤已核平，后续未派发步骤须重新拍板")
        record(
            db,
            run,
            steps,
            "reconciled" if result.status == "succeeded" else "still_pending",
            current.user_id,
            step,
        )
        response = run_view(run, steps)
        db.commit()
        return response
    except HTTPException:
        denied(request, db, context, run_id)
        raise
