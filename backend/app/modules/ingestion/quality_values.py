from datetime import date, datetime
from decimal import Decimal, InvalidOperation


def text_value(value: object) -> str:
    return "" if value is None else str(value).strip()


def date_value(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    value = text_value(value)
    try:
        return date.fromisoformat(value)
    except ValueError:
        try:
            return datetime.fromisoformat(value).date()
        except ValueError:
            return None


def decimal_value(value: object) -> Decimal | None:
    try:
        number = Decimal(text_value(value))
    except InvalidOperation:
        return None
    # 排除无穷、非数值与远超经营数据尺度的指数，避免数量汇总溢出。
    return number if number.is_finite() and -28 <= number.adjusted() <= 28 else None
