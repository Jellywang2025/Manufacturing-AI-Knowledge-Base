"""订单事实和授权从生效映射取得。草案源独立于发货和财务写入口。"""

from dataclasses import dataclass
from hashlib import sha256
from json import dumps

from fastapi import HTTPException
from sqlalchemy import String, cast, false, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.core.policy import PermissionContext
from app.decision_ports import fresh_actor
from app.infra.raw_warehouse import _ESCAPE, _encode
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.exploration.models import DraftSource
from app.modules.exploration.planning import DRAFT, OVERVIEW, Action, can_draft, same_authority
from app.modules.exploration.source_rows import current_orders, landed_batches
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_projection_service import lock_contract_confirmation
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.ontology.locks import lock_sqlite
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.system.audit import audit
from app.modules.system.models import DataScope, Workspace, utc_now
from app.spec07_ports import DraftInput, JsonObject, Recheck, StopFacts, StopPort

DRAFT_CREATED = "exploration.draft.create"
ACTIONS: dict[Action, str] = {"pause_shipment": "暂停发货", "mark_high_risk": "标记高危"}


@dataclass(frozen=True)
class Original:
    number: str
    contract: str
    batch: int
    record: str
    mapping: int
    owner: int | None
    dept: int | None
    version: str
    position: int
    proof: str

    def evidence(self) -> JsonObject:
        return {
            "source": "sales_order", "order_no": self.number, "contract_no": self.contract,
            "record_id": self.record, "batch_id": self.batch, "mapping_version_id": self.mapping,
            "row_position": self.position,
        }


def numeric_id(value: object) -> int | None:
    raw = text_value(value)
    return int(raw) if raw.isdecimal() else None


def original(
    db: Session, context: PermissionContext, number: str | None, action: Action, *, customer: str | None = None,
) -> Original | None:
    if not context.allows(OVERVIEW) or not (number or customer):
        return None
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        return None
    with read_landed_catalog(db, context) as landed:
        source = AnalyticsWarehouse(landed, context, mapping)
        selectors: list[tuple[str, set[str]]] = []
        if number:
            selectors.append(("sales_order_no", {number}))
        elif customer:
            customer_keys = set()
            for binding in source.bindings("customers"):
                if source.usable(binding, {"customer_no", "customer_name"}):
                    no, name = (binding.fields[field] for field in ("customer_no", "customer_name"))
                    customer_keys.update(text_value(row[0]) for row in source.scan(
                        binding, (no,), relation=(name, {customer}), within_scope=False,
                    ))
            customer_keys.discard("")
            if customer_keys:
                selectors.append(("customer_no", customer_keys))
            selectors.append(("consignee_name", {customer}))
        matched = {}
        for binding in source.bindings("sales_orders"):
            if not source.usable(binding, {"sales_order_no", "contract_no"}):
                continue
            fields = binding.fields
            source_table = landed.tables[binding.source.table_name]
            names = ("sales_order_no", "contract_no", "owner_user_id", "department_id")
            available = [name for name in names if fields.get(name) in source_table.columns]
            columns = ("ingest_batch_id", "raw_doc_no", *(fields[name] for name in available))
            for key, values in selectors:
                if fields.get(key) not in source_table.columns:
                    continue
                for batch, record, position, proof, *items in source.scan(
                    binding, columns, relation=(fields[key], values), identity=True, fingerprint=True,
                ):
                    data = dict(zip(available, items, strict=True))
                    identity = (binding.source.table_name, batch, position, data["sales_order_no"], data["contract_no"])
                    matched[identity] = batch, record, position, proof, data
                    if len(matched) > 1:
                        return None
        if not matched:
            return None
        batch, record, position, proof, values_by_name = next(iter(matched.values()))
        order = text_value(values_by_name["sales_order_no"])
        contract = text_value(values_by_name["contract_no"])
        if (
            not order or not contract or not isinstance(batch, int) or not isinstance(position, int)
            or not isinstance(proof, str)
        ):
            return None
        valid = current_orders(source, numbers={order})
        if valid is None or not db.scalar(select(select(valid.c.number).where(
            valid.c.batch == batch, valid.c.position == position, valid.c.proof == proof,
        ).exists())):
            return None
        version = sha256(dumps(
            [context.selected_workspace(), mapping.id, action, order, batch, record, position, proof],
            default=str, ensure_ascii=False,
        ).encode()).hexdigest()
        return Original(
            order, contract, batch, text_value(record), mapping.id,
            numeric_id(values_by_name.get("owner_user_id")), numeric_id(values_by_name.get("department_id")),
            version, position, proof,
        )


