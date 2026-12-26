"""Telegram handlers: trade entry flow, reports, holdings, export."""
import logging
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes,
    ConversationHandler, MessageHandler, TypeHandler, filters,
)

from . import fmt
from .config import IST, Config
from .db import Database
from .ledger import (
    Capital, Cash, Loan, PeriodSummary, Transfer, day_range, holdings_by_chain, holdings_by_wallet, in_period,
    inr_balance, month_range, our_wallet, outstanding, receivables, replay, summarize,
)
from .reports import write_statement
from .validators import CHAINS, parse_positive_decimal, valid_address

logger = logging.getLogger(__name__)

CHAIN, AMOUNT, PRICE, OURS, OTHER, CONFIRM = range(6)
T_FCHAIN, T_FROM, T_TCHAIN, T_TO, T_AMT, T_CONFIRM = range(10, 16)
L_CUR, L_PERSON, L_CHAIN, L_WALLET, L_AMT, L_CONFIRM, R_PICK = range(20, 27)
C_KIND, C_AMT, C_CONFIRM, C_NOTE = range(30, 34)
O_CHAIN, O_WALLET, O_AMT, O_PRICE, O_NOTE, O_CONFIRM = range(40, 46)

BTN_BUY, BTN_SELL, BTN_TRANSFER = "🟢 BUY", "🔴 SELL", "🔁 Transfer"
BTN_HOLD, BTN_TODAY, BTN_PNL, BTN_HIST = "💼 Holdings", "📅 Today", "📈 P&L", "📜 History"
BTN_BORROW, BTN_REPAY, BTN_LEND, BTN_COLLECT = "🤝 Borrow", "💸 Repay", "➡️ Lend", "⬅️ Collect"
BTN_CASH = "🏦 Own funds"
BTN_CASH_OLD = "🏦 INR"      # label on keyboards sent before the rename

MENU = ReplyKeyboardMarkup(
    [[BTN_BUY, BTN_SELL, BTN_TRANSFER],
     [BTN_BORROW, BTN_REPAY, BTN_CASH],
     [BTN_HOLD, BTN_PNL],
     [BTN_TODAY, BTN_HIST]],
    resize_keyboard=True,
)
MENU_TEXTS = [BTN_BUY, BTN_SELL, BTN_TRANSFER, BTN_BORROW, BTN_REPAY, BTN_CASH,
              BTN_HOLD, BTN_PNL, BTN_TODAY, BTN_HIST]


def _chain_kb(prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(CHAINS["ETH"][0], callback_data=f"{prefix}:ETH"),
         InlineKeyboardButton(CHAINS["ARB"][0], callback_data=f"{prefix}:ARB")],
        [InlineKeyboardButton(CHAINS["TRON"][0], callback_data=f"{prefix}:TRON"),
         InlineKeyboardButton(CHAINS["SOL"][0], callback_data=f"{prefix}:SOL")],
        [InlineKeyboardButton("✖ Cancel", callback_data="cancel")],
    ])


def _db(ctx: ContextTypes.DEFAULT_TYPE) -> Database:
    return ctx.bot_data["db"]


def _cfg(ctx: ContextTypes.DEFAULT_TYPE) -> Config:
    return ctx.bot_data["config"]


def _now() -> datetime:
    return datetime.now(IST).replace(microsecond=0)


# ---------- access control: only the owner ----------

async def owner_gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user is None or user.id != _cfg(ctx).owner_id:
        raise ApplicationHandlerStop


def _position_line(state) -> str:
    if state.inventory < 0:
        return (f"Sold ahead (to buy back): {fmt.usdt(-state.inventory)} "
                f"@ avg sell {fmt.inr(state.avg_cost)}")
    return f"Total holdings: {fmt.usdt(state.inventory)} @ avg {fmt.inr(state.avg_cost)}"


# ---------- basic ----------

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "USDT ⇄ INR ledger.\n\n"
        "BUY = you receive USDT, pay INR.\nSELL = you send USDT, receive INR.\n"
        "TRANSFER = move USDT between your own wallets (no profit effect).\n"
        "BORROW / REPAY = money you borrowed (INR or USDT). LEND / COLLECT = money others owe you.\n"
        "🏦 Own funds = your own INR or USDT going in / out.\n\n"
        "Commands: /buy /sell /transfer /borrow /repay /lend /collect /funds /own /holdings /pnl /today "
        "/month [YYYY-MM] /history [n] /export [YYYY-MM|all] /delete <id> /undo /backup /cancel",
        reply_markup=MENU,
    )


# ---------- trade entry conversation ----------

