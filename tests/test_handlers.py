"""Drive the real handlers with fake Telegram objects: every screen, both entry flows."""
import asyncio
from types import SimpleNamespace

import pytest

from bot import handlers as h
from bot.config import Config
from bot.db import Database

TRON_A = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
ETH_B = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
ETH_C = "0x" + "c" * 40


class FakeMessage:
    def __init__(self, sink, text=""):
        self.text, self.sink = text, sink

    async def reply_text(self, text, **kw):
        self.sink.append(text)

    async def reply_document(self, f, **kw):
        self.sink.append(f"DOC:{f.name}")


class FakeQuery:
    def __init__(self, sink, data):
        self.data, self.sink = data, sink
        self.message = FakeMessage(sink)

    async def answer(self, *a, **kw):
        self.sink.append(f"ANSWER:{a[0] if a else ''}")

    async def edit_message_text(self, text, **kw):
        self.sink.append(text)


@pytest.fixture
def env(tmp_path):
    sink: list[str] = []
    cfg = Config("x:y", 1, str(tmp_path / "l.db"), str(tmp_path / "reports"))
    ctx = SimpleNamespace(bot_data={"db": Database(cfg.db_path), "config": cfg}, user_data={}, args=[])

    def msg(text):
        m = FakeMessage(sink, text)
        return SimpleNamespace(message=m, effective_message=m, callback_query=None)

    def cb(data):
        return SimpleNamespace(callback_query=FakeQuery(sink, data), message=None, effective_message=None)

    return sink, ctx, msg, cb


def run(coro):
    return asyncio.run(coro)


def test_screens_on_empty_ledger(env):
    sink, ctx, msg, cb = env
    for fn in (h.holdings, h.pnl, h.today, h.month, h.history, h.undo):
        run(fn(msg("x"), ctx))
    assert "Total holdings: 0.00 USDT" in sink[0]
    assert "All time: ₹0.00" in sink[1]


def test_buy_sell_transfer_and_all_screens(env):
    sink, ctx, msg, cb = env
    # BUY 1000 @ 88 on Tron
    assert run(h.begin_trade(msg("/buy"), ctx)) == h.CHAIN
    assert run(h.got_chain(cb("chain:TRON"), ctx)) == h.OURS   # chain -> your wallet first
    assert "RECEIVED" in sink[-1]
    assert run(h.ours_text(msg("bad"), ctx)) == h.OURS         # invalid address rejected
    assert run(h.ours_text(msg(TRON_A), ctx)) == h.OTHER       # new wallet typed
    assert run(h.other_skip(cb("skip"), ctx)) == h.AMOUNT      # counterparty skipped
    assert run(h.got_amount(msg("abc"), ctx)) == h.AMOUNT      # non-number rejected
    assert run(h.got_amount(msg("1,000"), ctx)) == h.PRICE
    assert run(h.got_price(msg("88.5"), ctx)) == h.CONFIRM
    assert "Amount: 1,000.00 USDT" in sink[-1] and "Price: ₹88.5" in sink[-1]
    run(h.save_trade(cb("save"), ctx))
    assert "INR balance: -₹88,500.00" in sink[-1]               # BUY pays INR out
    assert "New wallet" in sink[-1] and "1,000.00 USDT" in sink[-1]

    # second BUY into the same wallet, picked from the buttons
    run(h.begin_trade(msg("/buy"), ctx))
    run(h.got_chain(cb("chain:TRON"), ctx))
    assert run(h.ours_pick(cb("tw:0"), ctx)) == h.OTHER
    run(h.other_text(msg(TRON_A), ctx))
    run(h.got_amount(msg("100"), ctx))
    run(h.got_price(msg("88.5"), ctx))
    run(h.save_trade(cb("save"), ctx))
    assert "1,000.00 USDT → 1,100.00 USDT" in sink[-1]
    run(h.undo(msg("x"), ctx))
    run(h.undo_confirm(cb("undo:trade:2"), ctx))
    assert sink[-1] == "Deleted #2."

    # Bridge 1000 Tron -> Ethereum wallet B
    run(h.begin_transfer(msg("/transfer"), ctx))
    run(h.x_from_chain(cb("xfc:TRON"), ctx))
    assert run(h.x_from_pick(cb("xw:0"), ctx)) == h.T_TCHAIN
    run(h.x_to_chain(cb("xtc:ETH"), ctx))
    assert run(h.x_to_text(msg(ETH_B), ctx)) == h.T_AMT
    assert run(h.x_amount(msg("1000"), ctx)) == h.T_CONFIRM
    run(h.x_save(cb("xsave"), ctx))
    assert "Saved transfer T1" in sink[-1]

    # SELL 400 @ 90 from Ethereum wallet B
    run(h.begin_trade(msg("/sell"), ctx))
    run(h.got_chain(cb("chain:ETH"), ctx))
    assert "SEND the USDT from" in sink[-1]
    run(h.ours_pick(cb("tw:0"), ctx))                           # wallet B (bridged in)
    run(h.other_text(msg(ETH_C), ctx))
    assert run(h.got_amount(msg("400"), ctx)) == h.PRICE
    assert run(h.got_price(msg("90"), ctx)) == h.CONFIRM
    run(h.save_trade(cb("save"), ctx))
    assert "Profit on this trade: ₹600.00" in sink[-1]          # (90 - 88.5) x 400
    assert "1,000.00 USDT → 600.00 USDT" in sink[-1]

    run(h.holdings(msg("x"), ctx))
    out = sink[-1]
    assert "Ethereum: 600.00 USDT" in out and "Tron: 0.00 USDT" in out and "Total holdings: 600.00 USDT" in out
    assert "INR balance: -₹52,500.00" in out                    # -88,500 + 36,000

    run(h.pnl(msg("x"), ctx))
    assert "All time: ₹600.00" in sink[-1]
    for fn in (h.today, h.month, h.history):
        run(fn(msg("x"), ctx))
    assert "TRANSFER" in sink[-1]

    run(h.export(msg("x"), ctx))
    assert sink[-2].startswith("DOC:") and sink[-1].startswith("DOC:")

    # undo removes the SELL (the latest entry)
    run(h.undo(msg("x"), ctx))
    run(h.undo_confirm(cb("undo:trade:3"), ctx))
    assert sink[-1] == "Deleted #3."
