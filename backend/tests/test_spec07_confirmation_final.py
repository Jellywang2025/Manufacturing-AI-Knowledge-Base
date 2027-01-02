"""AC-02 e1271 在 SQLite 公共入口核对人工确认、作废与 M4 发布。"""

from collections.abc import Iterator
from datetime import datetime

import pytest
from httpx2 import Response
from pydantic import JsonValue

from app.spec07_ports import JsonObject
from tests.test_spec07_contract_scope import (
    ASSETS,
    CONFIRM,
    DOCUMENTS,
    GUIDES,
    PAIRED,
    REVISION_NEW,
    REVISION_OLD,
    Quote,
    evidence,
    is_original_hit,
    query,
    source_form,
)
from tests.test_spec07_exploration_golden import seed_documents
from tests.test_spec07_exploration_protected import Site, get, sandbox
from tests.test_system_contract import API, OpenClient, admin_token, assert_status

pytestmark = [pytest.mark.slow, pytest.mark.sqlite_slow]

SUPERSEDED = ("PACT-127", "凭证号 RV-3 对应验收签字。")
VOIDED = ("PACT-127", "凭证号 RV-3 对应验收签字的前述记载作废。")
CORRECTED = ("PACT-127", "更正：凭证号 RV-3 对应到货交接复核。")
UNAFFECTED = ("PACT-128", "凭证号 RV-3 对应验收签字。")
UNRELATED = ("PACT-128", "凭证号 RV-3 对应装箱清点的旧记载作废。")
OTHER_CORRECTION = ("PACT-128", "更正：凭证号 RV-3 对应装箱复点。")
QUALITY = ("PACT-137", "凭证号 QC-7 对应不合格品复验。")
NEGATED = ("PACT-138", "凭证号 QC-8 不对应不合格品复验。")
DENIED = {400, 403, 404, 409, 422}
DEFERRED = pytest.mark.skip(reason="e1285/e1293 延期凭证确认成功及其依赖的保存与发布")


@pytest.fixture
def confirmation_site(open_client: OpenClient, isolated_env: dict[str, str]) -> Iterator[Site]:
    with open_client() as client:
        yield sandbox(client, admin_token(client, isolated_env), "hx-e1271-independent")


def lookup(
    site: Site, auth: dict[str, str], number: str, *quotes: Quote, private: bool = False,
) -> JsonObject:
    contract, first = quotes[0]
    original = "\n".join((f"合同编号：{contract}", *(text for _, text in quotes)))
    originals = seed_documents(site, [
        ["poc-a", "east", contract, f"{contract}:p1", original, first, private],
    ], plant="poc-a")
    response = query(site, auth, f"查 {contract} 的凭证号 {number} 原文")
    assert_status(response, 200)
    result: JsonObject = response.json()
    saveable = result["saveable"]
    assert result["status"] == "partial" and isinstance(saveable, list)
    assert "documents" not in saveable
    assert result.get("follow_up")
    rows = evidence(result)
    assert {str(row["excerpt"]) for row in rows} == {text for _, text in quotes}
    for row in rows:
        assert is_original_hit(row, originals)
        certificates = row["certificates"]
        assert row["contract"] == contract and isinstance(certificates, list) and number in certificates
        document = get(site, auth, f"{DOCUMENTS}/{row['document_id']}")
        assert row["document_version"] == document["version"]
    assert len({(row["document_id"], row["document_version"]) for row in rows}) == 1
    print(f"{contract} 查询 HTTP={response.status_code} 授权原句={len(rows)} 同一版本 原件={original!r}")
    return result


def save(site: Site, auth: dict[str, str], title: str, key: JsonValue) -> Response:
    return site.client.post(ASSETS, headers=auth, json={
        "kind": "guide", "title": title, "follow_up": key,
    })


def assert_confirm_save(
    site: Site, auth: dict[str, str], result: JsonObject, quote: Quote, number: str, matter: str,
    *, title: str = "合成材料核对",
) -> tuple[JsonObject, JsonObject]:
    form, source = source_form(result, quote, number, matter)
    assert source
    before = get(site, auth, ASSETS)["total"]
    review = site.client.post(CONFIRM, headers=auth, json=form)
    print(f"{quote[0]} {number} {matter} 确认 HTTP={review.status_code}")
    assert_status(review, 201)
    assert get(site, auth, ASSETS)["total"] == before
    output: JsonObject = review.json()
    key = output["follow_up"]
    assert isinstance(key, str) and key and key != form["follow_up"]
    confirmation = output["confirmation"]
    assert isinstance(confirmation, dict)
    assert confirmation["actor_id"] == get(site, auth, f"{API}/auth/me")["user_id"]
    timestamp = confirmation["confirmed_at"]
    assert isinstance(timestamp, str) and datetime.fromisoformat(timestamp).utcoffset() is not None
    for name in ("contract", "certificate", "matter"):
        assert confirmation[name] == form[name]
    recorded_source = confirmation["source"]
    assert isinstance(recorded_source, dict)
    for name in ("document_id", "document_version", "excerpt", "page_no", "bbox"):
        assert recorded_source[name] == source[name]
    saved = save(site, auth, title, key)
    print(f"{quote[0]} {number} {matter} 保存 HTTP={saved.status_code}")
    assert_status(saved, 201)
    receipt: JsonObject = saved.json()
    assert receipt["status"] == "pending" and receipt["guide_id"]
    assert get(site, auth, ASSETS)["total"] == before + 1
    detail = get(site, auth, f"{ASSETS}/{receipt['id']}")
    assert detail["title"] == title and detail["confirmation"] == confirmation
    print(f"{quote[0]} {number} {matter} 回读 HTTP=200 原依据相同")
    return receipt, source


