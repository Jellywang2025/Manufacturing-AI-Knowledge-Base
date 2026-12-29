from contextlib import nullcontext
from typing import cast
from weakref import ref

import pytest
from fastapi import FastAPI
from sqlalchemy import event

from app.core.policy import background_web_context
from app.modules.otc.facts import open_facts
from tests.otc_commitments_claims_support import FIRST, FRAMEWORK, Actor, OtcCase
from tests.otc_commitments_claims_support import otc_case as shared_otc_case  # noqa: F401


class AbortFacts(Exception):
    pass


@pytest.mark.parametrize("abort", [False, True], ids=["normal", "exception"])
def test_facts_cache_hits_and_misses_only_until_context_exit(
    otc_case: tuple[OtcCase, Actor], abort: bool,
) -> None:
    case, reader = otc_case
    scoped = case.actor("scoped-facts", case.finance, ["ontology:mapping:read"], scope="DEPT_ONLY")
    app = cast(FastAPI, case.client.app)
    identifier = case.contracts[FRAMEWORK]
    missing = f"{identifier.rpartition('.')[0]}.{'0' * 64}"
    order_no = "AC03-ORDER-A"
    with app.state.session_factory() as db:
        connection = db.connection()
        count = 0

        def count_query(*_args: object) -> None:
            nonlocal count
            count += 1

        event.listen(connection, "after_cursor_execute", count_query)
        context = background_web_context(db, case.workspace, reader.id)
        with (
            pytest.raises(AbortFacts) if abort else nullcontext(),
            open_facts(db, context, orders=True) as facts,
        ):
            assert facts is not None
            delivery = facts.require_delivery(identifier, order_no)
            contract, order = delivery
            assert order.number == order_no and order.contract_no == FRAMEWORK
            after_hit = count
            assert facts.delivery(identifier, order_no) == delivery
            assert count == after_hit

            assert facts.contract(missing) is None
            assert count > after_hit
            after_missing_contract = count
            assert facts.contract(missing) is None
            assert count == after_missing_contract

            assert facts.order("AC03-ORDER-MISSING", contract) is None
            assert count > after_missing_contract
            after_missing_order = count
            assert facts.order("AC03-ORDER-MISSING", contract) is None
            assert count == after_missing_order

            # 同一订单号配另一合同仍须核对原单归属。
            assert facts.delivery(case.contracts[FIRST], order_no) is None
            contract_ref, order_ref, facts_ref = ref(contract), ref(order), ref(facts)
            del delivery, contract, order
            if abort:
                raise AbortFacts

        # 即使调用方仍持有上下文对象，退出也释放缓存条目，随后对象可立即回收。
        assert contract_ref() is None and order_ref() is None
        del facts
        assert facts_ref() is None

        restricted = background_web_context(db, case.workspace, scoped.id)
        with open_facts(db, restricted, orders=True) as facts:
            assert facts is not None
            assert facts.delivery(identifier, order_no) is None
            assert facts.contract(case.contracts[FIRST]) is not None
