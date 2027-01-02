"""AC-02｜通过授权 Web 和企业 MCP 验证原页折行保留原字符。"""

from dataclasses import dataclass
from itertools import pairwise
from json import dumps
from pathlib import Path

import pytest
from knowledge_qa_support import recognized
from sqlalchemy import select

from app.modules.knowledge.models import Document
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.service import NAMESPACE
from app.modules.system.models import AuditLog
from tests import test_spec07_deferred as deferred
from tests.sqlite_case_template import wait_for_template_indexes
from tests.test_spec07_clause_scope import (
    capture,
    mcp_queries,
    mcp_read_only,
    retain,
)
from tests.test_spec07_contract_scope import DOCUMENTS, evidence, query
from tests.test_spec07_exploration_protected import Site
from tests.test_spec07_mcp_protected import EXPLORE
from tests.test_system_contract import API, JsonObject, assert_status

case = deferred.case
pytestmark = [pytest.mark.slow, pytest.mark.sqlite_slow]
FINANCE = "财务总监"
SALES = "销售总监"
VERSION = "合成空格边界-v1"


@dataclass(frozen=True)
class Original:
    label: str
    contract: str
    certificate: str
    old: tuple[str, str]
    correction: tuple[str, str]

    @property
    def question(self) -> str:
        return f"查 {self.contract} 的凭证号 {self.certificate} 原文"

    @property
    def filename(self) -> str:
        return f"{self.contract}.md"

    @property
    def lines(self) -> tuple[str, ...]:
        return (f"合同编号：{self.contract}", *self.old, *self.correction)

    @property
    def quotes(self) -> list[str]:
        return ["".join(self.old), "".join(self.correction)]

    @property
    def original_bytes(self) -> bytes:
        return "\n".join((self.lines[0], *self.quotes, "")).encode("utf-8")


ORIGINALS = (
    Original(
        "NUM", "PACT-971", "RV-971",
        ("收货凭证 RV-971 的旧记载有误，核对标签 OLD-NUMERIC-971-A，两组数码依次是 12\x20", "34。"),
        ("更正：收货凭证 RV-971 的复核记录，核对标签 NEW-BATCH-971，两组数码依次是 14\x20", "36。"),
    ),
    Original(
        "WORD", "PACT-972", "RV-972",
        ("收货凭证 RV-972 的旧记载有误，核对标签 OLD-LOCATION-972，库位英文名为 ALPHA\x20", "BETA。"),
        ("更正：收货凭证 RV-972 的复核记录，核对标签 NEW-ZONE-972，库位英文名为 GAMMA\x20", "DELTA。"),
    ),
    Original(
        "TIGHT", "PACT-973", "RV-973",
        ("收货凭证 RV-973 的旧记载有误，核对标签 OLD-EQUIPMENT-973-AA，设备编号为 CTRL", "91。"),
        ("更正：收货凭证 RV-973 的复核记录，核对标签 NEW-DEVICE-973-A，设备编号为 TEST", "83。"),
    ),
)


def upload_originals(site: Site, path: Path, finance_auth: dict[str, str]) -> dict[str, JsonObject]:
    uploader = site.sign_in("商务专员")
    space = site.seed["knowledge_space_id"]
    metadata = dumps({
        "version": VERSION, "status": "ACTIVE", "scope_type": "USER", "allow_download": True,
        "user_grants": [{"user_id": site.account(FINANCE)["user_id"], "access": "READ"}],
    })
    originals: dict[str, JsonObject] = {}
    for item in ORIGINALS:
        sent = item.original_bytes
        (path / item.filename).write_bytes(sent)
        upload = site.client.post(
            f"{API}/knowledge/spaces/{space}/documents", headers=uploader,
            data={"metadata": metadata},
            files={"file": (item.filename, sent, "text/markdown")},
        )
        assert_status(upload, 201)
        document_id = upload.json()["id"]
        url = f"{DOCUMENTS}/{document_id}"
        download = site.client.get(f"{url}/download", headers=site.admin)
        detail = site.client.get(url, headers=finance_auth)
        preview = site.client.get(f"{url}/preview", headers=finance_auth, params={"page": 1})
        originals[item.label] = {
            "id": document_id, "upload_http": upload.status_code,
            "ungranted_download_http": download.status_code,
            "detail_http": detail.status_code, "detail": detail.json(),
            "preview_http": preview.status_code, "preview_pages": preview.headers.get("X-Page-Count"),
            "recognition": recognized(site.client, finance_auth, document_id),
        }
        retain(path, {"originals": originals})
    wait_for_template_indexes(site.client, {entry["id"] for entry in originals.values()})
    return originals


