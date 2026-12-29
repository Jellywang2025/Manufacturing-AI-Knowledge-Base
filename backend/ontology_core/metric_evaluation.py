"""解释白名单聚合，按业务日计算可追溯的精确金额和数量。"""

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext

from ontology_core.metrics import MetricCandidate, MetricSpec

_EXPRESSION = re.compile(r"(sum|sum_positive|count|ratio)\(([a-z][a-z0-9_]*(?:,[a-z][a-z0-9_]*){1,2})\)")
_ARITY = {"sum": 2, "sum_positive": 2, "count": 2, "ratio": 3}


@dataclass(frozen=True)
class MetricFormula:
    operation: str
    fields: tuple[str, ...]
    date_field: str

    @classmethod
    def parse(cls, expression: str) -> "MetricFormula":
        match = _EXPRESSION.fullmatch(expression)
        if match is None:
            raise ValueError("口径使用 sum、sum_positive、count 或 ratio 及业务属性编号")
        operation, arguments = match.groups()
        fields = tuple(arguments.split(","))
        if len(fields) != _ARITY[operation]:
            raise ValueError("口径参数不完整，最后一项须为业务日期属性")
        return cls(operation, fields[:-1], fields[-1])


@dataclass(frozen=True)
class MetricPoint:
    date: date
    value: Decimal | None
    evidence_count: int


@dataclass
class _Bucket:
    numerator: Decimal = Decimal(0)
    denominator: Decimal = Decimal(0)
    evidence: set[tuple[str, ...]] = field(default_factory=set)
    unavailable: bool = False


def metric_columns(spec: MetricSpec, formula: MetricFormula) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*formula.fields, formula.date_field, *spec.deduplicate_by, *spec.evidence_fields)))


def _text(row: Mapping[str, object], fields: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(str(row[field]).strip() if row[field] is not None else "" for field in fields)


def _amounts(
    row: Mapping[str, object], formula: MetricFormula, number: Callable[[object], Decimal | None],
) -> tuple[Decimal | None, Decimal | None]:
    first = row[formula.fields[0]]
    if formula.operation == "count":
        return (Decimal(1) if first is not None and str(first).strip() else None), None
    numerator = number(first)
    if formula.operation == "sum_positive" and numerator is not None:
        numerator = max(numerator, Decimal(0))
    denominator = number(row[formula.fields[1]]) if formula.operation == "ratio" else None
    return numerator, denominator


def evaluate_metric(
    spec: MetricSpec, candidate: MetricCandidate, rows: Iterable[Mapping[str, object]], *,
    start_on: date, end_on: date, parse_date: Callable[[object], date | None],
    parse_number: Callable[[object], Decimal | None],
) -> tuple[list[MetricPoint], int]:
    formula = MetricFormula.parse(candidate.expression)
    buckets: dict[date, _Bucket] = {}
    seen: dict[tuple[str, ...], tuple[date, Decimal, Decimal | None]] = {}
    missing = 0
    with localcontext() as context:
        context.prec = 64
        for row in rows:
            day = parse_date(row[formula.date_field])
            if day is not None and not start_on <= day <= end_on:
                continue
            numerator, denominator = _amounts(row, formula, parse_number)
            key = _text(row, spec.deduplicate_by)
            evidence = _text(row, spec.evidence_fields)
            if (
                day is None or numerator is None or (formula.operation == "ratio" and denominator is None)
                or not all(key) or not all(evidence)
            ):
                missing += 1
                if spec.missing_value == "reject":
                    raise ValueError("存在缺少日期、数值、业务主键或原单凭据的指标事实")
                if day is not None:
                    buckets.setdefault(day, _Bucket()).unavailable = True
                continue
            fact = (day, numerator, denominator)
            if key and key in seen:
                if seen[key] != fact:
                    raise ValueError("同一业务主键存在冲突的日期或数值，请先核对来源")
                if evidence:
                    buckets[day].evidence.add(evidence)
                continue
            if key:
                seen[key] = fact
            bucket = buckets.setdefault(day, _Bucket())
            bucket.numerator += numerator
            if denominator is not None:
                bucket.denominator += denominator
            if evidence:
                bucket.evidence.add(evidence)
        return [MetricPoint(day, _result(formula.operation, bucket), len(bucket.evidence))
                for day, bucket in sorted(buckets.items())], missing


def _result(operation: str, bucket: _Bucket) -> Decimal | None:
    if bucket.unavailable:
        return None
    if operation == "ratio":
        return bucket.numerator / bucket.denominator if bucket.denominator else None
    return bucket.numerator


def validate_metric_definition(spec: MetricSpec) -> None:
    if len({candidate.code for candidate in spec.candidates}) != len(spec.candidates):
        raise ValueError("候选口径编号须唯一")
    for candidate in spec.candidates:
        MetricFormula.parse(candidate.expression)
