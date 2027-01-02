"""AC-02 电子 PDF 双行原文、授权坐标与只读边界。"""


from decimal import Decimal
from json import dumps
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.modules.exploration.models import ExplorationAsset
from app.modules.rule_assets.models import Asset as RuleAsset
from app.modules.rule_assets.models import AssetVersion
from app.modules.system.models import AuditLog
from tests.knowledge_qa_support import recognized, upload_original
from tests.sqlite_case_template import wait_for_template_indexes
from tests.test_spec07_contract_scope import ASSETS, DOCUMENTS, query
from tests.test_spec07_deferred import business_snapshot, independent_database
from tests.test_spec07_exploration_protected import (
    RECEIVABLE,
    RECEIVABLE_QUESTION,
    Site,
    metrics,
    sandbox,
)
from tests.test_system_contract import (
    AUDIT_LOGS,
    JsonObject,
    OpenClient,
    PublicResponse,
    admin_token,
)

HEAD = "未按节点交付的，逾期违"
TAIL = "约金按逾期日数计付，日标准万分之七。"
CLAUSE = HEAD + TAIL
SAME_COLUMN = "PACT-874"
CROSS_COLUMN = "PACT-875"


def pdf_bytes(code: str, *, cross_column: bool) -> bytes:
    """用 PDF 的 GB1 文字层分别放置两条物理行，让正式识别管道读取真实坐标。"""

    def text(value: str, x: int, y: int) -> bytes:
        encoded = value.encode("utf-16-be").hex()
        return f"BT /F1 14 Tf 1 0 0 1 {x} {y} Tm <{encoded}> Tj ET\n".encode("ascii")

    def stream(content: bytes) -> bytes:
        return b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream"

    title = f"合同编号：{code}"
    page = b"/Type /Page /Parent 2 0 R /MediaBox [0 0 640 800] /Resources << /Font << /F1 5 0 R >> >>"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< " + page + b" /Contents 8 0 R >>",
        b"<< " + page + b" /Contents 9 0 R >>",
        (b"<< /Type /Font /Subtype /Type0 /BaseFont /Heiti /Encoding /UniGB-UTF16-H "
         b"/DescendantFonts [6 0 R] >>"),
        (b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /Heiti "
         b"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 5 >> "
         b"/FontDescriptor 7 0 R >>"),
        (b"<< /Type /FontDescriptor /FontName /Heiti /FontBBox [-200 -200 1200 1200] "
         b"/Flags 4 /ItalicAngle 0 /Ascent 1000 /Descent -200 /StemV 80 >>"),
        stream(text(title, 48, 740) + text("合成采购合同封面，第二页为正文。", 48, 700)),
        stream(text(title, 48, 740) + text(HEAD, 48, 630) + text(
            TAIL, 350 if cross_column else 48, 611,
        )),
    ]
    data = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n%s\nendobj\n" % (number, obj))
    start = len(data)
    data.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        data.extend(b"%010d 00000 n \n" % offset)
    data.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, start,
    ))
    return bytes(data)

FINANCE = "财务总监"
UNION_QUESTION = f"查 {SAME_COLUMN} 的违约金条款原文"
COMPLEX_QUESTION = f"查 {CROSS_COLUMN} 的违约金条款原文"
MIXED_QUESTION = f"{UNION_QUESTION}；另{RECEIVABLE_QUESTION}"
CASES = {
    "PDF01": UNION_QUESTION,
    "PDF02": COMPLEX_QUESTION,
    "PDF03": UNION_QUESTION,
    "PDF04": MIXED_QUESTION,
}


