from dataclasses import dataclass, field
from typing import Any

from app.modules.knowledge.review_extraction import Fact, normalized
from app.modules.knowledge.review_types import (
    RecognitionPage,
    SourceLine,
    TableStructure,
    annex_begins_after,
    is_section_boundary,
    is_section_heading,
    last_section_before,
)


@dataclass(frozen=True)
class TablePart:
    page_no: int
    table: TableStructure


@dataclass
class ContinuedTable:
    parts: list[TablePart]
    links: list[dict[str, Any]] = field(default_factory=list)


def has_position(line: SourceLine, part: TablePart) -> bool:
    if line.page_no != part.page_no:
        return False
    x1, y1, x2, y2 = part.table.bbox
    x = (line.bbox[0] + line.bbox[2]) / 2
    y = (line.bbox[1] + line.bbox[3]) / 2
    return x1 <= x <= x2 and y1 <= y <= y2


def same_header(prior: TableStructure, following: TableStructure) -> bool:
    return (
        bool(prior.rows and following.rows)
        and any(cell.header and cell.row_start == 0 for cell in following.cells)
        and [normalized(value) for value in prior.rows[0]]
        == [normalized(value) for value in following.rows[0]]
    )


def table_view(group: ContinuedTable) -> dict[str, Any]:
    rows: list[list[str]] = []
    cells = []
    owner_column = next(
        (
            cell.column_start
            for cell in group.parts[0].table.cells
            if cell.header
            and normalized(cell.text)
            in ("货物", "货物名称", "设备", "设备名称", "产品", "产品名称", "名称", "品名")
        ),
        None,
    )
    for part in group.parts:
        skip = 1 if rows and same_header(group.parts[0].table, part.table) else 0
        offset = len(rows) - skip
        rows.extend(list(row) for row in part.table.rows[skip:])
        for link in group.links:
            if link["to_page"] != part.page_no or link["status"] != "CONFIRMED":
                continue
            row = link["table_row"]
            owner = link["goods_owner"]
            if (
                row is not None
                and owner
                and owner_column is not None
                and 0 <= offset + row < len(rows)
            ):
                values = rows[offset + row]
                if owner_column < len(values):
                    values[owner_column] = owner
                    link["owner_cell"] = {
                        "row": offset + row,
                        "column": owner_column,
                        "source": "HUMAN",
                    }
        cells.extend(
            {
                **cell.model_dump(mode="json"),
                "page_no": part.page_no,
                "row_start": offset + cell.row_start,
                "row_end": offset + cell.row_end,
            }
            for cell in part.table.cells
            if cell.row_start >= skip
        )
    columns = max((len(row) for row in rows), default=0)
    markdown = [
        [
            value.replace("|", r"\|").replace("\n", "<br>")
            for value in [*row, *([""] * (columns - len(row)))]
        ]
        for row in rows
    ]
    if markdown:
        if not any(cell.header and cell.row_start == 0 for cell in group.parts[0].table.cells):
            markdown.insert(0, [""] * columns)
        markdown.insert(1, ["---"] * columns)
    return {
        "pages": [part.page_no for part in group.parts],
        "rows": rows,
        "cells": cells,
        "markdown": "\n".join("| " + " | ".join(row) + " |" for row in markdown),
        "continuations": group.links,
    }


def document_tables(pages: list[RecognitionPage], facts: list[Fact]) -> list[dict[str, Any]]:
    """按相邻整页组织表格，原表行边界与人工归属结论独立保留。"""
    groups: list[ContinuedTable] = []
    anchors = [item for item in facts if item.field.startswith("parameter_continuation")]
    headings = {
        page.page_no: [line for line in page.lines if is_section_heading(line.text)]
        for page in pages
    }
    for page in pages:
        for table in page.tables:
            part = TablePart(page.page_no, table)
            if groups:
                group = groups[-1]
                prior = group.parts[-1]
                previous_section = next(
                    (
                        heading
                        for entry in reversed(group.parts)
                        if (
                            heading := last_section_before(
                                headings[entry.page_no], entry.table.bbox[1]
                            )
                        )
                    ),
                    None,
                )
                if (
                    prior.page_no + 1 == page.page_no
                    and not annex_begins_after(headings[prior.page_no], prior.table.bbox[3])
                    and not any(
                        line.bbox[1] < table.bbox[1]
                        and is_section_boundary(line.text, previous_section)
                        for line in headings[page.page_no]
                    )
                ):
                    link = next(
                        (
                            item
                            for item in anchors
                            if any(has_position(line, prior) for line in item.context)
                            and any(has_position(line, part) for line in item.evidence)
                        ),
                        None,
                    )
                    header_continues = same_header(group.parts[0].table, table) and not any(
                        line.bbox[1] >= prior.table.bbox[3] for line in headings[prior.page_no]
                    )
                    if link is not None or header_continues:
                        target_row = (
                            next(
                                (
                                    cell.row_start
                                    for line in link.evidence
                                    for cell in table.cells
                                    if cell.bbox
                                    and normalized(cell.text) == normalized(line.text)
                                    and abs(cell.bbox[1] - line.bbox[1]) <= 0.012
                                ),
                                None,
                            )
                            if link
                            else None
                        )
                        group.parts.append(part)
                        group.links.append(
                            {
                                "from_page": prior.page_no,
                                "to_page": page.page_no,
                                "field": link.field if link else None,
                                "continuation_confirmed": link.continuation_confirmed
                                if link
                                else None,
                                "goods_owner": link.goods_owner if link else None,
                                "table_row": target_row,
                                "status": link.status if link else "HEADER_REPEATED",
                            }
                        )
                        continue
            groups.append(ContinuedTable([part]))
    return [table_view(group) for group in groups]
