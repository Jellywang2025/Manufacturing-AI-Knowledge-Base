"""持久化运行状态、控制代际及每次变更回执。"""

from datetime import timedelta
from json import dumps, loads
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.crypto import CredentialCipher
from app.core.policy import PermissionContext, require_fresh_web_authority
from app.infra.worker_queue import enqueue, lock_timed_out, utc_now
from app.modules.external_actions.models import Control, Run, RunEvent, Step
from app.modules.external_actions.orders import Order, find_order
from app.modules.external_actions.schemas import RunInput
from app.modules.external_actions.transport import (
    Outbound,
    Target,
    can_check_bound_target,
)
from app.modules.external_actions.versions import stamp
from app.modules.system.audit import audit
from app.modules.system.models import Workspace, as_utc
from app.spec07_ports import JsonObject, Recheck, StopPort
from app.web_authority import WebAuthority

TASK_KIND = "external_action"
EXTERNAL_KEY_LOCK = 73572106
ABSENCE_WINDOW = timedelta(minutes=5)


def lock_submission_keys(
    db: Session, workspace: int, request_key: str, intent: str, step_keys: list[str]
) -> None:
    """唯一约束排队发生在用户外键写入前，所有提交按同一顺序取得事务锁。"""
    if db.get_bind().dialect.name != "postgresql":
        return
    keys = [("request", request_key), ("intent", intent), *(("step", key) for key in step_keys)]
    lock_ids = {int(stamp([workspace, kind, key])[:8], 16) - 2**31 for kind, key in keys}
    for key in sorted(lock_ids):
        db.execute(select(func.pg_advisory_xact_lock(EXTERNAL_KEY_LOCK, key)))


def control(db: Session, workspace: int, *, lock: bool = False, write: bool = False) -> Control:
    query = select(Control).where(Control.workspace_id == workspace)
    if lock:
        query = query.with_for_update(read=not write)
    row = db.scalar(query.execution_options(populate_existing=True))
    if row is not None:
        return row
    if not lock:
        return Control(workspace_id=workspace, version=1, mode="replay", halted=False)
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(
        insert(Control)
        .values(
            workspace_id=workspace,
            version=1,
            mode="replay",
            halted=False,
        )
        .on_conflict_do_nothing()
    )
    return db.scalars(query.execution_options(populate_existing=True)).one()


def control_view(row: Control) -> JsonObject:
    return {"version": row.version, "mode": row.mode, "halted": row.halted}


def run_row(db: Session, workspace: int, identifier: int, *, lock: bool = False) -> Run:
    query = select(Run).where(Run.workspace_id == workspace, Run.id == identifier)
    if lock:
        query = query.with_for_update()
    row = db.scalar(query.execution_options(populate_existing=True))
    if row is None:
        raise HTTPException(404, "找不到当前空间的外部动作")
    return row


def position_order():
    return Step.run_id, Step.position


def run_steps(db: Session, run: Run) -> list[Step]:
    # 每次状态变更由所属动作行锁串行化，步骤无需单独等待锁。
    return list(db.scalars(select(Step).where(
        Step.workspace_id == run.workspace_id, Step.run_id == run.id,
    ).order_by(*position_order())))


def step_view(step: Step, *, review_required: bool = False) -> JsonObject:
    return {
        "id": step.id,
        "status": step.status,
        "external_no": step.external_no,
        "receipt_no": step.receipt_no,
        "error": step.error,
        "owner_id": step.owner_id,
        "owner_name": step.owner_name,
        "action": step.action,
        "connector_id": step.connector_id,
        "connector_version": step.connector_version,
        "can_retry": not review_required and bool(step.target_snapshot) and step.dispatch_until is None and (
            step.status == "failed" or (step.status == "unknown" and fresh_absence(step))
        ),
        "reviewing_absence": reviewing_absence(step),
    }


def fresh_absence(step: Step) -> bool:
    return (
        step.absence_confirmed_at is not None
        and step.absence_target_snapshot is not None
        and as_utc(step.absence_confirmed_at) + ABSENCE_WINDOW > utc_now()
    )


def reviewing_absence(step: Step) -> bool:
    return (
        step.status in {"failed", "unknown"}
        and step.target_snapshot is not None
        and step.absence_confirmed_at is not None
        and step.absence_target_snapshot is not None
        and step.receipt_no is None
    )


def recoverable_steps(run: Run, steps: list[Step]) -> list[Step]:
    if run.status not in {"stop", "compensation"} or run.task_id is not None:
        return []
    outstanding = [step for step in steps if step.status != "succeeded"]
    if any(
        step.dispatch_until is not None
        or step.receipt_no is not None
        or not (
            fresh_absence(step) if reviewing_absence(step) else step.status in {"pending", "failed"}
        )
        for step in outstanding
    ):
        return []
    return outstanding


