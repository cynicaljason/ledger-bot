from datetime import datetime, timedelta
from decimal import Decimal as D

from bot import fmt
from bot.config import IST
from bot.db import Database
from bot.ledger import Capital, Cash, Loan, Trade, Transfer, inr_balance, outstanding, receivables, holdings_by_chain, holdings_by_wallet, in_period, month_range, replay, summarize
from bot.reports import write_statement
from bot.validators import parse_positive_decimal, valid_address

T0 = datetime(2026, 11, 1, 10, 0, tzinfo=IST)


def tr(i, side, usdt, price, chain="TRON", days=0):
    return Trade(i, T0 + timedelta(days=days), side, chain, D(usdt), D(price), "r", "s")


def test_weighted_average_profit():
    trades = [tr(1, "BUY", 5000, 88), tr(2, "BUY", 3000, 89, days=1), tr(3, "SELL", 6000, 90, days=2)]
    s = replay(trades)
    avg = (D(5000) * 88 + D(3000) * 89) / 8000          # 88.375
    assert s.profit[3] == (D(90) - avg) * 6000           # 9750
    assert s.inventory == 2000
    assert s.avg_cost == avg


def test_sell_before_buy_books_profit_on_cover():
    s = replay([tr(1, "BUY", 100, 88), tr(2, "SELL", 150, 90, days=1)])
    assert s.profit[2] == D(2) * 100                  # 100 closed from holdings
    assert s.shortfall[2] == 50 and s.inventory == -50 and s.avg_cost == 90
    s = replay([tr(1, "BUY", 100, 88), tr(2, "SELL", 150, 90, days=1), tr(3, "BUY", 80, 87, days=2)])
    assert s.profit[3] == D(3) * 50                   # buy covers the 50 sold ahead
    assert s.inventory == 30 and s.avg_cost == 87     # remaining 30 is a fresh long at 87


def test_jason_dec4_sequence():
    """SELLs entered before BUYs: total must end at 0 and the covering BUYs carry the profit."""
    t = [tr(1, "BUY", 500, 96, "ETH"), tr(2, "BUY", 273, 96, "SOL"),
         tr(10, "SELL", 3025, "103.5", "ETH", days=1), tr(11, "SELL", 5190, "103.5", "ETH", days=1),
         tr(12, "SELL", 1585, "103.5", "ETH", days=1), tr(13, "BUY", 4110, 96, "ETH", days=1),
         tr(14, "BUY", 4917, 96, "ETH", days=1)]
    t[3].created_at = t[2].created_at + timedelta(minutes=2)
    t[4].created_at = t[2].created_at + timedelta(minutes=6)
    t[5].created_at = t[2].created_at + timedelta(minutes=7)
    t[6].created_at = t[2].created_at + timedelta(minutes=8)
    s = replay(t)
    assert s.inventory == 0
    assert s.profit[10] == D("7.5") * 773
    assert s.profit[13] + s.profit[14] == D("7.5") * 9027      # 67,702.50
    assert sum(s.profit.values()) == D("7.5") * 9800


def test_month_profit_uses_cost_from_earlier_month():
    trades = [tr(1, "BUY", 1000, 85, days=-10), tr(2, "SELL", 1000, 90, days=2)]
    s = replay(trades)
    p = summarize(in_period(trades, *month_range(2026, 11)), s)
    assert p.profit == 5000 and p.buys == 0 and p.sells == 1


def test_holdings_by_chain():
    h = holdings_by_chain([tr(1, "BUY", 100, 88, "ETH"), tr(2, "SELL", 30, 90, "ETH"), tr(3, "BUY", 5, 88, "SOL")])
    assert h == {"ETH": 70, "SOL": 5}


def test_holdings_by_wallet():
    a = Trade(1, T0, "BUY", "ETH", D(100), D(88), "0xOURS", "0xTHEM")
    b = Trade(2, T0, "SELL", "ETH", D(40), D(90), "0xBUYER", "0xOURS")
    assert holdings_by_wallet([a, b]) == {("ETH", "0xOURS"): 60}


