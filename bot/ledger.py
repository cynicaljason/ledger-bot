"""Profit calculation using weighted-average cost.

Every BUY updates the average INR cost of the USDT held.
Every SELL books profit = (sell price - average cost) x quantity.
Profit for any period is taken from a replay of the full history,
so the average cost carried in from earlier months is correct.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from .config import IST

D0 = Decimal(0)


@dataclass
class Trade:
    id: int
    created_at: datetime
    side: str  # BUY or SELL
    chain: str
    usdt: Decimal
    price_inr: Decimal
    receiving_address: str
    sending_address: str
    note: str | None = None

    @property
    def inr(self) -> Decimal:
        return self.usdt * self.price_inr


@dataclass
class LedgerState:
    inventory: Decimal = D0          # USDT held (pooled across chains)
    avg_cost: Decimal = D0           # INR per USDT
    profit: dict[int, Decimal] = field(default_factory=dict)      # sell id -> profit INR
    shortfall: dict[int, Decimal] = field(default_factory=dict)   # sell id -> USDT sold beyond holdings


def replay(trades: list[Trade]) -> LedgerState:
    s = LedgerState()
    for t in sorted(trades, key=lambda t: (t.created_at, t.id)):
        if t.side == "BUY":
            new_inv = s.inventory + t.usdt
            s.avg_cost = (s.inventory * s.avg_cost + t.usdt * t.price_inr) / new_inv
            s.inventory = new_inv
        else:
            covered = min(t.usdt, s.inventory)
            # USDT sold with no recorded buy has no cost basis: it books zero profit and is flagged.
            s.profit[t.id] = (t.price_inr - s.avg_cost) * covered
            if t.usdt > s.inventory:
                s.shortfall[t.id] = t.usdt - s.inventory
            s.inventory -= covered
            if s.inventory == 0:
                s.avg_cost = D0
    return s


@dataclass
class Transfer:
    """USDT moved between our own wallets (same chain or bridged). No effect on profit or total."""
    id: int
    created_at: datetime
    from_chain: str
    from_address: str
    to_chain: str
    to_address: str
    usdt: Decimal
    note: str | None = None


def inr_balance(trades: list[Trade], opening: Decimal = D0) -> Decimal:
    """INR cash: BUY pays INR out (negative), SELL brings INR in (positive)."""
    return opening + sum((t.inr if t.side == "SELL" else -t.inr for t in trades), D0)


def our_wallet(t: Trade) -> str:
    """Our wallet in a trade: BUY receives USDT into it, SELL sends USDT out of it."""
    return t.receiving_address if t.side == "BUY" else t.sending_address


def holdings_by_wallet(trades: list[Trade], transfers: list[Transfer] = ()) -> dict[tuple[str, str], Decimal]:
    out: dict[tuple[str, str], Decimal] = defaultdict(lambda: D0)
    for t in trades:
        out[(t.chain, our_wallet(t))] += t.usdt if t.side == "BUY" else -t.usdt
    for x in transfers:
        out[(x.from_chain, x.from_address)] -= x.usdt
        out[(x.to_chain, x.to_address)] += x.usdt
    return dict(out)


def holdings_by_chain(trades: list[Trade], transfers: list[Transfer] = ()) -> dict[str, Decimal]:
    out: dict[str, Decimal] = defaultdict(lambda: D0)
    for (chain, _), bal in holdings_by_wallet(trades, transfers).items():
        out[chain] += bal
    return dict(out)


@dataclass
class PeriodSummary:
    buys: int = 0
    sells: int = 0
    buy_usdt: Decimal = D0
    buy_inr: Decimal = D0
    sell_usdt: Decimal = D0
    sell_inr: Decimal = D0
    profit: Decimal = D0

    @property
    def avg_buy(self) -> Decimal:
        return self.buy_inr / self.buy_usdt if self.buy_usdt else D0

    @property
    def avg_sell(self) -> Decimal:
        return self.sell_inr / self.sell_usdt if self.sell_usdt else D0


def in_period(trades: list[Trade], start: datetime | None, end: datetime | None) -> list[Trade]:
    return [t for t in trades
            if (start is None or t.created_at >= start) and (end is None or t.created_at < end)]


def summarize(trades: list[Trade], state: LedgerState) -> PeriodSummary:
    p = PeriodSummary()
    for t in trades:
        if t.side == "BUY":
            p.buys += 1
            p.buy_usdt += t.usdt
            p.buy_inr += t.inr
        else:
            p.sells += 1
            p.sell_usdt += t.usdt
            p.sell_inr += t.inr
            p.profit += state.profit.get(t.id, D0)
    return p


def day_range(d: date) -> tuple[datetime, datetime]:
    start = datetime(d.year, d.month, d.day, tzinfo=IST)
    return start, start + timedelta(days=1)


def month_range(year: int, month: int) -> tuple[datetime, datetime]:
    start = datetime(year, month, 1, tzinfo=IST)
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=IST)
    return start, end
