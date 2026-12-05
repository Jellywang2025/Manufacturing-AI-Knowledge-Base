from collections.abc import Iterator
from contextlib import contextmanager
from json import loads
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import text
from starlette.requests import Request
from test_analytics_playbook_contract import COLLECTION, PlaybookCase
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414

from app.core.policy import get_permission_context
from app.infra.model_gateway import ModelConfig, ModelUnavailable
from app.modules.analytics.playbook_evidence import ModelContractBasis
from app.modules.analytics.playbook_service import AnalysisResult, analyze_otc, calculate_otc_facts


def test_controlled_analysis_checks_the_actual_model_body_without_holding_the_read_transaction(
    playbook_case: PlaybookCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = playbook_case
    state = cast(FastAPI, case.client.app).state
    auth = case.chair.auth["Authorization"].removeprefix("Bearer ")
    request = Request({
        "type": "http", "app": case.client.app,
        "headers": [(b"x-workspace-id", str(case.chair.workspace).encode())],
        "query_string": b"",
    })
    events: list[str] = []
    used: list[ModelContractBasis] = []
    failure = ModelUnavailable()
    deny = False
    handle = httpx.HTTPTransport.handle_request

    def transport(transport: httpx.HTTPTransport, outbound: httpx.Request) -> httpx.Response:
        events.append("transport")
        assert not used
        chunks: list[bytes] = []
        assert isinstance(outbound.stream, httpx.SyncByteStream)
        for block in outbound.stream:
            assert events[-1] == "authorized"
            chunks.append(block)
        assert events[-1] == "released"
        data = b"".join(chunks)
        payload = loads(loads(loads(data)["messages"][1]["content"])["资料"])
        assert payload["合同依据"] == [reference.model_fields() for reference in used]
        assert "document_id" not in data.decode() and "contract_record_id" not in data.decode()
        events.append("response")
        replay = httpx.Request(outbound.method, outbound.url, headers=outbound.headers, content=data)
        return handle(transport, replay)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", transport)
    with state.session_factory() as db:
        context = get_permission_context(
            request, db, HTTPAuthorizationCredentials(scheme="Bearer", credentials=auth)
        )

        @contextmanager
        def approve(
            result: AnalysisResult, basis: tuple[ModelContractBasis, ...], config: ModelConfig
        ) -> Iterator[None]:
            assert events[-1] == "transport"
            assert not db.in_transaction()
            with state.session_factory() as verification:
                assert verification.scalar(text("SELECT 1")) == 1
                assert result.metrics["overdue_receivables"] == 450
                assert {item.document_id for item in basis} >= {case.documents["private"].id}
                assert all(item.contract_record_id and item.page_no and item.bbox for item in basis)
                assert config == state.model_gateway.default
                if deny:
                    raise failure
                used.extend(basis)
                events.append("authorized")
                try:
                    yield
                finally:
                    events.append("released")

        def run() -> AnalysisResult:
            return analyze_otc(
                context, COLLECTION, case.today, db=db, manager=state.duckdb_manager,
                storage=state.storage_provider, gateway=state.model_gateway,
                cipher=state.credential_cipher, authorize_model_body=approve,
            )

        calculate_otc_facts(
            context, COLLECTION, case.today, db=db, manager=state.duckdb_manager,
            storage=state.storage_provider,
        )
        assert events == []
        assert run().metrics["overdue_receivables"] == 450
        assert events == ["transport", "authorized", "released", "response"]
        events.clear()
        used.clear()
        deny = True
        traffic_before = len(case.traffic.prompts)
        with pytest.raises(ModelUnavailable) as denied:
            run()
        assert denied.value is failure and events == ["transport"]
        assert len(case.traffic.prompts) == traffic_before
        events.clear()
        monkeypatch.setattr(state.model_gateway, "available", lambda _config: False)
        assert run().metrics["overdue_receivables"] == 450
        assert events == []
