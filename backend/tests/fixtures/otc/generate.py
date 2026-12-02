"""在 backend 目录内运行 `uv run python -m tests.fixtures.otc.generate`。"""

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import Workbook

from app.modules.ingestion.cde_catalog import CATALOG

FIXTURES = Path(__file__).resolve().parent


def generate() -> None:
    book = Workbook()
    assert book.active is not None
    book.remove(book.active)
    with TemporaryDirectory(dir=FIXTURES) as directory:
        source = Path(directory) / "otc-source.sqlite3"
        with closing(sqlite3.connect(source)) as db, db:
            for item in CATALOG:
                columns = [field.field_code for field in item.required_fields]
                rows = [tuple(row[column] for column in columns) for row in item.sample_rows]
                if item.table_code == "sales_orders":
                    rows.extend(
                        [
                            ("0040", "HT-404", "CRM-03", "C-03", "P-01", 20, 1200, None),
                            ("0012", "HT-001", "CRM-01", "C-01", "P-01", 80, 4800, "2026-05-18"),
                        ]
                    )
                sheet = book.create_sheet(item.table_code)
                sheet.append(columns)
                for row in rows:
                    sheet.append(row)
                sheet.freeze_panes = "A2"
                db.execute(f"CREATE TABLE {item.table_code} ({', '.join(columns)})")
                placeholders = ", ".join("?" for _ in columns)
                db.executemany(f"INSERT INTO {item.table_code} VALUES ({placeholders})", rows)
        source.replace(FIXTURES / source.name)
    book.save(FIXTURES / "otc-workbook.xlsx")


if __name__ == "__main__":
    generate()
