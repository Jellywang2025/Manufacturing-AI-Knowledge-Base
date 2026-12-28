from collections.abc import Iterator, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from knowledge_qa_support import qa_database
from sqlalchemy import delete
from test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    role_payload,
)

from app.modules.ingestion.quality_models import DataGap, DataGapSupplement
from app.modules.mcp_server.models import FdeToken, GovernanceDraft
from app.modules.system.audit import audit
from app.modules.system.models import AuditLog
from tests.test_ontology_mapping_contract import activate, land_sheet, landed_mapping


@dataclass(frozen=True)
class HistoryCase:
    client: TestClient
    workspace: int
    another_workspace: int
    auth: dict[str, str] = field(repr=False)
    fde: dict[str, str] = field(repr=False)
    first: int
    second: int
    batches: list[int]
    completed: int
    failed: int
    processing: int
    legacy: int

    def request(self, params: Mapping[str, int | str], *, as_fde: bool = False):
        response = self.client.get(f"{API}/workspaces/{self.workspace}/history",
                                   headers=self.fde if as_fde else self.auth, params=params)
        assert_status(response, 200)
        return response.json()


@pytest.fixture(params=[False, pytest.param(True, marks=pytest.mark.slow)], ids=["sqlite", "postgres"])
def history_case(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[HistoryCase]:
    postgres: bool = request.param
    with (qa_database() if postgres else nullcontext()) as url:
        if url:
            monkeypatch.setenv("DATABASE_URL", url)
            monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
        with open_client() as client:
            root = admin_token(client, isolated_env)
            workspace = create_workspace(client, root, "actor-history", "历史操作人合成厂")
            other = create_workspace(client, root, "actor-other", "历史操作人隔离厂")
            fde = headers(root, workspace["id"])
            team = create_department(client, fde, "数据治理")
            role = create_role(client, fde, role_payload("ALL", permissions=[
                "ontology:mapping:read", "ingestion:gap:read",
            ]))
            first = create_employee(
                client, fde, employee_payload("actor-one", team["id"], role["id"]),
            )["id"]
            second = create_employee(
                client, fde, employee_payload("actor-two", team["id"], role["id"]),
            )["id"]
            employee = login(client, "actor-one", EMPLOYEE_PASSWORD)["access_token"]
            auth = headers(employee, workspace["id"])

            mapping = landed_mapping(client, fde, merged=False)
            columns = [
                "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
            ]
            batches = [
                int(land_sheet(client, fde, "contracts", columns, [
                    ("ACTOR-SAME", "C-01", "direct", "2026-11-30", amount),
                ]))
                for amount in (101, 102, 103)
            ]
            activate(client, fde, mapping)
            app = client.app
            assert isinstance(app, FastAPI)
            with app.state.session_factory() as db:
                db.execute(delete(AuditLog).where(
                    AuditLog.workspace_id == workspace["id"],
                    AuditLog.action == "ingestion.batch.completed",
                    AuditLog.resource_id.in_(batches),
                ))
                for batch, actor in zip(batches[:2], [first, second], strict=True):
                    audit(db, actor, workspace["id"], "ingestion.batch.completed", batch)
                audit(db, second, other["id"], "ingestion.batch.completed", batches[0])
                gap = DataGap(
                    workspace_id=workspace["id"], title="补录操作人", gap_type="custom",
                    affected_scope="合成", degradation_strategy="人工核查", owner_name="负责人",
                )
                unrelated = DataGap(
                    workspace_id=workspace["id"], title="另一个缺口", gap_type="custom",
                    affected_scope="合成", degradation_strategy="人工核查", owner_name="负责人",
                )
                db.add_all((gap, unrelated))
                db.flush()
                supplements = [
                    DataGapSupplement(
                        workspace_id=workspace["id"], gap_id=gap.id,
                        filename="补录操作人.xlsx", status=status,
                    )
                    for status in ("completed", "failed", "processing", "completed")
                ]
                db.add_all(supplements)
                db.flush()
                completed, failed, processing, legacy = (record.id for record in supplements)
                for actor, event, record in [
                    (first, "ingestion.gap.supplement", completed),
                    (first, "ingestion.gap.supplement", completed),
                    (second, "ingestion.gap.supplement_failed", failed),
                    (second, "ingestion.gap.supplement", processing),
                ]:
                    audit(db, actor, workspace["id"], event, gap.id, after={"record_id": record})
                audit(db, second, other["id"], "ingestion.gap.supplement", gap.id,
                      after={"record_id": completed})
                audit(db, second, workspace["id"], "ingestion.gap.supplement", unrelated.id,
                      after={"record_id": legacy})
                audit(db, second, workspace["id"], "ingestion.gap.supplement", gap.id,
                      after={"record_id": f"{legacy}-bad"})
                audit(db, second, workspace["id"], "ingestion.gap.supplement", gap.id,
                      after={"record_id": True})
                fde_token = FdeToken(
                    workspace_id=workspace["id"], user_id=first, auth_version=1,
                    name="合成治理令牌", token_hash="test-history-actor", token_mask="synthetic",
                    expires_at=datetime.now(UTC) + timedelta(days=1),
                )
                db.add(fde_token)
                db.flush()
                db.add_all([
                    GovernanceDraft(
                        workspace_id=workspace["id"], token_id=fde_token.id, kind="mapping",
                        arguments={}, status=status, decided_by=actor,
                    )
                    for status, actor in [("PENDING", None), ("CONFIRMED", first), ("REJECTED", second)]
                ])
                db.commit()

            yield HistoryCase(
                client, workspace["id"], other["id"], auth, fde, first, second,
                batches, completed, failed, processing, legacy,
            )


CONTRACT = {"category": "business", "kind": "contract", "q": "ACTOR-SAME"}
SUPPLEMENT = {"category": "supplements", "kind": "data_gap_supplement"}


def test_contract_history_projects_source_batch_actor_and_exact_total(history_case: HistoryCase) -> None:
    case = history_case
    assert_status(case.client.get(f"{API}/system/audit-logs", headers=case.auth), 403)
    history = case.request(CONTRACT)
    assert history["total"] == 3
    assert {
        row["parent_id"]: row["actor_id"] for row in history["items"]
    } == dict(zip(case.batches, [case.first, case.second, None], strict=True))
    for row in history["items"]:
        detail = case.client.get(row["detail_url"], headers=case.auth)
        assert_status(detail, 200)
        assert [item["id"] for item in detail.json()] == [row["id"]]
    params = {**CONTRACT, "actor_id": case.first, "limit": 1}
    found = case.request(params)
    assert found["total"] == 1
    assert [row["parent_id"] for row in found["items"]] == [case.batches[0]]
    assert case.request({**params, "offset": 1}) == {"items": [], "total": 1, "limit": 1, "offset": 1}


def test_supplement_history_disambiguates_success_failure_and_unknown(history_case: HistoryCase) -> None:
    case = history_case
    history = case.request(SUPPLEMENT)
    assert history["total"] == 4
    assert {
        row["id"]: row["actor_id"] for row in history["items"]
    } == {case.completed: case.first, case.failed: case.second, case.processing: None, case.legacy: None}
    params = {**SUPPLEMENT, "actor_id": case.second, "limit": 1}
    found = case.request(params)
    assert found["total"] == 1
    assert [row["id"] for row in found["items"]] == [case.failed]
    assert case.request({**params, "offset": 1}) == {"items": [], "total": 1, "limit": 1, "offset": 1}


def test_history_rechecks_workspace_and_counts_matching_kinds_together(history_case: HistoryCase) -> None:
    case = history_case
    identifiers = set()
    for offset in (0, 1):
        mixed = case.request({"actor_id": case.first, "limit": 1, "offset": offset})
        assert mixed["total"] == 2
        identifiers.update(row["kind"] for row in mixed["items"])
    assert identifiers == {"data_gap_supplement", "contract"}
    forbidden = case.client.get(f"{API}/workspaces/{case.another_workspace}/history", headers=case.auth)
    assert_status(forbidden, 403)


def test_draft_history_filters_on_approver_only(history_case: HistoryCase) -> None:
    case = history_case
    drafts = {"category": "governance_drafts"}
    history = case.request(drafts, as_fde=True)
    assert history["total"] == 3
    assert {row["status"]: row["actor_id"] for row in history["items"]} == {
        "PENDING": None, "CONFIRMED": case.first, "REJECTED": case.second,
    }
    approved = case.request({**drafts, "actor_id": case.first}, as_fde=True)
    assert approved["total"] == 1
    assert [row["status"] for row in approved["items"]] == ["CONFIRMED"]
    assert case.request(drafts)["total"] == 0


def test_draft_history_searches_display_title_and_kind_before_paging(history_case: HistoryCase) -> None:
    case = history_case
    drafts = {"category": "governance_drafts", "kind": "governance_draft", "limit": 1}
    expected = []
    for offset in range(3):
        code = case.request({**drafts, "q": "MaPpInG", "offset": offset}, as_fde=True)
        assert code["total"] == 3
        expected.append(code["items"][0]["id"])
    for offset, identifier in enumerate(expected):
        title = case.request({**drafts, "q": "对象与表映射", "offset": offset}, as_fde=True)
        assert title["total"] == 3
        assert [row["id"] for row in title["items"]] == [identifier]
    assert case.request({**drafts, "q": "生效对象与表映射", "offset": 3}, as_fde=True) == {
        "items": [], "total": 3, "limit": 1, "offset": 3,
    }
    for keyword in ("对象%映射", "对象_表映射"):
        assert case.request({**drafts, "q": keyword}, as_fde=True)["total"] == 0
    assert case.request({**drafts, "q": "对象与表映射"})["total"] == 0
    other = case.client.get(
        f"{API}/workspaces/{case.another_workspace}/history",
        headers={**case.fde, "X-Workspace-Id": str(case.another_workspace)},
        params={**drafts, "q": "对象与表映射"},
    )
    assert_status(other, 200)
    assert other.json()["total"] == 0
