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
    inventory: Decimal = D0          # USDT position (pooled). Negative = sold ahead of buying (short).
    avg_cost: Decimal = D0           # INR per USDT of the open position (avg sell price when short)
    profit: dict = field(default_factory=dict)       # trade id (or "U<id>" for own USDT) -> profit booked
    shortfall: dict[int, Decimal] = field(default_factory=dict)   # sell id -> USDT sold ahead of buying


@dataclass
class Capital:
    """Your own USDT put into (DEPOSIT) or taken out of (WITHDRAW) the business. No INR moves.

    price_inr is the cost price: it sets the cost basis, and so the profit when the coins are sold.
    """
    id: int
    created_at: datetime
    kind: str            # DEPOSIT or WITHDRAW
    chain: str | None
    wallet: str | None
    usdt: Decimal
    price_inr: Decimal
    note: str | None = None

    @property
    def signed(self) -> Decimal:
        return self.usdt if self.kind == "DEPOSIT" else -self.usdt


def replay(trades: list[Trade], capital: list[Capital] = ()) -> LedgerState:
    """Weighted-average cost that also handles SELL-before-BUY.

    Long position: a SELL books (sell price - avg cost) x qty.
    Short position (sold before buying): a later BUY books (avg sell price - buy price) x qty.
    Own USDT deposited counts like a BUY at its cost price (so it can also cover a short).
    Own USDT withdrawn leaves at average cost and books no profit.
    """
    s = LedgerState()
    for t in sorted([*trades, *capital], key=lambda t: (t.created_at, t.id)):
        own = isinstance(t, Capital)
        key = f"U{t.id}" if own else t.id
        d = t.signed if own else (t.usdt if t.side == "BUY" else -t.usdt)
        sell = not own and t.side == "SELL"
        withdraw = own and d < 0
        q, a, p = s.inventory, s.avg_cost, t.price_inr
        if q == 0 or (q > 0) == (d > 0):
            # opening / adding to a position in the same direction
            s.avg_cost = (abs(q) * a + abs(d) * p) / (abs(q) + abs(d))
            s.inventory = q + d
            if sell:
                s.profit[key] = D0
                s.shortfall[key] = t.usdt
            continue
        closing = min(abs(d), abs(q))
        if not withdraw:
            s.profit[key] = closing * ((p - a) if q > 0 else (a - p))
        s.inventory = q + d
        if abs(d) > abs(q):                      # flipped through zero: remainder opens at this price
            s.avg_cost = p
            if sell:
                s.shortfall[key] = abs(d) - abs(q)
        elif s.inventory == 0:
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


@dataclass
class Loan:
    """Money borrowed from / repaid to a person. Changes balances and debts, never profit."""
    id: int
    created_at: datetime
    kind: str            # BORROW / REPAY (we owe them) or LEND / COLLECT (they owe us)
    currency: str        # INR or USDT
    person: str
    chain: str | None    # USDT only, optional
    wallet: str | None   # USDT only, optional
    amount: Decimal
    note: str | None = None

    @property
    def signed(self) -> Decimal:
        """Cash/coin flow for us: money comes in on BORROW and COLLECT, goes out on REPAY and LEND."""
        return self.amount if self.kind in ("BORROW", "COLLECT") else -self.amount


@dataclass
class Cash:
    """INR you add to (DEPOSIT) or take out of (WITHDRAW) the business yourself."""
    id: int
    created_at: datetime
    kind: str            # DEPOSIT or WITHDRAW
    amount: Decimal
    note: str | None = None

    @property
    def signed(self) -> Decimal:
        return self.amount if self.kind == "DEPOSIT" else -self.amount


def inr_balance(trades: list[Trade], loans: list[Loan] = (), cash: list[Cash] = (),
                opening: Decimal = D0) -> Decimal:
    """INR cash: SELL in, BUY out; borrowed/collected in, repaid/lent out; deposits in, withdrawals out."""
    total = sum((t.inr if t.side == "SELL" else -t.inr for t in trades), D0)
    total += sum((l.signed for l in loans if l.currency == "INR"), D0)
    total += sum((c.signed for c in cash), D0)
    return opening + total


def _net(loans: list[Loan], plus: str, minus: str) -> dict[tuple[str, str], Decimal]:
    out: dict[tuple[str, str], Decimal] = defaultdict(lambda: D0)
    for l in loans:
        if l.kind == plus:
            out[(l.person, l.currency)] += l.amount
        elif l.kind == minus:
            out[(l.person, l.currency)] -= l.amount
    return {k: v for k, v in out.items() if v != 0}


def outstanding(loans: list[Loan]) -> dict[tuple[str, str], Decimal]:
    """What WE owe: (person, currency) -> borrowed - repaid. Settled debts are dropped."""
    return _net(loans, "BORROW", "REPAY")


def receivables(loans: list[Loan]) -> dict[tuple[str, str], Decimal]:
    """What OTHERS owe us: (person, currency) -> lent - collected."""
    return _net(loans, "LEND", "COLLECT")


def our_wallet(t: Trade) -> str:
    """Our wallet in a trade: BUY receives USDT into it, SELL sends USDT out of it."""
    return t.receiving_address if t.side == "BUY" else t.sending_address


def holdings_by_wallet(trades: list[Trade], transfers: list[Transfer] = (),
                       loans: list[Loan] = (), capital: list[Capital] = ()) -> dict[tuple[str, str], Decimal]:
    out: dict[tuple[str, str], Decimal] = defaultdict(lambda: D0)
    for t in trades:
        out[(t.chain, our_wallet(t))] += t.usdt if t.side == "BUY" else -t.usdt
    for x in transfers:
        out[(x.from_chain, x.from_address)] -= x.usdt
        out[(x.to_chain, x.to_address)] += x.usdt
    for l in loans:
        if l.currency == "USDT" and l.wallet:
            out[(l.chain, l.wallet)] += l.signed
    for c in capital:
        if c.wallet:
            out[(c.chain, c.wallet)] += c.signed
    return dict(out)


def holdings_by_chain(trades: list[Trade], transfers: list[Transfer] = (),
                      loans: list[Loan] = (), capital: list[Capital] = ()) -> dict[str, Decimal]:
    out: dict[str, Decimal] = defaultdict(lambda: D0)
    for (chain, _), bal in holdings_by_wallet(trades, transfers, loans, capital).items():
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


def summarize(trades: list[Trade], state: LedgerState, capital: list[Capital] = ()) -> PeriodSummary:
    p = PeriodSummary()
    for c in capital:                            # a deposit that covers USDT sold ahead books profit
        p.profit += state.profit.get(f"U{c.id}", D0)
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