async def begin_trade(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").lower()
    side = "BUY" if "buy" in text else "SELL"
    _reset(ctx)
    ctx.user_data["t"] = {"side": side, "other": ""}
    await update.effective_message.reply_text(f"{side} — choose chain:", reply_markup=_chain_kb("chain"))
    return CHAIN


def _inr(ctx: ContextTypes.DEFAULT_TYPE):
    db = _db(ctx)
    return inr_balance(db.all_trades(), db.all_loans(), db.all_cash())


def _state(ctx: ContextTypes.DEFAULT_TYPE):
    return replay(_db(ctx).all_trades(), _db(ctx).all_capital())


def _balances(ctx: ContextTypes.DEFAULT_TYPE) -> dict:
    db = _db(ctx)
    return holdings_by_wallet(db.all_trades(), db.all_transfers(), db.all_loans(), db.all_capital())


def _wallet_balance(ctx: ContextTypes.DEFAULT_TYPE, chain: str, wallet: str):
    return _balances(ctx).get((chain, wallet))


def _ours_prompt(side: str, chain: str) -> str:
    name = CHAINS[chain][0]
    if side == "BUY":
        return f"BUY on {name}\n\nWhich of your addresses RECEIVED the USDT?\nPick one or type a new address:"
    return f"SELL on {name}\n\nWhich of your addresses did you SEND the USDT from?\nPick one or type a new address:"


def _other_prompt(side: str) -> str:
    who = "came FROM (counterparty)" if side == "BUY" else "was sent TO (counterparty)"
    return f"Address the USDT {who}?\nType it, or tap Skip."


SKIP_KB = InlineKeyboardMarkup([[InlineKeyboardButton("Skip", callback_data="skip"),
                                 InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])


async def got_chain(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    chain = q.data.split(":", 1)[1]
    t = ctx.user_data["t"]
    t["chain"] = chain
    await q.edit_message_text(_ours_prompt(t["side"], chain), reply_markup=_wallet_kb(ctx, chain, prefix="tw"))
    return OURS


async def _set_ours(update: Update, ctx: ContextTypes.DEFAULT_TYPE, addr: str) -> int:
    ctx.user_data["t"]["ours"] = addr
    text = f"Your wallet: {addr}\n\n" + _other_prompt(ctx.user_data["t"]["side"])
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=SKIP_KB)
    else:
        await update.message.reply_text(text, reply_markup=SKIP_KB)
    return OTHER


async def ours_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    idx = int(update.callback_query.data.split(":", 1)[1])
    return await _set_ours(update, ctx, ctx.user_data["x_choices"][idx])


async def ours_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    addr = update.message.text.strip()
    chain = ctx.user_data["t"]["chain"]
    if not valid_address(chain, addr):
        await update.message.reply_text(f"That isn't a valid {CHAINS[chain][0]} address. Try again:")
        return OURS
    return await _set_ours(update, ctx, addr)


async def other_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    addr = update.message.text.strip()
    t = ctx.user_data["t"]
    if not valid_address(t["chain"], addr):
        await update.message.reply_text(f"That isn't a valid {CHAINS[t['chain']][0]} address. "
                                        "Try again, or tap Skip.", reply_markup=SKIP_KB)
        return OTHER
    t["other"] = addr
    await update.message.reply_text("USDT amount?")
    return AMOUNT


async def other_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    ctx.user_data["t"]["other"] = ""
    await q.edit_message_text(f"Your wallet: {ctx.user_data['t']['ours']}\nCounterparty: —\n\nUSDT amount?")
    return AMOUNT


def _confirm_view(t: dict, wallet_bal=None) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data="save"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    text = (f"Confirm {t['side']}\n"
            f"Chain: {CHAINS[t['chain']][0]}\n"
            f"Your wallet: {t['ours']}\n"
            f"Counterparty: {t['other'] or '—'}\n"
            f"Amount: {fmt.usdt(t['usdt'])}\n"
            f"Price: {fmt.price(t['price'])}\n"
            f"Total: {fmt.inr(t['usdt'] * t['price'])}")
    if t["side"] == "SELL" and (wallet_bal or 0) < t["usdt"]:
        text += f"\n\n⚠️ This wallet only has {fmt.usdt(wallet_bal or 0)} in the ledger."
    return text, kb


async def got_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    value = parse_positive_decimal(update.message.text)
    if value is None:
        await update.message.reply_text("Enter a positive number, e.g. 1500 or 1500.50")
        return AMOUNT
    ctx.user_data["t"]["usdt"] = value
    await update.message.reply_text("Price in INR per USDT? (e.g. 89.25)")
    return PRICE


async def got_price(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    value = parse_positive_decimal(update.message.text)
    if value is None:
        await update.message.reply_text("Enter a positive price, e.g. 89.25")
        return PRICE
    t = ctx.user_data["t"]
    t["price"] = value
    text, kb = _confirm_view(t, _wallet_balance(ctx, t["chain"], t["ours"]))
    await update.message.reply_text(text, reply_markup=kb)
    return CONFIRM


async def save_trade(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    t = ctx.user_data.pop("t")
    ctx.user_data.pop("x_choices", None)
    db = _db(ctx)
    before = _wallet_balance(ctx, t["chain"], t["ours"])
    recv, send = (t["ours"], t["other"]) if t["side"] == "BUY" else (t["other"], t["ours"])
    trade_id = db.add_trade(_now(), t["side"], t["chain"], t["usdt"], t["price"], recv, send)
    after = _wallet_balance(ctx, t["chain"], t["ours"])
    state = replay(db.all_trades(), db.all_capital())
    lines = [f"✅ Saved #{trade_id}: {t['side']} {fmt.usdt(t['usdt'])} @ {fmt.price(t['price'])} "
             f"on {CHAINS[t['chain']][0]}"]
    if state.profit.get(trade_id):
        lines.append(f"Profit on this trade: {fmt.inr(state.profit[trade_id])}")
    if trade_id in state.shortfall:
        lines.append(f"ℹ️ {fmt.usdt(state.shortfall[trade_id])} sold ahead of buying — "
                     "profit is booked when you BUY to cover it.")
    if before is None:
        lines.append(f"🆕 New wallet {fmt.short_addr(t['ours'])}: {fmt.usdt(after)}")
    else:
        lines.append(f"Wallet {fmt.short_addr(t['ours'])}: {fmt.usdt(before)} → {fmt.usdt(after)}")
    lines.append(_position_line(state))
    lines.append(f"INR balance: {fmt.inr(_inr(ctx))}")
    await q.edit_message_text("\n".join(lines))
    return ConversationHandler.END


# ---------- transfer between own wallets ----------

def _wallet_kb(ctx: ContextTypes.DEFAULT_TYPE, chain: str, exclude: str | None = None,
               prefix: str = "xw", skip: str | None = None) -> InlineKeyboardMarkup:
    """Buttons for wallets already used on this chain, biggest balance first."""
    balances = _balances(ctx)
    wallets = [(w, b) for (c, w), b in sorted(balances.items(), key=lambda kv: -kv[1])
               if c == chain and w != exclude][:8]
    ctx.user_data["x_choices"] = [w for w, _ in wallets]
    rows = [[InlineKeyboardButton(f"{fmt.short_addr(w)} · {fmt.usdt(b)}", callback_data=f"{prefix}:{i}")]
            for i, (w, b) in enumerate(wallets)]
    last = [InlineKeyboardButton("✖ Cancel", callback_data="cancel")]
    if skip:
        last.insert(0, InlineKeyboardButton("Skip", callback_data=skip))
    rows.append(last)
    return InlineKeyboardMarkup(rows)


async def begin_transfer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    _reset(ctx)
    ctx.user_data["x"] = {}
    await update.effective_message.reply_text("TRANSFER — from which chain?", reply_markup=_chain_kb("xfc"))
    return T_FCHAIN


async def x_from_chain(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    chain = q.data.split(":", 1)[1]
    ctx.user_data["x"]["from_chain"] = chain
    await q.edit_message_text(f"From {CHAINS[chain][0]} — pick your wallet or type the address:",
                              reply_markup=_wallet_kb(ctx, chain))
    return T_FROM


async def _set_from(update: Update, ctx: ContextTypes.DEFAULT_TYPE, addr: str) -> int:
    x = ctx.user_data["x"]
    x["from"] = addr
    text = f"From {fmt.short_addr(addr)} ({CHAINS[x['from_chain']][0]})\n\nTo which chain?"
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=_chain_kb("xtc"))
    else:
        await update.message.reply_text(text, reply_markup=_chain_kb("xtc"))
    return T_TCHAIN


async def x_from_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    idx = int(update.callback_query.data.split(":", 1)[1])
    return await _set_from(update, ctx, ctx.user_data["x_choices"][idx])


async def x_from_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    addr = update.message.text.strip()
    chain = ctx.user_data["x"]["from_chain"]
    if not valid_address(chain, addr):
        await update.message.reply_text(f"That isn't a valid {CHAINS[chain][0]} address. Try again:")
        return T_FROM
    return await _set_from(update, ctx, addr)


async def x_to_chain(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    chain = q.data.split(":", 1)[1]
    x = ctx.user_data["x"]
    x["to_chain"] = chain
    exclude = x["from"] if chain == x["from_chain"] else None
    await q.edit_message_text(f"To {CHAINS[chain][0]} — pick your wallet or type the address:",
                              reply_markup=_wallet_kb(ctx, chain, exclude))
    return T_TO


async def _set_to(update: Update, ctx: ContextTypes.DEFAULT_TYPE, addr: str) -> int:
    x = ctx.user_data["x"]
    if x["to_chain"] == x["from_chain"] and addr == x["from"]:
        msg = "From and To are the same wallet. Choose a different destination:"
        if update.callback_query:
            await update.callback_query.message.reply_text(msg)
        else:
            await update.message.reply_text(msg)
        return T_TO
    x["to"] = addr
    text = "USDT amount to transfer?"
    if update.callback_query:
        await update.callback_query.edit_message_text(text)
    else:
        await update.message.reply_text(text)
    return T_AMT


async def x_to_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    idx = int(update.callback_query.data.split(":", 1)[1])
    return await _set_to(update, ctx, ctx.user_data["x_choices"][idx])


async def x_to_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    addr = update.message.text.strip()
    chain = ctx.user_data["x"]["to_chain"]
    if not valid_address(chain, addr):
        await update.message.reply_text(f"That isn't a valid {CHAINS[chain][0]} address. Try again:")
        return T_TO
    return await _set_to(update, ctx, addr)


async def x_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    value = parse_positive_decimal(update.message.text)
    if value is None:
        await update.message.reply_text("Enter a positive number, e.g. 1500")
        return T_AMT
    x = ctx.user_data["x"]
    x["usdt"] = value
    bal = _balances(ctx).get((x["from_chain"], x["from"]), 0)
    warn = (f"\n⚠️ Wallet balance in the ledger is only {fmt.usdt(bal)}." if value > bal else "")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data="xsave"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    await update.message.reply_text(
        f"Confirm TRANSFER\n"
        f"From: {x['from']} ({CHAINS[x['from_chain']][0]})\n"
        f"To: {x['to']} ({CHAINS[x['to_chain']][0]})\n"
        f"Amount: {fmt.usdt(value)}{warn}",
        reply_markup=kb,
    )
    return T_CONFIRM


async def x_save(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    x = ctx.user_data.pop("x")
    ctx.user_data.pop("x_choices", None)
    tid = _db(ctx).add_transfer(_now(), x["from_chain"], x["from"], x["to_chain"], x["to"], x["usdt"])
    await q.edit_message_text(
        f"✅ Saved transfer T{tid}: {fmt.usdt(x['usdt'])} "
        f"{fmt.short_addr(x['from'])} ({CHAINS[x['from_chain']][0]}) → "
        f"{fmt.short_addr(x['to'])} ({CHAINS[x['to_chain']][0]})\nProfit and total holdings unchanged."
    )
    return ConversationHandler.END


# ---------- borrow / repay / lend / collect ----------

KINDS = {
    #          title                  ask_person     prep    verb         wallet question
    "BORROW":  ("BORROW",             "Borrow from?", "from", "Borrowed",  "received it in"),
    "REPAY":   ("REPAY",              None,           "to",   "Repaid",    "are repaying from"),
    "LEND":    ("LEND",               "Lend to?",     "to",   "Lent",      "are sending from"),
    "COLLECT": ("COLLECT",            None,           "from", "Collected", "received it in"),
}
WE_OWE = ("BORROW", "REPAY")


def _amt(cur: str, v) -> str:
    return fmt.usdt(v) if cur == "USDT" else fmt.inr(v)


def _loan_desc(l: Loan) -> str:
    where = f" · {CHAINS[l.chain][0]} {fmt.short_addr(l.wallet)}" if l.wallet else ""
    return f"{l.kind} {KINDS[l.kind][2]} {l.person}: {_amt(l.currency, l.amount)}{where}"


def _balance_with(ctx: ContextTypes.DEFAULT_TYPE, kind: str, person: str, cur: str):
    loans = _db(ctx).all_loans()
    table = outstanding(loans) if kind in WE_OWE else receivables(loans)
    return table.get((person, cur), 0)


def _status_line(kind: str, person: str, cur: str, bal) -> str:
    if kind in WE_OWE:
        if bal > 0:
            return f"You owe {person}: {_amt(cur, bal)}"
        return f"✅ {person} fully settled ({cur})" if bal == 0 else f"⚠️ You overpaid {person} by {_amt(cur, -bal)}"
    if bal > 0:
        return f"{person} owes you: {_amt(cur, bal)}"
    return f"✅ {person} fully settled ({cur})" if bal == 0 else f"⚠️ Collected {_amt(cur, -bal)} more than {person} owed"


def _loan_chain_kb() -> InlineKeyboardMarkup:
    rows = [list(r) for r in _chain_kb("lch").inline_keyboard[:-1]]
    rows.append([InlineKeyboardButton("Skip wallet", callback_data="lskip"),
                 InlineKeyboardButton("✖ Cancel", callback_data="cancel")])
    return InlineKeyboardMarkup(rows)


def _reset(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    for key in ("t", "x", "l", "c", "o", "x_choices", "l_names", "r_choices"):
        ctx.user_data.pop(key, None)


async def _begin_new_loan(update: Update, ctx: ContextTypes.DEFAULT_TYPE, kind: str) -> int:
    _reset(ctx)
    ctx.user_data["l"] = {"kind": kind, "chain": None, "wallet": None}
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("💵 INR", callback_data="lc:INR"),
                                InlineKeyboardButton("🪙 USDT", callback_data="lc:USDT")],
                               [InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    await update.effective_message.reply_text(f"{kind} — INR or USDT?", reply_markup=kb)
    return L_CUR


async def begin_borrow(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    return await _begin_new_loan(update, ctx, "BORROW")


async def begin_lend(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    return await _begin_new_loan(update, ctx, "LEND")


async def l_currency(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    l = ctx.user_data["l"]
    l["currency"] = q.data.split(":", 1)[1]
    names = sorted({x.person for x in _db(ctx).all_loans()})[:8]
    ctx.user_data["l_names"] = names
    rows = [[InlineKeyboardButton(n, callback_data=f"lp:{i}")] for i, n in enumerate(names)]
    rows.append([InlineKeyboardButton("✖ Cancel", callback_data="cancel")])
    await q.edit_message_text(f"{l['kind']} {l['currency']}\n\n{KINDS[l['kind']][1]} Type the name"
                              + (" or pick one:" if names else ":"), reply_markup=InlineKeyboardMarkup(rows))
    return L_PERSON


async def _after_person(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    l = ctx.user_data["l"]
    who = f"{KINDS[l['kind']][2].capitalize()} {l['person']}"
    if l["currency"] == "USDT":
        text, kb, nxt = f"{who}\n\nWhich chain? (or Skip wallet)", _loan_chain_kb(), L_CHAIN
    else:
        return await _ask_loan_amount(update, ctx)
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=kb)
    else:
        await update.message.reply_text(text, reply_markup=kb)
    return nxt


async def l_person_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    idx = int(update.callback_query.data.split(":", 1)[1])
    ctx.user_data["l"]["person"] = ctx.user_data["l_names"][idx]
    return await _after_person(update, ctx)


async def l_person_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    name = " ".join(update.message.text.split())[:40]
    if not name:
        await update.message.reply_text("Type a name:")
        return L_PERSON
    existing = {n.lower(): n for n in ctx.user_data.get("l_names", [])}
    ctx.user_data["l"]["person"] = existing.get(name.lower(), name)
    return await _after_person(update, ctx)


async def l_chain(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    l = ctx.user_data["l"]
    l["chain"] = q.data.split(":", 1)[1]
    await q.edit_message_text(f"{CHAINS[l['chain']][0]} — which of your wallets {KINDS[l['kind']][4]}? "
                              "Pick, type an address, or Skip:",
                              reply_markup=_wallet_kb(ctx, l["chain"], prefix="lw", skip="lskip"))
    return L_WALLET


async def _ask_loan_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    l = ctx.user_data["l"]
    head = f"{l['kind']} {KINDS[l['kind']][2]} {l['person']}\n"
    if l["currency"] == "USDT":
        head += f"Wallet: {l['wallet']}\n" if l["wallet"] else "No wallet\n"
    extra = ""
    if l["kind"] in ("REPAY", "COLLECT"):
        extra = f" (balance {_amt(l['currency'], _balance_with(ctx, l['kind'], l['person'], l['currency']))})"
    text = f"{head}\n{l['currency']} amount{extra}?"
    if update.callback_query:
        await update.callback_query.edit_message_text(text)
    else:
        await update.message.reply_text(text)
    return L_AMT


async def l_wallet_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    idx = int(update.callback_query.data.split(":", 1)[1])
    ctx.user_data["l"]["wallet"] = ctx.user_data["x_choices"][idx]
    return await _ask_loan_amount(update, ctx)


async def l_wallet_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    addr = update.message.text.strip()
    chain = ctx.user_data["l"]["chain"]
    if not valid_address(chain, addr):
        await update.message.reply_text(f"That isn't a valid {CHAINS[chain][0]} address. Try again:")
        return L_WALLET
    ctx.user_data["l"]["wallet"] = addr
    return await _ask_loan_amount(update, ctx)


async def l_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    ctx.user_data["l"].update(chain=None, wallet=None)
    return await _ask_loan_amount(update, ctx)


async def l_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    value = parse_positive_decimal(update.message.text)
    if value is None:
        await update.message.reply_text("Enter a positive number, e.g. 50000")
        return L_AMT
    l = ctx.user_data["l"]
    l["amount"] = value
    cur = l["currency"]
    lines = [f"Confirm {l['kind']}",
             f"{KINDS[l['kind']][2].capitalize()}: {l['person']}",
             f"Amount: {_amt(cur, value)}"]
    if l["wallet"]:
        lines.append(f"Wallet: {l['wallet']} ({CHAINS[l['chain']][0]})")
    if l["kind"] in ("REPAY", "COLLECT"):
        bal = _balance_with(ctx, l["kind"], l["person"], cur)
        if value > bal:
            lines.append(f"\n⚠️ More than the balance ({_amt(cur, bal)}).")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data="lsave"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    await update.message.reply_text("\n".join(lines), reply_markup=kb)
    return L_CONFIRM


async def l_save(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    l = ctx.user_data.pop("l")
    _reset(ctx)
    db = _db(ctx)
    before = _wallet_balance(ctx, l["chain"], l["wallet"]) if l["wallet"] else None
    lid = db.add_loan(_now(), l["kind"], l["currency"], l["person"], l["chain"], l["wallet"], l["amount"])
    cur = l["currency"]
    lines = [f"✅ Saved L{lid}: {KINDS[l['kind']][3]} {_amt(cur, l['amount'])} {KINDS[l['kind']][2]} {l['person']}",
             _status_line(l["kind"], l["person"], cur, _balance_with(ctx, l["kind"], l["person"], cur))]
    if l["wallet"]:
        after = _wallet_balance(ctx, l["chain"], l["wallet"])
        if before is None:
            lines.append(f"🆕 New wallet {fmt.short_addr(l['wallet'])}: {fmt.usdt(after)}")
        else:
            lines.append(f"Wallet {fmt.short_addr(l['wallet'])}: {fmt.usdt(before)} → {fmt.usdt(after)}")
    if cur == "INR":
        lines.append(f"INR balance: {fmt.inr(_inr(ctx))}")
    await q.edit_message_text("\n".join(lines))
    return ConversationHandler.END


async def _begin_settle(update: Update, ctx: ContextTypes.DEFAULT_TYPE, kind: str) -> int:
    _reset(ctx)
    loans = _db(ctx).all_loans()
    table = outstanding(loans) if kind == "REPAY" else receivables(loans)
    items = [(k, v) for k, v in sorted(table.items()) if v > 0]
    if not items:
        await update.effective_message.reply_text(
            "You don't owe anyone. 🎉" if kind == "REPAY" else "Nobody owes you anything right now.")
        return ConversationHandler.END
    ctx.user_data["r_choices"] = [k for k, _ in items]
    ctx.user_data["r_kind"] = kind
    rows = [[InlineKeyboardButton(f"{p} · {_amt(c, v)}", callback_data=f"rp:{i}")]
            for i, ((p, c), v) in enumerate(items[:10])]
    rows.append([InlineKeyboardButton("✖ Cancel", callback_data="cancel")])
    question = "REPAY — who are you paying back?" if kind == "REPAY" else "COLLECT — who paid you back?"
    await update.effective_message.reply_text(question, reply_markup=InlineKeyboardMarkup(rows))
    return R_PICK


async def begin_repay(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    return await _begin_settle(update, ctx, "REPAY")


async def begin_collect(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    return await _begin_settle(update, ctx, "COLLECT")


async def r_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    person, cur = ctx.user_data["r_choices"][int(q.data.split(":", 1)[1])]
    kind = ctx.user_data.get("r_kind", "REPAY")
    ctx.user_data["l"] = {"kind": kind, "currency": cur, "person": person, "chain": None, "wallet": None}
    if cur == "USDT":
        await q.edit_message_text(f"{kind} {KINDS[kind][2]} {person} (USDT)\n\nWhich chain? (or Skip wallet)",
                                  reply_markup=_loan_chain_kb())
        return L_CHAIN
    return await _ask_loan_amount(update, ctx)


# ---------- INR deposit / withdraw ----------

async def begin_cash(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    _reset(ctx)
    ctx.user_data["c"] = {}
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ INR in", callback_data="ck:DEPOSIT"),
                                InlineKeyboardButton("➖ INR out", callback_data="ck:WITHDRAW")],
                               [InlineKeyboardButton("➕ USDT in", callback_data="uk:DEPOSIT"),
                                InlineKeyboardButton("➖ USDT out", callback_data="uk:WITHDRAW")],
                               [InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    await update.effective_message.reply_text(
        f"🏦 Own funds\nINR balance: {fmt.inr(_inr(ctx))}\nOwn USDT: {fmt.usdt(_state(ctx).inventory)}\n\n"
        "Are you putting your own money in, or taking it out?", reply_markup=kb)
    return C_KIND


async def c_kind(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    ctx.user_data["c"]["kind"] = q.data.split(":", 1)[1]
    await q.edit_message_text(f"{ctx.user_data['c']['kind']} — INR amount?")
    return C_AMT


async def c_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    value = parse_positive_decimal(update.message.text)
    if value is None:
        await update.message.reply_text("Enter a positive number, e.g. 500000")
        return C_AMT
    c = ctx.user_data["c"]
    c["amount"] = value
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Skip", callback_data="cnote_skip"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    await update.message.reply_text(f"{c['kind']} {fmt.inr(value)}\n\nRemarks? (e.g. capital from HDFC, "
                                    "personal expense) — type it or tap Skip.", reply_markup=kb)
    return C_NOTE


def _cash_confirm(c: dict) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data="csave"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    return (f"Confirm {c['kind']} {fmt.inr(c['amount'])}\nRemarks: {c.get('note') or '—'}", kb)


async def c_note(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    c = ctx.user_data["c"]
    c["note"] = " ".join(update.message.text.split())[:200]
    text, kb = _cash_confirm(c)
    await update.message.reply_text(text, reply_markup=kb)
    return C_CONFIRM


async def c_note_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    c = ctx.user_data["c"]
    c["note"] = None
    text, kb = _cash_confirm(c)
    await q.edit_message_text(text, reply_markup=kb)
    return C_CONFIRM


async def c_save(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    c = ctx.user_data.pop("c")
    cid = _db(ctx).add_cash(_now(), c["kind"], c["amount"], c.get("note"))
    remark = f" — {c['note']}" if c.get("note") else ""
    await q.edit_message_text(f"✅ Saved C{cid}: {c['kind']} {fmt.inr(c['amount'])}{remark}\n"
                              f"INR balance: {fmt.inr(_inr(ctx))}")
    return ConversationHandler.END


# ---------- own USDT deposit / withdraw ----------

def _own_desc(e: Capital) -> str:
    where = f" {CHAINS[e.chain][0]}" if e.chain else ""
    return f"OWN USDT {e.kind}{where} {fmt.usdt(e.usdt)} @ cost {fmt.inr(e.price_inr)}"


async def o_kind(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    _reset(ctx)
    kind = q.data.split(":", 1)[1]
    ctx.user_data["o"] = {"kind": kind}
    await q.edit_message_text(f"OWN USDT {kind} — which chain?", reply_markup=_chain_kb("uch"))
    return O_CHAIN


async def o_chain(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    o = ctx.user_data["o"]
    o["chain"] = q.data.split(":", 1)[1]
    verb = "holds this USDT" if o["kind"] == "DEPOSIT" else "is the USDT leaving"
    await q.edit_message_text(f"OWN USDT {o['kind']} on {CHAINS[o['chain']][0]}\n\n"
                              f"Which of your wallets {verb}? Pick one or type an address:",
                              reply_markup=_wallet_kb(ctx, o["chain"], prefix="uw"))
    return O_WALLET


async def o_wallet_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    ctx.user_data["o"]["wallet"] = ctx.user_data["x_choices"][int(q.data.split(":", 1)[1])]
    await q.edit_message_text(f"Wallet: {ctx.user_data['o']['wallet']}\n\nUSDT amount?")
    return O_AMT


async def o_wallet_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    addr = update.message.text.strip()
    chain = ctx.user_data["o"]["chain"]
    if not valid_address(chain, addr):
        await update.message.reply_text(f"That isn't a valid {CHAINS[chain][0]} address. Try again:")
        return O_WALLET
    ctx.user_data["o"]["wallet"] = addr
    await update.message.reply_text("USDT amount?")
    return O_AMT


async def _ask_own_note(update: Update, o: dict) -> int:
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Skip", callback_data="unote_skip"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    await update.message.reply_text("Remarks? Type it or tap Skip.", reply_markup=kb)
    return O_NOTE


async def o_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    value = parse_positive_decimal(update.message.text)
    if value is None:
        await update.message.reply_text("Enter a positive number, e.g. 1500")
        return O_AMT
    o = ctx.user_data["o"]
    o["usdt"] = value
    state = _state(ctx)
    if o["kind"] == "WITHDRAW" and state.inventory > 0:
        o["price"] = state.avg_cost              # own coins leave at average cost: no profit, no question
        return await _ask_own_note(update, o)
    await update.message.reply_text("Cost price in INR per USDT? (what you paid, e.g. 96)")
    return O_PRICE


async def o_price(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    value = parse_positive_decimal(update.message.text)
    if value is None:
        await update.message.reply_text("Enter a positive price, e.g. 96")
        return O_PRICE
    ctx.user_data["o"]["price"] = value
    return await _ask_own_note(update, ctx.user_data["o"])


def _own_confirm(ctx: ContextTypes.DEFAULT_TYPE) -> tuple[str, InlineKeyboardMarkup]:
    o = ctx.user_data["o"]
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data="usave"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    text = (f"Confirm OWN USDT {o['kind']}\nWallet: {o['wallet']} ({CHAINS[o['chain']][0]})\n"
            f"Amount: {fmt.usdt(o['usdt'])}\nCost price: {fmt.inr(o['price'])}\nRemarks: {o.get('note') or '—'}")
    if o["kind"] == "WITHDRAW":
        bal = _wallet_balance(ctx, o["chain"], o["wallet"]) or 0
        own = max(_state(ctx).inventory, 0)
        if o["usdt"] > bal:
            text += f"\n\n⚠️ This wallet only has {fmt.usdt(bal)} in the ledger."
        if o["usdt"] > own:
            text += f"\n\n⚠️ Only {fmt.usdt(own)} is your own. The rest is borrowed."
    return text, kb


async def o_note(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data["o"]["note"] = " ".join(update.message.text.split())[:200]
    text, kb = _own_confirm(ctx)
    await update.message.reply_text(text, reply_markup=kb)
    return O_CONFIRM


async def o_note_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    ctx.user_data["o"]["note"] = None
    text, kb = _own_confirm(ctx)
    await update.callback_query.edit_message_text(text, reply_markup=kb)
    return O_CONFIRM


async def o_save(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    o = ctx.user_data.pop("o")
    before = _wallet_balance(ctx, o["chain"], o["wallet"]) or 0
    uid = _db(ctx).add_capital(_now(), o["kind"], o["chain"], o["wallet"], o["usdt"], o["price"], o.get("note"))
    after = _wallet_balance(ctx, o["chain"], o["wallet"])
    state = _state(ctx)
    lines = [f"✅ Saved U{uid}: OWN USDT {o['kind']} {fmt.usdt(o['usdt'])} @ cost {fmt.inr(o['price'])}"
             + (f" — {o['note']}" if o.get("note") else "")]
    if state.profit.get(f"U{uid}"):
        lines.append(f"Profit booked on USDT you had sold ahead: {fmt.inr(state.profit[f'U{uid}'])}")
    lines.append(f"Wallet {fmt.short_addr(o['wallet'])}: {fmt.usdt(before)} → {fmt.usdt(after)}")
    lines.append(_position_line(state))
    await q.edit_message_text("\n".join(lines))
    return ConversationHandler.END


# ---------- /own <name> <price>: turn someone's borrow entries into own funds ----------

def _loans_as_own(loans: list[Loan], price) -> tuple[list[Capital], list[Cash]]:
    """Same dates, wallets and amounts. Money in = DEPOSIT, money out = WITHDRAW."""
    capital, cash = [], []
    for l in loans:
        kind = "DEPOSIT" if l.signed > 0 else "WITHDRAW"
        note = f"was L{l.id} {l.kind} {l.person}"
        if l.currency == "USDT":
            capital.append(Capital(-l.id, l.created_at, kind, l.chain, l.wallet, l.amount, price, note))
        else:
            cash.append(Cash(-l.id, l.created_at, kind, l.amount, note))
    return capital, cash


async def own(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    ctx.user_data.pop("own", None)
    args = ctx.args or []
    price = parse_positive_decimal(args[-1]) if len(args) >= 2 else None
    if price is None:
        await update.effective_message.reply_text(
            "Usage: /own Jason 96\n\nTurns every borrow/repay entry under that name into your own funds, at that "
            "cost price per USDT, and removes the name from your debts.")
        return
    name = " ".join(args[:-1])
    db = _db(ctx)
    loans = [l for l in db.all_loans() if l.person.lower() == name.lower()]
    if not loans:
        await update.effective_message.reply_text(f"No borrow/lend entries for {name}.")
        return
    trades, capital = db.all_trades(), db.all_capital()
    before = replay(trades, capital)
    new_capital, new_cash = _loans_as_own(loans, price)
    after = replay(trades, [*capital, *new_capital])
    ctx.user_data["own"] = {"ids": [l.id for l in loans], "price": price, "name": loans[0].person}
    lines = [f"Turn {loans[0].person}'s {len(loans)} entries into your own funds?", ""]
    lines += [f"L{l.id} {l.created_at:%d %b} {_loan_desc(l)}" for l in loans[:15]]
    if len(loans) > 15:
        lines.append(f"…and {len(loans) - 15} more")
    lines += ["", f"Cost price: {fmt.inr(price)} per USDT",
              f"Own USDT: {fmt.usdt(before.inventory)} → {fmt.usdt(after.inventory)}",
              f"All-time profit: {fmt.inr(sum(before.profit.values(), start=0))} → "
              f"{fmt.inr(sum(after.profit.values(), start=0))}",
              "Wallet and INR balances stay the same.", "", "A backup is sent to you first."]
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Yes, convert", callback_data="own:yes"),
                                InlineKeyboardButton("Keep as is", callback_data="own:no")]])
    await update.effective_message.reply_text("\n".join(lines), reply_markup=kb)


async def own_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    pending = ctx.user_data.pop("own", None)
    if q.data == "own:no":
        await q.edit_message_text("Nothing changed.")
        return
    db = _db(ctx)
    loans = [l for l in db.all_loans() if pending and l.id in pending["ids"]]
    if not loans or len(loans) != len(pending["ids"]):
        await q.edit_message_text("Those entries changed since you asked. Send /own again.")
        return
    await _send_backup(ctx, _cfg(ctx).owner_id, f"🗄 Backup before converting {pending['name']}'s entries.")
    capital, cash = _loans_as_own(loans, pending["price"])
    db.replace_loans([l.id for l in loans], capital, cash)
    state = _state(ctx)
    await q.edit_message_text(f"✅ {pending['name']} removed from your debts. {len(loans)} entries are now your own "
                              f"funds.\n{_position_line(state)}\n"
                              f"All-time profit: {fmt.inr(sum(state.profit.values(), start=0))}")


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    _reset(ctx)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text("Cancelled.")
    else:
        await update.effective_message.reply_text("Cancelled.", reply_markup=MENU)
    return ConversationHandler.END


# ---------- reports ----------

def _summary_text(title: str, s: PeriodSummary) -> str:
    return (
        f"{title}\n"
        f"Buys: {s.buys} | {fmt.usdt(s.buy_usdt)} | {fmt.inr(s.buy_inr)}"
        + (f" | avg {fmt.inr(s.avg_buy)}" if s.buy_usdt else "") + "\n"
        f"Sells: {s.sells} | {fmt.usdt(s.sell_usdt)} | {fmt.inr(s.sell_inr)}"
        + (f" | avg {fmt.inr(s.avg_sell)}" if s.sell_usdt else "") + "\n"
        f"Realized profit: {fmt.inr(s.profit)}"
    )


def _parse_month(args: list[str]) -> tuple[int, int] | None:
    if not args:
        now = _now()
        return now.year, now.month
    try:
        y, m = args[0].split("-")
        y, m = int(y), int(m)
        if 1 <= m <= 12:
            return y, m
    except ValueError:
        pass
    return None


async def today(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    trades, capital = _db(ctx).all_trades(), _db(ctx).all_capital()
    state = replay(trades, capital)
    start, end = day_range(_now().date())
    s = summarize(in_period(trades, start, end), state, in_period(capital, start, end))
    await update.effective_message.reply_text(_summary_text(f"📅 Today ({start:%d %b %Y})", s))


async def month(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    ym = _parse_month(ctx.args or [])
    if ym is None:
        await update.effective_message.reply_text("Usage: /month 2026-11")
        return
    trades, capital = _db(ctx).all_trades(), _db(ctx).all_capital()
    state = replay(trades, capital)
    start, end = month_range(*ym)
    s = summarize(in_period(trades, start, end), state, in_period(capital, start, end))
    await update.effective_message.reply_text(_summary_text(f"🗓 {start:%B %Y}", s))


async def pnl(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    trades, capital = _db(ctx).all_trades(), _db(ctx).all_capital()
    state = replay(trades, capital)
    now = _now()
    d0, d1 = day_range(now.date())
    m0, m1 = month_range(now.year, now.month)
    t_profit = summarize(in_period(trades, d0, d1), state, in_period(capital, d0, d1)).profit
    m_profit = summarize(in_period(trades, m0, m1), state, in_period(capital, m0, m1)).profit
    a_profit = sum(state.profit.values(), start=0)
    await update.effective_message.reply_text(
        "📈 Realized profit\n"
        f"Today: {fmt.inr(t_profit)}\n"
        f"{now:%B}: {fmt.inr(m_profit)}\n"
        f"All time: {fmt.inr(a_profit)}\n\n"
        f"{_position_line(state)}\n"
        f"INR balance: {fmt.inr(_inr(ctx))}"
    )


async def holdings(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    db = _db(ctx)
    trades, transfers, loans, capital = db.all_trades(), db.all_transfers(), db.all_loans(), db.all_capital()
    state = replay(trades, capital)
    per_chain = holdings_by_chain(trades, transfers, loans, capital)
    per_wallet = holdings_by_wallet(trades, transfers, loans, capital)
    debts, owed_to_me = outstanding(loans), receivables(loans)
    cash = _inr(ctx)
    lines = ["💼 Holdings (in your wallets)"]
    for code, (name, _) in CHAINS.items():
        lines.append(f"\n{name}: {fmt.usdt(per_chain.get(code, 0))}")
        for (chain, wallet), bal in sorted(per_wallet.items(), key=lambda kv: -kv[1]):
            if chain == code and bal != 0:
                lines.append(f"   {fmt.short_addr(wallet)}  {fmt.usdt(bal)}")
    lines.append(f"\nIn wallets: {fmt.usdt(sum(per_wallet.values(), start=0))}")
    lines.append(f"INR balance: {fmt.inr(cash)}")
    if debts:
        lines.append("\n🤝 You owe")
        lines += [f"   {p}: {_amt(c, a)}" for (p, c), a in sorted(debts.items())]
    if owed_to_me:
        lines.append("\n➡️ Owed to you")
        lines += [f"   {p}: {_amt(c, a)}" for (p, c), a in sorted(owed_to_me.items())]
    if debts or owed_to_me:
        net_inr = cash - sum((a for (_, c), a in debts.items() if c == "INR"), start=0) \
            + sum((a for (_, c), a in owed_to_me.items() if c == "INR"), start=0)
        lines.append(f"\nOwn USDT (after debts & loans): {fmt.usdt(state.inventory)}")
        lines.append(f"Own INR (after debts & loans): {fmt.inr(net_inr)}")
    lines.append(_position_line(state))
    if any(v < 0 for v in per_wallet.values()):
        lines.append("\n⚠️ A negative wallet means more was sent from it than received into it "
                     "(e.g. you moved funds between your own wallets, or a BUY is missing).")
    await update.effective_message.reply_text("\n".join(lines))


async def history(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    n = 10
    if ctx.args and ctx.args[0].isdigit():
        n = max(1, min(50, int(ctx.args[0])))
    db = _db(ctx)
    trades, transfers, loans, cash = db.all_trades(), db.all_transfers(), db.all_loans(), db.all_cash()
    capital = db.all_capital()
    if not (trades or transfers or loans or cash or capital):
        await update.effective_message.reply_text("No entries yet.")
        return
    state = replay(trades, capital)
    entries = sorted([*trades, *transfers, *loans, *cash, *capital], key=lambda e: e.created_at)[-n:]
    lines = [f"📜 Last {len(entries)} entries"]
    for e in reversed(entries):
        if isinstance(e, Capital):
            pl = state.profit.get(f"U{e.id}")
            lines.append(f"U{e.id} {e.created_at:%d %b %H:%M} {_own_desc(e)}"
                         + (f" | P&L {fmt.inr(pl)}" if pl else "")
                         + (f"\n   wallet {fmt.short_addr(e.wallet)}" if e.wallet else "")
                         + (f"\n   {e.note}" if e.note else ""))
            continue
        if isinstance(e, Cash):
            lines.append(f"C{e.id} {e.created_at:%d %b %H:%M} INR {e.kind} {fmt.inr(e.amount)}"
                         + (f"\n   {e.note}" if e.note else ""))
            continue
        if isinstance(e, Loan):
            lines.append(f"L{e.id} {e.created_at:%d %b %H:%M} {_loan_desc(e)}")
            continue
        if isinstance(e, Transfer):
            lines.append(f"T{e.id} {e.created_at:%d %b %H:%M} TRANSFER {fmt.usdt(e.usdt)}\n"
                         f"   {fmt.short_addr(e.from_address)} ({CHAINS[e.from_chain][0]}) → "
                         f"{fmt.short_addr(e.to_address)} ({CHAINS[e.to_chain][0]})")
            continue
        line = (f"#{e.id} {e.created_at:%d %b %H:%M} {e.side} {CHAINS[e.chain][0]} "
                f"{fmt.usdt(e.usdt)} @ {fmt.price(e.price_inr)} = {fmt.inr(e.inr)}")
        if state.profit.get(e.id):
            line += f" | P&L {fmt.inr(state.profit[e.id])}"
        cp = e.sending_address if e.side == "BUY" else e.receiving_address
        line += f"\n   wallet {fmt.short_addr(our_wallet(e))}" + (f" · counterparty {fmt.short_addr(cp)}" if cp else "")
        lines.append(line)
    await update.effective_message.reply_text("\n".join(lines))


# ---------- export / statements ----------

def build_statement(ctx_or_app_data: dict, label: str) -> tuple[str, str]:
    db: Database = ctx_or_app_data["db"]
    cfg: Config = ctx_or_app_data["config"]
    trades, transfers, loans, cash = db.all_trades(), db.all_transfers(), db.all_loans(), db.all_cash()
    capital = db.all_capital()
    state = replay(trades, capital)
    period_u = capital
    if label == "all":
        period, period_x, period_l, period_c = trades, transfers, loans, cash
    else:
        y, m = map(int, label.split("-"))
        start, end = month_range(y, m)
        period = in_period(trades, start, end)
        period_x = [x for x in transfers if start <= x.created_at < end]
        period_l = [l for l in loans if start <= l.created_at < end]
        period_c = [c for c in cash if start <= c.created_at < end]
        period_u = in_period(capital, start, end)
    return write_statement(period, state, cfg.reports_dir, label, period_x, period_l, outstanding(loans),
                           receivables(loans), period_c, period_u)


async def export(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if ctx.args and ctx.args[0].lower() == "all":
        label = "all"
    else:
        ym = _parse_month(ctx.args or [])
        if ym is None:
            await update.effective_message.reply_text("Usage: /export 2026-11  or  /export all")
            return
        label = f"{ym[0]:04d}-{ym[1]:02d}"
    csv_path, xlsx_path = build_statement(ctx.bot_data, label)
    msg = update.effective_message
    with open(xlsx_path, "rb") as f:
        await msg.reply_document(f, caption=f"Statement {label} (saved on server)")
    with open(csv_path, "rb") as f:
        await msg.reply_document(f)


async def monthly_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs on the 1st of each month: saves last month's statement and sends it to the owner."""
    first = _now().replace(day=1)
    prev = first - timedelta(days=1)
    label = f"{prev.year:04d}-{prev.month:02d}"
    csv_path, xlsx_path = build_statement(ctx.bot_data, label)
    owner = ctx.bot_data["config"].owner_id
    with open(xlsx_path, "rb") as f:
        await ctx.bot.send_document(owner, f, caption=f"Monthly statement {label}")


# ---------- delete any entry / undo last ----------

PREFIX = {"trade": "#", "transfer": "T", "loan": "L", "cash": "C", "capital": "U"}


def _entry_desc(kind: str, e) -> str:
    when = f"({e.created_at:%d %b %H:%M})"
    if kind == "trade":
        return f"#{e.id} {e.side} {CHAINS[e.chain][0]} {fmt.usdt(e.usdt)} @ {fmt.price(e.price_inr)} {when}"
    if kind == "transfer":
        return (f"T{e.id} TRANSFER {fmt.usdt(e.usdt)} {fmt.short_addr(e.from_address)} → "
                f"{fmt.short_addr(e.to_address)} {when}")
    if kind == "loan":
        return f"L{e.id} {_loan_desc(e)} {when}"
    if kind == "capital":
        return f"U{e.id} {_own_desc(e)}" + (f" — {e.note}" if e.note else "") + f" {when}"
    return f"C{e.id} INR {e.kind} {fmt.inr(e.amount)}" + (f" — {e.note}" if e.note else "") + f" {when}"


def parse_entry_ref(ref: str) -> tuple[str, int] | None:
    """'12' / '#12' -> trade 12, 'T1' -> transfer, 'L3' -> loan, 'C2' -> INR deposit/withdrawal."""
    ref = ref.strip().upper()
    kinds = {"#": "trade", "T": "transfer", "L": "loan", "C": "cash", "U": "capital"}
    kind = "trade"
    if ref and ref[0] in kinds:
        kind, ref = kinds[ref[0]], ref[1:]
    return (kind, int(ref)) if ref.isdigit() else None


def _delete_kb(kind: str, entry_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Delete it", callback_data=f"del:{kind}:{entry_id}"),
                                  InlineKeyboardButton("Keep", callback_data="del:no")]])


async def delete(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    parsed = parse_entry_ref(ctx.args[0]) if ctx.args else None
    if parsed is None:
        await update.effective_message.reply_text(
            "Usage: /delete 12 (trade #12), /delete T1 (transfer), /delete L3 (borrow/lend), "
            "/delete C2 (INR deposit/withdraw), /delete U1 (own USDT). Numbers are shown in 📜 History.")
        return
    kind, entry_id = parsed
    e = _db(ctx).get_entry(kind, entry_id)
    if e is None:
        await update.effective_message.reply_text(f"No entry {PREFIX[kind]}{entry_id}.")
        return
    await update.effective_message.reply_text(
        f"Delete this entry?\n{_entry_desc(kind, e)}\n\nProfit and balances will be recalculated.",
        reply_markup=_delete_kb(kind, entry_id))


async def undo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    last = _db(ctx).last_entry()
    if last is None:
        await update.effective_message.reply_text("Nothing to undo.")
        return
    kind, e = last
    await update.effective_message.reply_text(f"Delete last entry?\n{_entry_desc(kind, e)}",
                                              reply_markup=_delete_kb(kind, e.id))


async def delete_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    parts = q.data.split(":")
    if parts[1] == "no":
        await q.edit_message_text("Kept.")
        return
    kind, entry_id = parts[1], int(parts[2])
    db = _db(ctx)
    if db.get_entry(kind, entry_id) is None:
        await q.edit_message_text("Already deleted.")
        return
    db.delete_entry(kind, entry_id)
    await q.edit_message_text(f"Deleted {PREFIX[kind]}{entry_id}.")


# ---------- scheduled: daily summary, weekly backup ----------

async def daily_summary_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """11 pm IST: today's numbers, sent only if anything was recorded today."""
    db = _db(ctx)
    trades = db.all_trades()
    start, end = day_range(_now().date())
    capital = db.all_capital()
    others = [e for e in [*db.all_transfers(), *db.all_loans(), *db.all_cash(), *capital] if start <= e.created_at < end]
    today_trades = in_period(trades, start, end)
    if not today_trades and not others:
        return
    state = replay(trades, capital)
    text = (_summary_text(f"🌙 Daily summary {start:%d %b %Y}", summarize(today_trades, state, in_period(capital, start, end)))
            + f"\nOther entries today: {len(others)}\n\n{_position_line(state)}\nINR balance: {fmt.inr(_inr(ctx))}")
    await ctx.bot.send_message(_cfg(ctx).owner_id, text)


async def _send_backup(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, caption: str) -> None:
    import os
    import tempfile
    stamp = _now().strftime("%Y-%m-%d_%H%M")
    path = os.path.join(tempfile.gettempdir(), f"ledger_backup_{stamp}.db")
    _db(ctx).snapshot(path)
    try:
        with open(path, "rb") as f:
            await ctx.bot.send_document(chat_id, f, filename=f"ledger_backup_{stamp}.db", caption=caption)
    finally:
        os.remove(path)


async def weekly_backup_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_backup(ctx, _cfg(ctx).owner_id,
                       "🗄 Weekly backup of your full ledger. Keep this file — it restores everything.")


async def backup(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_backup(ctx, update.effective_chat.id, "🗄 Backup of your full ledger.")


# ---------- errors: never fail silently ----------

async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Handler error", exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                f"⚠️ Something went wrong: {type(ctx.error).__name__}. Details are in the server logs.")
        except Exception:
            pass


# ---------- wiring ----------

def register(app: Application) -> None:
    app.add_error_handler(on_error)
    app.add_handler(TypeHandler(Update, owner_gate), group=-1)

    text = filters.TEXT & ~filters.COMMAND & ~filters.Text([*MENU_TEXTS, BTN_CASH_OLD])
    # One conversation for trades and transfers, so starting one resets the other.
    conv = ConversationHandler(
        entry_points=[
            CommandHandler(["buy", "sell"], begin_trade),
            MessageHandler(filters.Text([BTN_BUY, BTN_SELL]), begin_trade),
            CommandHandler("transfer", begin_transfer),
            MessageHandler(filters.Text([BTN_TRANSFER]), begin_transfer),
            CommandHandler("borrow", begin_borrow),
            MessageHandler(filters.Text([BTN_BORROW]), begin_borrow),
            CommandHandler("repay", begin_repay),
            MessageHandler(filters.Text([BTN_REPAY]), begin_repay),
            CommandHandler("lend", begin_lend),
            MessageHandler(filters.Text([BTN_LEND]), begin_lend),
            CommandHandler("collect", begin_collect),
            MessageHandler(filters.Text([BTN_COLLECT]), begin_collect),
            CommandHandler(["funds", "inr"], begin_cash),
            MessageHandler(filters.Text([BTN_CASH, BTN_CASH_OLD]), begin_cash),
        ],
        states={
            CHAIN: [CallbackQueryHandler(got_chain, pattern=r"^chain:")],
            AMOUNT: [MessageHandler(text, got_amount)],
            PRICE: [MessageHandler(text, got_price)],
            OURS: [CallbackQueryHandler(ours_pick, pattern=r"^tw:"), MessageHandler(text, ours_text)],
            OTHER: [CallbackQueryHandler(other_skip, pattern=r"^skip$"), MessageHandler(text, other_text)],
            CONFIRM: [CallbackQueryHandler(save_trade, pattern=r"^save$")],
            T_FCHAIN: [CallbackQueryHandler(x_from_chain, pattern=r"^xfc:")],
            T_FROM: [CallbackQueryHandler(x_from_pick, pattern=r"^xw:"), MessageHandler(text, x_from_text)],
            T_TCHAIN: [CallbackQueryHandler(x_to_chain, pattern=r"^xtc:")],
            T_TO: [CallbackQueryHandler(x_to_pick, pattern=r"^xw:"), MessageHandler(text, x_to_text)],
            T_AMT: [MessageHandler(text, x_amount)],
            T_CONFIRM: [CallbackQueryHandler(x_save, pattern=r"^xsave$")],
            L_CUR: [CallbackQueryHandler(l_currency, pattern=r"^lc:")],
            L_PERSON: [CallbackQueryHandler(l_person_pick, pattern=r"^lp:"), MessageHandler(text, l_person_text)],
            L_CHAIN: [CallbackQueryHandler(l_chain, pattern=r"^lch:"), CallbackQueryHandler(l_skip, pattern=r"^lskip$")],
            L_WALLET: [CallbackQueryHandler(l_wallet_pick, pattern=r"^lw:"),
                       CallbackQueryHandler(l_skip, pattern=r"^lskip$"), MessageHandler(text, l_wallet_text)],
            L_AMT: [MessageHandler(text, l_amount)],
            L_CONFIRM: [CallbackQueryHandler(l_save, pattern=r"^lsave$")],
            R_PICK: [CallbackQueryHandler(r_pick, pattern=r"^rp:")],
            C_KIND: [CallbackQueryHandler(c_kind, pattern=r"^ck:"), CallbackQueryHandler(o_kind, pattern=r"^uk:")],
            O_CHAIN: [CallbackQueryHandler(o_chain, pattern=r"^uch:")],
            O_WALLET: [CallbackQueryHandler(o_wallet_pick, pattern=r"^uw:"), MessageHandler(text, o_wallet_text)],
            O_AMT: [MessageHandler(text, o_amount)],
            O_PRICE: [MessageHandler(text, o_price)],
            O_NOTE: [CallbackQueryHandler(o_note_skip, pattern=r"^unote_skip$"), MessageHandler(text, o_note)],
            O_CONFIRM: [CallbackQueryHandler(o_save, pattern=r"^usave$")],
            C_AMT: [MessageHandler(text, c_amount)],
            C_NOTE: [CallbackQueryHandler(c_note_skip, pattern=r"^cnote_skip$"), MessageHandler(text, c_note)],
            C_CONFIRM: [CallbackQueryHandler(c_save, pattern=r"^csave$")],
        },
        fallbacks=[CommandHandler("cancel", cancel), CallbackQueryHandler(cancel, pattern=r"^cancel$")],
        allow_reentry=True,
    )
    app.add_handler(conv)

    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("today", today))
    app.add_handler(CommandHandler("month", month))
    app.add_handler(CommandHandler("pnl", pnl))
    app.add_handler(CommandHandler("holdings", holdings))
    app.add_handler(CommandHandler("history", history))
    app.add_handler(CommandHandler("export", export))
    app.add_handler(CommandHandler("undo", undo))
    app.add_handler(CommandHandler("delete", delete))
    app.add_handler(CommandHandler("backup", backup))
    app.add_handler(CommandHandler("own", own))
    app.add_handler(CallbackQueryHandler(own_confirm, pattern=r"^own:"))
    app.add_handler(CallbackQueryHandler(delete_confirm, pattern=r"^del:"))
    app.add_handler(MessageHandler(filters.Text([BTN_TODAY]), today))
    app.add_handler(MessageHandler(filters.Text([BTN_PNL]), pnl))
    app.add_handler(MessageHandler(filters.Text([BTN_HOLD]), holdings))
    app.add_handler(MessageHandler(filters.Text([BTN_HIST]), history))
