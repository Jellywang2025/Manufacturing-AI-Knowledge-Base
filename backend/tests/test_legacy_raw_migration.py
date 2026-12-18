"""验证旧仓回放、字节完整性，以及结算历史与附件不失联。"""

import json
import os
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import cast

import duckdb
import pytest
from fastapi import FastAPI
from sqlalchemy import MetaData, Table, inspect
from sqlalchemy.orm import Session, sessionmaker

from app.infra.raw_warehouse import (
    FINGERPRINT,
    ROW_NUMBER,
    TRACE,
    RawWorkspace,
    row_fingerprint,
)
from app.modules.ingestion.migrate_legacy_raw import migrate_source, quote
from tests.raw_warehouse_support import rows_at
from tests.test_analytics_overview_contract import (
    Case,
    case,  # noqa: F401 - 复用正式上传、映射与结算页面
    checked,
    read_list,
    record,
    supplement_path,
)
from tests.test_ingestion_raw_contract import UPLOADS
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401


def test_duckdb_json_fingerprint_keeps_control_characters_and_ignores_null_columns() -> None:
    value = '原件\x00\x1f\r\n\t\b\f"\\\ue000😀'
    with duckdb.connect() as legacy:
        digest = legacy.execute(
            "SELECT sha256(concat_ws(',', to_json(list_value('a', ?)), NULL))", [value]
        ).fetchone()
    assert digest is not None
    assert row_fingerprint(("a", "new"), (value, None)) == digest[0]


@pytest.mark.usefixtures("warehouse_database")
def test_old_batch_replay_preserves_formal_settlement_history_and_attachment(
    request: pytest.FixtureRequest,
    isolated_env: dict[str, str],
    tmp_path: Path,
) -> None:
    fixture: Case = request.getfixturevalue("case")
    workspace = int(fixture.reader.workspace)
    route = supplement_path(record(fixture, "HT-77"))
    evidence = b"%PDF-1.4\n% Old settlement evidence\n%%EOF"
    checked(
        fixture.client.post(
            route,
            headers=fixture.editor.auth,
            data={
                "basis": json.dumps(
                    {
                        "base_version": 0,
                        "due_date": fixture.day(-2),
                        "explanation": "核对历史结算依据",
                    }
                )
            },
            files=[("attachments", ("历史凭证.pdf", evidence, "application/pdf"))],
        ),
        204,
    )
    old_history = read_list(fixture.client, fixture.editor.auth, f"{route}/history")
    (attachment,) = old_history[0]["attachments"]
    witness_fields = ("doc_no", "__raw_row_number", "__raw_fingerprint")
    business_row = ("WITNESS-1", "business-number", "business-digest")
    upload = fixture.client.post(
        UPLOADS, headers=fixture.admin,
        data={"source_system": "历史", "target_table": "raw_witness_fixture"},
        files={
            "file": (
                "同名.csv", (",".join(witness_fields) + "\n" + ",".join(business_row) + "\n").encode(),
                "text/csv",
            ),
        },
    )
    checked(upload, 201)
    witness_batch = upload.json()["batch_id"]
    path = tmp_path / "fixture-legacy.duckdb"
    factory: sessionmaker[Session] = cast(FastAPI, fixture.client.app).state.session_factory
    with factory.begin() as db, duckdb.connect(str(path)) as legacy:
        raw = RawWorkspace(db.connection(), workspace)
        for layouts in raw.layouts.values():
            name = layouts[0].logical
            fields = raw.columns(name)
            definitions = ", ".join(f"{quote(field)} VARCHAR" for field in fields)
            legacy.execute(
                f"CREATE TABLE {quote(name)} (source_system VARCHAR, raw_doc_no VARCHAR, "
                f"ingest_batch_id BIGINT, ingested_at TIMESTAMP, {definitions})"
            )
            rows = rows_at(raw, name, (*TRACE, *fields))
            legacy.executemany(
                f"INSERT INTO {quote(name)} VALUES ({', '.join('?' for _ in (*TRACE, *fields))})",
                rows,
            )
        for table in inspect(raw.connection).get_table_names(schema=raw.schema):
            if raw.schema or table.startswith(raw.namespace + "__"):
                Table(table, MetaData(), schema=raw.schema, autoload_with=raw.connection).drop(
                    raw.connection
                )
    original_bytes = sha256(path.read_bytes()).hexdigest()
    archives = Path(isolated_env["STORAGE_LOCAL_ROOT"])
    with factory.begin() as db:
        created, checked_again, unfinished = migrate_source(db, workspace, path, archives)
        assert created > 2 and (checked_again, unfinished) == (0, 0)
    with factory.begin() as db:
        assert migrate_source(db, workspace, path, archives) == (0, created, 0)
        raw = RawWorkspace(db.connection(), workspace)
        assert list(raw.rows(
            "raw_witness_fixture", (*witness_fields, ROW_NUMBER, FINGERPRINT),
            (witness_batch,),
        )) == [(*business_row, 1, row_fingerprint(witness_fields, business_row))]
    followup = fixture.client.post(
        UPLOADS, headers=fixture.admin,
        data={"source_system": "升级后", "target_table": "raw_overview_contracts"},
        files={"file": ("新批次.csv", b"contract_no,extra_field\nAFTER-CUTOVER,extra\n", "text/csv")},
    )
    checked(followup, 201)
    with factory.begin() as db:
        assert migrate_source(db, workspace, path, archives) == (0, created, 0)
        raw = RawWorkspace(db.connection(), workspace)
        assert raw.receipt("raw_overview_contracts", followup.json()["batch_id"]) == (1, None)
    assert sha256(path.read_bytes()).hexdigest() == original_bytes

    altered = tmp_path / "altered-copy.duckdb"
    altered.write_bytes(path.read_bytes())
    with duckdb.connect(str(altered)) as legacy:
        legacy.execute(
            "UPDATE raw_overview_contracts SET contract_amount = '1' WHERE raw_doc_no = 'HT-77'"
        )
    with pytest.raises(ValueError, match="不同目标回执"), factory.begin() as db:
        migrate_source(db, workspace, altered, archives)

    assert supplement_path(record(fixture, "HT-77")) == route
    assert read_list(fixture.client, fixture.editor.auth, f"{route}/history") == old_history
    response = fixture.client.get(
        f"{route}/attachments/{attachment['id']}",
        headers=fixture.editor.auth,
    )
    checked(response, 200)
    assert response.content == evidence


