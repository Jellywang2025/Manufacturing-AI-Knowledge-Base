"""逐步放行时重读有效授权、目标版本及工作空间熔断。"""

from collections.abc import Callable
from decimal import Decimal

from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import CredentialCipher
from app.core.policy import PermissionContext
from app.infra.worker_queue import utc_now
from app.modules.external_actions.access import APPROVE, BREAKER, SUBMIT
from app.modules.external_actions.connector_service import has_evidence_settings, target_for
from app.modules.external_actions.models import Connector, Control, Grant, Run, Step
from app.modules.external_actions.orders import Order, require_order
from app.modules.external_actions.schemas import TEMPLATES, StepInput
from app.modules.external_actions.state import control, restore, run_order
from app.modules.external_actions.transport import Target
from app.modules.system.models import as_utc


def valid_connector(row: Connector | None, version: int, action: str) -> bool:
    return bool(
        row is not None
        and row.enabled
        and row.verified
        and has_evidence_settings(row)
        and row.version == version
        and TEMPLATES[row.kind].tier == 1
        and action in TEMPLATES[row.kind].actions
    )


def connectors_for(
    db: Session, workspace: int, actions: list[StepInput], *, lock: bool = True,
) -> dict[int, Connector]:
    query = (
        select(Connector)
        .where(Connector.workspace_id == workspace, Connector.id.in_({item.connector_id for item in actions}))
        .order_by(Connector.id)
    )
    if lock:
        query = query.with_for_update(read=True)
    return {row.id: row for row in db.scalars(query.execution_options(populate_existing=True))}


def can_grant(authority: PermissionContext, order: Order) -> bool:
    return authority.allows(BREAKER) or authority.user_id == order.owner


def lock_grants(
    db: Session, workspace: int, amount: Decimal, step: Step | StepInput
) -> list[Grant]:
    return list(
        db.scalars(
            select(Grant)
            .where(
                Grant.workspace_id == workspace,
                Grant.connector_id == step.connector_id,
                Grant.connector_version == step.connector_version,
                Grant.action == step.action,
                Grant.object_type == "sales_order",
                Grant.expires_at > utc_now(),
                Grant.max_amount >= amount,
                Grant.revoked_at.is_(None),
            )
            .order_by(Grant.id.desc())
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    )


def covering_grant(db: Session, cipher: CredentialCipher, order: Order, rows: list[Grant]) -> Grant | None:
    for grant in rows:
        if grant.revoked_at is not None or as_utc(grant.expires_at) <= utc_now():
            continue
        try:
            authority = restore(cipher, grant.authority, db, APPROVE)
            if (
                can_grant(authority, order)
                and require_order(db, authority, order.number, lock=False).version == order.version
                and as_utc(grant.expires_at) > utc_now()
            ):
                return grant
        except HTTPException:
            continue
    return None


def controlled_gate(db: Session, workspace: int, version: int | None = None) -> Control:
    current = control(db, workspace, lock=True)
    if current.halted or current.mode != "controlled" or (
        version is not None and current.version != version
    ):
        raise HTTPException(409, "全局熔断或放权配置已变更，未派发步骤须重新拍板")
    return current


def step_target(
    db: Session, cipher: CredentialCipher, run: Run, step: Step
) -> tuple[Target, int | None]:
    connector = db.scalar(
        select(Connector)
        .where(
            Connector.workspace_id == run.workspace_id,
            Connector.id == step.connector_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if connector is None or not valid_connector(connector, step.connector_version, step.action):
        raise HTTPException(409, "连接器配置或目标能力已变更")
    try:
        return target_for(db, cipher, connector, established=True)
    except ValueError:
        raise HTTPException(409, "连接器配置或目标能力已变更") from None


def release_step(
    db: Session,
    app: FastAPI,
    run: Run,
    step: Step,
    *,
    before_control: Callable[[], object] | None = None,
) -> tuple[Target, int | None]:
    cipher: CredentialCipher = app.state.credential_cipher
    initial = restore(cipher, run.authority, db, SUBMIT, lock=False)
    order = run_order(db, run, initial)
    target = step_target(db, cipher, run, step)
    grants = lock_grants(db, run.workspace_id, order.amount, step) if run.approval is None else []
    # 在原单、连接器、绑定数据源及额度行锁全到位后取得身份锁。
    submitter = restore(cipher, run.authority, db, SUBMIT)
    run_order(db, run, submitter, lock_source=False)
    if run.m6_review_required:
        raise HTTPException(409, "M6 单步补办须重新人工拍板")
    grant = None
    if run.approval is not None:
        approver = restore(cipher, run.approval, db, APPROVE)
        run_order(db, run, approver, lock_source=False)
    else:
        grant = covering_grant(db, cipher, order, grants)
        if grant is None:
            raise HTTPException(409, "动作额度、有效期或授权范围不足，须人工拍板")
    if before_control is not None:
        before_control()
    # 可能排队的原单、目标、额度、身份都已核验。控制行锁只覆盖最后登记。
    controlled_gate(db, run.workspace_id, run.control_version)
    if grant is not None and as_utc(grant.expires_at) <= utc_now():
        raise HTTPException(409, "动作额度已到期，须重新拍板")
    return target