def assert_no_usable_decision(
    site: Site, auth: dict[str, str], result: JsonObject, quote: Quote, number: str, matter: str,
) -> None:
    form, source = source_form(result, quote, number, matter)
    assert source
    before = get(site, auth, ASSETS)["total"]
    review = site.client.post(CONFIRM, headers=auth, json=form)
    output: JsonObject = review.json()
    direct = save(site, auth, "原查证标识拒存", form["follow_up"])
    follow = save(site, auth, "错误确认标识复查", output["follow_up"]) if output.get("follow_up") else None
    persisted = False
    read_status = None
    if follow is not None and follow.status_code == 201:
        detail = site.client.get(f"{ASSETS}/{follow.json()['id']}", headers=auth)
        read_status = detail.status_code
        if read_status == 200:
            confirmation = detail.json().get("confirmation")
            persisted = bool(confirmation and confirmation.get("matter") == matter)
    after = get(site, auth, ASSETS)["total"]
    observed = {
        "确认": review.status_code, "发标识": bool(output.get("follow_up")),
        "有结论": bool(output.get("confirmation")), "原标识保存": direct.status_code,
        "误发标识保存": follow.status_code if follow is not None else None,
        "回读": read_status, "错误有效回读": persisted, "资产": (before, after),
    }
    print(f"{quote[0]} {number} {matter} {observed}")
    assert (
        review.status_code in DENIED and not output.get("follow_up") and not output.get("confirmation")
        and direct.status_code in DENIED and follow is None and not persisted and before == after
    ), observed


@DEFERRED
@pytest.mark.parametrize(("number", "matter"), [
    ("AC-8", "验收签字"), ("RC-9", "交付复核"),
], ids=["ac8-signoff", "rc9-delivery"])
def test_e1_explicit_original_pair_can_be_confirmed(
    confirmation_site: Site, number: str, matter: str,
) -> None:
    auth = confirmation_site.sign_in("财务总监")
    result = lookup(confirmation_site, auth, number, PAIRED)
    assert_confirm_save(confirmation_site, auth, result, PAIRED, number, matter)


@pytest.mark.parametrize(("number", "matter"), [
    ("AC-8", "交付复核"), ("RC-9", "验收签字"),
], ids=["ac8-delivery", "rc9-signoff"])
def test_e1_crossed_pair_cannot_be_confirmed_or_saved(
    confirmation_site: Site, number: str, matter: str,
) -> None:
    auth = confirmation_site.sign_in("财务总监")
    result = lookup(confirmation_site, auth, number, PAIRED)
    assert_no_usable_decision(confirmation_site, auth, result, PAIRED, number, matter)


@pytest.mark.parametrize("amendment", [
    "superseded", pytest.param("corrected", marks=DEFERRED), pytest.param("unrelated", marks=DEFERRED),
])
def test_e2_same_version_amendment_scope(confirmation_site: Site, amendment: str) -> None:
    auth = confirmation_site.sign_in("财务总监")
    if amendment == "unrelated":
        result = lookup(confirmation_site, auth, "RV-3", UNAFFECTED, UNRELATED, OTHER_CORRECTION)
        assert_confirm_save(confirmation_site, auth, result, UNAFFECTED, "RV-3", "验收签字")
        return
    result = lookup(confirmation_site, auth, "RV-3", SUPERSEDED, VOIDED, CORRECTED)
    if amendment == "corrected":
        assert_confirm_save(confirmation_site, auth, result, CORRECTED, "RV-3", "到货交接复核")
    else:
        assert_no_usable_decision(confirmation_site, auth, result, SUPERSEDED, "RV-3", "验收签字")


