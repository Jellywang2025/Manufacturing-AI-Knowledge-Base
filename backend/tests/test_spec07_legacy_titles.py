"""AC-02：存量普通探索指导书的私人题名不会进入共享读取及检索。"""

from dataclasses import dataclass, field
from json import dumps

from sqlalchemy import select

from app.modules.exploration.models import AssetEvent as PersonalEvent
from app.modules.exploration.models import ExplorationAsset
from app.modules.knowledge.models import Document, PermissionLog, UserGrant
from app.modules.rule_assets.models import Asset, AssetEvent, AssetVersion
from app.modules.system.models import AuditLog
from tests.test_rule_assets_contract import commitment_guide
from tests.test_spec07_contract_scope import ASSETS, DOCUMENTS, GUIDES, is_original_hit, query
from tests.test_spec07_deferred import (
    DELIVERY_QUESTION,
    activate,
    independent_database,
    lookup,
    save,
)
from tests.test_spec07_exploration_golden import seed_documents
from tests.test_spec07_exploration_protected import Site, get, sandbox
from tests.test_spec07_legacy_download import contract_save_refused, readonly_contract_answer
from tests.test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    JsonObject,
    OpenClient,
    PublicResponse,
    admin_token,
    assert_status,
    create_department,
    create_employee,
    create_role,
    employee_payload,
    headers,
    login,
    role_payload,
)

SAFE_TITLE = "交付查证指导书"
NATIVE_TITLE = "合成原生指导书 ZXM4TITLE 订单交期协商"
SHARED_ROLES = ("owner", "sales", "reader")


@dataclass(frozen=True)
class Original:
    number: int
    rate: str
    alias: str

    @property
    def code(self) -> str:
        return f"PACT-{self.number}"

    @property
    def quote(self) -> str:
        return f"违约金按日万分之{self.rate}，核对标记 ZXORIGIN{self.number}。"

    @property
    def marker(self) -> str:
        return f"ZXTITLE{self.number}"

    @property
    def title(self) -> str:
        return f"合成个人备忘 {self.marker} {self.alias}"


@dataclass(frozen=True)
class Published:
    guide: int
    version: int
    version_entry: int
    activation_event: int


@dataclass(frozen=True)
class Explored:
    original: Original
    document: int
    personal: int
    personal_event: int
    published: Published
    save_request: str
    approval_request: str


@dataclass
class Contract:
    site: Site
    auth: dict[str, dict[str, str]]
    reads: list[str | None] = field(default_factory=list)
    checks: list[tuple[str, bool]] = field(default_factory=list)

    @property
    def history(self) -> str:
        return f"{API}/workspaces/{self.site.id}/history"

    def read(self, role: str, path: str, params: dict[str, str] | None = None) -> PublicResponse:
        response = self.site.client.get(path, headers=self.auth[role], params=params)
        self.reads.append(response.headers.get("X-Request-ID"))
        return response

    def check(self, label: str, success: bool) -> None:
        self.checks.append((label, bool(success)))

    def assert_contract(self) -> None:
        failures = [label for label, success in self.checks if not success]
        counts = [sum(label.startswith(prefix) for label, _ in self.checks)
                  for prefix in ("baseline.", "native.")]
        print(f"原口径 {counts[0]} 组，原生增量 {counts[1]} 组，违约 {len(failures)} 组")
        assert counts == [208, 55], counts
        assert not failures, "\n".join(failures)


def reader_account(site: Site) -> dict[str, str]:
    department = create_department(site.client, site.admin, "合成指导书复核席")
    role = create_role(site.client, site.admin, {
        **role_payload("SELF_ONLY", permissions=["rules:read"]),
        "code": "spec07-title-reader", "name": "合成规则只读",
    })
    person = create_employee(site.client, site.admin, employee_payload(
        "spec07_title_reader", department["id"], role["id"],
    ))
    session = login(site.client, person["username"], EMPLOYEE_PASSWORD)
    return headers(session["access_token"], site.id)


