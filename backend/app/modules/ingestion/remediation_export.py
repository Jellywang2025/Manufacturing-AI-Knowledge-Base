"""将源头整改建议单的量化数据转为通用文档内容。"""

from decimal import Decimal

from app.infra.document_export import Cell, ExportDocument, ExportSection, ExportTable
from app.modules.ingestion.remediation import RemediationOrderPayload


def _impact(
    count: int,
    complete: bool,
    risk: Decimal | None,
    known: Decimal | None,
    unknown_orders: list[str],
    reasons: list[str],
) -> list[tuple[Cell, ...]]:
    orders = f"{count} 单" if complete else f"已核验 {count} 单，未覆盖全部受影响订单"
    return [
        ("无法准确判定的订单", orders),
        ("完整风险金额", f"{risk} 元" if risk is not None else "待核"),
        ("已知风险金额", f"{known} 元" if known is not None else "待核"),
        ("金额待核订单", "、".join(unknown_orders) or "—"),
        ("待核原因", "\n".join(reasons) or "—"),
    ]


def remediation_document(payload: RemediationOrderPayload) -> ExportDocument:
    sections = [
        ExportSection(
            "整体影响（同一订单去重）",
            [
                ExportTable(
                    ("项目", "说明"),
                    [
                        ("体检记录", payload.check_id),
                        *_impact(
                            payload.undecidable_order_count,
                            payload.order_count_complete,
                            payload.risk_amount,
                            payload.known_risk_amount,
                            payload.unknown_amount_order_nos,
                            payload.reasons,
                        ),
                    ],
                )
            ],
        )
    ]
    for item in payload.items:
        details = ExportTable(
            ("项目", "说明"),
            [
                ("缺口编号", item.gap_id),
                ("责任人", item.owner_name or "待明确"),
                ("责任部门", item.department_name or "待明确"),
                *_impact(
                    item.undecidable_order_count,
                    item.order_count_complete,
                    item.risk_amount,
                    item.known_risk_amount,
                    item.unknown_amount_order_nos,
                    item.reasons,
                ),
            ],
        )
        evidence = ExportTable(
            ("异常编号", "来源单据", "订单关联", "原始批次及关联来源"),
            [
                (
                    row.issue_id,
                    f"{row.table_name} · {row.raw_doc_no} · {row.field_name}",
                    (
                        f"已核验订单 {'、'.join(row.sales_order_nos) or '—'}\n"
                        f"未核验订单 {'、'.join(row.unverified_order_nos) or '—'}"
                    ),
                    "\n".join(
                        [
                            "批次 " + ("、".join(map(str, row.batch_ids)) or "—"),
                            *(
                                f"{ref.sales_order_no} · {ref.table_name} · 批次 {ref.batch_id}"
                                for ref in row.related_sources
                            ),
                        ]
                    ),
                )
                for row in item.evidence
            ],
        )
        sections.append(ExportSection(item.title, [details, evidence]))
    return ExportDocument("源头整改建议单", sections)
