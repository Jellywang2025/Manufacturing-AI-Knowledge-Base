import hashlib
import json
from collections.abc import Callable

from fastapi import HTTPException, Request
from sqlalchemy import case, or_, select
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
)
from app.modules.ontology.access import RULING_CREATE, ensure_current_access
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.ontology.locks import lock_workspace
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.ontology.ruling_schemas import (
    CardDetails,
    CardInput,
    CardSummary,
    Comparison,
    Owner,
    Provenance,
)
from app.modules.ontology.ruling_sources import (
    calculate_delivery,
    delivery_sources,
)
from app.modules.system.models import (
    AuditLog,
    DataScope,
    User,
)
from app.modules.system.service import audit, lock_organization
from otc_domain_pack.delivery import DEFINITIONS


def card_summary(card: RulingCard) -> CardSummary:
    return CardSummary(
        id=card.id,
        name=card.name,
        owner=Owner(user_id=card.owner_user_id, username=card.owner_name),
    )


def card_details(card: RulingCard) -> CardDetails:
    return CardDetails(
        **card_summary(card).model_dump(),
        provenance=Provenance.model_validate(card.provenance),
        comparison=[Comparison.model_validate(item) for item in card.comparison],
    )


def stage_card(
    form: CardInput,
    request: Request,
    db: Session,
    context: PermissionContext,
    *,
    authorize: Callable[[], PermissionContext],
) -> CardDetails:
    workspace_id = context.selected_workspace()
    positions = sorted(form.positions, key=lambda position: position.method)
    department_ids = {position.department_id for position in positions}
    if {position.method for position in positions} != DEFINITIONS.keys() or len(
        department_ids
    ) != 2:
        raise HTTPException(422, "请选择两个不同部门，分别登记发货与签收主张")
    fingerprint = hashlib.sha256(
        json.dumps(
            form.model_copy(update={"positions": positions}).model_dump(), sort_keys=True
        ).encode("utf-8")
    ).hexdigest()
    if context.credential_type != "web" or context.data_scope != DataScope.ALL:
        raise HTTPException(403, "指标口径裁决需要全公司数据权限")
    lock_workspace(db, workspace_id)
    queries = ontology_queries(db, context)
    actor = ensure_current_access(db, context, RULING_CREATE, authorize=authorize)
    existing = db.scalar(
        select(RulingCard).where(
            RulingCard.workspace_id == workspace_id,
            RulingCard.request_fingerprint == fingerprint,
        )
    )
    if existing is not None:
        ensure_current_access(db, context, RULING_CREATE, authorize=authorize)
        return card_details(existing)

    owners = queries.eligible_owners(form.owner_user_id)
    if not owners:
        raise HTTPException(422, "请选择本企业具备确认权限的数据所有者")
    mapping = queries.active_mapping()
    if mapping is None or mapping.id != form.mapping_version_id:
        raise HTTPException(409, "生效映射已变化，请重新选择落仓来源")
    with read_landed_catalog(db, context) as warehouse:
        source = next(delivery_sources(warehouse, mapping, form.batch_id), None)
        if source is None:
            raise HTTPException(422, "所选批次不属于生效映射或缺少裁决所需的字段")
        totals = calculate_delivery(warehouse, source)
        provenance = Provenance(
            **source.option(mapping.id).model_dump(), raw_doc_nos=totals.raw_doc_nos
        )
    # 计算结束后再与组织变更串行，按当前部门状态和名称保存主张快照。
    lock_organization(db, workspace_id)
    departments = {
        dept.id: dept.name
        for dept in queries.eligible_departments(department_ids)
    }
    if departments.keys() != department_ids:
        raise HTTPException(422, "请选择本企业的主张部门")
    comparison = [
        Comparison(
            department_name=departments[position.department_id],
            method=position.method,
            definition=DEFINITIONS[position.method],
            value=totals.values[position.method],
        ).model_dump(mode="json")
        for position in form.positions
    ]
    ensure_current_access(db, context, RULING_CREATE, authorize=authorize)
    # 创建者和所有者与批量撤权使用同一账号顺序，外键检查无需补锁低 ID 账号。
    db.scalars(
        select(User.id)
        .where(
            User.id.in_({actor.id, form.owner_user_id}),
            or_(User.id == actor.id, User.workspace_id == workspace_id),
        )
        .order_by(User.id)
        .with_for_update(read=True)
    ).all()
    ensure_current_access(db, context, RULING_CREATE, authorize=authorize)
    owners = queries.eligible_owners(form.owner_user_id)
    if not owners:
        raise HTTPException(422, "请选择本企业具备确认权限的数据所有者")
    card = RulingCard(
        workspace_id=workspace_id,
        name=form.name,
        owner_user_id=owners[0].id,
        owner_name=owners[0].username,
        mapping_version_id=mapping.id,
        batch_id=form.batch_id,
        request_fingerprint=fingerprint,
        provenance=provenance.model_dump(mode="json"),
        comparison=comparison,
    )
    db.add(card)
    db.flush()
    audit(
        db,
        context.user_id,
        workspace_id,
        "ontology.ruling.create",
        card.id,
        after={"status": "PENDING"},
    )
    with db.no_autoflush:
        authorize()
    return card_details(card)


def ruling_history_fields(workspace_id: int):
    created_at = (
        select(AuditLog.created_at)
        .where(
            AuditLog.workspace_id == workspace_id,
            AuditLog.action == "ontology.ruling.create",
            AuditLog.resource_id == RulingCard.id,
        )
        .order_by(AuditLog.id)
        .limit(1)
        .scalar_subquery()
    )
    confirmed = select(RulingVersion.id).where(RulingVersion.card_id == RulingCard.id).exists()
    return created_at, case((confirmed, "confirmed"), else_="pending")
