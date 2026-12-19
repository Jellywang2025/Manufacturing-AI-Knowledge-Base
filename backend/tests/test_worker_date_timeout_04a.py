from asyncio import run
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import HTTPException, Request
from psycopg.errors import LockNotAvailable, QueryCanceled
from sqlalchemy.exc import OperationalError

from app.core.policy import PermissionContext
from app.modules.knowledge import review_router
from app.modules.knowledge.models import Document
from app.modules.knowledge.recognition import OfflineOcr
from app.modules.knowledge.review_service import DateSourceNeeded
from app.modules.knowledge.review_types import BatchDecision


@pytest.mark.parametrize(
    ("received", "database_error", "expected"),
    [
        (False, QueryCanceled, OperationalError),
        (True, QueryCanceled, HTTPException),
        (False, LockNotAvailable, HTTPException),
    ],
)
def test_date_statement_timeout_requires_a_received_worker_result(
    monkeypatch: pytest.MonkeyPatch,
    received: bool,
    database_error: type[Exception],
    expected: type[Exception],
) -> None:
    @asynccontextmanager
    async def session(_request: Request):
        yield SimpleNamespace(execute=lambda *_args: None)

    async def disconnected() -> bool:
        return False

    async def read_pages(*_args):
        if not received:
            raise review_router.date_unavailable()
        return []

    def recheck(*_args):
        raise OperationalError(None, None, database_error())

    needed = DateSourceNeeded(Document(), {1}, [])
    request = cast(Request, SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(
            ocr_provider=OfflineOcr(None, None),
            worker_uses_postgres=True,
            settings=SimpleNamespace(worker_date_timeout_seconds=120),
        )),
        is_disconnected=disconnected,
    ))
    monkeypatch.setattr(review_router, "db_session", session)
    monkeypatch.setattr(review_router, "prepare_decisions", lambda *_: (cast(PermissionContext, object()), needed))
    monkeypatch.setattr(review_router, "read_queued_date_pages", read_pages)
    monkeypatch.setattr(review_router, "visual_document", recheck)

    form = BatchDecision.model_validate({"items": [{"item_id": 1, "action": "KEEP_PENDING"}]})
    with pytest.raises(expected) as error:
        run(review_router.decisions(1, form, request, None))
    if isinstance(error.value, HTTPException):
        assert error.value.status_code == 503