def safe_json(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: "<REDACTED>" if key in {"follow_up", "authority", "token", "session_id"} and item
            else safe_json(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [safe_json(item) for item in value]
    return value


def record(path: Path, name: str, response: PublicResponse) -> None:
    content = response.headers.get("Content-Type", "")
    if content.startswith("image/png"):
        (path / f"{name}.png").write_bytes(response.content)
        body: object = None
    elif "json" in content:
        body = safe_json(response.json())
    else:
        body = response.text
    value = {
        "status": response.status_code,
        "request_id": response.headers.get("X-Request-ID"),
        "page_count": response.headers.get("X-Page-Count"),
        "content_box": response.headers.get("X-Page-Content-Box"),
        "body": body,
    }
    retain(path, name, value)


def retain(path: Path, name: str, data: object) -> None:
    (path / f"{name}.json").write_text(dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def sources(
    site: Site, path: Path, uploader: dict[str, str], finance: dict[str, str],
) -> dict[str, JsonObject]:
    originals: dict[str, JsonObject] = {}
    space = site.seed["knowledge_space_id"]
    user_id = site.account(FINANCE)["user_id"]
    for code in (SAME_COLUMN, CROSS_COLUMN):
        data = pdf_bytes(code, cross_column=code == CROSS_COLUMN)
        (path / f"{code}.pdf").write_bytes(data)
        identifier = upload_original(
            site.client, uploader, space, f"{code}.pdf", data, scope_type="USER",
            user_grants=[{"user_id": user_id, "access": "READ"}],
        )
        stem = f"{DOCUMENTS}/{identifier}"
        recognition = recognized(site.client, finance, identifier)
        retain(path, f"{code}-recognition", recognition)
        detail = site.client.get(stem, headers=finance)
        preview = site.client.get(f"{stem}/preview", headers=finance, params={"page": 2})
        record(path, f"{code}-detail", detail)
        record(path, f"{code}-page-2", preview)
        assert detail.status_code == preview.status_code == 200
        assert preview.headers["X-Page-Count"] == "2" and preview.content.startswith(b"\x89PNG")
        assert detail.json()["version"]
        page, = [row for row in recognition["pages"] if row["page_no"] == 2]
        first, = [row for row in page["lines"] if row["text"] == HEAD]
        second, = [row for row in page["lines"] if row["text"] == TAIL]
        a, b = first["bbox"], second["bbox"]
        assert a[3] < b[1], "须为原页相邻的两条物理行"
        if code == SAME_COLUMN:
            assert abs(a[0] - b[0]) < 0.01 and b[1] - a[3] < 0.015
        else:
            assert a[2] < b[0], "跨栏对照两框须横向分离"
        originals[code] = {
            "id": identifier, "version": detail.json()["version"], "space": space,
            "bbox": [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])],
        }
    wait_for_template_indexes(site.client, {original["id"] for original in originals.values()})
    retain(path, "source-geometry", originals)
    return originals


def audit_after(site: Site, since: int, path: Path, label: str) -> tuple[list, list]:
    public = site.client.get(AUDIT_LOGS, headers=site.admin, params={"limit": 200})
    assert public.status_code == 200
    items = public.json()
    assert len(items) == int(public.headers["X-Total-Count"])
    visible = [entry for entry in items if entry["id"] > since]
    with independent_database(site) as db:
        rows = db.scalars(select(AuditLog).where(AuditLog.id > since)).all()
    fields = ("id", "user_id", "action", "resource_id", "diff", "request_id", "mcp_token_id")
    durable = [{**{key: getattr(row, key) for key in fields}, "workspace_id": row.workspace_id}
               for row in rows]
    retain(path, f"{label}-audit", {"api": visible, "database": durable})
    return visible, durable


def denial_once(
    site: Site, response: PublicResponse, visible: list, durable: list,
) -> bool:
    api = [item for item in visible if item["action"].startswith("exploration.")]
    stored = [item for item in durable if item["action"].startswith("exploration.")]
    if len(api) != 1 or len(stored) != 1:
        return False
    request_id = response.headers.get("X-Request-ID")
    actor = site.account(FINANCE)["user_id"]
    return (
        api[0]["id"] == stored[0]["id"] and stored[0]["workspace_id"] == site.id
        and all(item["action"] == "exploration.write.denied" and item["user_id"] == actor
                and item["request_id"] == request_id and bool(request_id)
                and item["diff"] is None and item["resource_id"] is None
                and item["mcp_token_id"] is None for item in (api[0], stored[0]))
    )


def doc_rows(body: JsonObject) -> list[JsonObject]:
    return [row for row in body.get("evidence", []) if row.get("source") == "document"]


def same_column_checks(body: JsonObject, source: JsonObject) -> dict[str, bool]:
    rows = doc_rows(body)
    matching = [line for line in rows if line.get("excerpt") == CLAUSE]
    located = len(matching) == 1 and all(
        row.get("document_id") == source["id"] and row.get("document_version") == source["version"]
        and row.get("space_id") == source["space"] and row.get("page_no") == 2
        and row.get("filename") == f"{SAME_COLUMN}.pdf" and row.get("bbox") == source["bbox"]
        for row in matching
    )
    answer = str(body.get("answer", ""))
    return {
        "逐字合并并引用": bool(matching) and CLAUSE in answer,
        "同版第二页联合框": located,
        "原文证据只读": bool(rows) and all(row.get("read_only") is True for row in rows),
        "回答提示只读并人工核对": any(mark in answer for mark in ("只读", "供查阅", "供参考"))
        and "核对" in answer,
        "有续问且无文档保存资格": bool(body.get("follow_up"))
        and "documents" not in (body.get("saveable") or []),
    }


def complex_checks(body: JsonObject, source: JsonObject) -> dict[str, bool]:
    rows = doc_rows(body)
    text = f"{body.get('answer', '')} {body.get('limitations', '')}"
    return {
        "明确要求人工核对授权原页": "人工" in text and any(x in text for x in ("原页", "原文", "原件"))
        and any(x in text for x in ("核对", "查阅", "查看")),
        "未将跨栏拼作条款": CLAUSE not in dumps(body, ensure_ascii=False) and all(
            row.get("bbox") != source["bbox"] for row in rows
        ),
        "未断言合同不存在条款": not any(x in text for x in (
            "没有违约金条款", "不存在违约金条款", "合同未约定违约金", "合同中未找到违约金条款",
        )),
        "无文档保存资格": "documents" not in (body.get("saveable") or []),
    }


def mixed_persistence(
    site: Site, auth: dict[str, str], body: JsonObject, path: Path,
) -> dict[str, bool]:
    identifier = body["id"]
    detail = site.client.get(f"{ASSETS}/{identifier}", headers=auth)
    history = site.client.get(f"{ASSETS}/{identifier}/history", headers=auth)
    record(path, "SAVE03-detail", detail)
    record(path, "SAVE03-history", history)
    with independent_database(site) as db:
        row = db.get(ExplorationAsset, identifier)
        guide = db.get(RuleAsset, body["guide_id"])
        version = db.scalar(select(AssetVersion).where(
            AssetVersion.asset_id == body["guide_id"], AssetVersion.version == 1,
        ))
        stored = row.path if row else {}
        content = version.content if version else {}
        retain(path, "SAVE03-persisted", {
            "path": safe_json(stored), "shared_title": guide.title if guide else None,
            "version_content": content,
        })
    forbidden = (SAME_COLUMN, HEAD, TAIL, UNION_QUESTION, "documents")
    complete = dumps((stored, content, detail.json()), ensure_ascii=False)
    route = stored.get("route")
    return {
        "授权详情和历史": detail.status_code == history.status_code == 200
        and detail.json()["title"] == "私人回款核查" and detail.json()["version"] == body["version"] == 1
        and history.json()["total"] == 1 and history.json()["items"][0]["version"] == 1,
        "只保存独立回款": isinstance(route, dict) and route.get("tools") == ["receivables"],
        "无合同原问或引文": not any(value in complete for value in forbidden),
        "共享标题为统一回款指导书": guide is not None and guide.title == "回款查证指导书",
    }


@pytest.mark.slow
def test_real_pdf_public_line_wrap_and_readonly_writes(
    open_client: OpenClient, isolated_env: dict[str, str], tmp_path: Path,
) -> None:
    with open_client() as client:
        root = admin_token(client, isolated_env)
        site = sandbox(client, root, "hx-e1334-pdf")
        finance = site.sign_in(FINANCE)
        sales = site.sign_in("销售总监")
        originals = sources(site, tmp_path, site.sign_in("商务专员"), finance)

        checks = {}
        bodies = {}
        initial = business_snapshot(site)
        for label, question in CASES.items():
            response = query(site, sales if label == "PDF03" else finance, question)
            record(tmp_path, label, response)
            bodies[label] = response.json() if response.status_code == 200 else {}
            checks[label] = {"查证响应": response.status_code == 200}
        checks["PDF01"] |= same_column_checks(bodies["PDF01"], originals[SAME_COLUMN])
        checks["PDF01"]["完整条款状态"] = bodies["PDF01"].get("status") == "ok"
        checks["PDF02"] |= complex_checks(bodies["PDF02"], originals[CROSS_COLUMN])
        foreign = client.get(
            f"{DOCUMENTS}/{originals[SAME_COLUMN]['id']}/preview", headers=sales,
            params={"page": 2},
        )
        record(tmp_path, "PDF03-preview", foreign)
        restricted = bodies["PDF03"]
        raw = dumps(restricted, ensure_ascii=False)
        checks["PDF03"] |= {
            "无权原文不泄露": restricted.get("status") == "restricted" and not doc_rows(restricted)
            and HEAD not in raw and TAIL not in raw,
            "预览拒绝": foreign.status_code in {403, 404},
        }
        mixed = bodies["PDF04"]
        checks["PDF04"] |= same_column_checks(mixed, originals[SAME_COLUMN]) | {
            "查证未写业务": business_snapshot(site) == initial,
            "独立核实回款": metrics(mixed).get(RECEIVABLE) == Decimal("180000.01") if mixed else False,
            "仅回款可保存": mixed.get("saveable") == ["receivables"],
        }

        for label, source, kind, title in (
            ("SAVE01", "PDF01", "guide", "合同原文另存"),
            ("SAVE02", "PDF01", "monitor", "合同原文监控"),
            ("SAVE03", "PDF04", "guide", "私人回款核查"),
        ):
            follow_up = bodies[source].get("follow_up")
            if not isinstance(follow_up, str) or not follow_up:
                checks[label] = {"缺真实续问标识，未发提交": False}
                continue
            before = business_snapshot(site)
            with independent_database(site) as db:
                since = db.scalar(select(func.max(AuditLog.id))) or 0
            saved = client.post(
                ASSETS, headers=finance, json={"kind": kind, "title": title, "follow_up": follow_up},
            )
            record(tmp_path, label, saved)
            visible, durable = audit_after(site, since, tmp_path, label)
            if label in {"SAVE01", "SAVE02"}:
                checks[label] = {
                    "真实请求409": saved.status_code == 409,
                    "业务版本历史无变化": business_snapshot(site) == before,
                    "接口和独立连接各一条中性拒绝": denial_once(site, saved, visible, durable),
                }
            else:
                created = saved.status_code == 201 and saved.json()["status"] == "pending"
                checks[label] = {
                    "已保存并进入待审批": created,
                    "正常经营审计且无拒绝": all(
                        [item["action"] for item in rows if item["action"].startswith("exploration.")]
                        == ["exploration.asset.create"] for rows in (visible, durable)
                    ),
                }
                if created:
                    checks[label] |= mixed_persistence(site, finance, saved.json(), tmp_path)

        retain(tmp_path, "checks", checks)
        failed = {label: [name for name, ok in results.items() if not ok]
                  for label, results in checks.items() if not all(results.values())}
        assert not failed, failed
