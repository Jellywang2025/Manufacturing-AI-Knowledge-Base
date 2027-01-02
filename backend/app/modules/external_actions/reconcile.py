"""M6 财务按单查证与安全单步补办。"""

from asyncio import timeout
from dataclasses import dataclass
from datetime import datetime, timedelta
from logging import getLogger

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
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
from app.modules.external_actions.connector_service import target_for, version_is
from app.modules.external_actions.models import Connector, Run, Step
from app.modules.external_actions.policy import release_step, valid_connector
from app.modules.external_actions.schemas import ReconcileInput
from app.modules.external_actions.state import (
    clear_absence,
    decode_target,
    encode_target,
    fresh_absence,
    hold_stop,
    operation,
    record,
    reviewing_absence,
    run_order,
    run_steps,
    run_view,
    scoped_run,
)
from app.modules.external_actions.transport import (
    ABSENCE_TARGETS,
    BUDGET,
    Outbound,
    Result,
    Target,
    can_check_bound_target,
    invoke,
)
from app.modules.external_actions.worker import apply_receipt
from app.modules.system.models import as_utc
from app.modules.system.schemas import Id
from app.spec07_ports import JsonObject

router = APIRouter(prefix="/external-actions", tags=["受控外部动作"])


@dataclass(frozen=True)
class Reservation:
    target: Target
    read_target: Target
    outbound: Outbound
    version: int
    attempt: int
    retryable: bool
    known_unsent: bool
    until: datetime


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
        refresh_review = (
            run.status == "stop"
            and run.m6_review_required
            and form.action == "check"
            and reviewing_absence(step)
        )
        if (
            (run.status != "compensation" and not refresh_review)
            or step.status not in {"failed", "unknown"}
            or not step.target_snapshot
        ):
            raise HTTPException(409, "此步骤当前不在待核平状态")
        if step.dispatch_until is not None and as_utc(step.dispatch_until) > utc_now():
            raise HTTPException(409, "此步骤正在核查，请刷新后重试")
        target = decode_target(app.state.credential_cipher, step.target_snapshot)
        known_unsent = step.status == "failed" and step.dispatch_until is None
        read_target = lookup_target(db, run, step, target)
        retryable = form.action == "retry" and not run.m6_review_required and read_target == target and (
            known_unsent
            or (step.status == "unknown" and step.dispatch_until is None and fresh_absence(step))
        )
        run_order(db, run, context, same_fact=False)
        current = check_actor(db, run, context)
        if refresh_review:
            app.state.stops.retire(db, run.workspace_id, "external", str(run.id))
            run.status = "compensation"
            run.proposal_id = run.approval = run.stop_reason = None
            clear_absence(step)
        if step.dispatch_until is not None:
            step.status = "unknown"
            clear_absence(step)
        until = utc_now() + timedelta(seconds=BUDGET + 5)
        step.dispatch_until = until
        run.version += 1
        record(db, run, steps, "rechecking", current.user_id, step)
        reserved = Reservation(
            target, read_target, operation(run, step), run.version, step.attempt,
            retryable, known_unsent, until,
        )
        db.commit()
        return reserved

    def release_check(db: Session, check: Reservation) -> None:
        # 只撤销本次未进入派发的查证占位。写前登记已推进版本和次数，必须保留未知态。
        try:
            limit_lock_wait(db)
            run = db.scalar(select(Run).where(
                Run.id == run_id, Run.workspace_id == context.selected_workspace(),
                Run.version == check.version, Run.status == "compensation",
            ).with_for_update(nowait=True))
            if run is None:
                return
            step = db.scalar(select(Step).where(
                Step.workspace_id == run.workspace_id, Step.run_id == run.id,
                Step.id == step_id, Step.attempt == check.attempt, Step.status.in_(("failed", "unknown")),
            ))
            if step and step.dispatch_until and as_utc(step.dispatch_until) == as_utc(check.until):
                step.dispatch_until = None
                db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            getLogger(__name__).warning("查证占位待到期释放 %s", type(exc).__name__)

    def lookup_target(db: Session, run: Run, step: Step, original: Target) -> Target:
        if original.kind not in ABSENCE_TARGETS:
            return original
        connector = db.scalar(
            select(Connector)
            .where(Connector.workspace_id == run.workspace_id, Connector.id == step.connector_id)
            .execution_options(populate_existing=True)
        )
        if connector is not None and valid_connector(connector, connector.version, step.action):
            try:
                target, _ = target_for(db, app.state.credential_cipher, connector, established=True)
                if can_check_bound_target(original, target):
                    return target
            except (HTTPException, ValueError):
                pass
        return original

    def fenced(
        db: Session, reservation: Reservation, *, absence: str | None = None,
        destination: Target | None = None,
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
            latest, _ = release_step(
                db, app, run, step, before_control=lambda: check_actor(db, run, context)
            )
            if destination is None or latest != reservation.target or destination != latest:
                raise HTTPException(409, "外部目标已变化")
        else:
            if lookup_target(db, run, step, reservation.target) != reservation.read_target:
                raise HTTPException(409, "查证配置已变化，请重新核对")
            run_order(db, run, context, same_fact=False)
            check_actor(db, run, context)
        if as_utc(step.dispatch_until) <= utc_now():
            raise HTTPException(409, "等待授权期间核查登记已过期")
        if absence is not None:
            assert destination is not None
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
            clear_absence(step)
            step.target_snapshot = encode_target(app.state.credential_cipher, destination)
            step.attempt += 1
            run.version += 1
            record(db, run, run_steps(db, run), "retrying", context.user_id, step)

    def settle(
        db: Session, reservation: Reservation, result: Result, *, resend: bool
    ) -> JsonObject:
        limit_lock_wait(db)
        run, steps, step = locked_step(db, context, run_id, step_id)
        dispatched = resend and step.attempt == reservation.attempt + 1
        version_is(run.version, reservation.version + int(dispatched))
        if step.attempt != reservation.attempt + int(dispatched):
            raise HTTPException(409, "核查或补办登记已变化")
        if dispatched and result.status in {"absent", "empty"}:
            result = Result("unknown", error="补办已登记，待重新查证回执")
        run_order(db, run, context, same_fact=False)
        current = check_actor(db, run, context)
        if result.status == "succeeded" or dispatched:
            apply_receipt(db, run, steps, step, result)
        else:
            step.dispatch_until = None
            step.error = result.error
            if result.status == "absent":
                step.absence_confirmed_at = utc_now()
                step.absence_target_snapshot = encode_target(
                    app.state.credential_cipher, reservation.read_target
                )
            else:
                clear_absence(step)
        run.version += 1
        if (
            result.status == "succeeded"
            and not any(entry.status in {"failed", "unknown"} for entry in steps)
            and any(entry.status == "pending" for entry in steps)
        ):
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

    registered: Reservation | None = None
    try:
        reservation = await threaded_db(request, reserve)
        registered = reservation

        def read_fence() -> None:
            short_fence(app, lambda db: fenced(db, reservation))

        resend = False
        try:
            async with timeout(BUDGET):
                result = await invoke(
                    app, reservation.read_target, "check", reservation.outbound, before_check=read_fence
                )
                evidence = result.status
                resend = reservation.retryable and (
                    evidence == "absent" or (reservation.known_unsent and evidence == "empty")
                )
                if resend:

                    def write_fence(destination: Target) -> None:
                        short_fence(
                            app, lambda db: fenced(db, reservation, absence=evidence, destination=destination)
                        )

                    try:
                        result = await invoke(
                            app,
                            reservation.target,
                            "send",
                            reservation.outbound,
                            before_dispatch=write_fence,
                        )
                    except HTTPException as failure:
                        if failure.status_code == 503:
                            raise
                        result = Result(evidence, error="核查后授权已变化，未安排补发")
        except TimeoutError:
            result = Result("unknown", error="核查超时取消，待按单核对")
        return await threaded_db(request, lambda db: settle(db, reservation, result, resend=resend))
    except HTTPException as error:
        unavailable = error.status_code == 503
        await threaded_db(request, lambda db: denied(request, db, context, run_id, ledger_unavailable=unavailable))
        if unavailable and registered is not None:
            await threaded_db(request, lambda db: release_check(db, registered))
        raise
    except OperationalError as error:
        if not lock_timed_out(error):
            raise
        await threaded_db(request, lambda db: denied(request, db, context, run_id))
        raise HTTPException(409, "外部动作暂被占用，请刷新后按单查证") from None