def why(action: str) -> str:
    return "请责任人核对履约与回款依据，决定是否安排后续跟进。"


class AssistantStopSource:
    def visible(
        self, context: PermissionContext, object_id: ColumnElement[str], *, db: Session | None = None,
    ) -> ColumnElement[bool]:
        if context.is_fde_admin or not context.allows(OVERVIEW):
            return false()
        workspace = context.selected_workspace()
        mapping = select(func.max(MappingVersion.id)).where(MappingVersion.workspace_id == workspace).scalar_subquery()
        if db is not None:
            current = ontology_queries(db, context).active_mapping()
            if current is None:
                return false()
            publication = landed_batches(workspace)
            count, latest = db.execute(publication).one()
            head = publication.subquery()
            with read_landed_catalog(db, context) as catalog:
                originals = current_orders(AnalyticsWarehouse(catalog, context, current))
            if originals is None:
                return false()
            return select(DraftSource.id).join(originals, (
                originals.c.number == func.replace(DraftSource.order_no, _ESCAPE, _encode(_ESCAPE))
            ) & (originals.c.batch == DraftSource.batch_id)
              & (originals.c.position == DraftSource.source_position)
              & (originals.c.proof == DraftSource.source_proof)).where(
                DraftSource.workspace_id == workspace, DraftSource.mapping_id == current.id,
                DraftSource.mapping_id == mapping,
                select(head.c.published).scalar_subquery() == count,
                select(head.c.latest).scalar_subquery().is_not_distinct_from(latest),
                cast(DraftSource.id, String) == object_id,
            ).correlate_except(DraftSource, originals).exists()
        scope = [] if context.data_scope == DataScope.ALL else [or_(
            DraftSource.dept_id.in_(context.allowed_dept_ids),
            DraftSource.owner_id == context.user_id if context.include_self and context.user_id else false(),
        )]
        return select(DraftSource.id).where(
            DraftSource.workspace_id == workspace, cast(DraftSource.id, String) == object_id,
            DraftSource.mapping_id == mapping, *scope,
            select(IngestionBatch.id).where(
                IngestionBatch.id == DraftSource.batch_id, IngestionBatch.workspace_id == workspace,
            ).exists(),
        ).correlate_except(DraftSource).exists()

    def load(
        self, db: Session, context: PermissionContext, object_id: str, *, lock: bool,
    ) -> StopFacts | None:
        if not object_id.isascii() or not object_id.isdecimal() or len(object_id) > 10:
            return None
        stmt = select(DraftSource).where(
            DraftSource.id == int(object_id), DraftSource.workspace_id == context.selected_workspace(),
        ).execution_options(populate_existing=True)
        row = db.scalar(stmt.with_for_update() if lock else stmt)
        if row is None or row.action not in ACTIONS:
            return None
        if lock:
            # 入仓发布持工作空间 SHARE。先锁草稿源，再排除事实变更，最后由父层锁提案。
            lock_contract_confirmation(db, row.workspace_id)
        source = original(db, context, row.order_no, action_of(row))
        if source is None or source.version != row.fact_version:
            return None
        return StopFacts(
            source.version, f"{source.number} · {ACTIONS[action_of(row)]}",
            source.evidence() | {"action": row.action, "action_label": ACTIONS[action_of(row)]},
            {"scope": "仅登记人工跟进，不发送外部指令", "action": row.action}, why(row.action),
        )

    def decided(
        self, db: Session, context: PermissionContext, object_id: str, proposal_id: int,
        *, approved: bool, fact_version: str,
    ) -> None:
        facts = self.load(db, context, object_id, lock=True)
        row = db.get(DraftSource, int(object_id)) if facts is not None else None
        if row is None or row.proposal_id != proposal_id or row.status != "pending" or facts is None or facts.fact_version != fact_version:
            raise HTTPException(409, "提案依据或状态已变化")
        row.status = "approved" if approved else "rejected"
        row.decided_at = utc_now()


