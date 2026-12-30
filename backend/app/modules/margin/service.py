from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException
from pydantic import JsonValue
from sqlalchemy import String, and_, cast, false, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.core.policy import PermissionContext, active_user_condition, background_web_context
from app.decision_ports import fresh_actor
from app.infra.worker_queue import enqueue
from app.modules.margin.models import Cost, History, Policy, PolicyDraft
from app.modules.margin.query import get_policy, one, warehouse
from app.modules.margin.schemas import DECIDE, READ, WRITE, CostCommand, PolicyCommand, PolicyView
from app.modules.margin.sources import authority, cents, orders
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.system.models import (
    DataScope,
    Department,
    Role,
    RoleDepartment,
    RolePermission,
    User,
    UserRole,
    Workspace,
)
from app.modules.system.service import audit
from app.spec07_ports import JsonObject, MarginRow, Recheck, StopFacts, StopPort
from app.web_authority import WebAuthority

ACTIONS = {
    "margin.costs": "补录订单毛利依据", "margin.policy": "确认毛利口径",
    "margin.decided": "毛利 STOP 处置", "margin.recheck_denied": "拒绝无效毛利重评",
    "margin.write_denied": "拒绝毛利变更",
}


def require(context: PermissionContext, permission: str) -> int:
    if context.is_fde_admin or not context.allows(permission):
        raise HTTPException(403, "当前账号缺少毛利操作权限")
    return context.selected_workspace()


def current(db: Session, initial: PermissionContext, permission: str) -> PermissionContext:
    fresh_actor(db, initial, permission, enterprise_only=True)
    checked = WebAuthority.capture(initial).recheck(db, lock_binding=True)
    require(checked, permission)
    return checked


def workspace_guard(db: Session, workspace: int, *, read: bool) -> None:
    db.execute(select(Workspace.id).where(Workspace.id == workspace)
               .with_for_update(read=read, key_share=not read))


def record(
    db: Session, context: PermissionContext, kind: str, number: str | None,
    before: JsonObject | None, after: JsonObject,
) -> None:
    workspace = context.selected_workspace()
    db.add(History(workspace_id=workspace, order_no=number, status=kind,
                   actor_id=context.user_id, before=before, after=after))
    audit(db, context.user_id, workspace,
          {"costs": "margin.costs", "policy": "margin.policy", "decided": "margin.decided"}[kind],
          after={"order_no": number, "status": kind})


def save_policy(db: Session, initial: PermissionContext, form: PolicyCommand) -> PolicyView:
    workspace = require(initial, DECIDE)
    if initial.data_scope != DataScope.ALL:
        raise HTTPException(403, "毛利裁决需要全厂数据范围")
    workspace_guard(db, workspace, read=False)
    actor = current(db, initial, DECIDE)
    if actor.data_scope != DataScope.ALL:
        raise HTTPException(403, "毛利裁决需要全厂数据范围")
    before = get_policy(db, workspace)
    if before.version != form.version:
        raise HTTPException(409, "毛利裁决已变化，请刷新后重算")
    saved = PolicyView.model_validate({**form.model_dump(), "version": before.version + 1})
    row = db.get(Policy, workspace, populate_existing=True)
    if row is None:
        row = Policy(workspace_id=workspace)
        db.add(row)
    row.basis, row.include_expedite = saved.basis, saved.include_expedite
    row.version, row.redline = saved.version, str(saved.redline)
    if draft := db.get(PolicyDraft, workspace):
        db.delete(draft)
    record(db, actor, "policy", None, before.model_dump(mode="json"), saved.model_dump(mode="json"))
    enqueue(db, workspace, "margin_policy_recheck", {"policy_version": saved.version})
    return saved