@pytest.mark.usefixtures("warehouse_database")
def test_raw_values_roundtrip_control_characters_with_stable_row_id(
    isolated_env: dict[str, str],
) -> None:
    from pydantic import SecretStr

    from app.core.config import DatabaseSettings
    from app.infra.db import make_engine

    url = os.environ.get("DATABASE_URL", isolated_env["DATABASE_URL"])
    engine = make_engine(DatabaseSettings(database_url=SecretStr(url)))
    try:
        with engine.begin() as connection:
            raw = RawWorkspace(connection, 93)
            payload = "\x00\x1f\ue0000\n😀"
            raw.land(
                "raw_controls",
                ("rowid", "__raw_row_number", "note", "__raw_fingerprint"),
                9,
                "旧源",
                datetime(2026, 12, 19),
                [
                    (("business", "99", payload, "digest"), "单号\x00"),
                    (("business", "99", payload, "other-digest"), "单号\x00"),
                    ((None, None, "", None), "空内容"),
                ],
            )
            assert list(
                raw.rows(
                    "raw_controls",
                    (
                        ROW_NUMBER, "rowid", "__raw_row_number", "note", "raw_doc_no",
                        "__raw_fingerprint",
                    ),
                    (9,),
                )
            ) == [
                (1, "business", "99", payload, "单号\x00", "digest"),
                (2, "business", "99", payload, "单号\x00", "other-digest"),
                (3, None, None, "", "空内容", None),
            ]
    finally:
        engine.dispose()