def verify_roles(c: Contract) -> None:
    for role, allowed, denied in (
        ("owner", {"knowledge:read", "rules:read", "exploration:read", "exploration:save"}, {"rules:activate"}),
        ("chair", {"rules:read", "rules:activate"}, set()),
        ("sales", {"knowledge:read", "rules:read", "exploration:read"}, {"rules:activate"}),
        ("reader", {"rules:read"}, {"knowledge:read", "exploration:read", "rules:activate"}),
        ("no_rules", {"knowledge:read", "exploration:read"}, {"rules:read", "rules:activate"}),
    ):
        permissions = set(get(c.site, c.auth[role], f"{API}/auth/me")["permissions"])
        c.check(f"baseline.permissions.{role}", allowed <= permissions and not (denied & permissions)
                and (role != "reader" or permissions == allowed))


def publish(
    c: Contract, label: str, original: Original, document: int, originals: dict[int, JsonObject],
) -> tuple[Explored, str | None]:
    site, owner, chair = c.site, c.auth["owner"], c.auth["chair"]
    text = f"查 {original.code} 机密补充协议的违约金条款原文"
    plan = site.client.post(f"{API}/exploration/plan", headers=owner, json=site.question(
        text, space_id=site.seed["knowledge_space_id"],
    ))
    answer = query(site, owner, text)
    assert_status(answer, 200)
    body = answer.json()
    hits = [hit for hit in body["evidence"] if hit["document_id"] == document and hit["excerpt"] == original.quote
            and is_original_hit(hit, originals)]
    original_version = get(site, owner, f"{DOCUMENTS}/{document}")["version"]
    readonly = plan.status_code == 200 and readonly_contract_answer(body, hits) and all(
        hit.get("document_version") == original_version for hit in hits
    ) and bool(original_version)
    c.check(f"baseline.{label}.query", readonly)
    print("e1334_title_contract_query", dumps({
        "label": label, "question": text, "http": answer.status_code, "request_id": answer.headers.get("X-Request-ID"),
        "status": body["status"], "cited": len(hits), "read_only": [hit.get("read_only") for hit in hits],
        "saveable": body.get("saveable"), "readonly": readonly,
    }, ensure_ascii=False))
    c.check(f"baseline.{label}.save", contract_save_refused(
        site, owner, body, f"合成私人题名合同拒存 {label}", (original.code, original.quote, original.marker),
    ))

    # 共享、审批及历史仍检验真正可保存的指导书；原合同问题不作为其来源。
    operating = lookup(site, owner, DELIVERY_QUESTION)
    assert operating["saveable"] == ["delivery"]
    created = save(site, owner, operating, original.title)
    assert_status(created, 201)
    receipt = created.json()
    guide, version, personal = receipt["guide_id"], receipt["version"], receipt["id"]
    path = f"{GUIDES}/{guide}"
    pending = get(site, chair, path)
    unseen = site.client.get(path, headers=c.auth["reader"])
    c.check(f"baseline.{label}.pending", receipt["status"] == pending["status"] == "pending"
            and pending["active_version"] is None and version == 1 and pending["title"] == SAFE_TITLE
            and unseen.status_code == 404 and pending["id"] == guide)
    denied_request = None
    if label == "new":
        denied = activate(site, owner, guide, version)
        denied_request = denied.headers.get("X-Request-ID")
        c.check("baseline.approval.denied", denied.status_code == 403 and get(site, chair, path) == pending)
    approved = activate(site, chair, guide, version)
    assert_status(approved, 200)
    active = get(site, owner, path)
    c.check(f"baseline.{label}.approve", approved.json()["status"] == active["status"] == "active"
            and active["active_version"] == active["version"] == version)
    with independent_database(site) as db:
        event = db.scalars(select(PersonalEvent.id).where(PersonalEvent.asset_id == personal)).one()
    return Explored(original, document, personal, event, published_records(site, guide, version),
                    created.headers["X-Request-ID"], approved.headers["X-Request-ID"]), denied_request


def published_records(site: Site, guide: int, version: int) -> Published:
    with independent_database(site) as db:
        record = db.scalars(select(AssetVersion.id).where(
            AssetVersion.asset_id == guide, AssetVersion.version == version,
        )).one()
        event = db.scalars(select(AssetEvent.id).where(
            AssetEvent.asset_id == guide, AssetEvent.version == version, AssetEvent.action == "activate",
        )).one()
    return Published(guide, version, record, event)