def recipient_contexts(db: Session, cost: Cost):
    workspace = cost.workspace_id
    required = {READ, DECIDE, "harness:read", "harness:decide"}
    entitled = select(RolePermission.role_id).where(
        RolePermission.permission_code.in_(required),
    ).group_by(RolePermission.role_id).having(func.count() == len(required))
    custom = select(RoleDepartment.role_id).where(
        RoleDepartment.role_id == Role.id, RoleDepartment.dept_id == cost.department_id,
    ).exists()
    parent = cast(User.dept_id, String)
    child = select(Department.id).where(
        Department.id == cost.department_id, Department.workspace_id == workspace,
        Department.is_active, Department.deleted_at.is_(None),
        or_(Department.ancestors.like("%," + parent + ",%"),
            Department.ancestors.like("%," + parent)),
    ).exists()
    scope = or_(
        Role.data_scope == DataScope.ALL,
        and_(Role.data_scope == DataScope.SELF_ONLY, User.id == cost.owner_id),
        and_(Role.data_scope == DataScope.CUSTOM_DEPT, custom),
        and_(Role.data_scope.in_((DataScope.DEPT_ONLY, DataScope.DEPT_AND_CHILD)), User.dept_id == cost.department_id),
        and_(Role.data_scope == DataScope.DEPT_AND_CHILD, child),
    )
    # 每个责任岗位在 SQL 按原单行域选出首位，再核实该账号及实时来源。
    ranked = (
        select(
            User.id.label("user_id"), Role.id.label("role_id"), Role.code,
            func.row_number().over(partition_by=Role.code, order_by=User.id).label("rank"),
        ).join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id).where(
            User.workspace_id == workspace, active_user_condition(),
            ~User.must_change_password, Role.workspace_id == workspace, Role.is_active,
            Role.deleted_at.is_(None), Role.code.in_(("finance-director", "chair")), Role.id.in_(entitled),
            scope,
        ).subquery()
    )
    members = db.execute(select(ranked.c.user_id, ranked.c.role_id).where(ranked.c.rank == 1)
                         .order_by(ranked.c.code.desc())).all()
    for user, role in members:
        try:
            actor = background_web_context(db, workspace, user, role_limit=(role,))
        except HTTPException as error:
            if error.status_code not in {401, 403}:
                raise
            continue
        if not actor.is_fde_admin and actor.allows(DECIDE) and actor.allows(READ) and actor.allows("harness:decide"):
            yield actor


def original_one(db: Session, context: PermissionContext, number: str, permission: str):
    with warehouse(db, context) as source:
        visible = orders(source, permission, number=number) if source is not None else None
        if source is not None and visible is not None:
            row = db.execute(select(visible)).mappings().one_or_none()
            if row is not None:
                return source.mapping.id, row
    raise HTTPException(404, "没有找到可见销售订单")


def lock_cost(db: Session, workspace: int, number: str) -> Cost | None:
    return db.scalar(select(Cost).where(Cost.workspace_id == workspace, Cost.order_no == number)
                     .with_for_update().execution_options(populate_existing=True))


def update_origin(cost: Cost, mapping_id: int, row: Any) -> None:
    cost.mapping_id = mapping_id
    cost.source_batch, cost.source_position, cost.source_table = row["batch"], row["position"], row["origin"]
    cost.owner_id = int(row["owner"]) if str(row["owner"]).isdigit() else None
    cost.department_id = int(row["department"]) if str(row["department"]).isdigit() else None


def risk(row: MarginRow, redline: Decimal) -> bool:
    return row.margin_rate is not None and row.margin_rate < redline


def refresh(
    db: Session, stops: StopPort, cost: Cost, *, recheck: Recheck | None = None,
) -> None:
    workspace, number = cost.workspace_id, cost.order_no
    threshold = get_policy(db, workspace).redline
    eligible = None
    for actor in recipient_contexts(db, cost):
        try:
            row = one(db, actor, number)
            mapping_id, origin = original_one(db, actor, number, READ)
        except HTTPException as error:
            if error.status_code != 404:
                raise
            continue
        if risk(row, threshold):
            eligible = row
            update_origin(cost, mapping_id, origin)
            break
    if eligible is None:
        if cost.proposal_id is not None:
            stops.retire(db, workspace, "margin", number)
        cost.proposal_id = None
        cost.evaluated_fact = None
        cost.follow_up = None
        return
    if cost.evaluated_fact == eligible.fact_version and cost.proposal_id is not None:
        return
    cost.evaluated_fact = eligible.fact_version
    cost.follow_up = "pending"
    db.flush()
    ref = stops.open(db, workspace, "margin", number, fact_version=eligible.fact_version, recheck=recheck)
    cost.proposal_id = ref.proposal_id


