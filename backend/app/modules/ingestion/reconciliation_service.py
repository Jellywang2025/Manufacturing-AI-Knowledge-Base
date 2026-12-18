from collections.abc import Callable, Sequence

from fastapi import HTTPException
from pydantic import JsonValue
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.ingestion.quality_models import QualityIssue, ReconciliationItem
from app.modules.ingestion.quality_schemas import Confirmation, ReconciliationView
from app.modules.system.models import utc_now
from app.modules.system.service import audit

OPTIONS = {
    "missing_receipt_date": ["已收到回单，日期未录入", "客户尚未签收", "回单尚未收到"],
    "missing_promised_date": ["客户已确认交期，尚未登记", "交期仍待客户确认"],
    "missing_value": ["源单已有，请补录", "业务尚未产生此信息", "请负责部门继续核实"],
    "negative_amount": ["实际为红字或冲销", "金额填错，请更正", "交由财务继续核实"],
    "negative_quantity": ["实际有退货或退库", "数量填错，请更正"],
    "duplicate_document": ["同一单据被重复导入", "分批执行，应使用不同的单号", "请核实源单"],
    "unmatched_reference": ["关联单号填错", "关联单据尚未入仓", "这张单据无需关联，请说明"],
    "missing_production_allocation": ["已分货，补录实际数量", "尚未分货", "分货量需重新核对"],
    "conflicting_value": ["以本张单据为准，请核对关联单", "以关联单为准，请更正本单"],
    "date_out_of_order": ["日期录错，请更正", "实际流程如此，请说明原因"],
    "late_delivery": ["确认逾期签收", "客户已确认变更交期", "签收日期填错，请更正"],
}
DEFAULT_OPTIONS = ["源单信息填错，请更正", "确认原始记录，请说明情况"]


def create_items(db: Session, issues: Sequence[QualityIssue]) -> None:
    distinct: dict[tuple[str, str, str], QualityIssue] = {}
    for issue in issues:
        distinct.setdefault((issue.issue_type, issue.table_name, issue.raw_doc_no), issue)
    first_by_type: dict[str, QualityIssue] = {}
    for issue in distinct.values():
        first_by_type.setdefault(issue.issue_type, issue)
    # 优先覆盖不同异常，再从不同单据补足样本。
    ordered = {issue.id: issue for issue in (*first_by_type.values(), *distinct.values())}
    for issue in list(ordered.values())[:10]:
        db.add(
            ReconciliationItem(
                workspace_id=issue.workspace_id,
                run_id=issue.run_id,
                issue_id=issue.id,
                question=f"{issue.plain_summary}这张单据属于哪种情况？",
                options=OPTIONS.get(issue.issue_type, DEFAULT_OPTIONS),
            )
        )


def _view(item: ReconciliationItem, issue: QualityIssue) -> ReconciliationView:
    return ReconciliationView(
        id=item.id,
        run_id=item.run_id,
        table_name=issue.table_name,
        raw_doc_no=issue.raw_doc_no,
        issue_type=issue.issue_type,
        question=item.question,
        options=item.options,
        status=item.status,
        selected_option=item.selected_option,
        business_note=item.business_note,
    )


def _items(workspace_id: int):
    return (
        select(ReconciliationItem, QualityIssue)
        .join(
            QualityIssue,
            and_(
                QualityIssue.id == ReconciliationItem.issue_id,
                QualityIssue.workspace_id == ReconciliationItem.workspace_id,
                QualityIssue.run_id == ReconciliationItem.run_id,
            ),
        )
        .where(ReconciliationItem.workspace_id == workspace_id)
    )


def list_items(db: Session, workspace_id: int, run_id: int) -> list[ReconciliationView]:
    rows = db.execute(
        _items(workspace_id)
        .where(ReconciliationItem.run_id == run_id)
        .order_by(ReconciliationItem.id)
    )
    return [_view(item, issue) for item, issue in rows.tuples()]


def confirm(
    db: Session, context: PermissionContext, item_id: int, payload: Confirmation,
    authorize_write: Callable[[], PermissionContext],
) -> ReconciliationView:
    workspace_id = context.selected_workspace()
    result = (
        db.execute(
            _items(workspace_id)
            .where(ReconciliationItem.id == item_id)
            .with_for_update(of=ReconciliationItem)
        )
        .tuples()
        .one_or_none()
    )
    if result is None:
        raise HTTPException(404, "白话核对条目不存在")
    item, issue = result
    context = authorize_write()
    if payload.selected_option not in item.options:
        raise HTTPException(422, "请选择该核对条目中的业务解释")
    previous_status, previous_option, previous_note = item.status, item.selected_option, item.business_note
    item.selected_option = payload.selected_option
    if "business_note" in payload.model_fields_set:
        item.business_note = (payload.business_note or "").strip() or None
    item.status = "CONFIRMED"
    item.confirmed_by = context.user_id
    item.confirmed_at = utc_now()
    changed_fields = [
        field for field, old, current in (
            ("selected_option", previous_option, item.selected_option),
            ("business_note", previous_note, item.business_note),
        ) if old != current
    ]
    after: dict[str, JsonValue] = {"status": item.status, "record_id": item.id}
    if changed_fields:
        after["changed_fields"] = list[JsonValue](changed_fields)
    audit(
        db, context.user_id, workspace_id, "ingestion.reconciliation.confirm", item.id,
        before={"status": previous_status, "record_id": item.id}, after=after,
    )
    db.commit()
    return _view(item, issue)


def export_rows(items: Sequence[ReconciliationView]) -> list[list[str]]:
    return [
        ["原始单号", "核对问题", "业务选项", "确认状态", "确认选项", "经办人说明"],
        *[
            [
                item.raw_doc_no,
                item.question,
                " / ".join(item.options),
                "已确认" if item.status == "CONFIRMED" else "待确认",
                item.selected_option or "",
                item.business_note or "",
            ]
            for item in items
        ],
    ]
