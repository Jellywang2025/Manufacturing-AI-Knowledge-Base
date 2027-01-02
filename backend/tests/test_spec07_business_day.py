"""经营查询的日期解析保持同一原单行、时区和异常值口径。"""

import pytest
from sqlalchemy import String, column, create_engine, select, values
from sqlalchemy.dialects.postgresql import psycopg

from app.modules.ingestion.quality_values import business_event_date, date_value
from app.modules.knowledge.contract_list_queries import signed_day


def calendar_query(business: bool):
    days = [None, "", " 2026-04-01 ", "2026-02-29", "20240229", "2024-W01-1", "2026-01-31T16:30Z",
            "2026-02-01T03:00:00+12:00", "20260401T153000.75-04:00", "20260401T25:00",
            "2026-05-01 09:06:07.000001", "2026-06-02T00:00+08:00", "错误日期", "0000-01-01"]
    rows = values(column("raw", String), name="date_rows").data([(day,) for day in days])
    return select(rows.c.raw, signed_day(rows.c.raw, postgres=True, business=business))


def test_business_date_is_projected_in_bounded_stages() -> None:
    statement = str(calendar_query(True).compile(dialect=psycopg.dialect()))
    assert statement.count("regexp_match(") <= 6
    assert len(statement) < 20_000


@pytest.mark.slow
@pytest.mark.system_postgres
def test_postgres_business_date_matches_ingestion(isolated_env: dict[str, str]) -> None:
    engine = create_engine(isolated_env["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            assert connection.dialect.name == "postgresql"
            for business, parse in ((True, business_event_date), (False, date_value)):
                results = connection.execute(calendar_query(business)).all()
                assert len(results) == 14
                for raw, observed in results:
                    assert observed == parse(raw), raw
    finally:
        engine.dispose()
