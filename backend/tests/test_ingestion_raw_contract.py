import csv
import io
import logging
import posixpath
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr
from zipfile import BadZipFile, ZipFile

import pytest
from cryptography.fernet import Fernet, InvalidToken
from fastapi.testclient import TestClient
from httpx2 import Response

from app.infra.minio_client import LocalFsStorageProvider
from tests.raw_warehouse_support import raw_at, rows_at
from tests.sqlite_case_template import SqliteCaseRestore, SqliteCaseTemplates, prepared_sqlite_case
from tests.test_system_contract import (
    AUDIT_LOGS,
    CHANGED_PASSWORD,
    EMPLOYEE_PASSWORD,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    assert_no_plaintext,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    persisted_rows,
    role_payload,
    serialized,
)

INGESTION = "/api/v1/ingestion"
CDE_LIST = f"{INGESTION}/cde-list"
UPLOADS = f"{INGESTION}/uploads"
BATCHES = f"{INGESTION}/batches"
DATASOURCES = f"{INGESTION}/datasources"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "otc"
ROLES = ("sales", "production", "warehouse", "finance")
ORDER_COLUMNS = ("sales_order_no", "customer_name", "remark")
TARGET_TABLE = "raw_sales_orders"
SOURCE_SYSTEM = "fixture-erp"
SOURCE_QUERY = "SELECT sales_order_no, customer_name, remark FROM sales_orders"
CSV_MIME = "text/csv"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_TYPE_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

type Grid = list[list[str]]
type FixtureRow = dict[str, str]
type Auth = dict[str, str]


def xlsx_grids(content: bytes) -> dict[str, Grid]:
    assert content.startswith(b"PK\x03\x04"), "XLSX 必须是有效的 ZIP 工作簿"
    try:
        with ZipFile(io.BytesIO(content)) as archive:
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            relationships = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            sheet_paths = {
                relation.attrib["Id"]: posixpath.normpath(
                    posixpath.join("xl", relation.attrib["Target"])
                ).lstrip("/")
                for relation in relationships
                if relation.attrib["Type"].endswith("/worksheet")
            }
            shared = []
            if "xl/sharedStrings.xml" in archive.namelist():
                string_table = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                shared = [xlsx_text(item) for item in string_table]
            return {
                sheet.attrib["name"]: worksheet_grid(
                    ET.fromstring(
                        archive.read(sheet_paths[sheet.attrib[f"{{{OFFICE_REL_NS}}}id"]])
                    ),
                    shared,
                )
                for sheet in workbook.iter(f"{{{SHEET_NS}}}sheet")
            }
    except (BadZipFile, ET.ParseError, IndexError, KeyError, ValueError):
        pytest.fail("XLSX 的工作簿、关系或工作表 XML 无法读取", pytrace=False)


def xlsx_text(element: ET.Element) -> str:
    return "".join(node.text or "" for node in element.iter(f"{{{SHEET_NS}}}t"))


def worksheet_grid(worksheet: ET.Element, shared: list[str]) -> Grid:
    rows: Grid = []
    for row in worksheet.iter(f"{{{SHEET_NS}}}row"):
        values: list[str] = []
        for cell in row.findall(f"{{{SHEET_NS}}}c"):
            address = re.match(r"[A-Z]+", cell.get("r", ""))
            index = len(values) + 1
            if address:
                index = 0
                for letter in address[0]:
                    index = index * 26 + ord(letter) - ord("A") + 1
            value = cell.findtext(f"{{{SHEET_NS}}}v", "")
            if cell.get("t") == "s":
                value = shared[int(value)]
            elif cell.get("t") == "inlineStr":
                value = xlsx_text(cell)
            values.extend([""] * (index - len(values) - 1))
            values.append(value)
        rows.append(values)
    return rows


