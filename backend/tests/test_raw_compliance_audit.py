"""核对原始层治理的持久化审计，覆盖状态、变更字段名与敏感值隔离。"""

import json
from typing import cast

from fastapi import FastAPI
from sqlalchemy import select

from app.modules.system.models import AuditLog
from tests.knowledge_qa_support import upload_original
from tests.test_analytics_overview_contract import SETTINGS
from tests.test_data_gap_contract import GAPS, RECEIPT, gap_payload
from tests.test_ingestion_quality_contract import (
    RECONCILIATION,
    choices,
    load_otc_workbook,
    reconciliation_items,
    run_quality_check,
)
from tests.test_ingestion_raw_contract import DATASOURCES
from tests.test_knowledge_library_contract import ORIGINAL, create_space
from tests.test_system_contract import (
    OpenClient,
    admin_token,
    assert_status,
    create_workspace,
    headers,
)


def test_governance_audit_keeps_real_transitions_without_source_values(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    secret_note = "S2_业务内部说明_不可审计回显"
    secret_filename = "S2-受限材料文件名.pdf"
    external_address = "postgresql://fixture-reader@readonly-internal.invalid:5432/raw"
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "audit-raw", "审计合成工厂")["id"]
        auth = headers(token, workspace)
        assert_status(
            client.post(
                DATASOURCES,
                headers=auth,
                json={
                    "name": secret_note,
                    "source_system": "报表来源",
                    "db_type": "postgresql",
                    "connection_uri": external_address,
                },
            ),
            201,
        )

        load_otc_workbook(client, auth)
        run = run_quality_check(client, auth)
        item = reconciliation_items(client, auth, run["id"])[0]
        selected = choices(item)[0][0]
        assert_status(
            client.patch(
                f"{RECONCILIATION}/{item['id']}",
                headers=auth,
                json={"selected_option": selected, "business_note": secret_note},
            ),
            200,
        )
        gap = client.post(GAPS, headers=auth, json={**gap_payload(RECEIPT), "title": secret_note})
        assert_status(gap, 201)
        gap_path = f"{GAPS}/{gap.json()['id']}"
        assert_status(
            client.patch(
                gap_path,
                headers=auth,
                json={"status": "IN_PROGRESS", "owner_name": secret_note},
            ),
            200,
        )
        assert_status(
            client.post(
                f"{gap_path}/supplements",
                headers=auth,
                files={
                    "file": ("补录.csv", b"shipment_no,signed_date\nSH-02,2026-05-17\n", "text/csv")
                },
            ),
            201,
        )
        assert_status(client.delete(gap_path, headers=auth), 204)
        assert_status(client.put(SETTINGS, headers=auth, json={"warning_days": 11}), 204)
        space = create_space(client, auth, "测试资料空间", [])
        upload_original(
            client,
            auth,
            space,
            secret_filename,
            ORIGINAL,
            scope_type="UNSET",
            allow_download=False,
        )

        app = cast(FastAPI, client.app)
        with app.state.session_factory() as db:
            results = db.scalars(select(AuditLog).where(AuditLog.workspace_id == workspace)).all()
    snapshots = {row.action: row.diff for row in results if row.diff is not None}
    assert snapshots["ingestion.datasource.create"] == {
        "before": {},
        "after": {"source_type": "postgresql"},
    }
    completed = snapshots["ingestion.batch.completed"]
    assert completed["before"]["status"] == "processing"
    assert completed["after"]["status"] == "completed" and completed["after"]["row_count"] > 0
    assert snapshots["ingestion.quality.run"]["after"]["finding_count"] > 0
    reconciled = snapshots["ingestion.reconciliation.confirm"]
    assert reconciled["before"]["status"] != "CONFIRMED"
    assert reconciled["after"]["status"] == "CONFIRMED"
    assert reconciled["after"]["changed_fields"] == ["selected_option", "business_note"]
    assert snapshots["ingestion.gap.create"]["after"]["status"] == "OPEN"
    assert snapshots["ingestion.gap.update"]["after"] == {
        "status": "IN_PROGRESS",
        "gap_type": RECEIPT,
        "changed_fields": ["owner_name", "status"],
    }
    assert snapshots["ingestion.gap.supplement"]["after"]["row_count"] == 1
    assert snapshots["ingestion.gap.delete"]["before"]["deleted"] is False
    assert snapshots["ingestion.gap.delete"]["after"]["deleted"] is True
    assert snapshots["analytics.overview.settings"] == {
        "before": {"warning_days": 7},
        "after": {"warning_days": 11},
    }
    assert snapshots["knowledge.document.upload"]["after"] == {
        "scope_type": "UNSET",
        "allow_download": False,
        "space_id": space,
    }
    encoded = json.dumps([row.diff for row in results], ensure_ascii=False)
    for forbidden in (secret_note, secret_filename, external_address, selected):
        assert forbidden not in encoded
