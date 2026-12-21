from contextlib import closing

import pypdfium2 as pdfium
import pytest

from app.modules.knowledge.preview import PDF_LOCK
from app.modules.knowledge.recognition import inspect_pages, page_box


def _pdf(drawing: bytes) -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 500] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
        b"<< /Length %d >>\nstream\n" % len(drawing) + drawing + b"\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n%s\nendobj\n" % (index, obj))
    start = len(data)
    data.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        data.extend(b"%010d 00000 n \n" % offset)
    data.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start)
    return bytes(data)


def test_electronic_line_preserves_low_punctuation_and_its_original_box() -> None:
    text = "TOTAL 123.45, DATE 2028.11.24."
    payload = _pdf(b"BT /F1 24 Tf 36 440 Td (" + text.encode() + b") Tj ET")
    line, = inspect_pages(payload, force=False)[1]
    assert (line.text, line.page_no, line.confidence) == (text, 1, 1)

    with (
        PDF_LOCK,
        pdfium.PdfDocument(payload) as doc,
        closing(doc[0]) as page,
        closing(page.get_textpage()) as layer,
    ):
        assert layer.get_text_range() == text
        boxes = [
            page_box(page, layer.get_charbox(index))
            for index, char in enumerate(text) if not char.isspace()
        ]
    assert line.bbox == pytest.approx((
        min(box[0] for box in boxes), min(box[1] for box in boxes),
        max(box[2] for box in boxes), max(box[3] for box in boxes),
    ))
    assert line.bbox[2] == pytest.approx(boxes[-1][2])
    assert boxes[-2][2] < boxes[-1][2]


@pytest.mark.parametrize(("drawing", "expected"), [
    (
        b"BT /F1 24 Tf 36 440 Td (TOTAL) Tj 0 -30 Td (. CHECK) Tj ET",
        ["TOTAL", ". CHECK"],
    ),
    (
        b"BT /F1 24 Tf 36 440 Td [(TOTAL) -700 (. CHECK)] TJ ET",
        ["TOTAL", ". CHECK"],
    ),
    (
        b"BT /F1 24 Tf 36 440 Td (TOTAL) Tj ET BT /F1 24 Tf 109 436 Td (.) Tj ET",
        ["TOTAL", "."],
    ),
    (
        b"BT /F1 24 Tf 36 440 Td (TOTAL) Tj ET BT /F1 24 Tf 109 440 Td (.) Tj ET",
        ["TOTAL", "."],
    ),
], ids=["next-row", "table-gap", "shifted-position", "separate-text-run"])
def test_electronic_lines_keep_punctuation_at_its_own_source_boundary(
    drawing: bytes, expected: list[str],
) -> None:
    lines = inspect_pages(_pdf(drawing), force=False)[1]
    assert [line.text for line in lines] == expected