def run_view(run: Run, steps: list[Step]) -> JsonObject:
    return {
        "id": run.id,
        "status": run.status,
        "version": run.version,
        "proposal_id": run.proposal_id,
        "order_no": run.order_no,
        "contract_no": None if run.mode == "replay" else run.contract_no,
        "amount": None if run.mode == "replay" else format(run.amount, "f"),
        "mode": run.mode,
        "stop_reason": run.stop_reason,
        "operator_id": run.operator_id,
        "created_at": as_utc(run.created_at).isoformat(),
        "steps": [step_view(step, review_required=run.m6_review_required) for step in steps],
        "can_recover": bool(recoverable_steps(run, steps)),
    }


def record(
    db: Session,
    run: Run,
    steps: list[Step],
    event: str,
    user: int | None,
    step: Step | None = None,
    *,
    evaluation: JsonObject | None = None,
) -> None:
    snapshot = run_view(run, steps)
    if evaluation is not None:
        snapshot["evaluation"] = evaluation
    db.add(
        RunEvent(
            run_id=run.id,
            version=run.version,
            event=event,
            status=run.status,
            actor_id=user,
            step_id=step.id if step else None,
            snapshot=snapshot,
        )
    )
    mirror_audit(db, user, run.workspace_id, f"external.run.{event}", run.id)


def mirror_audit(
    db: Session, user: int | None, workspace: int, event: str, identifier: int | None = None,
) -> None:
    """RunEvent 或终态队列记录是同事务审计锚点，报表副本不等待映射写锁。"""
    if db.get_bind().dialect.name != "postgresql":
        audit(db, user, workspace, event, identifier)
        return
    db.flush()
    try:
        with db.begin_nested():
            parent = db.scalar(
                select(Workspace.id).where(Workspace.id == workspace)
                .with_for_update(read=True, key_share=True, nowait=True)
            )
            if parent is not None:
                audit(db, user, workspace, event, identifier)
    except OperationalError as error:
        if not lock_timed_out(error):
            raise


def initialize(
    db: Session,
    cipher: CredentialCipher,
    context: PermissionContext,
    current: Control,
    order: Order,
    command: RunInput,
    step_keys: list[str],
    intent: str,
) -> tuple[Run, list[Step]]:
    assert context.user_id is not None
    workspace = context.selected_workspace()
    run = Run(
        workspace_id=workspace,
        order_no=order.number,
        contract_no=order.contract,
        amount=order.amount,
        source_batch=order.batch,
        source_position=order.position,
        source_department=order.department,
        source_owner=order.owner,
        source_version=order.version,
        source_mapping_id=order.mapping_id,
        source_witness=order.witness,
        idempotency_key=command.idempotency_key,
        intent=intent,
        mode=current.mode,
        control_version=current.version,
        status={"replay": "replayed", "shadow": "shadow", "controlled": "stop"}[current.mode],
        version=1,
        operator_id=context.user_id,
        authority=protect(cipher, context),
    )
    db.add(run)
    db.flush()
    steps = [
        Step(
            run_id=run.id,
            workspace_id=workspace,
            position=position,
            connector_id=step.connector_id,
            connector_version=step.connector_version,
            action=step.action,
            business_key=step_keys[position] if current.mode == "controlled" else None,
            external_no=str(uuid4()),
            status="pending",
            attempt=0,
        )
        for position, step in enumerate(command.steps)
    ]
    db.add_all(steps)
    db.flush()
    return run, steps


def protect(cipher: CredentialCipher, context: PermissionContext) -> str:
    return cipher.encrypt(WebAuthority.capture(context).model_dump_json())


def restore(
    cipher: CredentialCipher,
    token: str,
    db: Session,
    permission: str,
    *,
    lock: bool = True,
) -> PermissionContext:
    authority = WebAuthority.model_validate_json(cipher.decrypt(token))
    context = authority.recheck(db)
    if lock:
        require_fresh_web_authority(db, context, permission)
        context = authority.recheck(db, lock_binding=True)
    if context.is_fde_admin or not context.allows(permission):
        raise HTTPException(403, "原会话的外部动作权限已收回")
    return context


