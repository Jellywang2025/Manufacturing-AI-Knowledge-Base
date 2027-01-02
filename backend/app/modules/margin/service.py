from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException
from pydantic import JsonValue
from sqlalchemy import and_, case, false, func, insert, select, true
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import CTE

from app.core.policy import (
    PermissionContext,
    active_user_condition,
    background_web_context,
)
from app.decision_ports import fresh_actor
from app.infra.worker_queue import enqueue
from app.modules.analytics.overview_service import business_date
from app.modules.margin.models import (
    Cost,
    History,
    HistoryAccess,
    Policy,
    PolicyDraft,
    RevenueSource,
    Snapshot,
)
from app.modules.margin.query import (
    company_finance,
    get_policy,
    ledger_anchor,
    money,
    one,
    posting_cutoff,
    report_rows,
    warehouse,
)
from app.modules.margin.schemas import (
    DECIDE,
    READ,
    WRITE,
    CostCommand,
    PolicyCommand,
    PolicyView,
    RevenueSourceCommand,
    SnapshotCommand,
)
from app.modules.margin.snapshots import (
    BASES,
    ENTRY_LIMIT,
    add_domain,
    book_digest,
    closing_book,
    closing_version,
    save_domains,
)
from app.modules.margin.sources import (
    MarginWarehouse,
    authority,
    cents,
    current_approvals,
    current_mapping,
    invoices,
    order_inputs,
    order_scope,
    ordered_invoices,
    orders,
    payments,
    period_rows,
    red_totals,
    required_access,
    role_scope,
)
from app.modules.ontology.locks import lock_sqlite
from app.modules.system.models import (
    DataScope,
    Role,
    RolePermission,
    User,
    UserRole,
    Workspace,
    utc_now,
)
from app.modules.system.service import audit
from app.spec07_ports import (
    JsonObject,
    MarginQuery,
    MarginRow,
    Recheck,
    Revenue,
    StopFacts,
    StopPort,
)
from app.web_authority import WebAuthority
from margin_domain_pack import COST

