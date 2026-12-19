"""将已授权的报告留档投影为可下载的文档。"""

from app.infra.document_export import Cell, ExportChart, ExportDocument, ExportSection, ExportTable
from app.modules.analytics.playbook_evidence import DocumentEvidence
from app.modules.analytics.playbook_service import Chart, SettlementEvidence
from app.modules.analytics.report_service import ReportDetail

SCENES = {"fulfillment": "履约分析", "receivables": "回款归因"}


def _chart(chart: Chart, image: bytes | None = None) -> ExportSection:
    return ExportSection(
        chart.title,
        [
            f"单位 {chart.unit}",
            ExportChart(
                chart.categories, [(row.name, row.data) for row in chart.series], chart.unit, image
            )
        ],
    )


def _evidence_rows(report: ReportDetail) -> list[tuple[Cell, ...]]:
    snapshot = report.snapshot
    if snapshot is None:
        return []
    rows: list[tuple[Cell, ...]] = []
    for index, item in enumerate(snapshot.evidence, 1):
        if isinstance(item, DocumentEvidence):
            rows.append(
                (
                    index,
                    "合同原文",
                    item.contract_no,
                    f"{item.filename} · {item.document_version} · 第 {item.page_no} 页",
                    f"{item.label}\n{item.text}",
                )
            )
        elif isinstance(item, SettlementEvidence):
            rows.append(
                (
                    index,
                    "人工补录",
                    item.contract_no,
                    f"修订 {item.version} · {item.username} · {item.created_at.isoformat()}",
                    item.explanation,
                )
            )
        else:
            details = "\n".join(
                str(value)
                for value in (
                    item.label,
                    item.observed_date,
                    item.observed_quantity,
                    item.observed_amount,
                    item.review_reason,
                )
                if value is not None
            )
            rows.append(
                (
                    index,
                    "落仓记录",
                    item.business_no,
                    f"{item.source_system} · 批次 {item.batch_id} · {item.raw_doc_no}",
                    details,
                )
            )
    return rows


def report_document(report: ReportDetail, image: bytes | None = None) -> ExportDocument:
    sections = [
        ExportSection(
            "报告信息",
            [
                ExportTable(
                    ("项目", "内容"),
                    [
                        ("分析场景", SCENES.get(report.scene, report.scene)),
                        ("生成时间", report.generated_at.isoformat()),
                        ("保存时间", report.saved_at.isoformat()),
                    ],
                )
            ],
        )
    ]
    result = report.snapshot
    if result is None:
        if report.data_notice:
            sections.append(ExportSection("查阅提示", [report.data_notice]))
        return ExportDocument(report.title, sections)

    definitions = result.metric_definitions
    sections.extend(
        [
            ExportSection(
                "业务口径",
                [
                    ExportTable(
                        ("项目", "内容"),
                        [
                            ("业务日期", result.business_date.isoformat()),
                            ("映射版本", result.mapping_version_id),
                            ("裁决版本", result.ruling_version_id),
                            ("裁决口径", result.ruling_method),
                            ("数据批次", "、".join(map(str, result.batch_ids))),
                            ("数据来源", "、".join(result.source_systems)),
                            (
                                "数据更新时间",
                                result.data_updated_at.isoformat()
                                if result.data_updated_at
                                else None,
                            ),
                        ],
                    )
                ],
            ),
            ExportSection(
                "关键指标",
                [
                    ExportTable(
                        ("指标", "数值", "口径"),
                        [
                            (key, amount, definitions.get(key))
                            for key, amount in result.metrics.items()
                        ],
                    )
                ],
            ),
            _chart(result.chart, image),
            _chart(result.trend),
            ExportSection("结论与跟进", [result.narrative]),
        ]
    )
    if result.attribution is not None:
        attribution = result.attribution
        sections.append(
            ExportSection(
                "归因依据",
                [
                    attribution.reason,
                    "关联明细行 " + str(attribution.row_index + 1),
                    "关联依据编号 "
                    + "、".join(str(index + 1) for index in attribution.evidence_indices),
                ],
            )
        )
    if result.rows:
        fields = list(dict.fromkeys(key for row in result.rows for key in row.facts))
        # 不为每个业务字段增加一列，保持宽字段和异构报告的打印排版可读。
        sections.append(
            ExportSection(
                "业务明细",
                [
                    ExportTable(
                        ("单号", "判定", "事实"),
                        [
                            (
                                row.number,
                                row.category,
                                "\n".join(
                                    f"{field} {row.facts[field]}"
                                    for field in fields
                                    if field in row.facts
                                ),
                            )
                            for row in result.rows
                        ],
                    )
                ],
            )
        )
    if result.checks:
        sections.append(
            ExportSection(
                "依据核对",
                [
                    ExportTable(
                        ("核对项", "状态", "依据"),
                        [
                            (row.label, "通过" if row.passed else "待核", row.detail)
                            for row in result.checks
                        ],
                    )
                ],
            )
        )
    if result.evidence:
        sections.append(
            ExportSection(
                "可查依据",
                [
                    ExportTable(
                        ("编号", "类型", "业务单号", "来源", "内容"),
                        _evidence_rows(report),
                    )
                ],
            )
        )
    notices = [*result.warnings, *result.limitations]
    if result.evidence_notice:
        notices.append(result.evidence_notice)
    if notices:
        sections.append(ExportSection("提示与边界", list(notices)))
    return ExportDocument(report.title, sections)