def test_transfer_moves_wallet_balance_not_total():
    buy = Trade(1, T0, "BUY", "TRON", D(1000), D(88), "TA", "x")
    sell = Trade(2, T0 + timedelta(hours=2), "SELL", "ETH", D(1000), D(90), "buyer", "0xB")
    bridge = Transfer(1, T0 + timedelta(hours=1), "TRON", "TA", "ETH", "0xB", D(1000))
    w = holdings_by_wallet([buy, sell], [bridge])
    assert w == {("TRON", "TA"): 0, ("ETH", "0xB"): 0}
    assert holdings_by_chain([buy, sell], [bridge]) == {"TRON": 0, "ETH": 0}
    assert replay([buy, sell]).profit[2] == 2000


def test_db_transfer_and_undo_order(tmp_path):
    db = Database(str(tmp_path / "l.db"))
    db.add_trade(T0, "BUY", "TRON", D(10), D(88), "TA", "x")
    db.add_transfer(T0 + timedelta(minutes=1), "TRON", "TA", "TRON", "TB", D(4))
    kind, e = db.last_entry()
    assert kind == "transfer" and e.usdt == 4
    db.delete_transfer(e.id)
    assert db.last_entry()[0] == "trade"
    csv_p, xlsx_p = write_statement(db.all_trades(), replay(db.all_trades()), str(tmp_path / "r"), "all",
                                    db.all_transfers())
    from openpyxl import load_workbook
    assert load_workbook(xlsx_p).sheetnames == ["Summary", "Trades", "Transfers", "Borrow-Repay", "INR Deposits", "Own USDT"]


def test_month_range_december():
    a, b = month_range(2026, 12)
    assert a.month == 12 and b.year == 2027 and b.month == 1


def test_addresses():
    assert valid_address("ETH", "0x" + "a" * 40)
    assert valid_address("ARB", "0xdAC17F958D2ee523a2206206994597C13D831ec7")
    assert not valid_address("ETH", "0x123")
    assert valid_address("TRON", "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t")
    assert not valid_address("TRON", "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6u")   # bad checksum
    assert valid_address("SOL", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
    assert not valid_address("SOL", "0x" + "a" * 40)


def test_parse_numbers():
    assert parse_positive_decimal("1,500.50") == D("1500.50")
    assert parse_positive_decimal("₹89.2") == D("89.2")
    assert parse_positive_decimal("-1") is None
    assert parse_positive_decimal("abc") is None
    assert parse_positive_decimal("nan") is None


def test_inr_format():
    assert fmt.inr(D("1234567.891")) == "₹12,34,567.89"
    assert fmt.inr(D("-950")) == "-₹950.00"


def test_db_and_statement(tmp_path):
    db = Database(str(tmp_path / "l.db"))
    db.add_trade(T0, "BUY", "TRON", D("1000"), D("88"), "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t", "x")
    db.add_trade(T0 + timedelta(hours=1), "SELL", "TRON", D("400"), D("89.5"), "y", "z")
    trades = db.all_trades()
    assert [t.side for t in trades] == ["BUY", "SELL"]
    s = replay(trades)
    assert s.profit[2] == D("600")
    csv_p, xlsx_p = write_statement(trades, s, str(tmp_path / "reports"), "2026-11")
    assert open(csv_p).read().count("\n") == 3
    db.delete_trade(db.last_trade().id)
    assert len(db.all_trades()) == 1


def test_app_builds(monkeypatch, tmp_path):
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("OWNER_ID", "42")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "l.db"))
    from bot.main import build_app
    app = build_app()
    assert app.handlers


def test_loans_change_balances_and_debts_not_profit():
    buy = tr(1, "BUY", 1000, 90, "TRON")
    b1 = Loan(1, T0, "BORROW", "USDT", "Ravi", "TRON", "TA", D(500))
    b2 = Loan(2, T0, "BORROW", "INR", "Ravi", None, None, D(100000))
    r1 = Loan(3, T0, "REPAY", "USDT", "Ravi", "TRON", "TA", D(200))
    r2 = Loan(4, T0, "REPAY", "INR", "Ravi", None, None, D(100000))
    loans = [b1, b2, r1, r2]
    assert outstanding(loans) == {("Ravi", "USDT"): 300}          # INR fully settled -> dropped
    assert holdings_by_wallet([buy], [], loans) == {("TRON", "r"): 1000, ("TRON", "TA"): 300}
    assert inr_balance([buy], loans) == -90000
    assert replay([buy]).inventory == 1000                           # own position unchanged


