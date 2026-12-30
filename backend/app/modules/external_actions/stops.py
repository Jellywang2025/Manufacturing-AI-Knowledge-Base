"""人工拍板来源。外部 I/O 只能由已提交的队列消费。"""

from fastapi import FastAPI, HTTPException
from sqlalchemy import String, cast, false, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from app.core.policy import PermissionContext, current_web_operation_condition
from app.modules.external_actions.access import APPROVE, SUBMIT, actor
from app.modules.external_actions.models import Run, Step
from app.modules.external_actions.orders import order_scope
from app.modules.external_actions.policy import controlled_gate, step_target
from app.modules.external_actions.state import (
    control,
    decode_target,
    encode_target,
    protect,
    queue_run,
    record,
    restore,
    reviewing_absence,
    run_order,
    run_row,
    run_steps,
    stop_version,
)
from app.modules.external_actions.transport import Target, same_absence_destination
from app.spec07_ports import StopFacts


class ExternalStops:
    def __init__(self, app: FastAPI):
        self.app = app

    def visible(
        self,
        context: PermissionContext,
        object_id: ColumnElement[str],
        *,
        db: Session | None = None,
    ) -> ColumnElement[bool]:
        if db is None or context.is_fde_admin or not context.allows(APPROVE):
            return false()
        return (
            select(Run.id)
            .where(
                Run.workspace_id == context.selected_workspace(),
                cast(Run.id, String) == object_id,
                order_scope(db, context, require_unique=True),
                current_web_operation_condition(context, APPROVE),
            )
            .correlate_except(Run)
            .exists()
        )

    def load(
        self,
        db: Session,
        context: PermissionContext,
        object_id: str,
        *,
        lock: bool,
    ) -> StopFacts | None:
        if (
            context.is_fde_admin
            or not context.allows(APPROVE)
            or not object_id.isascii()
            or not object_id.isdecimal()
            or len(object_id) > 10
        ):
            return None
        try:
            workspace = context.selected_workspace()
            identifier = int(object_id)
            run = run_row(db, workspace, identifier)
            if run.status != "stop":
                return None
            run_order(db, run, context, lock_source=False)
            if lock:
                run = run_row(db, workspace, identifier, lock=True)
                if run.status != "stop":
                    return None
                run_order(db, run, context)
            steps = run_steps(db, run)
            if lock:
                for step in sorted(steps, key=lambda item: item.connector_id):
                    if step.status == "pending" or reviewing_absence(step):
                        try:
                            step_target(db, self.app.state.credential_cipher, run, step)
                        except HTTPException:
                            # 已停用或旧版目标仍可看见并驳回。批准时再次严格检查。
                            pass
        except HTTPException:
            return None
        return StopFacts(
            fact_version=stop_version(run, steps),
            label=f"销售订单 {run.order_no} 外部动作",
            facts={
                "order_no": run.order_no,
                "amount": format(run.amount, "f"),
                "reason": run.stop_reason,
                "actions": [step.action for step in steps if step.status == "pending" or reviewing_absence(step)],
            },
            impact={"amount": format(run.amount, "f"), "order_no": run.order_no},
            suggestion=(
                "批准后由财务重新查证并按原外部号单步补办，已完成步骤保留原回执。"
                if run.m6_review_required
                else "批准只会将本单未派发步骤入队。已完成步骤保留原回执。"
            ),
        )

    def decided(
        self,
        db: Session,
        context: PermissionContext,
        object_id: str,
        proposal_id: int,
        *,
        approved: bool,
        fact_version: str,
    ) -> None:
        facts = self.load(db, context, object_id, lock=True)
        if facts is None or facts.fact_version != fact_version:
            raise HTTPException(409, "该动作的事实或权限已变化")
        run = run_row(db, context.selected_workspace(), int(object_id), lock=True)
        if run.proposal_id != proposal_id:
            raise HTTPException(409, "该动作的拍板记录已变化")
        steps = run_steps(db, run)
        expected_control = None
        if approved:
            cipher = self.app.state.credential_cipher
            retries: list[tuple[Step, Target]] = []
            for step in sorted(steps, key=lambda item: item.connector_id):
                if step.status == "pending":
                    step_target(db, cipher, run, step)
                elif reviewing_absence(step):
                    target, _ = step_target(db, cipher, run, step)
                    if step.target_snapshot is None or not same_absence_destination(
                        decode_target(cipher, step.target_snapshot), target
                    ):
                        raise HTTPException(409, "目标已变化，不能批准同键补办")
                    retries.append((step, target))
            owner = restore(cipher, run.authority, db, SUBMIT)
            approver = actor(db, context, APPROVE)
            run_order(db, run, owner, lock_source=False)
            run_order(db, run, approver, lock_source=False)
            expected_control = control(db, run.workspace_id).version
            run.control_version = expected_control
            run.approval = protect(cipher, approver)
            if run.m6_review_required:
                if not retries:
                    raise HTTPException(409, "缺少补办所引用的无效果证据")
                for step, target in retries:
                    step.target_snapshot = encode_target(cipher, target)
                    step.absence_confirmed_at = None
                    step.error = "已重新拍板，请按原外部号查证后单步补办"
                run.status, run.stop_reason = "compensation", None
                run.m6_review_required = False
            else:
                queue_run(db, run)
        else:
            approver = actor(db, context, APPROVE)
            run_order(db, run, approver, lock_source=False)
            run.status = "rejected"
        run.version += 1
        record(db, run, steps, "approved" if approved else "rejected", approver.user_id)
        if expected_control is not None:
            controlled_gate(db, run.workspace_id, expected_control)