ACTIONS = {
    "margin.costs": "补录订单毛利依据", "margin.policy": "确认毛利口径",
    "margin.decided": "毛利 STOP 处置", "margin.recheck_denied": "拒绝无效毛利重评",
    "margin.write_denied": "拒绝毛利变更",
    "margin.revenue_source": "确认不含税收入来源",
    "margin.snapshot": "封存月度毛利依据",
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
    if db.get_bind().dialect.name == "sqlite" and not read:
        lock_sqlite(db, Workspace, (Workspace.id == workspace,))
        return
    db.execute(select(Workspace.id).where(Workspace.id == workspace)
               .with_for_update(read=read, key_share=not read))


@dataclass(frozen=True)
class AuditOrigin:
    contract_key: str
    domains: frozenset[tuple[str, str]]
    scope_revision: str | None


def record(
    db: Session, context: PermissionContext, kind: str, number: str | None,
    before: JsonObject | None, after: JsonObject, *,
    snapshot_period: date | None = None, origin: AuditOrigin | None = None,
) -> None:
    workspace = context.selected_workspace()
    event = History(
        workspace_id=workspace, order_no=number, status=kind, actor_id=context.user_id,
        before=before, after=after, snapshot_period=snapshot_period,
        contract_key=origin.contract_key if origin else None, scope_revision=origin.scope_revision if origin else None,
    )
    db.add(event)
    db.flush()
    if origin and origin.domains:
        db.execute(insert(HistoryAccess), [
            {"history_id": event.id, "owner": owner, "department": department}
            for owner, department in sorted(origin.domains)
        ])
    # 系统审计留操作和关联编号，业务事实只通过受行域限制的历史读取。
    audit(db, context.user_id, workspace, f"margin.{kind}", resource_id=event.id, after={"status": kind})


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


STOP_OPERATIONS = (READ, DECIDE, "harness:read", "harness:decide")
STOP_DUTIES = ("finance-director", "chair")


def current_stop_actor(context: PermissionContext):
    duty = select(UserRole.role_id).join(Role).where(
        UserRole.user_id == context.user_id, Role.id.in_(context.role_ids),
        Role.workspace_id == context.selected_workspace(), Role.code.in_(STOP_DUTIES),
        Role.is_active, Role.deleted_at.is_(None),
    ).exists()
    return and_(duty, *(authority(context, code) for code in STOP_OPERATIONS))


def financial_access(source: MarginWarehouse, root: CTE, physical: CTE, basis: Revenue) -> CTE:
    cutoff = posting_cutoff()
    raw = invoices(source, scoped=False)
    bills = ordered_invoices(source, root, raw, cutoff=cutoff) if raw is not None else None
    ledger = bills if basis == "invoice" else None
    if basis == "received" and bills is not None and raw is not None:
        ledger = payments(source, root, bills, raw, scoped=False)
    if ledger is not None:
        ledger = period_rows(source, ledger, None, end=cutoff)
    return required_access(physical, bills, ledger)


def audit_origin(
    db: Session, actor: PermissionContext, number: str, order_witness: str | None, *, decision: bool = False,
) -> AuditOrigin:
    with warehouse(db, actor) as source:
        if source is not None and order_witness:
            physical, _ = order_inputs(source, number=number, scoped=False)
            root = orders(source, READ, number=number)
            if physical is not None and root is not None:
                scope = (financial_access(source, root, physical, get_policy(db, actor.selected_workspace()).basis)
                         if decision else required_access(physical, None, None))
                rows = db.execute(select(root.c.contract, scope.c.owner, scope.c.department).select_from(
                    root.join(scope, true()),
                ).where(root.c.coherent == 1, root.c.order_witness == order_witness, scope.c.scoped == 1).distinct()).all()
                if rows:
                    return AuditOrigin(rows[0].contract, frozenset(
                        (row.owner or "", row.department or "") for row in rows
                    ), source.scope_revision if decision else None)
    raise HTTPException(409, "订单历史依据已变化，请刷新后重取")


def cost_red_evidence(
    db: Session, actor: PermissionContext, number: str, red: JsonObject | None,
) -> tuple[list[JsonValue], AuditOrigin | None]:
    witness = red.get("witness") if red else None
    if not isinstance(witness, str):
        return [], None
    with warehouse(db, actor) as source:
        root = orders(source, READ, number=number) if source is not None else None
        raw = invoices(source) if source is not None else None
        if source is not None and root is not None and raw is not None:
            bills = ordered_invoices(source, root, raw, cutoff=posting_cutoff())
            stamp = red_totals(source, bills)
            rows = db.execute(select(
                bills, bills.c.day.label("business_day"),
            ).join(stamp, stamp.c.number == bills.c.number).where(
                stamp.c.witness == witness, stamp.c.visible == 1, bills.c.credit == 1,
                bills.c.attributed == 1, bills.c.copies == 1, bills.c.visible == 1,
            ).order_by(bills.c.origin, bills.c.batch, bills.c.position).limit(ENTRY_LIMIT + 1)).mappings().all()
            if len(rows) > ENTRY_LIMIT:
                raise HTTPException(422, "红字依据超出单次核对容量")
            if rows:
                domains: set[tuple[str, str]] = set()
                points: list[JsonValue] = []
                for row in rows:
                    add_domain(domains, row)
                    add_domain(domains, row, "original_")
                    points.append(ledger_anchor(source, row, "invoice", red=True, private=True))
                return points, AuditOrigin(rows[0]["contract"], frozenset(domains), source.scope_revision)
    raise HTTPException(409, "红字历史依据已变化，请刷新后重取")


def cost_revision(
    cost: Cost, row: MarginRow, *, red_evidence: list[JsonValue], redline: Decimal,
) -> JsonObject:
    return {
        "version": cost.version, "fact_version": row.fact_version, "mapping_id": cost.mapping_id,
        "policy_version": row.policy_version, "basis": row.basis, "include_expedite": row.include_expedite,
        "redline": str(redline), "status": row.status,
        "region": cost.region, "cost": str(money(cost.cost)) if cost.cost is not None else None,
        "expedite": str(money(cost.expedite)), "freight": str(money(cost.freight)), "discount": str(money(cost.discount)),
        "red_aligned": cost.red_aligned, "red_witness": cost.red_witness, "reference": cost.evidence,
        "source": {"table": cost.source_table, "batch": cost.source_batch,
                   "position": cost.source_position, "witness": cost.source_witness},
        "red_evidence": red_evidence,
    }


def previous_cost_revision(
    db: Session, cost: Cost, contract: str,
) -> tuple[History | None, frozenset[tuple[str, str]]]:
    event = db.scalar(select(History).where(
        History.workspace_id == cost.workspace_id, History.order_no == cost.order_no,
        History.status == "costs", History.contract_key == contract,
    ).order_by(History.created_at.desc(), History.id.desc()).limit(1))
    if event is None or event.after.get("version") != cost.version:
        return None, frozenset()
    domains = db.execute(select(HistoryAccess.owner, HistoryAccess.department).where(HistoryAccess.history_id == event.id))
    return event, frozenset((owner, department) for owner, department in domains)


def recipient_context(db: Session, initial: PermissionContext, number: str) -> PermissionContext | None:
    workspace = initial.selected_workspace()
    with warehouse(db, initial) as source:
        if source is None:
            return None
        physical, _ = order_inputs(source, number=number, scoped=False)
        root = order_scope(source, None, number=number)
        if physical is None or root is None:
            return None
        basis = get_policy(db, workspace).basis
        contributions = financial_access(source, root, physical, basis)
        required = STOP_OPERATIONS
        duties = select(
            UserRole.user_id.label("user_id"),
            func.min(case((Role.code == "finance-director", 0), else_=1)).label("priority"),
        ).join(Role, Role.id == UserRole.role_id).where(
            Role.workspace_id == workspace, Role.is_active, Role.deleted_at.is_(None),
            Role.code.in_(STOP_DUTIES),
        ).group_by(UserRole.user_id).cte()
        roles = select(UserRole.user_id, Role.id, Role.data_scope).join(Role, Role.id == UserRole.role_id).where(
            Role.workspace_id == workspace, Role.is_active, Role.deleted_at.is_(None),
        ).cte()
        entitled = select(roles.c.user_id).join(RolePermission, RolePermission.role_id == roles.c.id).where(
            RolePermission.permission_code.in_(required),
        ).group_by(roles.c.user_id).having(func.count(func.distinct(RolePermission.permission_code)) == len(required))
        line_access = select(roles.c.id).where(
            roles.c.user_id == User.id,
            role_scope(workspace, User, roles.c, contributions.c.owner, contributions.c.department),
        ).correlate(User, contributions).exists()
        denied = select(contributions.c.scoped).where(contributions.c.scoped == 1, ~line_access).correlate(User).exists()
        winner = db.scalar(select(User.id).join(duties, duties.c.user_id == User.id).where(
            current_mapping(source), current_approvals(source), User.workspace_id == workspace,
            ~User.is_fde_admin, active_user_condition(), User.id.in_(entitled),
            select(root.c.number).where(root.c.coherent == 1).exists(), ~denied,
        ).order_by(duties.c.priority, User.id).limit(1))
    if winner is None:
        return None
    try:
        return background_web_context(db, workspace, winner)
    except HTTPException as error:
        if error.status_code not in {401, 403}:
            raise
        return None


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
    cost.source_witness = row["order_witness"]
    cost.source_batch, cost.source_position, cost.source_table = row["batch"], row["position"], row["origin"]
    cost.owner_id = int(row["owner"]) if str(row["owner"]).isdigit() else None
    cost.department_id = int(row["department"]) if str(row["department"]).isdigit() else None


def risk(row: MarginRow, redline: Decimal) -> bool:
    return row.margin_rate is not None and row.margin_rate < redline


def stop_version(fact: str, actor: PermissionContext) -> str:
    return sha256(f"{fact}:{actor.user_id}:{actor.role_ids}".encode()).hexdigest()


def selected_recipient(
    db: Session, cost: Cost, context: PermissionContext | None = None,
) -> tuple[PermissionContext, MarginRow] | None:
    # 落仓和收件源查询都只用空间内生效映射。这里的初始上下文只用于定位空间，
    # SQL 先对所有候选做完整行域与操作核验，再为唯一赢家重建授权。
    if context is None:
        from app.modules.margin.query import warehouse_context

        context = warehouse_context(cost.workspace_id)
    actor = recipient_context(db, context, cost.order_no)
    if actor is None or not all(actor.allows(code) for code in STOP_OPERATIONS):
        return None
    try:
        return actor, one(db, actor, cost.order_no)
    except HTTPException as error:
        if error.status_code != 404:
            raise
        return None


def refresh(
    db: Session, stops: StopPort, cost: Cost, *, recheck: Recheck | None = None,
) -> None:
    workspace, number = cost.workspace_id, cost.order_no
    threshold = get_policy(db, workspace).redline
    recipient = selected_recipient(db, cost)
    if recipient is None or not risk(recipient[1], threshold):
        if cost.proposal_id is not None:
            stops.retire(db, workspace, "margin", number)
        cost.proposal_id = None
        cost.evaluated_fact = None
        cost.assignee_id = None
        cost.follow_up = None
        return
    actor, eligible = recipient
    mapping, origin = original_one(db, actor, number, READ)
    update_origin(cost, mapping, origin)
    # 事实与岗位都仍有效时 open 由共享提案端口幂等；换人进入同一业务键的新版本。
    cost.evaluated_fact = eligible.fact_version
    if cost.assignee_id != actor.user_id or cost.proposal_id is None:
        cost.follow_up = "pending"
    cost.assignee_id = actor.user_id
    db.flush()
    ref = stops.open(db, workspace, "margin", number, fact_version=stop_version(eligible.fact_version, actor), recheck=recheck)
    cost.proposal_id = ref.proposal_id
    cost.follow_up = ref.status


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
    if not origin["coherent"]:
        raise HTTPException(409, "订单或合同归属待核，暂不能补录毛利")
    red = next((point for point in before.evidence if point["source"] == "margin_red_basis"), None)
    if form.red_aligned and red is not None and red.get("originals_matched") is not True:
        raise HTTPException(422, "红字必须先通过来源映射关联当前订单的唯一原票")
    red_evidence, red_origin = cost_red_evidence(db, actor, number, red)
    redline = get_policy(db, workspace).redline
    attached = (cost.source_table, cost.source_batch, cost.source_position) == (
        origin["origin"], origin["batch"], origin["position"],
    ) and cost.source_witness in (None, origin["order_witness"])
    previous, previous_domains = previous_cost_revision(db, cost, origin["contract"]) if attached else (None, frozenset())
    if previous is not None:
        old_image = previous.after
    elif attached:
        # 种子或首次补录只有已存字段。当前红票不能冒充此前签认过的物理明细。
        old_image = cost_revision(cost, before, red_evidence=[], redline=redline)
        old_image["red_witness"] = None
    else:
        old_image = None
    facts = COST.validate_form({
        "sales_order_no": number, "cost": str(form.cost) if form.cost is not None else None,
        "expedite": str(form.expedite), "discount": str(form.discount), "freight": str(form.freight),
        "region": form.region or cost.region, "basis_note": form.evidence,
    })
    update_origin(cost, version, origin)
    cost.version += 1
    cost.region = facts["region"]
    cost.cost = None if facts["cost"] is None else cents(Decimal(facts["cost"]))
    cost.expedite, cost.freight, cost.discount = map(cents, (form.expedite, form.freight, form.discount))
    cost.red_aligned, cost.evidence = form.red_aligned, form.evidence
    witness = red.get("witness") if red else None
    cost.red_witness = witness if form.red_aligned and isinstance(witness, str) else None
    db.flush()
    refresh(db, stops, cost, recheck=recheck)
    db.flush()
    after = one(db, actor, number)
    after_red = next((point for point in after.evidence if point["source"] == "margin_red_basis"), None)
    if red != after_red or before.policy_version != after.policy_version:
        raise HTTPException(409, "毛利口径或红字依据已变化，请刷新后重取")
    proof = audit_origin(db, actor, number, cost.source_witness)
    if red_origin is not None and proof.contract_key != red_origin.contract_key:
        raise HTTPException(409, "订单历史依据已变化，请刷新后重取")
    revisions = {item.scope_revision for item in (previous, red_origin) if item is not None and item.scope_revision is not None}
    domains = proof.domains | previous_domains | (red_origin.domains if red_origin else frozenset())
    # 两次历史记录使用不同的票款行域映射时，保留原证据，限现有全厂权限回读。
    scope_revision = "" if len(revisions) > 1 else next(iter(revisions), None)
    image = cost_revision(cost, after, red_evidence=red_evidence, redline=redline)
    image["submitted_fact_version"] = form.fact_version
    record(db, actor, "costs", number, old_image, image, origin=AuditOrigin(proof.contract_key, domains, scope_revision))
    return after


SOURCE_OBJECTS = {"contract": "sales_orders", "invoice": "invoices", "received": "payments"}


def source_options(db: Session, actor: PermissionContext) -> JsonObject:
    require(actor, DECIDE)
    if not company_finance(db, actor):
        raise HTTPException(403, "收入来源签认需要全厂数据范围")
    with warehouse(db, actor) as source:
        if source is None:
            return {"mapping_id": None, "items": []}
        options: list[JsonValue] = []
        registered = {(row.basis, row.table_name): row for row in db.scalars(select(RevenueSource).where(
            RevenueSource.workspace_id == actor.selected_workspace(), RevenueSource.mapping_id == source.mapping.id,
        ))}
        seen: set[tuple[str, str]] = set()
        for basis, object_code in SOURCE_OBJECTS.items():
            for binding in source.bindings(object_code):
                name = binding.source.table_name
                table = source.warehouse.tables.get(name)
                if table is None or (basis, name) in seen:
                    continue
                seen.add((basis, name))
                existing = registered.get((basis, name))
                fields: list[JsonValue] = [*sorted(table.columns)]
                options.append({"basis": basis, "table_name": name, "fields": fields,
                                "revision": existing.revision if existing else 0,
                                "amount_field": existing.amount_field if existing else None,
                                "reference": existing.reference if existing else None,
                                "red_reference_field": existing.red_reference_field if existing else None})
        return {"mapping_id": source.mapping.id, "items": options}


def configure_revenue(db: Session, initial: PermissionContext, form: RevenueSourceCommand) -> JsonObject:
    workspace = require(initial, DECIDE)
    workspace_guard(db, workspace, read=False)
    actor = current(db, initial, DECIDE)
    if not company_finance(db, actor):
        raise HTTPException(403, "收入来源签认需要全厂数据范围")
    with warehouse(db, actor) as source:
        if source is None or source.mapping.id != form.mapping_id:
            raise HTTPException(409, "数据映射已变，请重取可签认来源")
        table = source.warehouse.tables.get(form.table_name)
        if table is None or not any(binding.source.table_name == form.table_name
                                    for binding in source.bindings(SOURCE_OBJECTS[form.basis])):
            raise HTTPException(422, "来源须属于所选口径的生效映射")
        fields = {form.amount_field}
        if form.red_reference_field is not None:
            fields.add(form.red_reference_field)
            if form.basis != "invoice" or len(fields) != 2:
                raise HTTPException(422, "红字关联须使用独立的原票号字段")
        if not fields <= set(table.columns):
            raise HTTPException(422, "来源字段不在当前已落仓台账")
    key = (workspace, form.mapping_id, form.basis, form.table_name)
    row = db.get(RevenueSource, key, populate_existing=True)
    before = {"revision": row.revision, "amount_field": row.amount_field,
              "red_reference_field": row.red_reference_field, "reference": row.reference} if row else None
    if (row.revision if row else 0) != form.revision:
        raise HTTPException(409, "收入来源已变，请重取")
    if row is None:
        row = RevenueSource(workspace_id=workspace, mapping_id=form.mapping_id, basis=form.basis,
                            table_name=form.table_name)
        db.add(row)
    row.amount_field = form.amount_field
    row.red_reference_field = form.red_reference_field
    row.revision = form.revision + 1
    row.reference = form.reference
    assert actor.user_id is not None
    row.actor_id = actor.user_id
    after = form.model_dump(mode="json")
    after["revision"] = row.revision
    record(db, actor, "revenue_source", None, before, after)
    enqueue(db, workspace, "margin_policy_recheck", {"policy_version": get_policy(db, workspace).version})
    return after


def closing_basis(
    db: Session, actor: PermissionContext, number: str, period: date,
) -> tuple[dict[Revenue, int | None], bool, str]:
    require(actor, DECIDE)
    check_period(period)
    if not company_finance(db, actor):
        raise HTTPException(403, "月末封存需要全厂数据范围")
    _, origin = original_one(db, actor, number, READ)
    if not origin["coherent"]:
        raise HTTPException(409, "订单归属待核")
    book, amounts, witness, matched = closing_book(db, actor, number, period)
    if not company_finance(db, actor):
        raise HTTPException(403, "月末封存需要全厂数据范围")
    _, current_origin = original_one(db, actor, number, READ)
    if current_origin["order_witness"] != origin["order_witness"] or current_origin["contract"] != origin["contract"]:
        raise HTTPException(409, "订单事实已变，请重取")
    return amounts, matched, closing_version(period, book, amounts, witness)


def check_period(period: date) -> None:
    if period.day != 1 or period >= business_date().replace(day=1):
        raise HTTPException(422, "请选择已经结束的自然月")


def seal_month(
    db: Session, initial: PermissionContext, number: str, form: SnapshotCommand,
) -> JsonObject:
    workspace = require(initial, DECIDE)
    check_period(form.period)
    workspace_guard(db, workspace, read=False)
    actor = current(db, initial, DECIDE)
    if actor.data_scope != DataScope.ALL:
        raise HTTPException(403, "月末封存需要全厂数据范围")
    _, origin = original_one(db, actor, number, READ)
    if not origin["coherent"] or one(db, actor, number).fact_version != form.fact_version:
        raise HTTPException(409, "订单事实已变，请重取")
    if db.get(Snapshot, (workspace, number, form.period)) is not None:
        raise HTTPException(409, "该月已有封存依据")
    book, signed, red_witness, matched = closing_book(db, actor, number, form.period)
    amounts = {key: None if getattr(form, key) is None else cents(getattr(form, key)) for key in BASES}
    if amounts != signed:
        raise HTTPException(422, "封存收入须与本月签认净额分录一致。缺证据的口径请留空")
    proof_version = closing_version(form.period, book, signed, red_witness)
    if form.book_version is not None and form.book_version != proof_version:
        raise HTTPException(409, "本期签认分录或核平见证已变化，请重新预览")
    if form.red_aligned and (not matched or (red_witness is not None and form.book_version != proof_version)):
        raise HTTPException(422, "本期红字须通过本月预览核对原票及累计冲红后签认")
    if (book, signed, red_witness, matched) != closing_book(db, actor, number, form.period):
        raise HTTPException(409, "封存期间的台账已变，请重新核对")
    actor = current(db, actor, DECIDE)
    if actor.data_scope != DataScope.ALL:
        raise HTTPException(403, "月末封存需要全厂数据范围")
    assert actor.user_id is not None
    now = utc_now()
    values = form.model_dump(mode="json", exclude={"fact_version", "book_version", "evidence"})
    witness = book_digest({
        "order": number, "mapping": origin["order_witness"], "contract": origin["contract_witness"],
        "signed_by": actor.user_id, "sealed_at": now.isoformat(), "red_witness": red_witness,
        "values": values, "note": form.evidence, "book": book,
    })
    monetary = {key: None if value is None else cents(value) for key, value in (
        ("cost", form.cost), ("expedite", form.expedite), ("freight", form.freight), ("discount", form.discount),
    )}
    scope_revision = book["scope_revision"]
    assert isinstance(scope_revision, str)
    db.add(Snapshot(workspace_id=workspace, order_no=number, period=form.period, region=form.region,
                    scope_revision=scope_revision,
                    red_aligned=form.red_aligned, evidence=form.evidence, contract_key=origin["contract"],
                    signer_id=actor.user_id, sealed_at=now, witness=witness, evidence_rows=book, scope_complete=True,
                    source_batch=origin["batch"], source_position=origin["position"], **amounts, **monetary))
    db.flush()
    save_domains(db, workspace, number, form.period, book)
    after = {**values, "witness": witness, "book_version": proof_version, "sealed_at": now.isoformat()}
    record(db, actor, "snapshot", number, None, after, snapshot_period=form.period)
    return after


class MarginStopSource:
    def visible(
        self, context: PermissionContext, object_id: ColumnElement[str], *, db: Session | None = None,
    ) -> ColumnElement[bool]:
        if context.is_fde_admin or not context.allows(DECIDE) or not context.allows(READ):
            return false()
        if db is None:
            # 没有原始仓连接时无法安全作出当前原单可见结论。
            return false()
        workspace = context.selected_workspace()
        assigned = select(Cost.order_no).where(
            Cost.workspace_id == workspace, Cost.assignee_id == context.user_id, Cost.evaluated_fact.is_not(None),
        )
        with warehouse(db, context) as source:
            visible = orders(source, READ, candidates=assigned) if source is not None else None
            if visible is None or source is None:
                return false()
            policy = get_policy(db, workspace)
            facts = report_rows(source, visible, MarginQuery(), policy)
            live_policy = select(Policy.version).where(Policy.workspace_id == workspace).scalar_subquery()
            return select(Cost.order_no).join(facts, facts.c.number == Cost.order_no).where(
                Cost.workspace_id == workspace, Cost.order_no == object_id, current_stop_actor(context),
                Cost.evaluated_fact.is_not(None), Cost.mapping_id == source.mapping.id,
                func.coalesce(live_policy, 1) == policy.version, Cost.source_witness == facts.c.order_witness, facts.c.rank_rate < policy.redline,
                Cost.assignee_id == context.user_id,
            ).exists()

    def load(self, db: Session, context: PermissionContext, object_id: str, *, lock: bool) -> StopFacts | None:
        if context.is_fde_admin or not context.allows(DECIDE) or not context.allows(READ):
            return None
        workspace = context.selected_workspace()
        if lock:
            workspace_guard(db, workspace, read=True)
        cost = lock_cost(db, workspace, object_id) if lock else db.get(Cost, (workspace, object_id))
        if cost is None or cost.evaluated_fact is None or not db.scalar(select(current_stop_actor(context))):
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
        recipient = selected_recipient(db, cost, context)
        if recipient is None or recipient[0].user_id != context.user_id or recipient[0].user_id != cost.assignee_id:
            return None
        evidence: list[JsonValue] = list(row.evidence)
        return StopFacts(
            stop_version(row.fact_version, recipient[0]), f"{object_id} 低毛利复核",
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
        proof = audit_origin(db, context, object_id, cost.source_witness, decision=True)
        before = cost.follow_up
        cost.follow_up = "approved" if approved else "rejected"
        record(db, context, "decided", object_id, {"follow_up": before},
               {"follow_up": cost.follow_up, "proposal_id": proposal_id, "fact_version": fact_version}, origin=proof)
