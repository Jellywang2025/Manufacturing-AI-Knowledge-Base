"""受控动作、三档策略、额度和台账公开入口。"""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import AwareDatetime
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, current_web_operation_condition
from app.infra.db import Database
from app.infra.worker_queue import limit_lock_wait, lock_timed_out, utc_now
from app.modules.external_actions.access import (
    APPROVE,
    BREAKER,
    READ,
    SUBMIT,
    Approver,
    Breaker,
    Reader,
    Submitter,
    actor,
    denied,
)
from app.modules.external_actions.connector_service import (
    cipher,
    settings_identity,
    target_for,
    target_identity,
    version_is,
)
from app.modules.external_actions.connectors import Limit, Offset, Search
from app.modules.external_actions.evaluation import (
    evaluation_view,
    replay_snapshot,
    replay_targets,
    shadow_snapshot,
)
from app.modules.external_actions.models import (
    Connector,
    ConnectorHistory,
    ControlHistory,
    Grant,
    Run,
    RunEvent,
    Step,
)
from app.modules.external_actions.orders import action_scope, find_order, require_order
from app.modules.external_actions.policy import (
    connectors_for,
    covering_grant,
    lock_grants,
    valid_connector,
)
from app.modules.external_actions.schemas import (
    TEMPLATES,
    ControlInput,
    GrantInput,
    RecoverInput,
    RunInput,
    RunStatus,
    operation_aliases,
    operation_name,
)
from app.modules.external_actions.state import (
    control,
    control_view,
    decode_target,
    fresh_absence,
    initialize,
    lock_submission_keys,
    open_stop,
    position_order,
    protect,
    queue_run,
    record,
    recoverable_steps,
    reviewing_absence,
    run_order,
    run_steps,
    run_view,
    scoped_run,
)
from app.modules.external_actions.transport import same_absence_destination
from app.modules.external_actions.versions import stamp
from app.modules.system.audit import audit
from app.modules.system.models import as_utc
from app.modules.system.schemas import Id
from app.spec07_ports import JsonObject
from app.web_authority import WebAuthority

router = APIRouter(prefix="/external-actions", tags=["受控外部动作"])

From = Annotated[AwareDatetime | None, Query(alias="from")]
To = Annotated[AwareDatetime | None, Query(alias="to")]


@router.get("/control")
def get_control(db: Database, context: Reader) -> JsonObject:
    return control_view(control(db, context.selected_workspace()))


@router.put("/control")
def change_control(
    form: ControlInput, request: Request, db: Database, context: Breaker
) -> JsonObject:
    try:
        limit_lock_wait(db)
        actual = actor(db, context, BREAKER)
        row = control(db, context.selected_workspace(), lock=True, write=True)
        version_is(row.version, form.version)
        before = control_view(row)
        row.mode, row.halted = form.mode, form.halted
        row.version += 1
        result = control_view(row)
        # 控制历史进入全站历史。避免重复写审计表时经工作空间外键等待原单映射锁。
        db.add(
            ControlHistory(
                workspace_id=row.workspace_id,
                version=row.version,
                actor_id=actual.user_id,
                before=before,
                after=result,
            )
        )
        db.commit()
        return result
    except HTTPException:
        denied(request, db, context)
        raise
    except OperationalError as error:
        if not lock_timed_out(error):
            raise
        denied(request, db, context)
        raise HTTPException(409, "放权控制正在提交，请刷新后重试") from None


def control_history_view(row: ControlHistory) -> JsonObject:
    return {
        "id": row.id,
        "version": row.version,
        "actor_id": row.actor_id,
        "status": "halted" if row.after["halted"] else "released",
        "created_at": as_utc(row.created_at).isoformat(),
        "snapshot": row.after,
        "before": row.before,
    }


