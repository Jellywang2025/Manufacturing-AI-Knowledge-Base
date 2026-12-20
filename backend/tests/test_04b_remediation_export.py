"""走实际上传、落仓和质量体检接口验证源头整改单。"""

import os

import pypdfium2 as pdfium
import pytest
from test_04b_report_exports import docx_text

from tests.test_data_gap_contract import GAPS, gap_payload
from tests.test_ingestion_quality_contract import run_quality_check
from tests.test_ingestion_raw_contract import INGESTION, UPLOADS
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import (
    AUDIT_LOGS,
    OpenClient,
    admin_token,
    create_workspace,
    headers,
)

pytestmark = [
    pytest.mark.slow,
    pytest.mark.usefixtures("warehouse_database"),
    pytest.mark.skipif(
        not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独占 PostgreSQL 16"
    ),
]


@pytest.mark.parametrize("kind", ["docx", "pdf"])
def test_remediation_exports_the_same_partial_aggregate_as_real_check(
    isolated_env: dict[str, str],
    open_client: OpenClient,
    kind: str,
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        first = create_workspace(client, token, "remediation-a", "合成制造甲厂")["id"]
        second = create_workspace(client, token, "remediation-b", "合成制造乙厂")["id"]
        auth, other = headers(token, first), headers(token, second)
        for table, key, data in (
            (
                "raw_sales_orders",
                "sales_order_no",
                (
                    "sales_order_no,order_amount,promised_date,reviewer\n"
                    "A,12.30,2026-05-23,\nB,,2026-05-23,Sales\n"
                ),
            ),
            (
                "raw_shipments",
                "shipment_no",
                (
                    "shipment_no,sales_order_no,shipped_date,customer_signed_at\n"
                    "S-A,A,2026-05-22,\nS-B,B,2026-05-22,\nS-M,MISSING,2026-05-22,\n"
                ),
            ),
        ):
            upload = client.post(
                UPLOADS,
                headers=auth,
                files={"file": ("sample.csv", data.encode())},
                data={"source_system": "合成ERP", "target_table": table, "doc_no_column": key},
            )
            assert upload.status_code == 201, upload.text
        for form in (
            gap_payload("custom")
            | {"target_table": "raw_sales_orders", "target_field": "reviewer"},
            gap_payload("missing_receipt_date"),
        ):
            created = client.post(GAPS, headers=auth, json=form)
            assert created.status_code == 201, created.text
        run = run_quality_check(client, auth)
        path = f"{INGESTION}/quality/remediation"
        preview = client.get(path, headers=auth)
        assert preview.status_code == 200, preview.text
        payload = preview.json()
        assert payload["check_id"] == run["id"]
        assert payload["undecidable_order_count"] == 2
        assert payload["order_count_complete"] is False
        assert payload["risk_amount"] is None
        assert payload["known_risk_amount"] == "12.30"
        assert sum(item["undecidable_order_count"] for item in payload["items"]) == 3
        exported = client.get(
            f"{path}/export", headers=auth, params={"format": kind, "check_id": run["id"]}
        )
        assert exported.status_code == 200, exported.text[:200]
        events = client.get(
            AUDIT_LOGS, headers=auth, params={"action": "ingestion.quality.remediation_export"}
        )
        assert events.status_code == 200
        (event,) = events.json()
        assert event["resource_id"] == run["id"]
        assert event["action_label"] == "导出源头整改建议单"
        if kind == "docx":
            text = docx_text(exported.content)
        else:
            pages = []
            with pdfium.PdfDocument(exported.content) as pdf:
                for page in pdf:
                    textpage = page.get_textpage()
                    pages.append(textpage.get_text_range())
                    textpage.close()
                    page.close()
            text = "\n".join(pages)
        for required in (
            "源头整改建议单",
            "已核验 2 单",
            "未覆盖全部",
            "12.30",
            "待核",
            "车间数据经办人",
            "未核验订单",
            "MISSING",
            "raw_shipments",
        ):
            assert required in text
        response = client.get(
            f"{path}/export", headers=other, params={"format": kind, "check_id": run["id"]}
        )
        assert response.status_code == 404
        assert "MISSING" not in response.text