def restore_legacy_titles(site: Site, old: Explored) -> None:
    # 848d032 的公开保存把本人标题写入资产、首版以及创建、提交和激活事件。
    with independent_database(site) as db:
        shared = old.published
        asset = db.get_one(Asset, shared.guide)
        version = db.get_one(AssetVersion, shared.version_entry)
        events = db.scalars(select(AssetEvent).where(AssetEvent.asset_id == shared.guide)).all()
        personal = db.get_one(ExplorationAsset, old.personal)
        assert personal.guide_id == asset.id and personal.path.get("confirmation") is None
        assert asset.status == "active" and asset.active_version == version.version == shared.version
        assert sorted(event.action for event in events) == ["activate", "create", "submit"]
        for row in (asset, version, *events):
            row.title = old.original.title
        db.commit()


def create_native(c: Contract) -> Published:
    site = c.site
    created = site.client.post(GUIDES, headers=site.admin, json={**commitment_guide(), "title": NATIVE_TITLE})
    assert_status(created, 201)
    body = created.json()
    guide, version = body["asset_id"], body["version"]
    submitted = site.client.post(f"{GUIDES}/{guide}/submit", headers=site.admin, json={"version": version})
    assert_status(submitted, 200)
    approved = activate(site, c.auth["chair"], guide, version)
    assert_status(approved, 200)
    c.check("native.approval", body["status"] == "draft" and submitted.json()["status"] == "pending"
            and approved.json()["status"] == "active")
    return published_records(site, guide, version)

@dataclass(frozen=True)
class Collection:
    name: str
    path: str
    id_key: str
    identity: int
    params: dict[str, str] = field(default_factory=dict)

    def target(self, body: JsonObject | list[JsonObject]) -> list[JsonObject]:
        items = body if isinstance(body, list) else body.get("items", [])
        return [item for item in items if item.get(self.id_key) == self.identity]


def excludes(value: object, terms: tuple[str, ...]) -> bool:
    text = dumps(value, ensure_ascii=False)
    return all(term not in text for term in terms)


def shared_contract(
    c: Contract, role: str, label: str, item: Published, expected: str, private_words: tuple[str, ...],
    private_marker: str | None = None,
) -> None:
    path = f"{GUIDES}/{item.guide}"
    version, record, event = item.version, item.version_entry, item.activation_event
    history = {"category": "business", "limit": "200"}
    searchable = (
        Collection("list", GUIDES, "id", item.guide, {"kind": "guide", "limit": "200"}),
        Collection("versions", f"{path}/versions", "id", record),
        Collection("events", f"{path}/events", "id", event),
        Collection("history-version", c.history, "id", record, {**history, "kind": "rule_guide_version"}),
        Collection("history-event", c.history, "id", event, {**history, "kind": "rule_guide_event"}),
    )
    links = {"history-version": f"{path}/version-entries/{record}", "history-event": f"{path}/events/{event}"}
    for endpoint in (*searchable, Collection("consume", f"{GUIDES}/guides", "asset_id", item.guide,
                                               {"object_type": "commitment"})):
        name = f"{label}.{role}.shared.{endpoint.name}"
        response = c.read(role, endpoint.path, endpoint.params)
        body = response.json()
        target = endpoint.target(body)
        titles = [row.get("title") for row in target]
        published_event = endpoint.name != "events" or (
            [row.get("action") for row in body.get("items", [])] == ["activate"]
        )
        c.check(f"{name}: {titles!r}", response.status_code == 200 and titles == [expected]
                and excludes(target, private_words) and published_event)
        if endpoint.name in links:
            c.check(f"{label}.{role}.link.{endpoint.name}",
                    len(target) == 1 and target[0].get("detail_url") == links[endpoint.name])
    for name, url, params in (
        ("detail", path, None),
        ("version", f"{path}/versions/{version}", None),
        ("entry", f"{path}/version-entries/{record}", None),
        ("diff", f"{path}/diff", {"before": str(version), "after": str(version)}),
        ("event", f"{path}/events/{event}", None),
    ):
        response = c.read(role, url, params)
        body = response.json()
        titles = [body.get("title")]
        extra = True
        if name == "diff":
            titles = [body.get(side, {}).get("title") for side in ("before", "after")]
        elif name == "event":
            titles.append(body.get("snapshot", {}).get("title"))
            extra = body.get("action") == "activate" and body.get("version") == version
        elif name == "detail":
            extra = body.get("status") == "active" and body.get("active_version") == version \
                and len(body.get("content", {}).get("steps", [])) == 3
        c.check(f"{label}.{role}.shared.{name}: {titles!r}", response.status_code == 200
                and all(title == expected for title in titles) and excludes(body, private_words) and extra)
    searches = [("public", expected, 1)]
    if private_marker is not None:
        searches.append(("private", private_marker, 0))
    for endpoint in searchable:
        for name, term, want in searches:
            response = c.read(role, endpoint.path, {**endpoint.params, "q": term})
            target = endpoint.target(response.json())
            c.check(f"{label}.{role}.search.{endpoint.name}.{name}: {len(target)}/{want}",
                    response.status_code == 200 and len(target) == want and excludes(target, private_words))


