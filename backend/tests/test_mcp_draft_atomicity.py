"""通过正式 MCP 提案和 Web 确认验证业务与草案的提交边界。"""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import cast

import pytest
from fastapi import FastAPI
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_mcp_fde_contract import (
    API,
    DRAFT_SCENARIOS,
    DRAFTS,
    MAPPINGS,
    RULINGS,
    audit,
    draft_operation_parameters,
    read,
)
from test_mcp_fde_lifecycle import case, local_model, submit_proposal  # noqa: F401

from app.modules.knowledge import service as knowledge
from app.modules.knowledge.models import Document, Space
from app.modules.mcp_server import publication_service
from app.modules.mcp_server.models import GovernanceDraft, Publication
from app.modules.ontology import mapping_service, ruling_service
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.ruling_models import RulingCard
from app.modules.system.models import AuditLog, User
from tests.raw_warehouse_support import backend_pid, wait_for_blocked_session
from tests.test_analytics_overview_contract import account
from tests.test_knowledge_upload_atomicity import short_upload_session
from tests.test_mcp_enterprise_contract import (
    PUBLICATION,
    Case,
    confirm_ruling,
    land_warehouse,
    readiness,
    register_gap,
    warning_revision,
)
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import (
    AUDIT_LOGS,
    JsonObject,
    assert_status,
    create_role,
    role_payload,
)

pytestmark = pytest.mark.usefixtures("warehouse_database")


class SimulatedCommitFailure(RuntimeError):
    pass