def run_order(
    db: Session,
    run: Run,
    context: PermissionContext,
    *,
    same_fact: bool = True,
    lock_source: bool = True,
) -> Order:
    found = find_order(db, context, run.order_no, lock=lock_source)
    if found is None or (found.batch, found.position, found.department, found.owner) != (
        run.source_batch, run.source_position, run.source_department, run.source_owner,
    ):
        raise HTTPException(404, "找不到当前空间的外部动作")
    if same_fact and (
        found.version != run.source_version
        or found.mapping_id is None
        or found.witness is None
        or (found.mapping_id, found.witness) != (run.source_mapping_id, run.source_witness)
    ):
        raise HTTPException(409, "销售订单来源已变更，请重新核查")
    return found


def scoped_run(
    db: Session, context: PermissionContext, permission: str, identifier: int, *, lock: bool,
) -> Run:
    """在可见性确认之前不加业务行锁或返回动作状态。"""
    workspace = context.selected_workspace()
    current = WebAuthority.capture(context).recheck(db)
    run = run_row(db, workspace, identifier)

    def verify(row: Run, authority: PermissionContext) -> None:
        if authority.is_fde_admin or not authority.allows(permission):
            raise HTTPException(404, "找不到当前空间的外部动作")
        try:
            run_order(db, row, authority, same_fact=False, lock_source=False)
        except HTTPException as error:
            if error.status_code == 503:
                raise
            raise HTTPException(404, "找不到当前空间的外部动作") from None

    verify(run, current)
    if lock:
        run = run_row(db, workspace, identifier, lock=True)
        verify(run, WebAuthority.capture(context).recheck(db))
    return run


def stop_version(run: Run, steps: list[Step]) -> str:
    return stamp(
        [
            run.source_version,
            run.id,
            run.version,
            run.control_version,
            run.stop_reason,
            [(item.id, item.connector_version, item.status) for item in steps],
        ]
    )


def open_stop(
    db: Session,
    stops: StopPort,
    run: Run,
    steps: list[Step],
    reason: str,
    *,
    recheck: Recheck | None = None,
) -> None:
    run.status = "stop"
    run.stop_reason = reason
    run.task_id = None
    run.approval = None
    db.flush()
    ref = stops.open(
        db,
        run.workspace_id,
        "external",
        str(run.id),
        fact_version=stop_version(run, steps),
        recheck=recheck,
    )
    run.proposal_id = ref.proposal_id


def queue_run(db: Session, run: Run) -> None:
    run.status = "queued"
    run.stop_reason = None
    run.task_id = enqueue(
        db, run.workspace_id, TASK_KIND, {"run_id": run.id, "order_no": run.order_no}
    )


def hold_stop(db: Session, stops: StopPort, run: Run, steps: list[Step], reason: str) -> None:
    """缺少当前事实或拍板人时，也要持久化停止并保留按单重算入口。"""
    run.status, run.stop_reason, run.task_id, run.approval = "stop", reason, None, None
    run.proposal_id = None
    try:
        with db.begin_nested():
            open_stop(db, stops, run, steps, reason)
    except HTTPException as error:
        if error.status_code not in {403, 404, 409}:
            raise
    except OperationalError as error:
        if not lock_timed_out(error):
            raise


def encode_target(cipher: CredentialCipher, target: Target) -> str:
    return cipher.encrypt(
        dumps(
            {
                "kind": target.kind,
                "settings": target.settings,
                "credentials": target.credentials,
                "fingerprint": target.fingerprint,
                "credential_scope": target.credential_scope,
            }
        )
    )


def decode_target(cipher: CredentialCipher, token: str) -> Target:
    return Target(**loads(cipher.decrypt(token)))


def target_for_proven_absence(cipher: CredentialCipher, step: Step, chosen: Target) -> Target:
    if not step.target_snapshot or not step.absence_target_snapshot:
        raise HTTPException(409, "缺少原目标的有效无效果证据，请重新查证")
    original = decode_target(cipher, step.target_snapshot)
    proven = decode_target(cipher, step.absence_target_snapshot)
    if (
        not can_check_bound_target(original, proven)
        or original.credential_scope != proven.credential_scope
        or proven != chosen
    ):
        raise HTTPException(409, "重算须保留已查证的远端账户、操作与幂等域")
    return proven


def clear_absence(step: Step) -> None:
    step.absence_confirmed_at = None
    step.absence_target_snapshot = None


def operation(run: Run, step: Step) -> Outbound:
    # 以 JSON 数字发送可精确往返的金额，大额/高精度合约以十进制文本表示。
    value = float(run.amount)
    amount = (
        int(run.amount)
        if run.amount == run.amount.to_integral_value() and run.amount < 2**53
        else (
            value if format(run.amount.normalize(), "f") == str(value) else format(run.amount, "f")
        )
    )
    return Outbound(
        step.action,
        step.external_no,
        {
            "order_no": run.order_no,
            "contract_no": run.contract_no,
            "amount": amount,
        },
    )
