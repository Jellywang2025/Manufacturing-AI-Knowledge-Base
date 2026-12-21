"""本地演示问答只能引用同句明确归属的英文字段编号。"""

from collections.abc import Iterator
from typing import cast

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.modules.knowledge import qa_index, qa_material
from app.modules.knowledge.qa_models import Embedding
from app.modules.knowledge.review_source import SourceLine
from app.modules.knowledge.review_types import RecognitionPage
from tests import test_qa_offline_evidence
from tests.knowledge_qa_support import qa_database, recognized, upload_original
from tests.test_04b_qa_security_contract import (
    assert_history,
    questions,
    stream_answer,
    sync_answer,
)
from tests.test_knowledge_library_contract import (
    LibraryUsers,
    library_users,
    provision_library,
    user_access,
)
from tests.test_system_contract import JsonObject, ObjectId, OpenClient

offline_library = test_qa_offline_evidence.offline_library


def electronic_pdf(line: str) -> bytes:
    # 与终审用例相同的单页电子原件，不经过扫描识别替身。
    text = b"BT /F1 18 Tf 36 520 Td (" + line.encode("ascii") + b") Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 600] /Resources "
            b"<< /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(text) + text + b"endstream",
    ]
    content = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, item in enumerate(objects, 1):
        offsets.append(len(content))
        content.extend(b"%d 0 obj\n%s\nendobj\n" % (index, item))
    xref = len(content)
    content.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        content.extend(b"%010d 00000 n \n" % offset)
    content.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref)
    return bytes(content)


def upload_line(
    users: LibraryUsers, filename: str, line: str, *, restricted: bool = False,
) -> tuple[ObjectId, list[float]]:
    original = electronic_pdf(line) if filename.endswith(".pdf") else line.encode()
    doc = upload_original(
        users.client, users.admin, users.space_id, filename, original,
        scope_type="USER" if restricted else "COMPANY",
        user_grants=[user_access(users.parent)] if restricted else [],
    )
    ready = recognized(users.client, users.parent.auth, doc)
    page = ready["pages"][0]
    assert page["source"] == "ELECTRONIC"
    source = next(source for source in page["lines"] if source["text"] == line)
    return doc, source["bbox"]


def assert_original(
    users: LibraryUsers, result: JsonObject,
    document: ObjectId, source: str, expected_value: str, box: list[float],
) -> None:
    assert expected_value in result["answer"]
    assert result["answer"].startswith(source)
    citation, = result["citations"]
    assert citation["document_id"] == document and citation["page_no"] == 1
    assert citation["excerpt"] == source and citation["bbox"] == box
    assert citation["evidence_id"] is None
    assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize("stream", [False, True], ids=["sync", "sse"])
def test_inline_fixture_uses_own_number_and_original_box(
    offline_library: LibraryUsers, stream: bool,
) -> None:
    users = offline_library
    line = "Fixture NW-4401: handover fixture SL-7702."
    document, box = upload_line(users, "工装交接.pdf", line, restricted=True)
    question = "NW-4401 handover fixture number?"
    value = "SL-7702"
    if stream:
        line = "Fixture NW-4402: handover fixture SL-7703."
        document, box = upload_line(users, "另一台工装交接.pdf", line, restricted=True)
        question, value = "NW-4402 handover fixture number?", "SL-7703"
        result = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ))
        assert "SL-7702" not in result["answer"]
    else:
        result = sync_answer(users.client, users.space_id, users.parent.auth, question)

    denied = sync_answer(users.client, users.space_id, users.child.auth, question)
    assert denied["citations"] == [] and value not in denied["answer"]
    assert_history(users, users.space_id, users.child.auth, denied)
    assert_original(users, result, document, line, value, box)


