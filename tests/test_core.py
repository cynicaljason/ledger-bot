from datetime import datetime, timedelta
from decimal import Decimal as D

from bot import fmt
from bot.config import IST
from bot.db import Database
from bot.ledger import Trade, Transfer, holdings_by_chain, holdings_by_wallet, in_period, month_range, replay, summarize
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


def test_oversell_is_flagged_and_zero_profit():
    s = replay([tr(1, "BUY", 100, 88), tr(2, "SELL", 150, 90, days=1)])
    assert s.profit[2] == D(2) * 100
    assert s.shortfall[2] == 50
    assert s.inventory == 0 and s.avg_cost == 0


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
    assert load_workbook(xlsx_p).sheetnames == ["Summary", "Trades", "Transfers"]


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
