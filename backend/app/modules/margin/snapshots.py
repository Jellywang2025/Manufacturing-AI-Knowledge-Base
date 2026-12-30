"""已签认封存账的实体证据。月度读数只依赖该月凭据及现时原单授权。"""

from calendar import monthrange
from datetime import date
from hashlib import sha256
from json import dumps

from fastapi import HTTPException
from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.margin.models import SnapshotAccess
from app.modules.margin.query import ledger_anchor, warehouse
from app.modules.margin.schemas import READ
from app.modules.margin.sources import (
    business_day,
    invoices,
    order_entries,
    order_inputs,
    ordered_invoices,
    orders,
    payments,
    period_rows,
    red_totals,
)
from app.spec07_ports import JsonObject, Revenue

BASES: tuple[Revenue, ...] = ("contract", "invoice", "received")
ENTRY_LIMIT = 10_000


def book_digest(book: JsonObject) -> str:
    return sha256(dumps(book, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def closing_version(
    period: date, book: JsonObject, amounts: dict[Revenue, int | None], red_witness: str | None,
) -> str:
    approved_amounts: JsonObject = {basis: value for basis, value in amounts.items()}
    return book_digest({"period": period.isoformat(), "book": book, "amounts": approved_amounts, "red_witness": red_witness})


def save_domains(db: Session, workspace: int, number: str, period: date, book: JsonObject) -> None:
    domains = book["domains"]
    assert isinstance(domains, list)
    values = [{"workspace_id": workspace, "order_no": number, "period": period,
               "owner": value[0], "department": value[1]} for value in domains if isinstance(value, list)]
    if values:
        db.execute(insert(SnapshotAccess), values)


def add_domain(domains: set[tuple[str, str]], row, prefix: str = "") -> None:
    if row[prefix + "scoped"] == 1:
        domains.add((row[prefix + "owner"] or "", row[prefix + "department"] or ""))


def closing_book(
    db: Session, actor: PermissionContext, number: str, period: date,
) -> tuple[JsonObject, dict[Revenue, int | None], str | None, bool]:
    end = period.replace(day=monthrange(period.year, period.month)[1])
    with warehouse(db, actor) as source:
        root = orders(source, READ, number=number) if source is not None else None
        if source is None or root is None:
            raise HTTPException(404, "没有找到可见销售订单")
        raw = invoices(source)
        bills = ordered_invoices(source, root, raw, cutoff=end) if raw is not None else None
        physical, _ = order_inputs(source, number=number)
        if physical is None:
            raise HTTPException(404, "没有找到可见销售订单")
        domains: set[tuple[str, str]] = set()
        for row in db.execute(select(physical.c.owner, physical.c.department, physical.c.scoped)).mappings():
            add_domain(domains, row)
        ledgers = (order_entries(source, root), bills,
                   payments(source, root, bills, raw) if bills is not None and raw is not None else None)
        evidence: JsonObject = {}
        totals: dict[Revenue, int | None] = {}
        for basis, ledger in zip(BASES, ledgers, strict=True):
            totals[basis] = None
            evidence[basis] = []
            if ledger is None:
                continue
            ledger = period_rows(source, ledger, period)
            statement = select(ledger, business_day(source, ledger.c.posted_on).label("business_day")).order_by(
                ledger.c.origin, ledger.c.batch, ledger.c.position,
            ).limit(ENTRY_LIMIT + 1)
            entries = db.execute(statement).mappings().all()
            if len(entries) > ENTRY_LIMIT:
                raise HTTPException(422, "单单月末明细超出封存容量，请先使用财务汇总台账")
            if entries and all(row["usable"] == 1 and row["business_day"] is not None and row["cents"] is not None
                               for row in entries):
                totals[basis] = sum(row["cents"] for row in entries)
            for row in entries:
                add_domain(domains, row)
                if basis == "received":
                    add_domain(domains, row, "invoice_")
            evidence[basis] = [ledger_anchor(source, row, basis, private=True) for row in entries if row["usable"] == 1]
        red_witness, matched = None, True
        evidence["red"] = []
        if bills is not None:
            red = red_totals(source, bills)
            proof = db.execute(select(red.c.witness, red.c.linked)).one_or_none()
            if proof is not None:
                red_witness, matched = proof.witness, proof.linked == 1
            credits = db.execute(select(bills, bills.c.day.label("business_day")).where(
                bills.c.credit == 1,
            ).order_by(bills.c.origin, bills.c.batch, bills.c.position).limit(ENTRY_LIMIT + 1)).mappings().all()
            if len(credits) > ENTRY_LIMIT:
                raise HTTPException(422, "单单冲红证据超出封存容量，请先核对财务汇总台账")
            for row in credits:
                add_domain(domains, row)
                add_domain(domains, row, "original_")
            evidence["red"] = [ledger_anchor(source, row, "invoice", red=True, private=True)
                               for row in credits if row["attributed"] == 1 and row["visible"] == 1 and row["copies"] == 1]
        evidence["scope_revision"] = source.scope_revision
        evidence["domains"] = [[owner, department] for owner, department in sorted(domains)]
    return evidence, totals, red_witness, matched