def test_lend_collect_and_cash():
    lend = Loan(1, T0, "LEND", "INR", "Amit", None, None, D(50000))
    coll = Loan(2, T0, "COLLECT", "INR", "Amit", None, None, D(20000))
    ul = Loan(3, T0, "LEND", "USDT", "Amit", "TRON", "TA", D(100))
    dep = Cash(1, T0, "DEPOSIT", D(500000))
    wd = Cash(2, T0, "WITHDRAW", D(100000))
    loans = [lend, coll, ul]
    assert receivables(loans) == {("Amit", "INR"): 30000, ("Amit", "USDT"): 100}
    assert outstanding(loans) == {}
    assert inr_balance([], loans, [dep, wd]) == 500000 - 100000 - 50000 + 20000
    assert holdings_by_wallet([], [], loans) == {("TRON", "TA"): -100}


def test_migrates_old_loans_table(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.executescript("""CREATE TABLE loans (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('BORROW', 'REPAY')), currency TEXT NOT NULL CHECK (currency IN ('INR', 'USDT')),
        person TEXT NOT NULL, chain TEXT, wallet TEXT, amount TEXT NOT NULL, note TEXT);
        INSERT INTO loans (created_at, kind, currency, person, amount) VALUES ('2026-12-04T18:00:00+05:30','BORROW','INR','Ravi','1000');""")
    con.commit(); con.close()
    db = Database(path)
    assert [l.person for l in db.all_loans()] == ["Ravi"]          # old row kept
    db.add_loan(T0, "LEND", "INR", "Amit", None, None, D(5))        # new kinds allowed
    assert len(db.all_loans()) == 2


def test_delete_any_entry_and_snapshot(tmp_path):
    db = Database(str(tmp_path / "l.db"))
    db.add_trade(T0, "BUY", "TRON", D(10), D(88), "TA", "")
    db.add_trade(T0 + timedelta(minutes=1), "SELL", "TRON", D(4), D(90), "", "TA")
    db.add_cash(T0 + timedelta(minutes=2), "DEPOSIT", D(1000))
    db.delete_entry("trade", 1)                                      # not the latest
    assert [t.id for t in db.all_trades()] == [2]
    assert db.last_entry()[0] == "cash"
    import sqlite3
    snap = db.snapshot(str(tmp_path / "snap.db"))
    assert sqlite3.connect(snap).execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1


def test_own_usdt_sets_cost_and_withdraw_books_no_profit():
    dep = Capital(1, T0, "DEPOSIT", "TRON", "TA", D(1000), D(96))
    sell = tr(1, "SELL", 400, "99.5", days=1)
    wd = Capital(2, T0 + timedelta(days=2), "WITHDRAW", "TRON", "TA", D(100), D(96))
    s = replay([sell], [dep, wd])
    assert s.profit == {1: D("3.5") * 400}
    assert s.inventory == 500 and s.avg_cost == 96
    assert holdings_by_wallet([], [], [], [dep, wd]) == {("TRON", "TA"): 900}


def test_own_usdt_covers_short_and_profit_reaches_period_summary():
    sell = tr(1, "SELL", 2530, "99.5")
    dep = Capital(1, T0 + timedelta(days=1), "DEPOSIT", "TRON", "TA", D(3807), D(96))
    s = replay([sell], [dep])                       # same id as the trade: keys must not collide
    assert s.inventory == 1277 and s.profit == {1: 0, "U1": D(8855)}
    assert summarize([], s, [dep]).profit == 8855


def test_replace_loans_is_all_or_nothing(tmp_path):
    import pytest, sqlite3
    db = Database(str(tmp_path / "l.db"))
    lid = db.add_loan(T0, "BORROW", "USDT", "Jason", "TRON", "TA", D(10))
    bad = Capital(0, T0, "NONSENSE", "TRON", "TA", D(10), D(96))
    good = Capital(0, T0, "DEPOSIT", "TRON", "TA", D(10), D(96))
    with pytest.raises(sqlite3.IntegrityError):
        db.replace_loans([lid], [good, bad], [])
    assert len(db.all_loans()) == 1 and db.all_capital() == []