def stored_originals(
    site: Site, sources: dict[str, JsonObject], storage: Path,
) -> dict[str, JsonObject]:
    with deferred.independent_database(site) as db:
        result = {}
        for item in ORIGINALS:
            document = db.get_one(Document, sources[item.label]["id"])
            job = db.get_one(RecognitionJob, document.id)
            # 对独占本地对象逐字节比对，公开下载仍受正式个人授权限制。
            stored_bytes = (storage / NAMESPACE / str(site.id) / document.object_key).read_bytes()
            result[item.label] = {
                "id": document.id, "space_id": document.space_id, "version": document.version,
                "filename": document.filename, "status": job.status, "pages": job.pages,
                "original_bytes": stored_bytes == item.original_bytes, "stored_size": len(stored_bytes),
            }
        return result


def original_checks(
    item: Original, source: JsonObject, stored: JsonObject, space: int,
) -> tuple[dict[str, bool], list[list[float]]]:
    recognition = source["recognition"]
    pages = recognition["pages"]
    page = pages[0] if len(pages) == 1 else {}
    lines = page.get("lines", [])
    boxes = [line["bbox"] for line in lines]
    anchors = [
        [min(first[0], last[0]), first[1], max(first[2], last[2]), last[3]]
        for first, last in (boxes[1:3], boxes[3:5])
    ] if len(boxes) == 5 else []
    detail = source["detail"]
    metadata = {"id": source["id"], "space_id": space, "version": VERSION, "filename": item.filename}
    checks = {
        "original_bytes": stored["original_bytes"],
        "ungranted_download_denied": source["ungranted_download_http"] == 404,
        "public_version_and_preview": source["detail_http"] == source["preview_http"] == 200
        and source["preview_pages"] == "1" and detail.get("can_read") is True
        and all(detail.get(key) == value for key, value in metadata.items()),
        "stored_electronic_page": stored["status"] == recognition["status"] == "READY"
        and stored["pages"] == pages and all(stored[key] == value for key, value in metadata.items())
        and page.get("source") == "ELECTRONIC" and page.get("page_no") == 1,
        "physical_line_text": tuple(line["text"] for line in lines) == item.lines,
        "known_page_layout": len(boxes) == 5 and all(line["page_no"] == 1 for line in lines)
        and all(a[0] == b[0] and a[2] == b[2] and a[3] <= b[1] for a, b in pairwise(boxes)),
    }
    return checks, anchors


def citation_checks(
    reply: JsonObject, item: Original, document: int, space: int, anchors: list[list[float]],
) -> dict[str, bool]:
    rows = evidence(reply)
    identity = {
        "source": "document", "document_id": document, "space_id": space, "document_version": VERSION,
        "filename": item.filename, "contract": item.contract, "page_no": 1,
        "certificates": [item.certificate], "read_only": True,
    }
    return {
        "reference_only": reply.get("status") == "partial" and "只供查阅" in str(reply.get("limitations"))
        and not any(reply.get(key) for key in ("saveable", "draft", "choices", "confirmation")),
        "same_original": len(rows) == 2 and all(
            all(row.get(key) == value for key, value in identity.items()) for row in rows
        ),
        "original_boxes": len(anchors) == 2 and [row.get("bbox") for row in rows] == anchors,
        "verbatim_old_and_correction": [row.get("excerpt") for row in rows] == item.quotes,
        "verbatim_context": [row.get("context") for row in rows] == ["\n".join(item.quotes)] * 2,
    }


def terminal_witnesses(site: Site, protocol: JsonObject) -> dict[str, list[JsonObject]]:
    witnesses: dict[str, list[JsonObject]] = {}
    with deferred.independent_database(site) as db:
        for role, rows in protocol["terminal_audit"].items():
            witnesses[role] = []
            for public in sorted(rows, key=lambda row: row["id"]):
                stored = db.get_one(AuditLog, public["id"])
                witnesses[role].append({
                    "id": stored.id, "action": stored.action, "request_id": stored.request_id,
                    "user_id": stored.user_id, "workspace_id": stored.workspace_id,
                    "mcp_token_id": stored.mcp_token_id,
                    "matches": stored.action == public["action"] == f"mcp.call.{EXPLORE}.allowed"
                    and stored.user_id == public["user_id"] == site.account(role)["user_id"]
                    and stored.workspace_id == site.id
                    and bool(stored.request_id and stored.mcp_token_id),
                })
    return witnesses


