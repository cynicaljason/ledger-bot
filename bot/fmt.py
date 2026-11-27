"""Number formatting: Indian digit grouping for INR."""
from decimal import ROUND_HALF_UP, Decimal


def _indian_group(int_part: str) -> str:
    if len(int_part) <= 3:
        return int_part
    head, tail = int_part[:-3], int_part[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups) + "," + tail


def _d(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def inr(value) -> str:
    q = _d(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if q < 0 else ""
    int_part, frac = f"{abs(q):.2f}".split(".")
    return f"{sign}₹{_indian_group(int_part)}.{frac}"


def usdt(value) -> str:
    q = _d(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{q:,.2f} USDT"


def price(value) -> str:
    value = _d(value)
    return f"₹{value.normalize():f}" if value == value.to_integral() else f"₹{value:f}"


def short_addr(addr: str) -> str:
    return addr if len(addr) <= 14 else f"{addr[:6]}…{addr[-4:]}"