@pytest.mark.parametrize("operation", ["mapping", "ruling"])
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"),
    reason="需要独立 PostgreSQL 事务验证在途撤权",
)
def test_web_versions_cannot_be_published_by_a_session_revoked_after_calculation(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    scenario_case: Case = request.getfixturevalue("case")
    scenario = DRAFT_SCENARIOS[operation](scenario_case)
    state = scenario_case.client.app.state  # type: ignore[union-attr]
    admin = read(scenario_case.client, scenario_case.admin, f"{API}/auth/me")["user_id"]
    if operation == "mapping":
        module, hook, path, model = (
            mapping_service, "validate_mapping", f"{MAPPINGS}/versions", MappingVersion,
        )
    else:
        module, hook, path, model = ruling_service, "calculate_delivery", RULINGS, RulingCard
    calculate = getattr(module, hook)

    def existing() -> tuple[list[int], list[int]]:
        with state.session_factory() as db:
            records = db.scalars(
                select(model.id).where(model.workspace_id == scenario_case.workspace)
                .order_by(model.id)
            ).all()
            audits = db.scalars(
                select(AuditLog.id)
                .where(
                    AuditLog.workspace_id == scenario_case.workspace,
                    AuditLog.action == scenario.business_action,
                )
                .order_by(AuditLog.id)
            ).all()
            return list(records), list(audits)

    def calculate_then_revoke(*args, **kwargs):
        checked = calculate(*args, **kwargs)
        with state.session_factory.begin() as db:
            actor = db.get(User, admin, with_for_update=True)
            assert actor is not None
            actor.auth_version += 1
        return checked

    original = existing()
    monkeypatch.setattr(module, hook, calculate_then_revoke)
    payload = scenario.arguments["mapping" if operation == "mapping" else "card"]
    assert_status(scenario_case.client.post(path, headers=scenario_case.admin, json=payload), 401)
    assert existing() == original


@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独立 PostgreSQL 撤权事务",
)
def test_web_acl_staged_by_a_revoked_session_rolls_back(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario_case: Case = request.getfixturevalue("case")
    scenario = DRAFT_SCENARIOS["acl"](scenario_case)
    state = scenario_case.client.app.state  # type: ignore[union-attr]
    admin = read(scenario_case.client, scenario_case.admin, f"{API}/auth/me")["user_id"]
    before, _, _ = cast(tuple[JsonObject, int, int], scenario.current())
    document_id = scenario.arguments["document_id"]
    update_acl = knowledge.update_acl

    def revoke_then_update(*args, **kwargs):
        with state.session_factory.begin() as db:
            actor = db.get(User, admin, with_for_update=True)
            assert actor is not None
            actor.auth_version += 1
        update_acl(*args, **kwargs)

    monkeypatch.setattr(knowledge, "update_acl", revoke_then_update)
    response = scenario_case.client.put(
        f"{API}/knowledge/documents/{document_id}/acl",
        headers=scenario_case.admin,
        json={"scope_type": "COMPANY", "user_grants": [], "allow_download": False},
    )
    assert_status(response, 401)
    with state.session_factory() as db:
        document = db.get(Document, document_id)
        assert document is not None
        assert knowledge.read_acl(db, document).model_dump(mode="json") == before
        assert db.scalars(
            select(AuditLog).where(
                AuditLog.action == "knowledge.document.acl", AuditLog.resource_id == document_id,
            )
        ).all() == []


@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要 PostgreSQL 资料空间行锁",
)
@pytest.mark.parametrize("entry", ["web", "draft"])
def test_acl_validates_web_session_after_waiting_for_space_lock(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    scenario_case: Case = request.getfixturevalue("case")
    client, admin = scenario_case.client, scenario_case.admin
    scenario = DRAFT_SCENARIOS["acl"](scenario_case)
    original = scenario.current()
    document_id = scenario.arguments["document_id"]
    draft_path = None
    if entry == "draft":
        draft = submit_proposal(scenario_case, "acl", scenario.arguments)
        draft_path = f"{DRAFTS}/{draft['id']}"
        invoke, path, body = client.post, f"{draft_path}/confirm", None
    else:
        invoke, path, body = client.put, f"{API}/knowledge/documents/{document_id}/acl", (
            scenario.arguments["acl"]
        )
    before_audit = {row["id"] for row in audit(scenario_case)}
    factory = client.app.state.session_factory  # type: ignore[union-attr]
    short, expire = short_upload_session(client.app, admin, monkeypatch)  # type: ignore[arg-type]
    with ThreadPoolExecutor(max_workers=1) as pool, factory() as blocker:
        document = blocker.get(Document, document_id)
        assert document is not None
        assert blocker.get(Space, document.space_id, with_for_update=True) is not None
        pending = pool.submit(invoke, path, headers=short, json=body)
        wait_for_blocked_session(factory, backend_pid(blocker))
        expire()
        blocker.commit()
        response = pending.result(timeout=10)

    assert_status(response, 401)
    assert scenario.current() == original
    if draft_path is not None:
        assert read(client, admin, draft_path)["status"] == "PENDING"
    assert not any(
        row["id"] not in before_audit
        and row["action"] in {"knowledge.document.acl", "mcp.fde.draft.confirm"}
        for row in audit(scenario_case)
    )
    assert_status(invoke(path, headers=admin, json=body), 200 if entry == "draft" else 204)
    assert scenario.current() != original


@pytest.mark.parametrize("entry", ["web", "draft"])
@pytest.mark.parametrize("change", ["enable", "confirm_warnings", "disable"])
@pytest.mark.case_account_logins("ALL")
def test_publication_rechecks_web_session_before_writing(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, entry: str, change: str,
) -> None:
    scenario: Case = request.getfixturevalue("case")
    client, admin = scenario.client, scenario.admin
    yellow = change == "confirm_warnings"
    confirm_ruling(scenario, land_warehouse(scenario, local_gap=yellow))
    if yellow:
        register_gap(scenario)
    if change == "disable":
        assert_status(client.put(PUBLICATION, headers=admin, json={"published": True}), 204)
    original = readiness(scenario)
    enabled = change != "disable"
    proposal = None
    body: JsonObject = {"published": enabled}
    if entry == "draft":
        proposal = submit_proposal(scenario, "publication", body)
        path = f"{DRAFTS}/{proposal['id']}/confirm"
        invoke = client.post
        body = {}
    else:
        path = PUBLICATION
        invoke = client.put
    if yellow:
        body["warning_revision"] = warning_revision(original)
        if entry == "web":
            body["confirm_warnings"] = True
    before_audit = {row["id"] for row in audit(scenario)}
    short, expire = short_upload_session(client.app, admin, monkeypatch)  # type: ignore[arg-type]
    original_evaluation = publication_service.evaluated_source
    original_get = Session.get

    @contextmanager
    def expire_after_evaluation(*args, **kwargs):
        with original_evaluation(*args, **kwargs) as evaluated:
            yield evaluated
        expire()

    def expire_after_read(db, entity, *args, **kwargs):
        result = original_get(db, entity, *args, **kwargs)
        if entity is Publication and kwargs.get("populate_existing"):
            expire()
        return result

    with monkeypatch.context() as timed:
        if enabled:
            timed.setattr(publication_service, "evaluated_source", expire_after_evaluation)
        else:
            timed.setattr(Session, "get", expire_after_read)
        denied = invoke(path, headers=short, json=body)
    assert_status(denied, 401)
    after = readiness(scenario)
    assert (after["enabled"], after["published"]) == (original["enabled"], original["published"])
    if proposal is not None:
        assert read(client, admin, f"{DRAFTS}/{proposal['id']}")["status"] == "PENDING"
    assert not any(
        row["id"] not in before_audit
        and row["action"] in {
            "mcp.publication.enable", "mcp.publication.disable", "mcp.fde.draft.confirm",
        }
        for row in audit(scenario)
    )
    assert_status(invoke(path, headers=admin, json=body), 200 if entry == "draft" else 204)
    assert readiness(scenario)["published"] is enabled


@pytest.mark.case_account_logins()
def test_publication_disable_audits_success_without_fabricating_changes(
    request: pytest.FixtureRequest,
) -> None:
    scenario: Case = request.getfixturevalue("case")
    client, admin = scenario.client, scenario.admin
    body = {"published": False}

    def closes() -> list[JsonObject]:
        return [row for row in audit(scenario) if row["action"] == "mcp.publication.disable"]

    original = len(closes())
    assert_status(client.put(PUBLICATION, headers=admin, json=body), 204)
    after_web = len(closes())
    proposal = submit_proposal(scenario, "publication", body)
    path = f"{DRAFTS}/{proposal['id']}/confirm"
    for _ in range(2):
        assert_status(client.post(path, headers=admin, json={}), 200)
    records = closes()
    assert (after_web, len(records)) == (original + 1, original + 2)
    assert all(row["diff"] is None for row in records[:2])


@pytest.mark.parametrize("operation", draft_operation_parameters())
def test_review_stages_business_and_audit_before_a_single_commit(
    request: pytest.FixtureRequest, operation: str
) -> None:
    scenario_case: Case = request.getfixturevalue("case")
    scenario = DRAFT_SCENARIOS[operation](scenario_case)
    original = scenario.current()
    proposal = submit_proposal(scenario_case, operation, scenario.arguments)
    draft_id = proposal["id"]
    path = f"{DRAFTS}/{draft_id}"
    before_audit = {row["id"] for row in audit(scenario_case)}
    commits = 0
    fail_commit = True

    def observe(db: Session) -> None:
        nonlocal commits
        if not any(
            isinstance(row, GovernanceDraft) and row.id == draft_id and row.status == "CONFIRMED"
            for row in db.identity_map.values()
        ):
            return
        if fail_commit:
            raise SimulatedCommitFailure
        commits += 1

    event.listen(Session, "before_commit", observe)
    try:
        with pytest.raises(SimulatedCommitFailure):
            scenario_case.client.post(f"{path}/confirm", headers=scenario_case.admin)
        assert read(scenario_case.client, scenario_case.admin, path)["status"] == "PENDING"
        assert scenario.current() == original
        assert not any(
            row["id"] not in before_audit
            and row["action"] in {scenario.business_action, "mcp.fde.draft.confirm"}
            for row in audit(scenario_case)
        )

        fail_commit = False
        assert_status(
            scenario_case.client.post(f"{path}/confirm", headers=scenario_case.admin), 200
        )
        assert commits == 1
        assert read(scenario_case.client, scenario_case.admin, path)["status"] == "CONFIRMED"
        scenario.check_effect()
        assert isinstance(scenario_case.client.app, FastAPI)
        with scenario_case.client.app.state.session_factory() as db:
            decisions = db.scalars(
                select(AuditLog).where(
                    AuditLog.action == "mcp.fde.draft.confirm",
                    AuditLog.workspace_id == scenario_case.workspace,
                    AuditLog.resource_id == draft_id,
                )
            ).all()
            (decision,) = decisions
            assert decision.fde_mcp_token_id is not None
            assert decision.diff is not None
            assert decision.diff["before"]["status"] == "PENDING"
            assert decision.diff["after"]["status"] == "CONFIRMED"
            assert set(decision.diff["before"]) == {"status", "kind", "draft_id"}
            assert set(decision.diff["after"]) == {
                "status",
                "kind",
                "draft_id",
                "decided_by",
                "decided_at",
            }
            (business,) = db.scalars(
                select(AuditLog).where(
                    AuditLog.workspace_id == scenario_case.workspace,
                    AuditLog.action == scenario.business_action,
                    AuditLog.id.not_in(before_audit),
                )
            ).all()
            assert business.diff is not None and business.diff["after"]
            if operation == "acl":
                previous = business.diff["before"]
                updated = business.diff["after"]
                keys = {"scope_type", "user_grants", "department_grants", "allow_download"}
                acl, _, _ = cast(tuple[JsonObject, int, int], original)
                assert set(previous) == set(updated) == keys
                assert {key: acl[key] for key in keys} == previous
                assert updated["scope_type"] == "USER"
                assert updated["user_grants"] == scenario.arguments["acl"]["user_grants"]
                assert updated["department_grants"] == []
                assert updated["allow_download"] is False
        if operation == "publication":
            role = create_role(
                scenario_case.client,
                scenario_case.admin,
                role_payload("ALL", permissions=["system:audit:read"]) | {"code": "compliance-auditor"},
            )["id"]
            reader = account(
                scenario_case.client,
                scenario_case.admin,
                "compliance_reader",
                scenario_case.sales,
                [role],
            )
            public_audit = scenario_case.client.get(AUDIT_LOGS, headers=reader.auth)
            assert_status(public_audit, 200)
            actions = {row["action"] for row in public_audit.json()}
            assert "mcp.publication.enable" in actions
            assert not any(action.startswith(("mcp.fde.", "fde.")) for action in actions)
    finally:
        event.remove(Session, "before_commit", observe)


@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
def test_acl_audit_write_failure_rolls_back_the_grant_and_pending_draft(
    request: pytest.FixtureRequest,
) -> None:
    scenario_case: Case = request.getfixturevalue("case")
    scenario = DRAFT_SCENARIOS["acl"](scenario_case)
    before = scenario.current()
    draft = submit_proposal(scenario_case, "acl", scenario.arguments)
    path = f"{DRAFTS}/{draft['id']}"
    before_audit = {row["id"] for row in audit(scenario_case)}

    def fail_audit(db: Session, *_: object) -> None:
        if any(
            isinstance(row, AuditLog) and row.action == "knowledge.document.acl" for row in db.new
        ):
            raise SimulatedCommitFailure

    event.listen(Session, "before_flush", fail_audit)
    try:
        with pytest.raises(SimulatedCommitFailure):
            scenario_case.client.post(f"{path}/confirm", headers=scenario_case.admin)
    finally:
        event.remove(Session, "before_flush", fail_audit)
    assert read(scenario_case.client, scenario_case.admin, path)["status"] == "PENDING"
    assert scenario.current() == before
    assert not any(
        row["id"] not in before_audit
        and row["action"] in {"knowledge.document.acl", "mcp.fde.draft.confirm"}
        for row in audit(scenario_case)
    )