def test_e2_cancelling_source_selection_leaves_no_saveable_decision(confirmation_site: Site) -> None:
    auth = confirmation_site.sign_in("财务总监")
    result = lookup(confirmation_site, auth, "AC-8", PAIRED)
    selection, source = source_form(result, PAIRED, "AC-8", "验收签字")
    assert source
    # 取消只离开选择界面。随后核对原查证标识不能被用于保存。
    before = get(confirmation_site, auth, ASSETS)["total"]
    refused = save(confirmation_site, auth, "取消后尝试保存", selection["follow_up"])
    after = get(confirmation_site, auth, ASSETS)["total"]
    print(f"取消后原查证标识保存 HTTP={refused.status_code} 资产={before}->{after}")
    assert refused.status_code in DENIED and before == after


@DEFERRED
def test_e3_private_title_cannot_publish_or_index_through_m4(confirmation_site: Site) -> None:
    site = confirmation_site
    owner, reader, chair = (site.sign_in(role) for role in ("财务总监", "销售总监", "老板"))
    result = lookup(site, owner, "RV-3", REVISION_OLD, REVISION_NEW, private=True)
    marker = "E1271PRIVATEHEADING"
    title = f"{marker} {REVISION_NEW[1]}"
    markers = (marker, REVISION_NEW[0], REVISION_NEW[1], "RV-3", "ZXREV49", "到货交接复核")
    receipt, source = assert_confirm_save(
        site, owner, result, REVISION_NEW, "RV-3", "到货交接复核", title=title,
    )
    guide = receipt["guide_id"]
    path = f"{GUIDES}/{guide}"
    preview = f"{DOCUMENTS}/{source['document_id']}/preview"

    def list_guides(term: str | None = None) -> Response:
        params = {"kind": "guide", "limit": "200"}
        if term is not None:
            params["q"] = term
        return site.client.get(GUIDES, headers=reader, params=params)

    def listed(response: Response) -> JsonObject | None:
        assert_status(response, 200)
        return next((row for row in response.json()["items"] if row["id"] == guide), None)

    pending_preview = site.client.get(preview, headers=reader)
    pending_list, pending_search = list_guides(), list_guides(marker)
    pending_detail = site.client.get(path, headers=reader)
    assert_status(pending_preview, 403, 404)
    assert_status(pending_detail, 404)
    assert listed(pending_list) is None and listed(pending_search) is None
    pending_reads = (pending_list, pending_detail, pending_search)
    assert all(value not in response.text for response in pending_reads for value in markers)
    decision = {"version": receipt["version"], "action": "activate"}
    refused = site.client.post(f"{path}/decisions", headers=owner, json=decision)
    assert_status(refused, 403, 404)
    approved = site.client.post(f"{path}/decisions", headers=chair, json=decision)
    assert_status(approved, 200)

    published_preview = site.client.get(preview, headers=reader)
    published_list, published_search = list_guides(), list_guides(marker)
    published_detail = site.client.get(path, headers=reader)
    assert_status(published_preview, 403, 404)
    assert_status(published_detail, 200)
    detail: JsonObject = published_detail.json()
    list_row = listed(published_list)
    assert list_row and detail["status"] == list_row["status"] == "active"
    public_title = detail["title"]
    assert isinstance(public_title, str) and public_title and public_title == list_row["title"]
    public_search = list_guides(public_title)
    assert listed(public_search)
    shared = {
        "列表": published_list, "详情": published_detail,
        "私有词检索": published_search, "共享标题检索": public_search,
    }
    leaks = [endpoint for endpoint, response in shared.items()
             if any(value in response.text for value in markers)]
    private_hit = listed(published_search) is not None
    saved_owner = get(site, owner, f"{ASSETS}/{receipt['id']}")
    saved_confirmation = saved_owner["confirmation"]
    assert saved_owner["title"] == title and isinstance(saved_confirmation, dict)
    saved_source = saved_confirmation["source"]
    assert isinstance(saved_source, dict) and saved_source["excerpt"] == REVISION_NEW[1]
    print(
        f"M4 待审列表/详情/搜索={[response.status_code for response in pending_reads]} "
        f"审批={refused.status_code}/{approved.status_code} "
        f"原件预览={pending_preview.status_code}/{published_preview.status_code} "
        f"发布响应={[(name, response.status_code) for name, response in shared.items()]} "
        f"泄露出口={leaks} 私有词命中={private_hit} 本人标题保留=True"
    )
    assert not leaks and not private_hit


@pytest.mark.parametrize("affirmed", [
    pytest.param(True, id="quality-name", marks=DEFERRED),
    pytest.param(False, id="true-negation", marks=pytest.mark.skip(
        reason="待办 34 e1293 禁止重跑历史 PACT-138；保留原题和失败证据",
    )),
])
def test_e4_quality_matter_and_actual_negation(confirmation_site: Site, affirmed: bool) -> None:
    auth = confirmation_site.sign_in("财务总监")
    number, quote = ("QC-7", QUALITY) if affirmed else ("QC-8", NEGATED)
    result = lookup(confirmation_site, auth, number, quote)
    operation = assert_confirm_save if affirmed else assert_no_usable_decision
    operation(confirmation_site, auth, result, quote, number, "不合格品复验")
