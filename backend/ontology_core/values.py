from decimal import Decimal, InvalidOperation


def text_value(value: object) -> str:
    return "" if value is None else str(value).strip()


def quantity(value: object) -> Decimal | None:
    try:
        number = Decimal(text_value(value))
    except InvalidOperation:
        return None
    if number.is_zero():
        return Decimal(0)
    if not number.is_finite() or number < 0 or not -28 <= number.adjusted() <= 28:
        return None
    parts = number.as_tuple()
    if not isinstance(parts.exponent, int):
        return None
    excess = -28 - parts.exponent
    if excess <= 0:
        return number
    if any(parts.digits[-excess:]):
        return None
    return Decimal((parts.sign, parts.digits[:-excess] or (0,), -28))


def number_for_display(value: Decimal) -> int | str:
    # 小数及超出浏览器整数安全范围的值以精确文本返回。
    if value == value.to_integral_value() and value <= 2**53 - 1:
        return int(value)
    return format(value, "f")
