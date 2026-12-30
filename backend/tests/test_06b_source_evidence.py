"""回款只监听已成为正式依据的识别事实。"""

from typing import cast

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from test_analytics_playbook_contract import PlaybookCase
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414

from app.modules.harness.models import Outbox, Publication
from app.modules.knowledge.review_models import ReviewFact


@pytest.mark.case_account_logins("chair")
def test_formal_fact_withdrawal_advances_only_receivable_epoch(playbook_case: PlaybookCase) -> None:
    case = playbook_case
    sessions = cast(FastAPI, case.client.app).state.session_factory
    workspace = case.chair.workspace
    with sessions.begin() as db:
        publication = db.get_one(Publication, workspace)
        before = publication.cash_epoch, publication.delivery_epoch
        fact = db.scalar(select(ReviewFact).where(
            ReviewFact.document_id == case.documents["public"].id,
            ReviewFact.active.is_(True), ReviewFact.current_evidence_id.is_not(None),
        ))
        assert fact is not None
        fact.active = False
    with sessions() as db:
        publication = db.get_one(Publication, workspace)
        assert (publication.cash_epoch, publication.delivery_epoch) == (before[0] + 1, before[1])
        latest = db.scalars(select(Outbox).where(
            Outbox.workspace_id == workspace, Outbox.event_type == "source.changed",
        ).order_by(Outbox.id.desc())).first()
        assert latest is not None and latest.payload == {"risk": "receivable", "keys": None}
