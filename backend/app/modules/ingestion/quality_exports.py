import csv
import io
import re
from collections.abc import Iterable

from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from app.modules.ingestion.cde_catalog import CSV_MIME, XLSX_MIME
from app.modules.ingestion.quality_schemas import FileFormat

INVALID_SHEET_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def download_table(
    filename: str, sheet_name: str, rows: Iterable[list[str]], format: FileFormat
) -> Response:
    if format == "csv":
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        for row in rows:
            writer.writerow(
                [
                    "'" + cell if cell.lstrip().startswith(("=", "+", "-", "@")) else cell
                    for cell in row
                ]
            )
        content = stream.getvalue().encode("utf-8-sig")
        media_type = CSV_MIME
    else:
        book = Workbook()
        sheet = book.active
        assert sheet is not None
        sheet.title = sheet_name
        sheet.freeze_panes = "A2"
        for row in rows:
            sheet.append([INVALID_SHEET_TEXT.sub("", value) for value in row])
            for cell in sheet[sheet.max_row]:
                cell.data_type = "s"
        for index in range(1, sheet.max_column + 1):
            column = sheet.column_dimensions[get_column_letter(index)]
            column.number_format = "@"
            column.width = 24
        buffer = io.BytesIO()
        book.save(buffer)
        book.close()
        content = buffer.getvalue()
        media_type = XLSX_MIME
    return Response(
        content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}.{format}"'},
    )
