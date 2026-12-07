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
    run(h.delete_confirm(cb("del:trade:2"), ctx))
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
    run(h.delete_confirm(cb("del:trade:3"), ctx))
    assert sink[-1] == "Deleted #3."


def test_borrow_repay_flow(env):
    sink, ctx, msg, cb = env
    # borrow 500 USDT from Ravi into a new Tron wallet
    assert run(h.begin_borrow(msg("/borrow"), ctx)) == h.L_CUR
    assert run(h.l_currency(cb("lc:USDT"), ctx)) == h.L_PERSON
    assert run(h.l_person_text(msg("  Ravi  "), ctx)) == h.L_CHAIN
    assert run(h.l_chain(cb("lch:TRON"), ctx)) == h.L_WALLET
    assert run(h.l_wallet_text(msg(TRON_A), ctx)) == h.L_AMT
    assert run(h.l_amount(msg("500"), ctx)) == h.L_CONFIRM
    run(h.l_save(cb("lsave"), ctx))
    assert "You owe Ravi: 500.00 USDT" in sink[-1] and "New wallet" in sink[-1]

    # borrow 1,00,000 INR from Ravi (picked from buttons), no wallet step
    run(h.begin_borrow(msg("/borrow"), ctx))
    run(h.l_currency(cb("lc:INR"), ctx))
    assert run(h.l_person_pick(cb("lp:0"), ctx)) == h.L_AMT
    run(h.l_amount(msg("100000"), ctx))
    run(h.l_save(cb("lsave"), ctx))
    assert "You owe Ravi: ₹1,00,000.00" in sink[-1] and "INR balance: ₹1,00,000.00" in sink[-1]

    # borrow USDT with wallet skipped
    run(h.begin_borrow(msg("/borrow"), ctx))
    run(h.l_currency(cb("lc:USDT"), ctx))
    run(h.l_person_text(msg("sam"), ctx))
    assert run(h.l_skip(cb("lskip"), ctx)) == h.L_AMT
    run(h.l_amount(msg("50"), ctx))
    run(h.l_save(cb("lsave"), ctx))

    run(h.holdings(msg("x"), ctx))
    out = sink[-1]
    assert "Ravi: 500.00 USDT" in out and "Ravi: ₹1,00,000.00" in out and "sam: 50.00 USDT" in out
    assert "Tron: 500.00 USDT" in out and "Own USDT (after debts & loans): 0.00 USDT" in out
    assert "Own INR (after debts & loans): ₹0.00" in out

    # repay 200 USDT to Ravi from the same wallet (picked)
    assert run(h.begin_repay(msg("/repay"), ctx)) == h.R_PICK
    idx = ctx.user_data["r_choices"].index(("Ravi", "USDT"))
    assert run(h.r_pick(cb(f"rp:{idx}"), ctx)) == h.L_CHAIN
    run(h.l_chain(cb("lch:TRON"), ctx))
    assert run(h.l_wallet_pick(cb("lw:0"), ctx)) == h.L_AMT
    run(h.l_amount(msg("200"), ctx))
    run(h.l_save(cb("lsave"), ctx))
    assert "You owe Ravi: 300.00 USDT" in sink[-1] and "500.00 USDT → 300.00 USDT" in sink[-1]

    # repay INR in full -> settled
    run(h.begin_repay(msg("/repay"), ctx))
    idx = ctx.user_data["r_choices"].index(("Ravi", "INR"))
    assert run(h.r_pick(cb(f"rp:{idx}"), ctx)) == h.L_AMT
    run(h.l_amount(msg("100000"), ctx))
    run(h.l_save(cb("lsave"), ctx))
    assert "fully settled" in sink[-1]

    run(h.history(msg("x"), ctx))
    assert "REPAY to Ravi" in sink[-1] and "BORROW from sam" in sink[-1]
    run(h.export(msg("x"), ctx))
    run(h.undo(msg("x"), ctx))
    run(h.delete_confirm(cb("del:loan:5"), ctx))
    assert sink[-1] == "Deleted L5."