def test_inline_identifier_requires_exact_owner_field_and_unqualified_value(
    offline_library: LibraryUsers,
) -> None:
    users = offline_library
    line = "Inspection record QC.142/7: acceptance stamp CP-118.2."
    document, box = upload_line(users, "核对资料.md", line)
    for filename, text in (
        ("不确定.md", "Review record AB-501: acceptance stamp CP-901 or CP-902."),
        ("否定.md", "Not record AB-502: acceptance stamp CP-903."),
        ("引用.md", "Reference record AB-503: acceptance stamp CP-904."),
        ("纯数值.md", "Review record AB-504: acceptance stamp 70954."),
        ("同编号不同字段.md", "Inspection record QC.142/7: calibration stamp CP-119.2."),
        ("附注.md", "Review record AB-505: acceptance stamp CP-905 (unconfirmed)."),
        (
            "同字段两个值.md",
            (
                "Review record AB-506: acceptance stamp CP-906.\n"
                "Review record AB-506: acceptance stamp CP-907."
            ),
        ),
        ("分号限定.md", "Review record AB-507: acceptance stamp CP-908; unconfirmed."),
        ("跨行引语.md", '"\nReview record AB-512: acceptance stamp CP-912.\n"'),
    ):
        other = upload_original(
            users.client, users.admin, users.space_id, filename, text.encode(), scope_type="COMPANY",
        )
        recognized(users.client, users.parent.auth, other)

    negative = (
        "QC.142 acceptance stamp number?",
        "QC.142/70 acceptance stamp number?",
        "QC.142/7 receiving stamp number?",
        "CP-118.2 acceptance stamp number?",
        "AB-501 acceptance stamp number?",
        "AB-502 acceptance stamp number?",
        "AB-503 acceptance stamp number?",
        "AB-504 acceptance stamp number?",
        "AB-505 acceptance stamp number?",
        "AB-506 acceptance stamp number?",
        "AB-507 acceptance stamp number?",
        "AB-512 acceptance stamp number?",
    )
    for question in negative:
        result = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert result["citations"] == []
        assert "CP-" not in result["answer"] and "70954" not in result["answer"]

    result = sync_answer(users.client, users.space_id, users.parent.auth, "QC.142/7 acceptance stamp?")
    assert_original(users, result, document, line, "CP-118.2", box)


def test_inline_identifier_keeps_qualifier_words_inside_codes(offline_library: LibraryUsers) -> None:
    users = offline_library
    line = "Inspection record OR.712/1: dispatch tag NO-135.2."
    document, box = upload_line(users, "派发记录.md", line)
    result = sync_answer(users.client, users.space_id, users.parent.auth, "OR.712/1 dispatch tag number?")
    assert_original(users, result, document, line, "NO-135.2", box)


@pytest.mark.parametrize(("terminator", "label"), [
    pytest.param(".", "工单 ", id="ascii"),
    pytest.param("。", "工单 ", id="ideographic"),
    pytest.param("。", "工单编号 ", id="legacy-label"),
    pytest.param(".", "工单编号：", id="legacy-colon"),
    pytest.param(".", "工单编号", id="legacy-adjacent"),
])
def test_inline_identifier_reconciles_both_supported_subject_labels(
    offline_library: LibraryUsers, terminator: str, label: str,
) -> None:
    users = offline_library
    for filename, lines in (
        (
            "中英文主体取材冲突.md",
            (
                "Work order AB-506: acceptance stamp CP-906.\n"
                f"{label}AB-506: acceptance stamp CP-907{terminator}"
            ),
        ),
        (
            "中英文主体取材一致.md",
            (
                "Work order AB-508: acceptance stamp CP-908.\n"
                "工单 AB-508: acceptance stamp CP-908."
            ),
        ),
    ):
        doc = upload_original(
            users.client, users.admin, users.space_id, filename, lines.encode(), scope_type="COMPANY",
        )
        recognized(users.client, users.parent.auth, doc)

    for suffix in ("", " number"):
        agreed = sync_answer(
            users.client, users.space_id, users.parent.auth, f"AB-508 acceptance stamp{suffix}?",
        )
        assert "CP-908" in agreed["answer"]
        assert {source["document_id"] for source in agreed["citations"]} == {doc}

        question = f"AB-506 acceptance stamp{suffix}?"
        separately = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ))
        for result in (separately, streamed):
            assert result["citations"] == []
            assert "CP-906" not in result["answer"] and "CP-907" not in result["answer"]
            assert_history(users, users.space_id, users.parent.auth, result)


def test_inline_identifier_ignores_another_field_with_the_same_prefix(
    offline_library: LibraryUsers,
) -> None:
    users = offline_library
    for subject, nearby_value in (("AB-509", "CP-910"), ("AB-510", "CP-909")):
        line = f"Work order {subject}: acceptance stamp CP-909."
        nearby = f"工单 {subject}: acceptance stamp status {nearby_value}."
        document = upload_original(
            users.client, users.admin, users.space_id, f"{subject}.md",
            f"{line}\n{nearby}".encode(), scope_type="COMPANY",
        )
        ready = recognized(users.client, users.parent.auth, document)
        boxes = [source["bbox"] for source in ready["pages"][0]["lines"]]
        original_box = [min(box[0] for box in boxes), min(box[1] for box in boxes),
                        max(box[2] for box in boxes), max(box[3] for box in boxes)]
        result = sync_answer(users.client, users.space_id, users.parent.auth, f"{subject} acceptance stamp?")
        assert_original(users, result, document, line, "CP-909", original_box)
        assert nearby not in result["answer"]