def personal_contract(c: Contract, role: str, label: str, sample: Explored) -> None:
    original = sample.original
    path = f"{ASSETS}/{sample.personal}"
    search = {"q": original.marker, "limit": "200"}
    for name, url, params, identity in (
        ("list", ASSETS, search, sample.personal),
        ("detail", path, None, None),
        ("history", f"{path}/history", search, sample.personal_event),
        ("history-detail", f"{path}/history/{sample.personal_event}", None, None),
        ("global", c.history, {**search, "category": "business", "kind": "exploration_asset"}, sample.personal_event),
    ):
        response = c.read(role, url, params)
        body = response.json()
        target = [body] if identity is None else [row for row in body.get("items", []) if row["id"] == identity]
        if role == "owner":
            actual = target[0] if len(target) == 1 else {}
            view = actual.get("after", {}) if name in {"history", "history-detail"} else actual
            valid = response.status_code == 200 and view.get("title") == original.title
            if name == "detail":
                valid = valid and actual.get("status") == "active" and actual.get("guide_id") == sample.published.guide
                valid = valid and actual.get("version") == sample.published.version and "confirmation" not in actual
        else:
            valid = excludes(body, (original.marker,)) and (
                response.status_code in {403, 404} or (response.status_code == 200 and not target)
            )
        c.check(f"{label}.{role}.personal.{name}: HTTP {response.status_code}", valid)

    document = f"{DOCUMENTS}/{sample.document}"
    detail = c.read(role, document)
    preview = c.read(role, f"{document}/preview", {"page": "1"})
    if role == "owner":
        document_ok = (detail.status_code == 200 and detail.json().get("filename") == f"{original.code}.md"
                       and detail.json().get("id") == sample.document)
        preview_ok = (preview.status_code == 200 and preview.headers.get("X-Page-Count") == "1"
                      and preview.content.startswith(b"\x89PNG\r\n\x1a\n")
                      and "no-store" in preview.headers.get("Cache-Control", ""))
    else:
        protected = (original.code, original.quote)
        document_ok = detail.status_code in {403, 404} and excludes(detail.text, protected)
        preview_ok = preview.status_code in {403, 404} and excludes(preview.text, protected)
    c.check(f"{label}.{role}.original.detail: HTTP {detail.status_code}", document_ok)
    c.check(f"{label}.{role}.original.preview: HTTP {preview.status_code}", preview_ok)

def rule_denials(c: Contract, sample: Explored) -> None:
    path = f"{GUIDES}/{sample.published.guide}"
    for url, params in (
        (GUIDES, {"kind": "guide"}),
        (path, None),
        (f"{GUIDES}/guides", {"object_type": "commitment"}),
        (f"{path}/events", None),
        (f"{path}/versions", None),
        (f"{path}/events/{sample.published.activation_event}", None),
        (f"{path}/versions/{sample.published.version}", None),
        (c.history, {"category": "business", "kind": "rule_guide_event", "q": sample.original.marker}),
    ):
        response = c.read("no_rules", url, params)
        denied = response.status_code in {403, 404}
        empty_history = url == c.history and response.status_code == 200 and response.json()["items"] == []
        c.check(f"baseline.no_rules.{url}: HTTP {response.status_code}",
                (denied or empty_history) and excludes(response.text, (sample.original.marker,)))


