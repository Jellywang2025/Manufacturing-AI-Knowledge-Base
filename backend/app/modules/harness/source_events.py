"""从已装配应用的正式来源收集事务事件。源模块不依赖 Harness。"""

from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from typing import Any

from pydantic import JsonValue
from sqlalchemy import event, inspect, select, update
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from app.decision_ports import Risk
from app.modules.analytics.models import SettlementRevision
from app.modules.harness.events import EventBusPort, advance_publication
from app.modules.harness.facts import text_members
from app.modules.harness.models import Proposal
from app.modules.ingestion.models import IngestionBatch
from app.modules.knowledge.models import Document, Space
from app.modules.knowledge.qa_models import ContractLink
from app.modules.knowledge.review_models import FormalEvidence, ReviewFact
from app.modules.otc.models import Allocation, BankClaim, BankReceipt, Commitment, Segment

type Change = tuple[int, Risk, str | None]
CHANGES = "harness_source_changes"
CLAIM_CHANGES = "harness_claim_changes"
MAPPING_CHANGES = "ontology_mapping_changes"
RULE_CHANGES = "harness_rule_changes"
SAVEPOINTS = "harness_rule_savepoints"
RISKS: tuple[Risk, ...] = ("receivable", "commitment")


def changes_for(db: Session, row: object) -> list[Change]:
    connection = db.connection()
    if isinstance(row, Commitment):
        return [(row.workspace_id, "commitment", str(row.id))]
    if isinstance(row, Segment):
        workspace = connection.scalar(select(Commitment.workspace_id).where(Commitment.id == row.commitment_id))
        return [(workspace, "commitment", str(row.commitment_id))] if workspace is not None else []
    if isinstance(row, Allocation):
        workspace = connection.scalar(
            select(BankReceipt.workspace_id).join(BankClaim, BankClaim.receipt_id == BankReceipt.id)
            .where(BankClaim.id == row.claim_id)
        )
        assignments = {row.contract_id, *inspect(row).attrs.contract_id.history.deleted}
        return [(workspace, "receivable", key) for key in assignments if key] if workspace is not None else []
    if isinstance(row, SettlementRevision):
        record_id = inspect(row).info.get("source_record_id")
        return [(row.workspace_id, "receivable", record_id)] if record_id else []
    if isinstance(row, IngestionBatch) and (
        row.status == "completed" or row in db.deleted
        or "completed" in inspect(row).attrs.status.history.deleted
    ):
        return [(row.workspace_id, risk, None) for risk in RISKS]
    if isinstance(row, (FormalEvidence, ReviewFact, ContractLink, Document)):
        document = row.id if isinstance(row, Document) else row.document_id
        query = select(Space.workspace_id).join(Document, Document.space_id == Space.id).where(Document.id == document)
        if isinstance(row, (ReviewFact, Document)):
            # 普通上传与候选识别不改变正式回款依据。证据产生、撤销和合同挂接另有独立事件。
            query = query.where(select(FormalEvidence.id).where(FormalEvidence.document_id == document).exists())
        workspace = connection.scalar(query)
        if workspace is not None:
            if isinstance(row, ContractLink):
                # 换绑需要同时撤回旧单依据，已读取的旧键由 ORM 属性历史提供。
                affected = {row.record_id, *inspect(row).attrs.record_id.history.deleted}
                return [(workspace, "receivable", key) for key in affected if key]
            return [(workspace, "receivable", None)]
    return []


def install(factory: sessionmaker[Session], bus: EventBusPort, clock: Callable[[], datetime]) -> None:
    def collect(db: Session, _flush_context: Any) -> None:
        transaction = db.get_nested_transaction() or db.get_transaction()
        bucket: set[Change] = db.info.setdefault(CHANGES, {}).setdefault(transaction, set())
        for row in (*db.new, *db.dirty, *db.deleted):
            if row not in db.dirty or db.is_modified(row, include_collections=False):
                changes = changes_for(db, row)
                bucket.update(changes)
                if isinstance(row, Allocation):
                    db.info.setdefault(CLAIM_CHANGES, {}).setdefault(transaction, set()).update(changes)

    def publish(db: Session) -> None:
        if db.in_nested_transaction():
            return
        db.flush()
        by_workspace: dict[int, dict[Risk, set[str | None]]] = defaultdict(lambda: defaultdict(set))
        for changes in db.info.pop(CHANGES, {}).values():
            for workspace, risk, key in changes:
                by_workspace[workspace][risk].add(key)
        claims: dict[int, set[str]] = defaultdict(set)
        for changes in db.info.pop(CLAIM_CHANGES, {}).values():
            for workspace, _, key in changes:
                if key:
                    claims[workspace].add(key)
        for workspaces in db.info.pop(MAPPING_CHANGES, {}).values():
            for workspace in workspaces:
                for risk in RISKS:
                    by_workspace[workspace][risk].add(None)
        invalidate = {
            workspace: {risk for risk, keys in by_risk.items() if None in keys}
            for workspace, by_risk in by_workspace.items()
        }
        # 通用规则变更覆盖整个场景，本单特批只重评绑定的原单。两者均不改变来源世代。
        for workspace, risk, *original in db.info.pop(RULE_CHANGES, set()):
            by_workspace[workspace][risk].add(original[0] if original else None)
        now = clock()
        for workspace, affected in sorted(by_workspace.items()):
            # 新认领可能来自原提案人无权查看的银行回单。沿用消费端提案在前的锁序，
            # 只让该原单的旧行域证明立即失效，等 Worker 按键重新核权后再放行。
            if workspace in claims and "receivable" not in invalidate.get(workspace, set()):
                db.execute(update(Proposal).where(
                    Proposal.workspace_id == workspace, Proposal.risk == "receivable",
                    text_members(db, Proposal.object_id, claims[workspace]),
                ).values(source_epoch=-1).execution_options(synchronize_session=False))
            revision = advance_publication(db, workspace, invalidate.get(workspace, set()))
            for risk, keys in sorted(affected.items()):
                packed: list[JsonValue] = []
                packed.extend(sorted(key for key in keys if key is not None))
                bus.emit(db, workspace, "source.changed", f"source:{revision}:{risk}", {
                    "risk": risk, "keys": None if None in keys else packed,
                }, now=now)

    def rolled_back(db: Session, transaction: SessionTransaction) -> None:
        if transaction.nested:
            saved = db.info.get(SAVEPOINTS, {}).pop(transaction, set())
            db.info[RULE_CHANGES] = saved
        for marker in (CHANGES, CLAIM_CHANGES, MAPPING_CHANGES):
            buckets = db.info.get(marker, {})
            for bucket in list(buckets):
                current = bucket
                while current is not None:
                    if current is transaction:
                        buckets.pop(bucket, None)
                        break
                    current = current.parent

    def clean(db: Session, transaction: SessionTransaction) -> None:
        if transaction.parent is None:
            db.info.pop(CHANGES, None)
            db.info.pop(CLAIM_CHANGES, None)
            db.info.pop(MAPPING_CHANGES, None)
            db.info.pop(RULE_CHANGES, None)
            db.info.pop(SAVEPOINTS, None)

    def savepoint(db: Session, transaction: SessionTransaction) -> None:
        if transaction.nested:
            db.info.setdefault(SAVEPOINTS, {})[transaction] = set(db.info.get(RULE_CHANGES, set()))

    event.listen(factory, "after_flush", collect)
    event.listen(factory, "before_commit", publish)
    event.listen(factory, "after_transaction_create", savepoint)
    event.listen(factory, "after_soft_rollback", rolled_back)
    event.listen(factory, "after_transaction_end", clean)
