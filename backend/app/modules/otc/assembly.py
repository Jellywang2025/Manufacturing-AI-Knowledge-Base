from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy import select

from app.core.policy import current_web_operation_condition
from app.infra.db import Database
from app.modules.otc.access import (
    CLAIM_READ,
    COMMITMENT_READ,
    OTC_PERMISSIONS,
    ClaimRead,
    CommitmentRead,
)
from app.modules.otc.facts import open_facts
from app.modules.otc.router_claims import router as claims_router
from app.modules.otc.router_commitments import router as commitments_router
from app.modules.otc.schemas import ContractId

lookup_router = APIRouter(prefix="/otc", tags=["业务单据选择"])

Search = Annotated[str | None, Query(max_length=120)]


@lookup_router.get("/delivery-contracts")
def delivery_contracts(db: Database, context: CommitmentRead, q: Search = None):
    with open_facts(db, context) as facts:
        result = [{
            **fact.origin(), "customer_name": fact.record.customer_name,
        } for fact in facts.contract_choices(q, 40)] if facts is not None and "\x00" not in (q or "") else []
    if db.scalar(select(1).where(current_web_operation_condition(context, COMMITMENT_READ))) is None:
        raise HTTPException(403, "当前账号缺少操作权限")
    return result


@lookup_router.get("/delivery-contracts/{contract_id}/orders")
def delivery_orders(
    contract_id: ContractId, db: Database, context: CommitmentRead, response: Response,
    q: Search = None, limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
):
    with open_facts(db, context, orders=True) as facts:
        if facts is None:
            raise HTTPException(404, "未找到可访问的合同单据")
        contract = facts.require_contract(contract_id)
        result = facts.order_choices(contract, q) if "\x00" not in (q or "") else []
    if db.scalar(select(1).where(current_web_operation_condition(context, COMMITMENT_READ))) is None:
        raise HTTPException(403, "当前账号缺少操作权限")
    response.headers["X-Total-Count"] = str(len(result))
    return [{
        "number": order.number, "contract_no": order.contract_no, "planned_quantity": order.planned_quantity,
        "source_batch_id": order.source_batch_id, "source_record_no": order.source_record_no,
    } for order in result[offset:offset + limit]]


@lookup_router.get("/claim-contracts")
def claim_contracts(db: Database, context: ClaimRead, q: Search = None):
    with open_facts(db, context) as facts:
        result = [{
            **fact.origin(), "customer_name": fact.record.customer_name,
            "receivable_amount": str(fact.amount),
        } for fact in facts.contract_choices(q, 40) if fact.amount is not None and fact.amount > 0
        ] if facts is not None and "\x00" not in (q or "") else []
    if db.scalar(select(1).where(current_web_operation_condition(context, CLAIM_READ))) is None:
        raise HTTPException(403, "当前账号缺少操作权限")
    return result


OTC_ROUTERS = (commitments_router, claims_router, lookup_router)
__all__ = ["OTC_PERMISSIONS", "OTC_ROUTERS"]