@router.get("/control/history")
def control_history(
    db: Database,
    context: Reader,
    status: Search = None,
    date_from: From = None,
    date_to: To = None,
    limit: Limit = 20,
    offset: Offset = 0,
):
    result = select(ControlHistory).where(
        ControlHistory.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, READ),
    )
    if status in {"halted", "released"}:
        result = result.where(ControlHistory.after["halted"].as_boolean() == (status == "halted"))
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "开始时间不能晚于截止时间")
    if date_from:
        result = result.where(ControlHistory.created_at >= as_utc(date_from))
    if date_to:
        result = result.where(ControlHistory.created_at <= as_utc(date_to))
    total = db.scalar(select(func.count()).select_from(result.subquery()))
    items = db.scalars(result.order_by(ControlHistory.version.desc()).limit(limit).offset(offset))
    return {
        "items": [control_history_view(row) for row in items],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/control/history/{history_id}")
def control_history_detail(history_id: Id, db: Database, context: Reader) -> JsonObject:
    row = db.scalar(
        select(ControlHistory).where(
            ControlHistory.id == history_id,
            ControlHistory.workspace_id == context.selected_workspace(),
            current_web_operation_condition(context, READ),
        )
    )
    if row is None:
        raise HTTPException(404, "找不到该放权变更")
    return control_history_view(row)


def grant_view(grant: Grant, now: datetime | None = None) -> JsonObject:
    return {
        "id": grant.id,
        "connector_id": grant.connector_id,
        "connector_version": grant.connector_version,
        "action": grant.action,
        "object_type": grant.object_type,
        "max_amount": format(grant.max_amount, "f"),
        "expires_at": as_utc(grant.expires_at).isoformat(),
        "actor_id": grant.actor_id,
        "status": "revoked"
        if grant.revoked_at
        else "expired"
        if as_utc(grant.expires_at) <= (now or utc_now())
        else "active",
        "created_at": as_utc(grant.created_at).isoformat(),
    }


@router.get("/grants")
def grants(
    db: Database,
    context: Approver,
    limit: Limit = 20,
    offset: Offset = 0,
    q: Search = None,
    status: Literal["active", "expired", "revoked"] | None = None,
    date_from: From = None,
    date_to: To = None,
    expires_from: AwareDatetime | None = None,
    expires_to: AwareDatetime | None = None,
):
    query = grant_scope(db, context)
    now = utc_now()
    if status == "revoked":
        query = query.where(Grant.revoked_at.is_not(None))
    elif status in {"expired", "active"}:
        expiry = Grant.expires_at <= now if status == "expired" else Grant.expires_at > now
        query = query.where(Grant.revoked_at.is_(None), expiry)
    for column, start, end in (
        (Grant.created_at, date_from, date_to),
        (Grant.expires_at, expires_from, expires_to),
    ):
        if start and end and start > end:
            raise HTTPException(422, "开始时间不能晚于截止时间")
        if start:
            query = query.where(column >= as_utc(start))
        if end:
            query = query.where(column <= as_utc(end))
    if q:
        if "\x00" in q:
            raise HTTPException(422, "搜索条件无效")
        query = query.join(Connector, Connector.id == Grant.connector_id).where(
            Connector.name.icontains(q, autoescape=True)
            | Connector.code.icontains(q, autoescape=True),
        )
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Grant.id.desc()).limit(limit).offset(offset))
    return {
        "items": [grant_view(row, now) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def grant_scope(db: Session, context: PermissionContext):
    actual = WebAuthority.capture(context).recheck(db)
    if actual.is_fde_admin or not actual.allows(APPROVE):
        raise HTTPException(403, "额度授权由企业负责人管理")
    query = select(Grant).where(
        Grant.workspace_id == actual.selected_workspace(),
        current_web_operation_condition(actual, APPROVE),
    )
    if not actual.allows(BREAKER):
        query = query.where(Grant.actor_id == actual.user_id)
    return query


@router.get("/grants/{grant_id}")
def grant_detail(grant_id: Id, db: Database, context: Approver) -> JsonObject:
    row = db.scalar(grant_scope(db, context).where(Grant.id == grant_id))
    if row is None:
        raise HTTPException(404, "找不到可查阅的额度授权")
    response = grant_view(row)
    response["revoked_at"] = as_utc(row.revoked_at).isoformat() if row.revoked_at else None
    return response


@router.post("/grants", status_code=201)
def grant(form: GrantInput, request: Request, db: Database, context: Approver) -> JsonObject:
    try:
        workspace = context.selected_workspace()
        items = connectors_for(db, workspace, [form])
        connector = items.get(form.connector_id)
        if connector is None or not valid_connector(connector, form.connector_version, form.action):
            raise HTTPException(409, "连接器尚未通过当前版本核验")
        try:
            target_for(db, cipher(request), connector, established=True)
        except ValueError:
            raise HTTPException(409, "连接器或数据源待重新核验") from None
        actual = actor(db, context, APPROVE)
        if form.expires_at <= utc_now():
            raise HTTPException(422, "授权截止时间必须晚于当前时间")
        row = Grant(
            workspace_id=workspace,
            connector_id=form.connector_id,
            connector_version=form.connector_version,
            action=form.action,
            object_type=form.object_type,
            max_amount=form.amount(),
            expires_at=as_utc(form.expires_at),
            actor_id=actual.user_id,
            authority=protect(cipher(request), actual),
        )
        db.add(row)
        db.flush()
        audit(db, actual.user_id, workspace, "external.grant.created", row.id)
        result = grant_view(row)
        db.commit()
        return result
    except HTTPException:
        denied(request, db, context)
        raise


@router.post("/grants/{grant_id}/revoke")
def revoke(grant_id: Id, request: Request, db: Database, context: Approver) -> JsonObject:
    try:
        row = db.scalar(
            select(Grant)
            .where(
                Grant.workspace_id == context.selected_workspace(),
                Grant.id == grant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        actual = actor(db, context, APPROVE)
        if row is None or (row.actor_id != actual.user_id and not actual.allows(BREAKER)):
            raise HTTPException(404, "找不到可撤销的额度授权")
        if row.revoked_at is not None:
            raise HTTPException(409, "该授权已经撤销")
        row.revoked_at = utc_now()
        audit(db, actual.user_id, row.workspace_id, "external.grant.revoked", row.id)
        response = grant_view(row)
        db.commit()
        return response
    except HTTPException:
        denied(request, db, context, grant_id)
        raise


@router.post("/runs", status_code=202)
def submit(form: RunInput, request: Request, db: Database, context: Submitter) -> JsonObject:
    try:
        if context.is_fde_admin:
            raise HTTPException(403, "外部动作须由企业账号提交")
        limit_lock_wait(db)
        workspace = context.selected_workspace()
        current = control(db, workspace)
        policy_at_entry = control_view(current)
        if form.control_version is not None:
            version_is(current.version, form.control_version)
        if form.as_of is not None and (current.mode != "replay" or form.as_of > utc_now()):
            raise HTTPException(422, "回放截止时间必须位于过去，且只用于历史回放")
        source = require_order(db, context, form.order_no, lock=False)
        connectors = connectors_for(db, workspace, form.steps, lock=False)
        past_targets: dict[int, ConnectorHistory] = {}
        if current.mode == "replay":
            if any(
                (row := connectors.get(step.connector_id)) is None
                or step.action not in TEMPLATES[row.kind].actions
                for step in form.steps
            ):
                raise HTTPException(409, "找不到历史动作所引用的连接器")
            past_targets = replay_targets(db, workspace, form.as_of, set(connectors))
            step_keys = []
            for step in form.steps:
                past = past_targets.get(step.connector_id)
                settings = past.snapshot.get("settings") if past and past.version == step.connector_version else None
                identity = (
                    settings_identity(connectors[step.connector_id].kind, settings)
                    if isinstance(settings, dict)
                    else ("historical", step.connector_id, step.connector_version)
                )
                step_keys.append(stamp([source.number, identity, operation_name(step.action)]))
        elif any(
            not valid_connector(
                connectors.get(step.connector_id), step.connector_version, step.action
            )
            for step in form.steps
        ):
            raise HTTPException(409, "连接器未通过当前版本核验，或不支持所选动作")
        else:
            step_keys = [
                stamp([source.number, target_identity(connectors[step.connector_id]), operation_name(step.action)])
                for step in form.steps
            ]
        if len(set(step_keys)) != len(step_keys):
            raise HTTPException(409, "同一业务原单的同目标动作不能重复登记")
        intent_basis: list[object] = [current.mode, source.number, sorted(step_keys)]
        if current.mode == "replay":
            intent_basis.append(as_utc(form.as_of).isoformat() if form.as_of else None)
        intent = stamp(intent_basis)
        lock_submission_keys(
            db, workspace, form.idempotency_key, intent,
            step_keys if current.mode == "controlled" else [],
        )
        # 业务键排队时，熔断、映射发布和目标编辑仍可提交。
        current = control(db, workspace)
        if control_view(current) != policy_at_entry:
            raise HTTPException(409, "放权配置已变更，请重新确认")
        if require_order(db, context, form.order_no).version != source.version:
            raise HTTPException(409, "订单已变化，请重新核算")
        connectors = connectors_for(db, workspace, form.steps)
        if current.mode == "replay":
            locked_history = replay_targets(db, workspace, form.as_of, set(connectors))
            if {key: row.id for key, row in locked_history.items()} != {
                key: row.id for key, row in past_targets.items()
            }:
                raise HTTPException(409, "回放目标的历史证据发生变化，请重新选择")
        elif any(
            not valid_connector(connectors.get(step.connector_id), step.connector_version, step.action)
            for step in form.steps
        ):
            raise HTTPException(409, "连接器未通过当前版本核验，或不支持所选动作")
        secret = cipher(request)
        reason = "工作空间已熔断，未派发的动作须人工拍板" if current.halted else None
        candidates: list[list[Grant]] = []
        if current.mode != "replay" and reason is None:
            for step in sorted(form.steps, key=lambda item: (item.connector_id, item.action)):
                try:
                    target_for(db, secret, connectors[step.connector_id], established=True)
                except (HTTPException, ValueError):
                    reason = "连接器目标已变更，须人工拍板"
                    break
                candidates.append(lock_grants(db, workspace, source.amount, step))
        actual = actor(db, context, SUBMIT)
        if require_order(db, actual, form.order_no, lock=False).version != source.version:
            raise HTTPException(409, "订单已变化，请重新核算")
        if current.mode == "controlled":
            aliases = {
                stamp([source.number, target_identity(connectors[step.connector_id]), name])
                for step in form.steps
                for name in operation_aliases(step.action)
            }
            if db.scalar(
                select(Step.id)
                .where(Step.workspace_id == workspace, Step.business_key.in_(aliases))
                .limit(1)
            ) is not None:
                raise HTTPException(409, "外部动作的请求键或业务意图已登记")
        grants: list[Grant | None] = []
        if current.mode != "replay" and reason is None:
            grants = [covering_grant(db, secret, source, group) for group in candidates]
            if any(grant is None for grant in grants):
                reason = "动作超出可自动放行的额度、有效期或原单范围"
        run, steps = initialize(db, secret, actual, current, source, form, step_keys, intent)
        if current.mode == "controlled":
            if reason is None:
                queue_run(db, run)
            else:
                open_stop(
                    db,
                    request.app.state.stops,
                    run,
                    steps,
                    reason,
                    recheck=lambda session: actor(session, context, SUBMIT),
                )
        result = run_view(run, steps)
        evaluation = None
        if current.mode == "replay":
            history = (
                find_order(db, actual, form.order_no, as_of=form.as_of, lock=False)
                if form.as_of else None
            )
            if history and (history.owner, history.department) != (source.owner, source.department):
                history = None
            evaluation = replay_snapshot(db, workspace, form.as_of, history, form.steps)
        elif current.mode == "shadow":
            evaluation = shadow_snapshot(source, step_keys, reason, utc_now())
        if evaluation is not None:
            result["evaluation"] = evaluation
        record(db, run, steps, "submitted", actual.user_id, evaluation=evaluation)
        if control_view(control(db, workspace, lock=True)) != policy_at_entry:
            raise HTTPException(409, "放权配置已变更，请重新确认")
        if current.mode == "controlled" and reason is None and any(
            grant is None or as_utc(grant.expires_at) <= utc_now() for grant in grants
        ):
            raise HTTPException(409, "动作额度已到期，请重新提交拍板")
        db.commit()
        return result
    except IntegrityError:
        denied(request, db, context)
        raise HTTPException(409, "外部动作的请求键或业务意图已登记") from None
    except OperationalError as error:
        if not lock_timed_out(error):
            raise
        denied(request, db, context)
        raise HTTPException(409, "外部动作暂被占用，请刷新后重试") from None
    except HTTPException:
        denied(request, db, context)
        raise


@router.post("/runs/{run_id}/recover", status_code=202)
def recover(
    run_id: Id,
    form: RecoverInput,
    request: Request,
    db: Database,
    context: Submitter,
) -> JsonObject:
    """使用当前事实和身份重开拍板，只刷新已知未发步骤。"""
    try:
        limit_lock_wait(db)
        workspace = context.selected_workspace()
        run = scoped_run(db, context, SUBMIT, run_id, lock=True)
        current = control(db, workspace)
        expected_control = control_view(current)
        source = run_order(db, run, context, same_fact=False)
        version_is(run.version, form.version)
        if current.mode != "controlled":
            raise HTTPException(409, "仅受控档接受外部动作重算")
        steps = run_steps(db, run)
        outstanding = recoverable_steps(run, steps)
        if not outstanding or len(form.steps) != len(outstanding):
            raise HTTPException(409, "只能重算全部已确认尚未发出的步骤")
        absence_review = [step for step in outstanding if reviewing_absence(step)]
        if (absence_review or any(step.status == "succeeded" for step in steps)) and (
            source.contract != run.contract_no or source.amount != run.amount
        ):
            raise HTTPException(409, "原单合同或金额已变更，已完成回执须先人工核对")
        connectors = connectors_for(db, workspace, form.steps)
        secret = cipher(request)
        for step, chosen in zip(outstanding, form.steps, strict=True):
            connector = connectors.get(chosen.connector_id)
            if connector is None or not valid_connector(
                connector, chosen.connector_version, chosen.action
            ):
                raise HTTPException(409, "请选择目标的已核验连接器版本")
            keys = {
                stamp([run.order_no, target_identity(connector), name])
                for name in operation_aliases(chosen.action)
            }
            if step.business_key not in keys or operation_name(step.action) != operation_name(
                chosen.action
            ):
                raise HTTPException(409, "重算必须保留原单、实际目标和业务操作")
            target, _ = target_for(db, secret, connector, established=True)
            if reviewing_absence(step) and (
                step.target_snapshot is None
                or not same_absence_destination(decode_target(secret, step.target_snapshot), target)
            ):
                raise HTTPException(409, "重算须保留原外部号的查证目标与字段映射")
        actual = actor(db, context, SUBMIT)
        if run_order(db, run, actual, same_fact=False, lock_source=False).version != source.version:
            raise HTTPException(409, "订单已变化，请重新核算")
        if any(not fresh_absence(step) for step in absence_review):
            raise HTTPException(409, "目标无效果证据已过期，请重新查证")
        for step, chosen in zip(outstanding, form.steps, strict=True):
            step.connector_id = chosen.connector_id
            step.connector_version = chosen.connector_version
            step.action = chosen.action
            if step in absence_review:
                step.status = "unknown"
                continue
            step.status = "pending"
            step.error = step.owner_id = step.owner_name = step.target_snapshot = None
            step.datasource_id = step.datasource_version = step.fingerprint = None
            step.absence_confirmed_at = None
        run.source_mapping_id, run.source_witness = source.mapping_id, source.witness
        run.source_version, run.amount, run.contract_no = (
            source.version,
            source.amount,
            source.contract,
        )
        if absence_review:
            run.m6_review_required = True
        assert actual.user_id is not None
        run.authority, run.operator_id = protect(secret, actual), actual.user_id
        run.version += 1
        run.control_version = current.version
        stops = request.app.state.stops
        stops.retire(db, workspace, "external", str(run.id))
        open_stop(
            db,
            stops,
            run,
            steps,
            "已确认目标无效果，待重新拍板后按单核平" if absence_review else "已按当前事实和连接器版本重算，待重新拍板",
            recheck=lambda session: actor(session, context, SUBMIT),
        )
        record(db, run, steps, "recovered", actual.user_id)
        if control_view(control(db, workspace, lock=True)) != expected_control:
            raise HTTPException(409, "放权配置已变更，请重新确认")
        response = run_view(run, steps)
        db.commit()
        return response
    except (HTTPException, ValueError) as error:
        denied(request, db, context, run_id)
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(409, "连接器或数据源待重新核验") from None
    except OperationalError as error:
        if not lock_timed_out(error):
            raise
        denied(request, db, context, run_id)
        raise HTTPException(409, "外部动作暂被占用，请刷新后重试") from None


def list_runs(
    db: Session,
    context: PermissionContext,
    q: str | None,
    status: str | None,
    date_from: datetime | None,
    date_to: datetime | None,
    limit: int,
    offset: int,
    *,
    compensation: bool,
):
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "开始时间不能晚于截止时间")
    current = WebAuthority.capture(context).recheck(db)
    filters = [*action_scope(db, current)]
    if status:
        filters.append(Run.status == status)
    if compensation:
        filters.append(Run.status == "compensation")
    if q:
        if "\x00" in q:
            raise HTTPException(422, "搜索条件无效")
        filters.append(
            Run.order_no.icontains(q, autoescape=True)
            | Run.contract_no.icontains(q, autoescape=True)
        )
    if date_from is not None:
        filters.append(Run.created_at >= date_from.astimezone(UTC))
    if date_to is not None:
        filters.append(Run.created_at <= date_to.astimezone(UTC))
    # 先对窄身份投影做授权计数和分页，再取本页回执。全表排序不携带凭据密文。
    selected = (
        select(
            Run.id.label("run_id"),
            Run.created_at.label("created_at"),
            func.count().over().label("total"),
        )
        .where(*filters)
        .order_by(Run.created_at.desc(), Run.id.desc())
        .limit(limit)
        .offset(offset)
        .subquery()
    )
    page = db.execute(
        select(Run, selected.c.total)
        .join(selected, selected.c.run_id == Run.id)
        .order_by(selected.c.created_at.desc(), selected.c.run_id.desc()),
    ).all()
    total = page[0][1] if page else 0
    if not page and offset:
        total = db.scalar(select(func.count(Run.id)).where(*filters))
    rows = [row for row, _ in page]
    steps: dict[int, list[Step]] = defaultdict(list)
    if rows:
        for step in db.scalars(
            select(Step)
            .where(Step.run_id.in_([row.id for row in rows]))
            .order_by(*position_order())
        ):
            steps[step.run_id].append(step)
    return {
        "items": [run_view(row, steps[row.id]) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/runs")
def runs(
    db: Database,
    context: Reader,
    q: Search = None,
    status: RunStatus | None = None,
    date_from: From = None,
    date_to: To = None,
    limit: Limit = 20,
    offset: Offset = 0,
):
    return list_runs(db, context, q, status, date_from, date_to, limit, offset, compensation=False)


@router.get("/compensations")
def compensations(
    db: Database,
    context: Reader,
    q: Search = None,
    status: RunStatus | None = None,
    date_from: From = None,
    date_to: To = None,
    limit: Limit = 20,
    offset: Offset = 0,
):
    return list_runs(db, context, q, status, date_from, date_to, limit, offset, compensation=True)


def detail(db: Session, context: PermissionContext, run_id: int) -> Run:
    current = WebAuthority.capture(context).recheck(db)
    if not current.allows(READ):
        raise HTTPException(403, "当前账号缺少动作查看权限")
    run = db.scalar(select(Run).where(Run.id == run_id, *action_scope(db, current)))
    if run is None:
        raise HTTPException(404, "找不到当前授权范围内的外部动作")
    return run


@router.get("/runs/{run_id}")
def read_run(run_id: Id, db: Database, context: Reader) -> JsonObject:
    row = detail(db, context, run_id)
    result = run_view(row, run_steps(db, row))
    if row.mode != "controlled":
        current = WebAuthority.capture(context).recheck(db)
        result["evaluation"] = evaluation_view(db, current, row)
    return result


def event_view(row: RunEvent) -> JsonObject:
    return {
        "id": row.id,
        "event": row.event,
        "status": row.status,
        "version": row.version,
        "step_id": row.step_id,
        "actor_id": row.actor_id,
        "snapshot": row.snapshot,
        "created_at": as_utc(row.created_at).isoformat(),
    }


@router.get("/runs/{run_id}/history")
def run_history(
    run_id: Id,
    db: Database,
    context: Reader,
    status: RunStatus | None = None,
    date_from: From = None,
    date_to: To = None,
    limit: Limit = 20,
    offset: Offset = 0,
):
    detail(db, context, run_id)
    query = select(RunEvent).where(RunEvent.run_id == run_id)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "开始时间不能晚于截止时间")
    if status:
        query = query.where(RunEvent.status == status)
    if date_from:
        query = query.where(RunEvent.created_at >= date_from.astimezone(UTC))
    if date_to:
        query = query.where(RunEvent.created_at <= date_to.astimezone(UTC))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    return {
        "items": [
            event_view(row)
            for row in db.scalars(
                query.order_by(RunEvent.version.desc()).limit(limit).offset(offset),
            )
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/runs/{run_id}/history/{event_id}")
def event_detail(run_id: Id, event_id: Id, db: Database, context: Reader) -> JsonObject:
    detail(db, context, run_id)
    event = db.scalar(select(RunEvent).where(RunEvent.run_id == run_id, RunEvent.id == event_id))
    if event is None:
        raise HTTPException(404, "找不到该处置历史")
    prior = db.scalar(
        select(RunEvent)
        .where(RunEvent.run_id == run_id, RunEvent.version < event.version)
        .order_by(RunEvent.version.desc())
        .limit(1)
    )
    result = event_view(event)
    result["before"] = dict(prior.snapshot) if prior else None
    return result
