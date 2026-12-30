"""M6 财务按单查证与安全单步补办。"""

from asyncio import timeout
from dataclasses import dataclass
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.worker_queue import limit_lock_wait, lock_timed_out, utc_now
from app.modules.external_actions.access import (
    RECONCILE,
    AsyncWeb,
    actor,
    denied,
    short_fence,
    threaded_db,
)
from app.modules.external_actions.connector_service import version_is
from app.modules.external_actions.models import Run, Step
from app.modules.external_actions.policy import release_step
from app.modules.external_actions.schemas import ReconcileInput
from app.modules.external_actions.state import (
    control,
    decode_target,
    fresh_absence,
    hold_stop,
    operation,
    record,
    run_order,
    run_steps,
    run_view,
    scoped_run,
)
from app.modules.external_actions.transport import BUDGET, Outbound, Result, Target, invoke
from app.modules.external_actions.worker import apply_receipt
from app.modules.system.models import as_utc
from app.modules.system.schemas import Id
from app.spec07_ports import JsonObject

router = APIRouter(prefix="/external-actions", tags=["受控外部动作"])


@dataclass(frozen=True)
class Reservation:
    target: Target
    outbound: Outbound
    version: int
    attempt: int
    retryable: bool
    known_unsent: bool


def locked_step(
    db: Session,
    context: PermissionContext,
    run_id: int,
    step_id: int,
) -> tuple[Run, list[Step], Step]:
    run = scoped_run(db, context, RECONCILE, run_id, lock=True)
    steps = run_steps(db, run)
    step = next((entry for entry in steps if entry.id == step_id), None)
    if step is None:
        raise HTTPException(404, "找不到该动作的步骤")
    return run, steps, step


def check_actor(db: Session, run: Run, context: PermissionContext) -> PermissionContext:
    current = actor(db, context, RECONCILE)
    run_order(db, run, current, same_fact=False, lock_source=False)
    return current


@router.post("/runs/{run_id}/steps/{step_id}/reconcile")
async def reconcile(
    run_id: Id,
    step_id: Id,
    form: ReconcileInput,
    request: Request,
    context: AsyncWeb,
) -> JsonObject:
    app = request.app
    if context.is_fde_admin or not context.allows(RECONCILE):
        raise HTTPException(403, "当前账号无权核平此动作")

    def reserve(db: Session) -> Reservation:
        limit_lock_wait(db)
        run, steps, step = locked_step(db, context, run_id, step_id)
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
        known_unsent = step.status == "failed" and step.dispatch_until is None
        retryable = form.action == "retry" and (
            known_unsent
            or (step.status == "unknown" and step.dispatch_until is None and fresh_absence(step))
        )
        if retryable:
            current_control = control(db, run.workspace_id, lock=True)
            latest, _ = release_step(db, app, current_control, run, step)
            if latest != target:
                raise HTTPException(409, "目标凭据已变更，请重算确认后再派发")
        run_order(db, run, context, same_fact=False)
        current = check_actor(db, run, context)
        if step.dispatch_until is not None:
            step.status = "unknown"
            step.absence_confirmed_at = None
        step.dispatch_until = utc_now() + timedelta(seconds=BUDGET + 5)
        run.version += 1
        record(db, run, steps, "rechecking", current.user_id, step)
        reserved = Reservation(
            target, operation(run, step), run.version, step.attempt, retryable, known_unsent
        )
        db.commit()
        return reserved

    def fenced(
        db: Session, reservation: Reservation, *, absence: str | None = None,
    ) -> None:
        run, _, step = locked_step(db, context, run_id, step_id)
        version_is(run.version, reservation.version)
        if (
            run.status != "compensation"
            or step.status not in {"failed", "unknown"}
            or step.attempt != reservation.attempt
            or operation(run, step) != reservation.outbound
            or not step.target_snapshot
            or decode_target(app.state.credential_cipher, step.target_snapshot) != reservation.target
            or step.dispatch_until is None or as_utc(step.dispatch_until) <= utc_now()
        ):
            raise HTTPException(409, "核查登记已过期")
        if absence is not None:
            current_control = control(db, run.workspace_id, lock=True)
            latest, _ = release_step(db, app, current_control, run, step)
            if latest != reservation.target:
                raise HTTPException(409, "外部目标已变化")
        run_order(db, run, context, same_fact=False)
        current = check_actor(db, run, context)
        if as_utc(step.dispatch_until) <= utc_now():
            raise HTTPException(409, "等待授权期间核查登记已过期")
        if absence is not None:
            if not (
                reservation.retryable
                and (
                    (step.status == "failed" and reservation.known_unsent and absence in {"empty", "absent"})
                    or (step.status == "unknown" and absence == "absent" and fresh_absence(step))
                )
            ):
                raise HTTPException(409, "缺少有效的未发送证据，请重新查证")
            # 写前先提交未知登记。即使 HTTP 进程退出也只允许后续查证。
            step.status = "unknown"
            step.absence_confirmed_at = None
            step.attempt += 1
            run.version += 1
            record(db, run, run_steps(db, run), "retrying", current.user_id, step)

    def settle(
        db: Session, reservation: Reservation, result: Result, *, resend: bool
    ) -> JsonObject:
        limit_lock_wait(db)
        run, steps, step = locked_step(db, context, run_id, step_id)
        dispatched = resend and step.attempt == reservation.attempt + 1
        version_is(run.version, reservation.version + int(dispatched))
        if step.attempt != reservation.attempt + int(dispatched):
            raise HTTPException(409, "核查或补办登记已变化")
        run_order(db, run, context, same_fact=False)
        current = check_actor(db, run, context)
        if result.status == "succeeded" or dispatched:
            apply_receipt(db, run, steps, step, result)
        else:
            step.dispatch_until = None
            step.error = result.error
            step.absence_confirmed_at = utc_now() if result.status == "absent" else None
        run.version += 1
        if result.status == "succeeded" and any(entry.status == "pending" for entry in steps):
            hold_stop(db, app.state.stops, run, steps, "异常步骤已核平，后续未派发步骤须重新拍板")
        record(
            db,
            run,
            steps,
            {"succeeded": "reconciled", "absent": "absence_confirmed"}.get(
                result.status, "still_pending"
            ),
            current.user_id,
            step,
        )
        response = run_view(run, steps)
        db.commit()
        return response

    try:
        reservation = await threaded_db(request, reserve)

        def read_fence() -> None:
            short_fence(app, lambda db: fenced(db, reservation))

        resend = False
        try:
            async with timeout(BUDGET):
                result = await invoke(
                    app, reservation.target, "check", reservation.outbound, before_check=read_fence
                )
                evidence = result.status
                resend = reservation.retryable and (
                    evidence == "absent" or (reservation.known_unsent and evidence == "empty")
                )
                if resend:

                    def write_fence() -> None:
                        short_fence(app, lambda db: fenced(db, reservation, absence=evidence))

                    try:
                        result = await invoke(
                            app,
                            reservation.target,
                            "send",
                            reservation.outbound,
                            before_send=write_fence,
                        )
                    except HTTPException:
                        result = Result("unknown", error="核查后授权已变化，未安排补发")
        except TimeoutError:
            result = Result("unknown", error="核查超时取消，待按单核对")
        return await threaded_db(request, lambda db: settle(db, reservation, result, resend=resend))
    except HTTPException:
        await threaded_db(request, lambda db: denied(request, db, context, run_id))
        raise
    except OperationalError as error:
        if not lock_timed_out(error):
            raise
        await threaded_db(request, lambda db: denied(request, db, context, run_id))
        raise HTTPException(409, "外部动作暂被占用，请刷新后按单查证") from None