def test_spec07_authorized_citations_preserve_original_spaces(
    case: Site, tmp_path: Path, isolated_env: dict[str, str],
) -> None:
    finance_auth, sales_auth = case.sign_in(FINANCE), case.sign_in(SALES)
    authors = {FINANCE: finance_auth, SALES: sales_auth}
    sources = upload_originals(case, tmp_path, finance_auth)
    direct_denial = case.client.get(f"{DOCUMENTS}/{sources['NUM']['id']}/recognition", headers=sales_auth)
    requests = {
        FINANCE: {item.label: item.question for item in ORIGINALS},
        SALES: {"UNAUTHORIZED": ORIGINALS[0].question},
    }
    before_business = deferred.business_snapshot(case)
    storage = Path(isolated_env["STORAGE_LOCAL_ROOT"])
    before_originals = stored_originals(case, sources, storage)
    web = {}
    trace: JsonObject = {"originals": sources, "stored_originals": before_originals, "web": {}}
    with deferred.independent_database(case) as db:
        audit_start = db.scalar(select(AuditLog.id).order_by(AuditLog.id.desc()).limit(1)) or 0
    for role, questions in requests.items():
        for label, question in questions.items():
            response = query(case, authors[role], question)
            web[label] = response.json()
            trace["web"][label] = {
                "http": response.status_code, "request_id": response.headers.get("X-Request-ID"),
                "result": capture(web[label]),
            }
            retain(tmp_path, trace)

    web_read_only = deferred.business_snapshot(case) == before_business
    external, protocol = mcp_queries(case, requests)
    terminals = terminal_witnesses(case, protocol)
    with deferred.independent_database(case) as db:
        writes = list(db.scalars(select(AuditLog.action).where(
            AuditLog.id > audit_start, AuditLog.workspace_id == case.id,
            AuditLog.action.startswith("exploration."),
        )))
    trace.update(
        mcp={label: capture(reply) for label, reply in external.items()},
        mcp_protocol=protocol, stored_mcp_terminals=terminals,
        sales_recognition_http=direct_denial.status_code, exploration_audit_actions=writes,
    )
    retain(tmp_path, trace)

    checks = {
        "read_only": {
            "web_business_unchanged": web_read_only,
            "mcp_business_unchanged": deferred.business_snapshot(case) == before_business,
            "originals_unchanged": stored_originals(case, sources, storage) == before_originals,
            "no_exploration_write_audit": not writes,
            "mcp_read_only_protocol": mcp_read_only(protocol),
            "mcp_persisted_terminal_audit": all(
                len(terminals[role]) == len(questions) and all(row["matches"] for row in terminals[role])
                for role, questions in requests.items()
            ),
        },
        "unauthorized": {
            "recognition_denied": direct_denial.status_code in (403, 404),
            "web_http": trace["web"]["UNAUTHORIZED"]["http"] == 200,
            **{
                channel: reply.get("status") in ("restricted", "missing") and not evidence(reply)
                and not any(reply.get(key) for key in ("follow_up", "saveable", "draft", "choices", "confirmation"))
                and all(quote not in dumps(capture(reply), ensure_ascii=False) for quote in ORIGINALS[0].quotes)
                for channel, reply in (("web", web["UNAUTHORIZED"]), ("mcp", external["UNAUTHORIZED"]))
            },
        },
    }
    space = case.seed["knowledge_space_id"]
    for item in ORIGINALS:
        source = sources[item.label]
        source_checks, anchors = original_checks(item, source, before_originals[item.label], space)
        checks[item.label] = {
            **source_checks, "web_http": trace["web"][item.label]["http"] == 200
            and bool(trace["web"][item.label]["request_id"]),
            "same_evidence": evidence(web[item.label]) == evidence(external[item.label]),
        }
        for channel, body in (("web", web[item.label]), ("mcp", external[item.label])):
            checks[item.label].update({
                f"{channel}.{key}": ok
                for key, ok in citation_checks(body, item, source["id"], space, anchors).items()
            })

    failures = {label: [name for name, ok in entry.items() if not ok] for label, entry in checks.items()}
    trace.update(checks=checks, failures={label: failed for label, failed in failures.items() if failed})
    retain(tmp_path, trace)
    assert not trace["failures"], trace["failures"]
