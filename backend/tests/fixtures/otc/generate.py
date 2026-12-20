"""在 backend 目录内运行 `uv run python -m tests.fixtures.otc.generate`。"""

import sqlite3
from argparse import ArgumentParser
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import Workbook

from app.modules.analytics.overview_service import business_date
from app.modules.ingestion.cde_catalog import CATALOG
from app.modules.sandbox import otc

FIXTURES = Path(__file__).resolve().parent


def generate(
    output: Path, today: date, *, write_source: bool = False,
    sales_id: int | None = None, sales_dept: int | None = None,
    finance_id: int | None = None, finance_dept: int | None = None,
) -> None:
    book = Workbook()
    assert book.active is not None
    book.remove(book.active)
    for item in CATALOG:
        columns = [field.field_code for field in item.required_fields]
        rows = [tuple(row[column] for column in columns) for row in item.sample_rows]
        if item.table_code == "sales_orders":
            rows.extend([
                ("0040", "HT-404", "CRM-03", "C-03", "P-01", 20, 1200, None),
                ("0012", "HT-001", "CRM-01", "C-01", "P-01", 80, 4800, "2026-05-18"),
            ])
        sheet = book.create_sheet(item.table_code)
        sheet.append(columns)
        for row in rows:
            sheet.append(row)
        sheet.freeze_panes = "A2"

    if write_source:
        with TemporaryDirectory() as directory:
            source = Path(directory) / "otc-source.sqlite3"
            with closing(sqlite3.connect(source)) as db, db:
                for sheet in book.worksheets:
                    columns, *rows = list(sheet.values)
                    db.execute(f"CREATE TABLE {sheet.title} ({', '.join(map(str, columns))})")
                    placeholders = ", ".join("?" for _ in columns)
                    db.executemany(f"INSERT INTO {sheet.title} VALUES ({placeholders})", rows)
            output.with_name(source.name).write_bytes(source.read_bytes())

    for data in otc.sheets(
        today, sales_id=sales_id, sales_dept=sales_dept, finance_id=finance_id, finance_dept=finance_dept,
    ):
        sheet = book.create_sheet(data.sheet_name)
        sheet.append(data.columns)
        for row in data.rows:
            sheet.append(row)
        sheet.freeze_panes = "A2"
    book.save(output)


if __name__ == "__main__":
    parser = ArgumentParser(description="生成含既有回归样本及华兴实景数据的 OTC 工作簿")
    parser.add_argument("--output", type=Path, default=FIXTURES / "otc-workbook.xlsx")
    parser.add_argument("--as-of", type=date.fromisoformat, default=business_date())
    parser.add_argument("--write-source", action="store_true")
    for owner in ("sales", "finance"):
        parser.add_argument(f"--{owner}-id", type=int)
        parser.add_argument(f"--{owner}-dept", type=int)
    args = parser.parse_args()
    generate(
        args.output, args.as_of, write_source=args.write_source,
        sales_id=args.sales_id, sales_dept=args.sales_dept,
        finance_id=args.finance_id, finance_dept=args.finance_dept,
    )