def order_workbook(*sheets: tuple[str, list[tuple[str, str, str]]]) -> bytes:
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        sheet_refs = []
        sheet_rels = []
        sheet_types = []
        for index, (name, records) in enumerate(sheets, start=1):
            sheet_path = f"worksheets/sheet{index}.xml"
            sheet_refs.append(
                f'<sheet name={quoteattr(name)} sheetId="{index}" r:id="rId{index}"/>'
            )
            sheet_rels.append(
                f'<Relationship Id="rId{index}" Type="{OFFICE_REL_NS}/worksheet" '
                f'Target="{sheet_path}"/>'
            )
            sheet_types.append(
                f'<Override PartName="/xl/{sheet_path}" ContentType="'
                'application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
            rows = []
            for row_number, values in enumerate([ORDER_COLUMNS, *records], start=1):
                cells = "".join(
                    f'<c r="{column}{row_number}" t="inlineStr">'
                    f'<is><t xml:space="preserve">{escape(value)}</t></is></c>'
                    for column, value in zip("ABC", values, strict=True)
                )
                rows.append(f'<row r="{row_number}">{cells}</row>')
            archive.writestr(
                f"xl/{sheet_path}",
                f'<worksheet xmlns="{SHEET_NS}"><sheetData>{"".join(rows)}</sheetData></worksheet>',
            )
        archive.writestr(
            "[Content_Types].xml",
            f'<Types xmlns="{CONTENT_TYPE_NS}">'
            '<Default Extension="rels" ContentType="'
            'application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{XLSX_MIME}.main+xml"/>'
            f"{''.join(sheet_types)}</Types>",
        )
        archive.writestr(
            "_rels/.rels",
            f'<Relationships xmlns="{PACKAGE_REL_NS}"><Relationship Id="rId1" '
            f'Type="{OFFICE_REL_NS}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        )
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{SHEET_NS}" xmlns:r="{OFFICE_REL_NS}">'
            f"<sheets>{''.join(sheet_refs)}</sheets></workbook>",
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{PACKAGE_REL_NS}">{"".join(sheet_rels)}</Relationships>',
        )
    return buffer.getvalue()


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def tabular_records(grid: Grid) -> list[FixtureRow]:
    if not grid:
        return []
    columns, *rows = grid
    return [
        {
            name.strip().lower(): values[index].strip() if index < len(values) else ""
            for index, name in enumerate(columns)
            if name.strip()
        }
        for values in rows
        if any(value.strip() for value in values)
    ]


def readonly_sqlite(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def sqlite_fixture_records(path: Path) -> list[list[FixtureRow]]:
    with closing(readonly_sqlite(path)) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        tables = db.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*'"
        ).fetchall()
        records = []
        for (table,) in tables:
            cursor = db.execute(f"SELECT * FROM {quote_identifier(table)}")
            columns = [column[0] for column in cursor.description]
            values = [[str(value) if value is not None else "" for value in row] for row in cursor]
            records.append(tabular_records([columns, *values]))
        return records


CONTRACT_TYPES = {
    "framework": {"framework", "framework_contract", "框架", "框架合同"},
    "direct": {"direct", "direct_contract", "直接", "直接合同"},
}
MERGED_MODES = {"merged", "combined", "合产", "合并生产"}
ORDER_NO_FIELDS = ("sales_order_no", "order_no", "销售订单号")
CONTRACT_NO_FIELDS = ("contract_no", "合同号", "合同编号")
OPPORTUNITY_NO_FIELDS = ("opportunity_no", "opportunity_id", "商机号", "商机编号")
WORK_ORDER_NO_FIELDS = ("work_order_no", "production_order_no", "工单号", "生产工单号")
SHIPMENT_NO_FIELDS = ("shipment_no", "delivery_no", "dispatch_no", "发货单号", "送货单号")
INVOICE_NO_FIELDS = ("invoice_no", "发票号", "发票号码")
SIGN_DATE_FIELDS = (
    "customer_signed_at",
    "customer_signed_date",
    "signed_at",
    "signed_date",
    "sign_date",
    "receipt_date",
    "客户签收日",
    "客户签收日期",
    "签收日期",
)


def field(row: FixtureRow, *names: str) -> str:
    return next((row[name] for name in names if name in row), "")


def is_sales_order(row: FixtureRow) -> bool:
    return (
        bool(field(row, *ORDER_NO_FIELDS))
        and any(name in row for name in CONTRACT_NO_FIELDS)
        and not any(
            row.get(name)
            for name in (*WORK_ORDER_NO_FIELDS, *SHIPMENT_NO_FIELDS, *INVOICE_NO_FIELDS)
        )
    )


def assert_otc_contracts_and_orders(records: list[FixtureRow]) -> None:
    assert any(
        field(row, "customer_no", "customer_code", "customer_id", "客户编号", "客户编码")
        and field(row, "customer_name", "客户名称", "客户名")
        for row in records
    ), "夹具缺少脱敏客户"
    contracts: dict[str, set[str]] = defaultdict(set)
    for row in records:
        contract_no = field(row, *CONTRACT_NO_FIELDS)
        contract_type = field(row, "contract_type", "合同类型").lower()
        if contract_no and not field(row, *ORDER_NO_FIELDS):
            for kind, labels in CONTRACT_TYPES.items():
                if contract_type in labels:
                    contracts[kind].add(contract_no)
    assert contracts["framework"] and contracts["direct"], "夹具须覆盖框架合同与直接合同"

    opportunities = {
        field(row, *OPPORTUNITY_NO_FIELDS) for row in records if not field(row, *ORDER_NO_FIELDS)
    } - {""}
    assert opportunities, "夹具缺少独立商机记录"
    batches: dict[tuple[str, str], set[str]] = defaultdict(set)
    unaligned_contract = False
    for row in records:
        if not is_sales_order(row):
            continue
        order_no = field(row, *ORDER_NO_FIELDS)
        contract_no = field(row, *CONTRACT_NO_FIELDS)
        opportunity_no = field(row, *OPPORTUNITY_NO_FIELDS)
        if contract_no:
            if contract_no in contracts["framework"] and opportunity_no in opportunities:
                batches[contract_no, opportunity_no].add(order_no)
            unaligned_contract |= contract_no not in contracts["framework"] | contracts["direct"]
    assert any(len(order_nos) >= 2 for order_nos in batches.values()), (
        "夹具须覆盖同一框架合同与商机下使用独立单号的分批销售订单"
    )
    assert unaligned_contract, "夹具缺少未对齐合同号的销售订单"


def assert_otc_production_and_delivery(records: list[FixtureRow]) -> None:
    merged_orders = set()
    make_to_order = set()
    allocations: dict[str, set[str]] = defaultdict(set)
    for row in records:
        work_order = field(row, *WORK_ORDER_NO_FIELDS)
        sales_order = field(row, *ORDER_NO_FIELDS)
        mode = field(row, "production_mode", "production_type", "work_order_type", "生产方式")
        quantity = field(row, "allocated_quantity", "allocated_qty", "allocation_qty", "分配数量")
        if work_order and mode.lower() in MERGED_MODES:
            merged_orders.add(work_order)
        if work_order and sales_order:
            if quantity:
                allocations[work_order].add(sales_order)
            elif mode.lower() not in MERGED_MODES:
                make_to_order.add(work_order)
    assert make_to_order, "夹具缺少直接关联销售订单的按单生产工单"
    assert any(len(allocations.get(order, ())) >= 2 for order in merged_orders), (
        "夹具缺少合产分货记录"
    )
    assert merged_orders - allocations.keys(), "夹具缺少尚无分货记录的合产工单"

    shipments = [row for row in records if field(row, *SHIPMENT_NO_FIELDS)]
    assert any(field(row, *SIGN_DATE_FIELDS) for row in shipments), "夹具缺少已签收的发货单"
    assert any(
        any(name in row for name in SIGN_DATE_FIELDS) and not field(row, *SIGN_DATE_FIELDS)
        for row in shipments
    ), "夹具缺少未填客户签收日期的发货单"
    assert any(field(row, *INVOICE_NO_FIELDS) for row in records), "夹具缺少开票记录"
    assert any(
        field(row, "payment_no", "receipt_no", "回款单号", "收款单号")
        or (
            field(row, "payment_date", "received_at", "回款日期", "收款日期")
            and field(row, "payment_amount", "received_amount", "回款金额", "收款金额")
        )
        for row in records
    ), "夹具缺少回款记录"


def assert_otc_anomalies_and_no_credentials(tables: list[list[FixtureRow]]) -> None:
    records = [row for table in tables for row in table]
    assert any(
        value == "" and name not in SIGN_DATE_FIELDS
        for row in records
        for name, value in row.items()
    ), "夹具缺少独立于签收日缺口的空值"
    assert any(
        ("amount" in name or "金额" in name)
        and re.fullmatch(r"-[0-9]+(?:\.[0-9]+)?", value)
        and float(value) < 0
        for row in records
        for name, value in row.items()
    ), "夹具缺少负金额"
    assert any(
        any(
            count > 1
            for count in Counter(
                field(row, *ORDER_NO_FIELDS) for row in table if is_sales_order(row)
            ).values()
        )
        for table in tables
    ), "夹具缺少同表重复销售订单号"

    credential_field = re.compile(
        r"password|passwd|secret|api[_ -]?key|access[_ -]?token|密码|密钥"
    )
    synthetic = re.compile(
        r"(?:\*+.{0,4}|(?:test|fake|dummy|masked|redacted|placeholder)\b.*)", re.IGNORECASE
    )
    credential_value = re.compile(
        r"://[^/@\s]+:[^/@\s]+@|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
        r"\b(?:sk-(?:live-|prod-)?[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}|ghp_[A-Za-z0-9]{20,})\b"
    )
    for row in records:
        if any(
            value
            and not synthetic.fullmatch(value)
            and (credential_field.search(name) or credential_value.search(value))
            for name, value in row.items()
        ):
            pytest.fail("OTC 夹具含疑似明文凭据，请删除或使用明确脱敏占位值", pytrace=False)


def test_ac05_builtin_workbook_and_readonly_source_cover_otc_and_known_gaps() -> None:
    assert FIXTURE_DIR.is_dir(), "AC-05 缺少 backend/tests/fixtures/otc/ 脱敏夹具目录"
    files = sorted(path for path in FIXTURE_DIR.rglob("*") if path.is_file())
    workbooks = [xlsx_grids(path.read_bytes()) for path in files if path.suffix.lower() == ".xlsx"]
    assert any(
        sum(bool(tabular_records(grid)) for grid in workbook.values()) >= 2
        for workbook in workbooks
    ), "AC-05 夹具须含至少两个可加载且有数据的 Excel 工作表"
    sqlite_tables = [
        table
        for path in files
        if path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}
        for table in sqlite_fixture_records(path)
    ]
    assert any(sqlite_tables), "AC-05 夹具缺少可只读打开且有数据的 SQLite 源库"

    tables = [tabular_records(grid) for workbook in workbooks for grid in workbook.values()]
    tables.extend(sqlite_tables)
    tables.extend(
        tabular_records(list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig")))))
        for path in files
        if path.suffix.lower() == ".csv"
    )
    records = [row for table in tables for row in table]
    assert_otc_contracts_and_orders(records)
    assert_otc_production_and_delivery(records)
    assert_otc_anomalies_and_no_credentials(tables)


def workspace_id(fixture: tuple[TestClient, ObjectId, Auth]) -> ObjectId:
    return fixture[1]


@pytest.fixture
def workspace_client(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[tuple[TestClient, ObjectId, Auth]]:
    def provision(client: TestClient) -> tuple[TestClient, ObjectId, Auth]:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        return client, workspace, headers(token, workspace)

    def bind(client: TestClient, workspace: ObjectId) -> tuple[TestClient, ObjectId, Auth]:
        token = login(client, isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
        return client, workspace, headers(token["access_token"], workspace)

    with prepared_sqlite_case(
        request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates, "ingestion",
        provision, workspace_id, bind,
    ) as prepared:
        yield prepared


def records_from(body: Any) -> list[JsonObject]:
    if isinstance(body, dict):
        body = body.get("items")
    assert isinstance(body, list) and all(isinstance(item, dict) for item in body), (
        "列表应返回记录数组或 items 记录数组"
    )
    return body


def cde_entries(response: Response) -> list[JsonObject]:
    assert_status(response, 200)
    body = response.json()
    groups = body.get("groups", body) if isinstance(body, dict) else None
    if isinstance(groups, dict) and groups and set(groups) <= set(ROLES):
        entries = []
        for role, items in groups.items():
            group = records_from(items)
            assert group and all(item.get("role") == role for item in group)
            entries.extend(group)
        return entries
    return records_from(body)


def field_labels(field_spec: Any) -> list[str]:
    if isinstance(field_spec, str):
        return [field_spec] if field_spec.strip() else []
    assert isinstance(field_spec, dict), "required_fields 应提供可供经办人识别的字段"
    return [
        field_spec[key]
        for key in ("field_code", "field_name", "code", "name")
        if isinstance(field_spec.get(key), str) and field_spec[key].strip()
    ]


@pytest.mark.parametrize("role", [None, *ROLES], ids=["all", *ROLES])
def test_ac05_cde_list_contains_minimal_fields_examples_and_plain_guides_by_role(
    workspace_client: tuple[TestClient, ObjectId, Auth], role: str | None
) -> None:
    client, _, auth = workspace_client
    entries = cde_entries(client.get(CDE_LIST, params={"role": role} if role else {}, headers=auth))
    assert {entry.get("role") for entry in entries} == ({role} if role else set(ROLES))
    for entry in entries:
        for key in ("table_code", "table_name", "plain_guide"):
            assert isinstance(entry.get(key), str) and entry[key].strip(), f"取数项缺少 {key}"
        assert entry.get("masking_boundary"), "取数项缺少脱敏边界"
        fields = entry.get("required_fields")
        assert isinstance(fields, list) and fields and all(field_labels(item) for item in fields)
        samples = entry.get("sample_rows")
        assert (
            isinstance(samples, list)
            and len(samples) == 3
            and all(isinstance(row, (dict, list)) and row for row in samples)
        ), "须提供三行可读样例"


@pytest.mark.parametrize("format_name", ["csv", "xlsx"])
@pytest.mark.parametrize("role", [None, "warehouse"], ids=["all", "warehouse"])
def test_ac05_cde_export_is_parseable_and_contains_requested_fields_and_guides(
    workspace_client: tuple[TestClient, ObjectId, Auth], format_name: str, role: str | None
) -> None:
    client, _, auth = workspace_client
    params = {"format": format_name}
    if role:
        params["role"] = role
    export = client.get(f"{CDE_LIST}/export", params=params, headers=auth)
    assert_status(export, 200)
    if format_name == "csv":
        grid = list(csv.reader(io.StringIO(export.content.decode("utf-8-sig")), strict=True))
        assert len(grid) >= 2 and len(grid[0]) >= 2, "CSV 应有表头及可解析的取数记录"
    else:
        sheets = xlsx_grids(export.content)
        assert sheets and any(len(grid) >= 2 for grid in sheets.values())
        grid = [row for sheet in sheets.values() for row in sheet]

    text = "\n".join(cell for row in grid for cell in row)
    all_entries = cde_entries(client.get(CDE_LIST, headers=auth))
    selected = [entry for entry in all_entries if role is None or entry["role"] == role]
    assert selected, "须存在与导出岗位对应的取数项"
    guides = {entry["plain_guide"] for entry in selected}
    for entry in selected:
        assert entry["plain_guide"] in text, "导出缺少对应岗位的白话取数指引"
        for item in entry["required_fields"]:
            assert any(label in text for label in field_labels(item)), "导出缺少最小取数字段"
    if role:
        other_guides = {entry["plain_guide"] for entry in all_entries if entry["role"] != role}
        assert all(guide not in text for guide in other_guides - guides), "导出混入了其他岗位指引"


def csv_orders(rows: list[tuple[str, str, str]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(ORDER_COLUMNS)
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8")


def upload(
    client: TestClient,
    auth: Auth,
    filename: str,
    content: bytes,
    *,
    doc_no_column: str | None = "sales_order_no",
) -> Response:
    metadata = {"source_system": SOURCE_SYSTEM, "target_table": TARGET_TABLE}
    if doc_no_column is not None:
        metadata["doc_no_column"] = doc_no_column
    media_type = XLSX_MIME if filename.endswith(".xlsx") else CSV_MIME
    return client.post(
        UPLOADS, headers=auth, files={"file": (filename, content, media_type)}, data=metadata
    )


def assert_original_upload(
    isolated_env: dict[str, str], workspace: ObjectId, storage_key: str, content: bytes
) -> None:
    prefix = f"raw-uploads/{workspace}/"
    assert isinstance(storage_key, str) and storage_key.startswith(prefix), (
        "原始包对象键必须在当前工作空间的 raw-uploads 前缀下"
    )
    provider = LocalFsStorageProvider(isolated_env["STORAGE_LOCAL_ROOT"])
    assert provider.get("raw-uploads", workspace, storage_key.removeprefix(prefix)) == content


def assert_raw_orders(
    isolated_env: dict[str, str],
    workspace: ObjectId,
    expected: list[tuple[str, str, str]],
    batch_id: ObjectId,
    *,
    explicit_doc_no: bool = True,
) -> None:
    with raw_at(isolated_env, workspace) as raw:
        assert TARGET_TABLE.casefold() in raw.layouts, "工作空间缺少目标原始表"
        assert set(ORDER_COLUMNS) <= set(raw.columns(TARGET_TABLE)), "原始数据列缺失"
        columns = (*ORDER_COLUMNS, "source_system", "raw_doc_no", "ingest_batch_id", "ingested_at")
        rows = sorted(rows_at(raw, TARGET_TABLE, columns), key=lambda row: row[0])

    assert [row[:3] for row in rows] == sorted(expected), "原始层须保留源单号与业务列原值"
    for order_no, _, _, source, raw_doc_no, ingest_batch_id, ingested_at in rows:
        assert source == SOURCE_SYSTEM
        assert raw_doc_no is not None and str(raw_doc_no).strip()
        if explicit_doc_no:
            assert raw_doc_no == order_no, "raw_doc_no 须取自指定列并保留源单号原值"
        assert ingest_batch_id is not None and str(ingest_batch_id) == str(batch_id)
        assert ingested_at is not None and str(ingested_at).strip()


def record_id(record: JsonObject, key: str) -> ObjectId:
    identifier = record.get(key, record.get("id"))
    assert isinstance(identifier, (str, int)) and not isinstance(identifier, bool) and identifier
    return identifier


def batch_history(client: TestClient, auth: Auth) -> list[JsonObject]:
    history = client.get(BATCHES, headers=auth)
    assert_status(history, 200)
    return records_from(history.json())


def assert_batch_history(
    client: TestClient, auth: Auth, batch_id: ObjectId, expected_count: int
) -> None:
    detail = client.get(f"{BATCHES}/{batch_id}", headers=auth)
    assert_status(detail, 200)
    view = detail.json()
    assert record_id(view, "batch_id") == batch_id
    assert view["target_table"] == TARGET_TABLE and view["row_count"] == expected_count
    assert isinstance(view.get("status"), str) and view["status"].strip(), "批次须显示状态"
    matches = [
        item for item in batch_history(client, auth) if record_id(item, "batch_id") == batch_id
    ]
    assert len(matches) == 1 and matches[0]["status"] == view["status"], (
        "历史与详情的批次状态应一致"
    )


@pytest.mark.parametrize("file_kind", ["csv", "single-sheet-xlsx", "multi-sheet-xlsx"])
def test_ac05_upload_archives_original_and_lands_traceable_rows_and_batch(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    isolated_env: dict[str, str],
    file_kind: str,
) -> None:
    client, workspace, auth = workspace_client
    expected = [("0007", "脱敏客户甲", '含逗号, 与"引号"'), ("0012", "脱敏客户乙", "保留两端空格 ")]
    if file_kind == "csv":
        filename, content = "订单.csv", csv_orders(expected)
    elif file_kind == "single-sheet-xlsx":
        filename, content = "订单.xlsx", order_workbook(("订单", expected))
    else:
        filename, content = (
            "订单.xlsx",
            order_workbook(("第一批", expected[:1]), ("第二批", expected[1:])),
        )

    explicit_doc_no = file_kind != "single-sheet-xlsx"
    result = upload(
        client, auth, filename, content, doc_no_column="sales_order_no" if explicit_doc_no else None
    )
    assert_status(result, 200, 201)
    batch = result.json()
    assert "batch_id" in batch, "上传响应缺少 batch_id"
    batch_id = record_id(batch, "batch_id")
    assert batch["target_table"] == TARGET_TABLE and batch["row_count"] == len(expected)
    assert_original_upload(isolated_env, workspace, batch["storage_key"], content)
    assert_raw_orders(isolated_env, workspace, expected, batch_id, explicit_doc_no=explicit_doc_no)
    assert_batch_history(client, auth, batch_id, len(expected))


@pytest.fixture
def sqlite_source(tmp_path: Path) -> tuple[Path, list[tuple[str, str, str]]]:
    path = tmp_path / "source-erp.db"
    rows = [("0020", "脱敏工厂甲客户", "样例甲"), ("0040", "脱敏工厂乙客户", "样例乙")]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE sales_orders (sales_order_no TEXT PRIMARY KEY, "
            "customer_name TEXT NOT NULL, remark TEXT NOT NULL)"
        )
        db.executemany("INSERT INTO sales_orders VALUES (?, ?, ?)", rows)
    return path, rows


def datasource_payload(source: Path, name: str = "脱敏 SQLite 只读源") -> dict[str, str]:
    return {
        "name": name,
        "source_system": SOURCE_SYSTEM,
        "db_type": "sqlite",
        "connection_uri": f"sqlite:///{source.as_posix()}",
    }


def create_datasource(client: TestClient, auth: Auth, payload: dict[str, str]) -> Response:
    response = client.post(DATASOURCES, headers=auth, json=payload)
    assert_status(response, 200, 201)
    return response


def datasource_list(client: TestClient, auth: Auth) -> list[JsonObject]:
    response = client.get(DATASOURCES, headers=auth)
    assert_status(response, 200)
    return records_from(response.json())


def sync(
    client: TestClient, auth: Auth, source_id: ObjectId, query: str = SOURCE_QUERY
) -> Response:
    return client.post(
        f"{DATASOURCES}/{source_id}/sync",
        headers=auth,
        json={"query": query, "target_table": TARGET_TABLE, "doc_no_column": "sales_order_no"},
    )


def test_ac03_sync_schedule_hot_updates_and_keeps_configuration_scoped(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    sqlite_source: tuple[Path, list[tuple[str, str, str]]],
) -> None:
    client, workspace, auth = workspace_client
    source, _ = sqlite_source
    response = create_datasource(client, auth, datasource_payload(source))
    assert_status(response, 201)
    source_id = response.json()["datasource_id"]
    path = f"{DATASOURCES}/{source_id}/schedule"
    configuration = {
        "enabled": True,
        "interval_seconds": 60,
        "sync": {
            "query": "SELECT * FROM sales_orders", "target_table": "raw_sales_orders",
            "doc_no_column": "sales_order_no",
        },
    }
    assert_status(client.get(path, headers=auth), 404)
    created = client.put(path, headers=auth, json=configuration)
    assert_status(created, 200)
    assert created.json()["version"] == 1
    assert client.get(path, headers=auth).json() == created.json()
    from datetime import UTC, datetime, timedelta
    from typing import cast

    from fastapi import FastAPI

    from app.infra.worker_queue import Queue
    from app.modules.ingestion.schedule import queue_due
    from app.worker import execute

    app = cast(FastAPI, client.app)
    when = datetime.now(UTC) + timedelta(seconds=61)
    queue = Queue(app.state.session_factory, clock=lambda: when)
    queue_due(queue)
    queue_due(queue)
    task = queue.claim(kinds=("datasource_sync",))
    assert task is not None and queue.claim(kinds=("datasource_sync",)) is None
    execute(app, queue, task)
    history = batch_history(client, auth)
    assert len(history) == 1 and history[0]["row_count"] == 2
    assert client.get(path, headers=auth).json()["last_run_status"] == "SUCCEEDED"

    when += timedelta(seconds=61)
    queue_due(queue)
    stale = queue.claim(kinds=("datasource_sync",))
    assert stale is not None
    stopped = client.put(path, headers=auth, json={**configuration, "enabled": False})
    assert_status(stopped, 200)
    assert stopped.json()["version"] == 2
    assert stopped.json()["next_run_at"] is None
    execute(app, queue, stale)
    assert batch_history(client, auth) == history
    assert_status(client.get(path), 401)
    department = create_department(client, auth, "接任数据组")["id"]
    role = create_role(client, auth, role_payload("ALL", permissions=[
        "ingestion:datasource:create", "ingestion:datasource:sync",
    ]))["id"]
    create_employee(client, auth, employee_payload("schedule_successor", department, role))
    successor = headers(
        login(client, "schedule_successor", EMPLOYEE_PASSWORD)["access_token"], workspace,
    )
    unchanged = configuration | {"enabled": False}
    took_over = client.put(path, headers=successor, json=unchanged)
    assert_status(took_over, 200)
    assert took_over.json()["version"] == 3
    assert client.put(path, headers=successor, json=unchanged).json()["version"] == 3


def test_ac05_datasource_password_is_encrypted_masked_and_absent_from_responses_and_audit(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    isolated_env: dict[str, str],
    sqlite_source: tuple[Path, list[tuple[str, str, str]]],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _, auth = workspace_client
    caplog.set_level(logging.DEBUG)
    password = f"TestOnly-{uuid4().hex}-5837"
    config = datasource_payload(sqlite_source[0])
    result = create_datasource(client, auth, config | {"password": password})
    assert_no_plaintext(result.text, password)
    source_id = record_id(result.json(), "datasource_id")

    listing = client.get(DATASOURCES, headers=auth)
    assert_status(listing, 200)
    assert_no_plaintext(listing.text, password)
    [source] = [
        item
        for item in records_from(listing.json())
        if record_id(item, "datasource_id") == source_id
    ]
    assert source["name"] == config["name"] and source["source_system"] == SOURCE_SYSTEM
    masks = [source[key] for key in ("password_masked", "credential_masked") if key in source]
    assert masks and all(
        isinstance(mask, str) and re.fullmatch(r"[*•●]+5837", mask) for mask in masks
    ), "数据源列表须仅展示凭据末四位掩码"

    rejected = client.post(DATASOURCES, headers=auth, json={"password": password})
    assert_status(rejected, 400, 422)
    audit = client.get(AUDIT_LOGS, headers=auth)
    assert_status(audit, 200)
    assert_no_plaintext(
        rejected.text
        + audit.text
        + serialized(persisted_rows(tmp_path, "sys_audit_log"))
        + caplog.text,
        password,
    )
    rows = persisted_rows(tmp_path, "ingestion_datasource")
    stored = serialized([row for row in rows if row.get("name") == config["name"]])
    assert_no_plaintext(serialized(rows), password)
    cipher = Fernet(isolated_env["APP_SECRET_ENCRYPTION_KEY"].encode("ascii"))
    for token in re.findall(r"gA[A-Za-z0-9_-]{98,}={0,2}", stored):
        try:
            decrypted = cipher.decrypt(token.encode("ascii"))
        except InvalidToken:
            continue
        if password.encode("ascii") in decrypted:
            break
    else:
        pytest.fail("数据源记录缺少可用 APP_SECRET_ENCRYPTION_KEY 解密的凭据", pytrace=False)


def test_ac05_select_sync_preserves_source_rows_and_lands_traceable_batch(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    isolated_env: dict[str, str],
    sqlite_source: tuple[Path, list[tuple[str, str, str]]],
) -> None:
    client, workspace, auth = workspace_client
    source, source_rows = sqlite_source
    expected = [source_rows[1]]
    source_id = record_id(
        create_datasource(client, auth, datasource_payload(source)).json(), "datasource_id"
    )
    result = sync(client, auth, source_id, f"{SOURCE_QUERY} WHERE sales_order_no = '0040'")
    assert_status(result, 200, 201)
    batch = result.json()
    assert "batch_id" in batch, "同步响应缺少 batch_id"
    batch_id = record_id(batch, "batch_id")
    assert batch["row_count"] == len(expected)
    assert_raw_orders(isolated_env, workspace, expected, batch_id)
    assert_batch_history(client, auth, batch_id, len(expected))
    with closing(readonly_sqlite(source)) as db:
        assert db.execute(f"{SOURCE_QUERY} ORDER BY sales_order_no").fetchall() == source_rows


@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM sales_orders WHERE sales_order_no = '0020'",
        "UPDATE sales_orders SET customer_name = '被更改' WHERE sales_order_no = '0020'",
        "INSERT INTO sales_orders VALUES ('0090', '额外客户', '不应写入')",
        "DROP TABLE sales_orders",
        "ALTER TABLE sales_orders ADD COLUMN forbidden TEXT",
        "SELECT 1; DROP TABLE sales_orders",
        "ATTACH DATABASE ':memory:' AS forbidden",
        "PRAGMA user_version = 42",
    ],
    ids=["delete", "update", "insert", "drop", "alter", "multiple", "attach", "pragma"],
)
def test_ac05_sync_rejects_non_readonly_sql_without_changing_source(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    sqlite_source: tuple[Path, list[tuple[str, str, str]]],
    query: str,
) -> None:
    client, _, auth = workspace_client
    source, _ = sqlite_source
    source_id = record_id(
        create_datasource(client, auth, datasource_payload(source)).json(), "datasource_id"
    )
    with closing(readonly_sqlite(source)) as db:
        snapshot = list(db.iterdump()), db.execute("PRAGMA user_version").fetchone()
    refused = sync(client, auth, source_id, query)
    with closing(readonly_sqlite(source)) as db:
        assert (list(db.iterdump()), db.execute("PRAGMA user_version").fetchone()) == snapshot, (
            "被拒绝的同步语句改变了源业务库的记录、结构或持久配置"
        )
    assert_status(refused, 400, 422)


def test_ac05_workspaces_isolate_datasource_batch_upload_and_raw_table(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    sqlite_source: tuple[Path, list[tuple[str, str, str]]],
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspaces = [
            create_workspace(client, token, "factory-a", "工厂 A")["id"],
            create_workspace(client, token, "factory-b", "工厂 B")["id"],
        ]
        datasource_ids: list[ObjectId] = []
        batch_ids: list[ObjectId] = []
        uploads: list[tuple[str, bytes]] = []
        expected = [
            [("000A", "脱敏客户甲", "工厂甲记录")],
            [("000B", "脱敏客户乙", "工厂乙记录")],
        ]
        for workspace, rows in zip(workspaces, expected, strict=True):
            auth = headers(token, workspace)
            result = create_datasource(client, auth, datasource_payload(sqlite_source[0]))
            datasource_ids.append(record_id(result.json(), "datasource_id"))
            content = csv_orders(rows)
            uploaded = upload(client, auth, "订单.csv", content)
            assert_status(uploaded, 200, 201)
            batch = uploaded.json()
            batch_ids.append(record_id(batch, "batch_id"))
            uploads.append((batch["storage_key"], content))

        assert len(set(batch_ids)) == len(set(datasource_ids)) == 2
        provider = LocalFsStorageProvider(isolated_env["STORAGE_LOCAL_ROOT"])
        for index, workspace in enumerate(workspaces):
            other = 1 - index
            auth = headers(token, workspace)
            storage_key, content = uploads[index]
            relative = storage_key.removeprefix(f"raw-uploads/{workspace}/")
            other_relative = uploads[other][0].removeprefix(f"raw-uploads/{workspaces[other]}/")
            assert_original_upload(isolated_env, workspace, storage_key, content)
            assert_raw_orders(isolated_env, workspace, expected[index], batch_ids[index])
            assert {
                record_id(source, "datasource_id") for source in datasource_list(client, auth)
            } == {datasource_ids[index]}
            assert {record_id(batch, "batch_id") for batch in batch_history(client, auth)} == {
                batch_ids[index]
            }
            own = client.get(f"{BATCHES}/{batch_ids[index]}", headers=auth)
            assert_status(own, 200)
            assert_status(client.get(f"{BATCHES}/{batch_ids[other]}", headers=auth), 403, 404)
            assert_status(sync(client, auth, datasource_ids[other]), 403, 404)
            if relative != other_relative:
                with pytest.raises(FileNotFoundError):
                    provider.get("raw-uploads", workspace, other_relative)


@pytest.mark.parametrize("operation", ["configure", "sync", "upload"])
def test_ac05_enterprise_role_without_ingestion_permission_is_forbidden(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    sqlite_source: tuple[Path, list[tuple[str, str, str]]],
    operation: str,
) -> None:
    client, workspace, admin_auth = workspace_client
    department = create_department(client, admin_auth, "销售部门")["id"]
    role = create_role(client, admin_auth, role_payload("ALL"))["id"]
    username = "sales-reader"
    create_employee(client, admin_auth, employee_payload(username, department, role))
    auth = headers(login(client, username, EMPLOYEE_PASSWORD)["access_token"], workspace)

    if operation == "configure":
        refused = client.post(DATASOURCES, headers=auth, json=datasource_payload(sqlite_source[0]))
    elif operation == "sync":
        own = create_datasource(client, admin_auth, datasource_payload(sqlite_source[0]))
        refused = sync(client, auth, record_id(own.json(), "datasource_id"))
    else:
        refused = upload(client, auth, "订单.csv", csv_orders(sqlite_source[1]))
    assert_status(refused, 403)


def test_ac01_previews_xlsx_sheets_and_utf8_csv_without_landing(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, _, auth = workspace_client

    workbook = order_workbook(
        ("订单", [("SO-01", "C-01", "10")]),
        ("补充", [("SO-02", "C-02", "20")]),
    )
    preview = client.post(f"{UPLOADS}/preview", headers=auth, files={"file": ("orders.xlsx", workbook)})
    assert preview.status_code == 200, preview.text
    assert [sheet["sheet_name"] for sheet in preview.json()["sheets"]] == ["订单", "补充"]
    assert "sales_order_no" in preview.json()["sheets"][0]["columns"]

    csv = client.post(
        f"{UPLOADS}/preview", headers=auth,
        files={"file": ("orders.csv", "\ufeff订单号,amount\n第一单,10\n".encode())},
    )
    assert csv.status_code == 200, csv.text
    assert csv.json()["sheets"] == [{"sheet_name": None, "columns": ["订单号", "amount"]}]
    assert client.get(BATCHES, headers=auth).json() == []


def test_ac01_datasource_lifecycle_and_batch_rerun(
    workspace_client: tuple[TestClient, ObjectId, Auth], sqlite_source: tuple[Path, list[tuple[str, str, str]]],
) -> None:
    client, _, auth = workspace_client
    source, records = sqlite_source
    payload = datasource_payload(source)
    probe = client.post(f"{DATASOURCES}/test", headers=auth, json=payload)
    assert probe.status_code == 200
    assert probe.json() == {"reachable": True}
    created = create_datasource(client, auth, payload)
    source_id = created.json()["datasource_id"]
    endpoint = f"{DATASOURCES}/{source_id}"
    edited = client.put(endpoint, headers=auth, json=payload | {"name": "调整后的只读源"})
    assert edited.status_code == 200
    assert edited.json()["name"] == "调整后的只读源"
    loaded = sync(client, auth, source_id)
    assert loaded.status_code == 201
    original_id = loaded.json()["batch_id"]
    rerun = client.post(f"{BATCHES}/{original_id}/rerun", headers=auth)
    assert rerun.status_code == 201
    assert rerun.json()["retry_of_batch_id"] == original_id
    assert rerun.json()["row_count"] == len(records)
    assert client.delete(endpoint, headers=auth).status_code == 204
    assert client.get(endpoint, headers=auth).status_code == 404
    assert sync(client, auth, source_id).status_code == 404
    assert client.get(f"{BATCHES}/{original_id}", headers=auth).status_code == 200
    audit = client.get(AUDIT_LOGS, headers=auth)
    assert_status(audit, 200)
    labels = {event["action"]: event["action_label"] for event in audit.json()}
    assert labels["ingestion.datasource.update"] == "修改数据源"
    assert labels["ingestion.datasource.delete"] == "删除数据源"