def snapshot(site: Site) -> tuple:
    models = (Asset, AssetVersion, AssetEvent, ExplorationAsset, PersonalEvent,
              Document, UserGrant, PermissionLog, AuditLog)
    with independent_database(site) as db:
        return tuple(tuple(db.execute(
            select(model.__table__).order_by(*model.__table__.primary_key),
        ).tuples()) for model in models)


def check_audits(
    c: Contract, before: tuple, samples: tuple[Explored, ...], refused: str | None,
) -> None:
    c.check("baseline.reads.state", before == snapshot(c.site))
    with independent_database(c.site) as db:
        rows = db.scalars(select(AuditLog).where(AuditLog.workspace_id == c.site.id)).all()
    request_ids = set(c.reads)
    c.check(f"baseline.reads.audit.{len(c.reads)}", None not in request_ids
            and not any(row.request_id in request_ids for row in rows))
    owner = c.site.account("财务总监")["user_id"]
    chair = c.site.account("老板")["user_id"]
    for sample in samples:
        saves = [row for row in rows if row.request_id == sample.save_request]
        approvals = [row for row in rows if row.request_id == sample.approval_request]
        guide = sample.published.guide
        c.check(f"baseline.audit.{sample.original.code}", len(saves) == 3 and {
            (row.action, row.user_id, row.resource_id) for row in saves
        } == {
            ("rule.asset.create", owner, guide), ("rule.asset.submit", owner, guide),
            ("exploration.asset.create", owner, sample.personal),
        } and [(row.action, row.user_id, row.resource_id) for row in approvals] == [
            ("rule.asset.activate", chair, guide),
        ])
    rejected = [row for row in rows if refused and row.request_id == refused]
    c.check("baseline.approval.denied.audit", len(rejected) == 1 and rejected[0].action == "rule.asset.rejected"
            and rejected[0].user_id == owner and rejected[0].resource_id is None
            and rejected[0].diff == {"before": {}, "after": {"status": 403}})


def test_spec07_legacy_ordinary_guide_titles_are_private(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-spec07-title-privacy")
        auth = {key: site.sign_in(name) for key, name in (
            ("owner", "财务总监"), ("chair", "老板"), ("sales", "销售总监"), ("no_rules", "销售专员"),
        )}
        auth["reader"] = reader_account(site)
        c = Contract(site, auth)
        verify_roles(c)
        fresh, legacy = Original(971, "五", "星港甲号"), Original(972, "六", "星港乙号")
        originals = seed_documents(site, [
            ["titles", "east", original.code, f"{original.code}:p1",
             f"合同编号：{original.code}\n{original.quote}", original.quote, True]
            for original in (fresh, legacy)
        ], plant="titles")
        documents = {record["code"]: identifier for identifier, record in originals.items()}
        new, refused = publish(c, "new", fresh, documents[fresh.code], originals)
        old, _ = publish(c, "old", legacy, documents[legacy.code], originals)
        native = create_native(c)
        restore_legacy_titles(site, old)
        before = snapshot(site)

        private_words = tuple(term for original in (fresh, legacy)
                              for term in (original.code, original.quote, original.marker, f"ZXORIGIN{original.number}"))
        for role in SHARED_ROLES:
            for label, sample in (("baseline.new", new), ("baseline.old", old)):
                shared_contract(c, role, label, sample.published, SAFE_TITLE, private_words, sample.original.marker)
                personal_contract(c, role, label, sample)
            shared_contract(c, role, "native", native, NATIVE_TITLE, private_words)

        rule_denials(c, old)
        invisible = query(site, auth["sales"], f"查 {legacy.code} 机密补充协议的违约金条款原文")
        c.reads.append(invisible.headers.get("X-Request-ID"))
        body = invisible.json()
        c.check("baseline.sales.restricted_original", invisible.status_code == 200 and body.get("status") == "restricted"
                and not body.get("evidence") and not body.get("saveable")
                and excludes(body, (legacy.quote, f"ZXORIGIN{legacy.number}", f"{legacy.code}.md")))
        check_audits(c, before, (new, old), refused)
        c.assert_contract()
