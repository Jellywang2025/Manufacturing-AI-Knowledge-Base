"""历史查询的原始投影编译复用、授权边界与合同身份。"""

import os
from collections import Counter
from collections.abc import Iterator
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.engine.default import DefaultExecutionContext

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from app.infra.raw_warehouse import RawWorkspace
from app.modules.knowledge import contract_projection_service
from app.modules.ontology.mapping_schemas import Draft
from app.modules.system.models import DataScope, Role
from tests.knowledge_qa_support import qa_database
from tests.test_contract_link_transfer_contract import contract_records
from tests.test_ontology_mapping_contract import activate, land_sheet, landed_mapping
from tests.test_system_contract import (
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

CONTRACT_COLUMNS = ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount"]
CONTRACT_HISTORY = {"category": "business", "kind": "contract"}


@pytest.fixture(params=[False, pytest.param(True, marks=pytest.mark.slow)], ids=["sqlite", "postgres"])
def history_database(
    isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> Iterator[str]:
    with (qa_database() if request.param else nullcontext()) as url:
        if url is not None:
            monkeypatch.setenv("DATABASE_URL", url)
            monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
        yield os.environ.get("DATABASE_URL", isolated_env["DATABASE_URL"])


def test_quality_projection_reuses_compilation_with_new_bound_batches(
    history_database: str,
) -> None:
    engine = make_engine(DatabaseSettings(database_url=SecretStr(history_database)))
    events: list[str] = []
    stamp = datetime(2026, 11, 30, tzinfo=UTC)
    logical = "raw_reuse_layout"
    columns = ("备注列", "Quoted Field", "编号")

    @event.listens_for(engine, "before_cursor_execute")
    def observe_compilation(
        _connection: Connection, _cursor: object, _statement: str, _parameters: object,
        context: DefaultExecutionContext, _executemany: bool,
    ) -> None:
        if context.execution_options.get("observe_projection_compilation"):
            events.append(context.cache_hit.name)

    def projection(workspace: int, *batches: int) -> list[tuple[object, ...]]:
        with engine.connect() as connection:
            raw = RawWorkspace(connection, workspace)
            source = raw.quality_projection(logical, columns, batches)
            query = (
                sa.select(
                    source.c.ingest_batch_id, *(source.c[raw.quality_field(col)] for col in columns),
                )
                .order_by(source.c.ingest_batch_id)
                .execution_options(observe_projection_compilation=True)
            )
            return [tuple(row) for row in connection.execute(query)]

    try:
        with engine.begin() as connection:
            first = RawWorkspace(connection, 81)
            other = RawWorkspace(connection, 82)
            first.land(logical, ("编号", "Quoted Field"), 1, "合成", stamp, [
                (("A-1", "first"), "A-1"),
            ])
            first.land(logical, ("Quoted Field", "编号"), 2, "合成", stamp, [
                (("second", "A-2"), "A-2"),
            ])
            first.land(logical, ("备注列", "编号", "Quoted Field"), 3, "合成", stamp, [
                (("新增", "A-3", "third"), "A-3"),
            ])
            other.land(logical, ("编号", "Quoted Field"), 1, "合成", stamp, [
                (("B-1", "other"), "B-1"),
            ])

        assert projection(81, 1) == [(1, None, "first", "A-1")]
        assert projection(81, 2) == [(2, None, "second", "A-2")]
        assert projection(82, 1) == [(1, None, "other", "B-1")]
        assert projection(81, 3) == [(3, "新增", "third", "A-3")]
        assert projection(81, 1, 3) == [
            (1, None, "first", "A-1"),
            (3, "新增", "third", "A-3"),
        ]
        assert projection(81, 2) == [(2, None, "second", "A-2")]
        assert projection(82, 2) == []
        assert events[:4] == ["CACHE_MISS", "CACHE_HIT", "CACHE_MISS", "CACHE_MISS"]
        assert events[5] == "CACHE_HIT"
    finally:
        engine.dispose()


def test_history_page_reuses_each_historical_draft_and_keeps_single_contract_ids(
    history_database: str,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with open_client() as client:
        root = admin_token(client, isolated_env)
        workspace = create_workspace(client, root, "history-id-reuse", "合同身份复用合成厂")["id"]
        auth = headers(root, workspace)
        mapping = landed_mapping(client, auth, merged=False)
        batch = land_sheet(
            client, auth, "contracts", [*CONTRACT_COLUMNS, "other_signed_date"],
            [
                ("CACHE-A", "C-01", "direct", "2026-05-02", 200, "2026-05-03"),
                ("CACHE-A", "C-01", "direct", "2026-05-03", 200, "2026-05-02"),
                ("CACHE-B", "C-01", "direct", "2026-05-06", 600, "2026-05-06"),
                ("CACHE-B", "C-01", "direct", "2026-05-06", 600, "2026-05-06"),
            ],
        )
        original = activate(client, auth, mapping)
        old_a_ids = {row["id"] for row in contract_records(client, auth, "CACHE-A")}
        changed = deepcopy(mapping)
        contract_binding = next(
            binding for binding in changed["bindings"] if binding["object"] == "contracts"
        )
        contract_binding["fields"]["signed_date"] = "other_signed_date"
        changed_version = activate(client, auth, changed)
        # 同一变更映射再次生效，旧版本的解析只可在当前历史查询中复用。
        active = activate(client, auth, changed)
        assert len({original["id"], changed_version["id"], active["id"]}) == 3
        per_number = {
            number: contract_records(client, auth, number) for number in ("CACHE-A", "CACHE-B")
        }
        assert all(len({row["id"] for row in rows}) == 2 for rows in per_number.values())
        assert old_a_ids.isdisjoint(row["id"] for row in per_number["CACHE-A"])
        assert all(row["source_batch_id"] == batch for rows in per_number.values() for row in rows)

        counts: Counter[str] = Counter()
        actual_validate = Draft.model_validate
        actual_projections = contract_projection_service.contract_projections
        actual_classifications = contract_projection_service.classifications

        def count_draft(value: object, **options):
            if value == original["draft"]:
                counts["original"] += 1
            elif value == changed_version["draft"]:
                counts["changed"] += 1
            return actual_validate(value, **options)

        def count_projections(draft: Draft):
            counts["layouts"] += 1
            return actual_projections(draft)

        def count_classifications(paths, overrides):
            counts["classifications"] += 1
            return actual_classifications(paths, overrides)

        monkeypatch.setattr(Draft, "model_validate", staticmethod(count_draft))
        monkeypatch.setattr(contract_projection_service, "contract_projections", count_projections)
        monkeypatch.setattr(contract_projection_service, "classifications", count_classifications)
        pages = []
        for _ in range(2):
            counts.clear()
            response = client.get(
                f"{API}/workspaces/{workspace}/history", headers=auth,
                params={**CONTRACT_HISTORY, "q": "CACHE-"},
            )
            assert_status(response, 200)
            data = response.json()
            assert data["total"] == 4
            assert {
                number: {row["id"] for row in data["items"] if row["title"] == number}
                for number in per_number
            } == {number: {row["id"] for row in items} for number, items in per_number.items()}
            # changed 同时对应当前映射和它之前的一期，两者各解析一次。
            assert counts["original"] == 1
            assert counts["changed"] == 2
            # 每次请求为三期各准备一次布局与分类，与页内合同编号数量无关。
            assert (counts["layouts"], counts["classifications"]) == (3, 3)
            pages.append(data)
        assert pages[0] == pages[1]


def test_warm_history_projection_preserves_empty_total_and_live_workspace_access(
    history_database: str, open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        root = admin_token(client, isolated_env)
        workspace = create_workspace(client, root, "history-access-reuse", "历史授权合成厂")["id"]
        overseas = create_workspace(client, root, "history-other-reuse", "历史隔离合成厂")["id"]
        for current, number in [(workspace, "REUSE-LOCAL"), (overseas, "REUSE-OTHER")]:
            admin = headers(root, current)
            mapping = landed_mapping(client, admin, merged=False)
            land_sheet(client, admin, "contracts", CONTRACT_COLUMNS, [
                (number, "C-01", "direct", "2026-05-02", 200),
            ])
            activate(client, admin, mapping)
        scoped = headers(root, workspace)
        team = create_department(client, scoped, "历史只读组")
        role = create_role(client, scoped, role_payload("ALL", permissions=["ontology:mapping:read"]))
        create_employee(client, scoped, employee_payload("reuse-reader", team["id"], role["id"]))
        token = login(client, "reuse-reader", EMPLOYEE_PASSWORD)["access_token"]
        employee = headers(token, workspace)
        params = {**CONTRACT_HISTORY, "q": "REUSE-", "limit": 1}
        path = f"{API}/workspaces/{workspace}/history"
        first = client.get(path, headers=employee, params=params)
        assert_status(first, 200)
        assert first.json()["total"] == 1
        assert [row["title"] for row in first.json()["items"]] == ["REUSE-LOCAL"]
        empty = client.get(path, headers=employee, params={**params, "offset": 1})
        assert_status(empty, 200)
        assert empty.json() == {"items": [], "total": 1, "limit": 1, "offset": 1}
        other = client.get(
            f"{API}/workspaces/{overseas}/history", headers=headers(root, overseas), params=params,
        )
        assert_status(other, 200)
        assert [row["title"] for row in other.json()["items"]] == ["REUSE-OTHER"]
        forbidden = client.get(
            f"{API}/workspaces/{overseas}/history", headers=headers(token, overseas), params=params,
        )
        assert_status(forbidden, 403, 404)
        app = client.app
        assert isinstance(app, FastAPI)
        with app.state.session_factory.begin() as db:
            db.execute(sa.update(Role).where(Role.id == role["id"]).values(data_scope=DataScope.SELF_ONLY))
        scoped_result = client.get(path, headers=employee, params=params)
        assert_status(scoped_result, 200)
        assert scoped_result.json() == {"items": [], "total": 0, "limit": 1, "offset": 0}