def save_cost(
    db: Session, initial: PermissionContext, stops: StopPort, number: str, form: CostCommand,
) -> MarginRow:
    workspace = require(initial, WRITE)
    require(initial, READ)
    workspace_guard(db, workspace, read=True)
    mapping_id, origin = original_one(db, initial, number, WRITE)
    # 缺成本记录的首次补录与常规补录共用工作空间和订单唯一键。
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(insert(Cost).values(
        workspace_id=workspace, order_no=number, version=0,
        mapping_id=mapping_id, source_batch=origin["batch"], source_position=origin["position"],
        source_table=origin["origin"], cost=None, expedite=0, freight=0, discount=0,
        red_aligned=True, evidence="",
    ).on_conflict_do_nothing(index_elements=["workspace_id", "order_no"]))
    cost = lock_cost(db, workspace, number)
    assert cost is not None

    def recheck(session: Session) -> PermissionContext:
        actor = current(session, initial, WRITE)
        original_one(session, actor, number, WRITE)
        return actor

    actor = recheck(db)
    version, origin = original_one(db, actor, number, WRITE)
    before = one(db, actor, number)
    # 刚插入的锁位不代表业务依据。读投影将第 0 版与未登记视作同一版本。
    if before.fact_version != form.fact_version:
        raise HTTPException(409, "订单事实已变化，请刷新后重取")
    update_origin(cost, version, origin)
    cost.version += 1
    cost.cost = None if form.cost is None else cents(form.cost)
    cost.expedite, cost.freight, cost.discount = map(cents, (form.expedite, form.freight, form.discount))
    cost.red_aligned, cost.evidence = form.red_aligned, form.evidence
    db.flush()
    refresh(db, stops, cost, recheck=recheck)
    db.flush()
    after = one(db, actor, number)
    record(db, actor, "costs", number, before.model_dump(mode="json"), after.model_dump(mode="json"))
    return after


def stored_scope(context: PermissionContext):
    if context.data_scope == DataScope.ALL:
        return Cost.workspace_id == context.selected_workspace()
    scopes: list[ColumnElement[bool]] = [Cost.department_id.in_(context.allowed_dept_ids)]
    if context.include_self and context.user_id is not None:
        scopes.append(Cost.owner_id == context.user_id)
    return and_(Cost.workspace_id == context.selected_workspace(), or_(false(), *scopes))


class MarginStopSource:
    def visible(self, context: PermissionContext, object_id: ColumnElement[str]) -> ColumnElement[bool]:
        if context.is_fde_admin or not context.allows(DECIDE) or not context.allows(READ):
            return false()
        # 收件箱 SQL 使用已核对的原单行域。映射改变期间先隐藏旧卡，详情再次查实时原单。
        current_mapping = select(func.max(MappingVersion.id)).where(
            MappingVersion.workspace_id == context.selected_workspace(),
        ).scalar_subquery()
        return select(Cost.order_no).where(
            stored_scope(context), Cost.order_no == object_id, Cost.evaluated_fact.is_not(None),
            Cost.mapping_id == current_mapping, authority(context, DECIDE),
        ).exists()

    def load(self, db: Session, context: PermissionContext, object_id: str, *, lock: bool) -> StopFacts | None:
        if context.is_fde_admin or not context.allows(DECIDE) or not context.allows(READ):
            return None
        workspace = context.selected_workspace()
        if lock:
            workspace_guard(db, workspace, read=True)
        cost = lock_cost(db, workspace, object_id) if lock else db.get(Cost, (workspace, object_id))
        if cost is None or cost.evaluated_fact is None:
            return None
        try:
            row = one(db, context, object_id)
        except HTTPException as error:
            if error.status_code == 404:
                return None
            raise
        redline = get_policy(db, workspace).redline
        if not risk(row, redline):
            return None
        evidence: list[JsonValue] = list(row.evidence)
        return StopFacts(
            row.fact_version, f"{object_id} 低毛利复核",
            {
                "summary": "不含税毛利率跌破企业红线，需要财务核对原单依据",
                "原单": "/business/margin?" + urlencode({"workspace": workspace, "order_no": object_id}),
                "销售订单": object_id,
                "不含税收入": str(row.revenue),
                "毛利": str(row.margin),
                "加急费": str(row.expedite),
                "依据": evidence,
            },
            {"当前毛利率": str(row.margin_rate), "企业红线": str(redline)},
            "核对加急费、折让和收入依据，确认财务跟进",
        )

    def decided(
        self, db: Session, context: PermissionContext, object_id: str, proposal_id: int, *,
        approved: bool, fact_version: str,
    ) -> None:
        source = self.load(db, context, object_id, lock=True)
        cost = lock_cost(db, context.selected_workspace(), object_id)
        if source is None or source.fact_version != fact_version or cost is None or cost.proposal_id != proposal_id:
            raise HTTPException(409, "毛利依据已变化，请重取提案")
        before = cost.follow_up
        cost.follow_up = "approved" if approved else "rejected"
        record(db, context, "decided", object_id, {"follow_up": before},
               {"follow_up": cost.follow_up, "proposal_id": proposal_id, "fact_version": fact_version})