def test_inline_identifier_does_not_merge_two_explicit_field_names(
    offline_library: LibraryUsers,
) -> None:
    users = offline_library
    for title, line in (
        ("标签.md", "Work order AB-511: acceptance stamp CP-911."),
        ("标签编号.md", "Work order AB-511: acceptance stamp number CP-911."),
    ):
        upload_line(users, title, line)
    unambiguous = sync_answer(users.client, users.space_id, users.parent.auth, "AB-511 acceptance stamp?")
    assert [source["excerpt"] for source in unambiguous["citations"]] == [
        "Work order AB-511: acceptance stamp CP-911.",
    ]
    question = "AB-511 acceptance stamp number?"
    separately = sync_answer(users.client, users.space_id, users.parent.auth, question)
    streamed = stream_answer(users.client.post(
        questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
    ))
    for result in (separately, streamed):
        assert result["citations"] == [] and "CP-911" not in result["answer"]
        assert_history(users, users.space_id, users.parent.auth, result)


@pytest.fixture(params=[
    pytest.param("sqlite", id="sqlite"),
    pytest.param("postgresql", marks=pytest.mark.slow, id="postgresql"),
])
def inline_boundary_library(
    request: pytest.FixtureRequest, open_client: OpenClient, isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[LibraryUsers]:
    if request.param == "sqlite":
        users: LibraryUsers = request.getfixturevalue("offline_library")
        assert_inline_dialect(users, "sqlite")
        yield users
        return
    with qa_database() as url:
        monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setenv("LLM_MOCK_MODE", "true")
        with open_client() as client:
            token, workspace = provision_library(client, isolated_env)
            users = library_users((client, token, workspace), frozenset({"parent", "child"}))
            assert_inline_dialect(users, "postgresql")
            yield users


def inline_factory(users: LibraryUsers) -> sessionmaker[Session]:
    return cast(FastAPI, users.client.app).state.session_factory


def assert_inline_dialect(users: LibraryUsers, dialect: str) -> None:
    with inline_factory(users)() as db:
        assert db.get_bind().dialect.name == dialect


def test_cross_chunk_cannot_treat_a_quoted_declaration_as_direct(
    inline_boundary_library: LibraryUsers,
) -> None:
    users = inline_boundary_library

    prefix = "\n".join(["x" * 58] * 20)
    suffix = "\n".join(["y" * 58] * 21)
    following = "Review record AB-514: acceptance stamp CP-914."
    for subject, stamp, opening, closing in (
        ("AB-513", "CP-913", ".", "."),
        ("AB-512", "CP-912", '"', '"'),
        ("AB-515", "CP-915", "(", ")"),
    ):
        line = f"Review record {subject}: acceptance stamp {stamp}."
        original = f"{prefix}\n{opening}\n{line}\n{suffix}\n{closing}\n"
        if subject == "AB-512":
            original += following
        document = upload_original(
            users.client, users.admin, users.space_id, f"{subject}.md", original.encode(), scope_type="COMPANY",
        )
        recognized(users.client, users.parent.auth, document)
        question = f"{subject} acceptance stamp number?"
        separately = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ))
        for result in (separately, streamed):
            if opening == ".":
                citation, = result["citations"]
                assert citation["document_id"] == document and citation["excerpt"] == line
                assert stamp in result["answer"]
            else:
                assert result["citations"] == [] and stamp not in result["answer"]
            assert_history(users, users.space_id, users.parent.auth, result)

        # 目标块中没有开闭符，两种拒答不能依靠召回文本局部的标点。
        with inline_factory(users)() as db:
            rows = db.scalars(select(Embedding).where(Embedding.document_id == document)).all()
            source, = [source for row in rows for source in (row.sources or []) if line in source[2]]
            if opening != ".":
                assert opening not in source[2] and closing not in source[2]
            assert len(source) == 5
            assert (line in [source[2][start:end] for start, end in source[4]]) == (opening == ".")

    after_quote = sync_answer(users.client, users.space_id, users.parent.auth, "AB-514 acceptance stamp number?")
    citation, = after_quote["citations"]
    assert citation["excerpt"] == following and "CP-914" in after_quote["answer"]
    assert_history(users, users.space_id, users.parent.auth, after_quote)