def action_of(row: DraftSource) -> Action:
    return "pause_shipment" if row.action == "pause_shipment" else "mark_high_risk"


def require_draft(context: PermissionContext) -> None:
    if not can_draft(context):
        raise HTTPException(403, "当前账号不能起草此类提案")


def open_draft(
    db: Session, initial: PermissionContext, form: DraftInput, recheck: Recheck, stops: StopPort,
) -> JsonObject:
    require_draft(initial)
    workspace = initial.selected_workspace()
    if db.get_bind().dialect.name == "sqlite":
        # 写锁争用尚未完成原单核实，不能当成草稿业务冲突留拒绝审计。
        lock_sqlite(db, Workspace, (Workspace.id == workspace,), busy_status=503)
    source = original(db, initial, form.order_no, form.action)
    if source is None:
        raise HTTPException(404, "找不到可操作的订单")
    if source.version != form.fact_version:
        raise HTTPException(409, "原单事实已更新，请重新查证")
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    row_id = db.scalar(insert(DraftSource).values(
        workspace_id=workspace, actor_id=initial.user_id, mapping_id=source.mapping, batch_id=source.batch,
        owner_id=source.owner, dept_id=source.dept, order_no=source.number, action=form.action,
        source_position=source.position, source_proof=source.proof,
        fact_version=source.version, request_key=form.idempotency_key, status="pending", created_at=utc_now(),
    ).on_conflict_do_nothing().returning(DraftSource.id))
    scope = (
        DraftSource.order_no == source.number, DraftSource.action == form.action,
        DraftSource.fact_version == source.version,
    )
    row = db.scalar(select(DraftSource).where(
        DraftSource.workspace_id == workspace, *scope,
    ).with_for_update().execution_options(populate_existing=True))

    def verify(tx: Session) -> PermissionContext:
        lock_contract_confirmation(tx, workspace)
        if initial.credential_type == "web" and initial.web_session_id:
            fresh_actor(tx, initial, DRAFT, enterprise_only=True)
        current = recheck(tx)
        require_draft(current)
        if not same_authority(initial, current):
            raise HTTPException(403, "当前授权已变化，请重新查证")
        latest = original(tx, current, form.order_no, form.action)
        if latest is None:
            raise HTTPException(404, "找不到可操作的订单")
        if latest.version != form.fact_version:
            raise HTTPException(409, "原单事实已更新，请重新查证")
        return current

    current = verify(db)
    if row is None or row.status != "pending":
        raise HTTPException(409, "请求键或提案状态已变化")
    if row_id is not None:
        receipt = stops.open(db, workspace, "assistant", str(row.id), fact_version=source.version, recheck=verify)
        if receipt.status != "pending":
            raise HTTPException(409, "提案状态已变化")
        row.proposal_id = receipt.proposal_id
        row.proposal_version = receipt.version
        audit(db, current.user_id, workspace, DRAFT_CREATED, row.id)
    if row.proposal_id is None or row.proposal_version is None:
        raise HTTPException(409, "提案尚未就绪")
    return {
        "proposal_id": row.proposal_id, "version": row.proposal_version,
        "fact_version": row.fact_version, "status": row.status,
    }