def test_lend_collect_cash_delete_and_jobs(env):
    sink, ctx, msg, cb = env
    sent = []
    async def send_message(chat_id, text, **kw): sent.append(text)
    async def send_document(chat_id, f, **kw): sent.append(f"DOC:{kw.get('filename')}")
    ctx.bot = SimpleNamespace(send_message=send_message, send_document=send_document)

    # nothing recorded yet -> daily summary stays silent
    run(h.daily_summary_job(ctx))
    assert sent == []

    # deposit own INR
    assert run(h.begin_cash(msg("/inr"), ctx)) == h.C_KIND
    assert run(h.c_kind(cb("ck:DEPOSIT"), ctx)) == h.C_AMT
    assert run(h.c_amount(msg("5,00,000"), ctx)) == h.C_NOTE
    assert run(h.c_note(msg("Capital from HDFC"), ctx)) == h.C_CONFIRM
    assert "Remarks: Capital from HDFC" in sink[-1]
    run(h.c_save(cb("csave"), ctx))
    assert "INR balance: ₹5,00,000.00" in sink[-1] and "Capital from HDFC" in sink[-1]
    run(h.history(msg("x"), ctx))
    assert "Capital from HDFC" in sink[-1]

    # withdraw with remarks skipped
    run(h.begin_cash(msg("/inr"), ctx))
    run(h.c_kind(cb("ck:WITHDRAW"), ctx))
    run(h.c_amount(msg("1000"), ctx))
    assert run(h.c_note_skip(cb("cnote_skip"), ctx)) == h.C_CONFIRM
    assert "Remarks: —" in sink[-1]
    run(h.c_save(cb("csave"), ctx))
    run(h.undo(msg("x"), ctx))
    run(h.delete_confirm(cb("del:cash:2"), ctx))

    # lend 50,000 INR to Amit, collect 20,000
    assert run(h.begin_lend(msg("/lend"), ctx)) == h.L_CUR
    run(h.l_currency(cb("lc:INR"), ctx))
    assert "Lend to?" in sink[-1]
    assert run(h.l_person_text(msg("Amit"), ctx)) == h.L_AMT
    run(h.l_amount(msg("50000"), ctx))
    run(h.l_save(cb("lsave"), ctx))
    assert "Amit owes you: ₹50,000.00" in sink[-1] and "INR balance: ₹4,50,000.00" in sink[-1]

    assert run(h.begin_collect(msg("/collect"), ctx)) == h.R_PICK
    assert run(h.r_pick(cb("rp:0"), ctx)) == h.L_AMT
    run(h.l_amount(msg("20000"), ctx))
    run(h.l_save(cb("lsave"), ctx))
    assert "Amit owes you: ₹30,000.00" in sink[-1]

    run(h.holdings(msg("x"), ctx))
    out = sink[-1]
    assert "Owed to you" in out and "Amit: ₹30,000.00" in out and "INR balance: ₹4,70,000.00" in out
    assert "Own INR (after debts & loans): ₹5,00,000.00" in out

    # repay with nobody owed
    assert run(h.begin_repay(msg("/repay"), ctx)) == h.ConversationHandler.END

    # delete the deposit (not the latest entry) by reference
    ctx.args = ["c1"]
    run(h.delete(msg("/delete c1"), ctx))
    assert "INR DEPOSIT" in sink[-1]
    run(h.delete_confirm(cb("del:cash:1"), ctx))
    assert sink[-1] == "Deleted C1."
    ctx.args = ["T99"]
    run(h.delete(msg("/delete T99"), ctx))
    assert sink[-1] == "No entry T99."
    ctx.args = []
    run(h.delete(msg("/delete"), ctx))
    assert sink[-1].startswith("Usage")

    # daily summary now has entries; backup sends a file
    run(h.daily_summary_job(ctx))
    assert "Daily summary" in sent[-1] and "Other entries today: 2" in sent[-1]
    run(h.weekly_backup_job(ctx))
    assert sent[-1].startswith("DOC:ledger_backup_")


def test_parse_entry_ref():
    p = h.parse_entry_ref
    assert p("12") == ("trade", 12) and p("#12") == ("trade", 12)
    assert p("t1") == ("transfer", 1) and p("L3") == ("loan", 3) and p("C2") == ("cash", 2)
    assert p("x") is None and p("T") is None


def test_menu_has_no_month_or_export():
    labels = [b.text for row in h.MENU.keyboard for b in row]
    assert not any(w in l for l in labels for w in ("Month", "Export", "Lend", "Collect"))
    assert set(h.MENU_TEXTS) == set(labels)