def test_legacy_four_field_sources_have_no_new_inline_evidence(
    inline_boundary_library: LibraryUsers,
) -> None:
    users = inline_boundary_library
    line = "Inspection record MR-311: release stamp VF-420."
    document, box = upload_line(users, "原始编号.pdf", line)
    question = "MR-311 release stamp number?"
    original = sync_answer(users.client, users.space_id, users.parent.auth, question)
    assert_original(users, original, document, line, "VF-420", box)

    with inline_factory(users).begin() as db:
        rows = db.scalars(select(Embedding).where(Embedding.document_id == document)).all()
        assert rows
        for row in rows:
            assert row.sources and all(len(source) == 5 for source in row.sources)
            row.sources = [source[:4] for source in row.sources]

    legacy = sync_answer(users.client, users.space_id, users.parent.auth, question)
    assert legacy["citations"] == [] and "VF-420" not in legacy["answer"]
    assert_history(users, users.space_id, users.parent.auth, legacy)
    assert_history(users, users.space_id, users.parent.auth, original)


def test_inline_conflict_remains_visible_at_the_tied_candidate_limit(
    inline_boundary_library: LibraryUsers,
) -> None:
    users = inline_boundary_library
    # 同一文档的 11 页词法同分，第 7 页的冲突值原本在前十。
    original = "\f".join(
        f"Work order AB-506: acceptance stamp CP-{'907' if page == 7 else '906'}."
        for page in range(1, 12)
    )
    document = upload_original(
        users.client, users.admin, users.space_id, "AB-506-1.md", original.encode(), scope_type="COMPANY",
    )
    ready = recognized(users.client, users.parent.auth, document)
    assert len(ready["pages"]) == 11
    question = "AB-506 acceptance stamp number?"
    separately = sync_answer(users.client, users.space_id, users.parent.auth, question)
    streamed = stream_answer(users.client.post(
        questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
    ))
    for result in (separately, streamed):
        assert result["citations"] == [] and "CP-906" not in result["answer"] and "CP-907" not in result["answer"]
        assert_history(users, users.space_id, users.parent.auth, result)


def test_office_wrapping_does_not_close_an_open_quote_at_a_word_apostrophe(
    inline_boundary_library: LibraryUsers,
) -> None:
    users = inline_boundary_library
    line = "Review record RA-116: dispatch tag MV-231."
    document = upload_original(
        users.client, users.admin, users.space_id, "渲染行引语.md",
        f"'\n{'x' * 74}a'b\n{line}\n'".encode(), scope_type="COMPANY",
    )
    ready = recognized(users.client, users.parent.auth, document)
    rendered = [row["text"] for row in ready["pages"][0]["lines"]]
    assert rendered == ["'", "x" * 74 + "a'", "b", line, "'"]

    question = "RA-116 dispatch tag number?"
    separately = sync_answer(users.client, users.space_id, users.parent.auth, question)
    streamed = stream_answer(users.client.post(
        questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
    ))
    for result in (separately, streamed):
        assert result["citations"] == [] and "MV-231" not in result["answer"]
        assert_history(users, users.space_id, users.parent.auth, result)


def test_index_preserves_the_difference_between_original_lines_and_cut_text() -> None:
    bbox = (0.1, 0.1, 0.2, 0.2)
    line = "Fixture LR-4802: dispatch tag WM-6224."
    part = SourceLine(page_no=1, text="x" * qa_material.CHUNK_CHARS + line, confidence=1, bbox=bbox)
    whole = SourceLine(page_no=1, text=line, confidence=1, bbox=bbox)
    page = RecognitionPage(page_no=1, source="ELECTRONIC", lines=[part])
    _, truncated = qa_material.recognized_material(1, "原始行.pdf", [page])
    complete, = qa_material.recognized_material(1, "原始行.pdf", [page.model_copy(update={"lines": [whole]})])
    assert truncated.text == complete.text == line
    assert truncated.sources[0].inline_spans == ()
    assert complete.sources[0].inline_spans == ((0, len(line)),)
    assert truncated.digest("test-model") == complete.digest("test-model")
    for item in (truncated, complete):
        item_key = item.digest("test-model")
        data, = qa_index.index_rows([(item, [1.0])], "test-model")
        assert data["digest"] == item_key
        assert data["sources"] == [list(item.sources[0].index_fields())]

    for first, second in ((complete, truncated), (truncated, complete)):
        shared, = qa_index.index_rows([(first, [1.0]), (second, [1.0])], "test-model")
        assert shared["digest"] == complete.digest("test-model")
        assert shared["sources"] == [list(truncated.sources[0].index_fields())]
