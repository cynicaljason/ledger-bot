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
    PeriodSummary, Transfer, day_range, holdings_by_chain, holdings_by_wallet, in_period, inr_balance, our_wallet, outstanding, Loan, month_range, replay, summarize,
)
from .reports import write_statement
from .validators import CHAINS, parse_positive_decimal, valid_address

logger = logging.getLogger(__name__)

CHAIN, AMOUNT, PRICE, OURS, OTHER, CONFIRM = range(6)
T_FCHAIN, T_FROM, T_TCHAIN, T_TO, T_AMT, T_CONFIRM = range(10, 16)
L_CUR, L_PERSON, L_CHAIN, L_WALLET, L_AMT, L_CONFIRM, R_PICK = range(20, 27)

BTN_BUY, BTN_SELL, BTN_TRANSFER = "🟢 BUY", "🔴 SELL", "🔁 Transfer"
BTN_HOLD, BTN_TODAY, BTN_MONTH, BTN_PNL = "💼 Holdings", "📅 Today", "🗓 Month", "📈 P&L"
BTN_HIST, BTN_EXPORT = "📜 History", "📤 Export"
BTN_BORROW, BTN_REPAY = "🤝 Borrow", "💸 Repay"

MENU = ReplyKeyboardMarkup(
    [[BTN_BUY, BTN_SELL, BTN_TRANSFER], [BTN_BORROW, BTN_REPAY], [BTN_HOLD, BTN_PNL], [BTN_TODAY, BTN_MONTH], [BTN_HIST, BTN_EXPORT]],
    resize_keyboard=True,
)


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
        "BORROW / REPAY = money borrowed from someone (INR or USDT); shows what you owe.\n\n"
        "Commands: /buy /sell /transfer /borrow /repay /holdings /pnl /today /month [YYYY-MM] "
        "/history [n] /export [YYYY-MM|all] /undo /cancel",
        reply_markup=MENU,
    )


# ---------- trade entry conversation ----------

async def begin_trade(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").lower()
    side = "BUY" if "buy" in text else "SELL"
    for key in ("x", "l"):
        ctx.user_data.pop(key, None)
    ctx.user_data["t"] = {"side": side, "other": ""}
    await update.effective_message.reply_text(f"{side} — choose chain:", reply_markup=_chain_kb("chain"))
    return CHAIN


def _balances(ctx: ContextTypes.DEFAULT_TYPE) -> dict:
    db = _db(ctx)
    return holdings_by_wallet(db.all_trades(), db.all_transfers(), db.all_loans())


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
    state = replay(db.all_trades())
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
    lines.append(f"INR balance: {fmt.inr(inr_balance(db.all_trades(), db.all_loans()))}")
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
    for key in ("t", "l"):
        ctx.user_data.pop(key, None)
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


# ---------- borrow / repay ----------

def _amt(cur: str, v) -> str:
    return fmt.usdt(v) if cur == "USDT" else fmt.inr(v)


def _loan_desc(l: Loan) -> str:
    verb = "BORROW from" if l.kind == "BORROW" else "REPAY to"
    where = f" · {CHAINS[l.chain][0]} {fmt.short_addr(l.wallet)}" if l.wallet else ""
    return f"{verb} {l.person}: {_amt(l.currency, l.amount)}{where}"


def _owed(ctx: ContextTypes.DEFAULT_TYPE, person: str, cur: str):
    return outstanding(_db(ctx).all_loans()).get((person, cur), 0)


def _loan_chain_kb() -> InlineKeyboardMarkup:
    kb = _chain_kb("lch").inline_keyboard
    rows = [list(r) for r in kb[:-1]]
    rows.append([InlineKeyboardButton("Skip wallet", callback_data="lskip"),
                 InlineKeyboardButton("✖ Cancel", callback_data="cancel")])
    return InlineKeyboardMarkup(rows)


async def begin_borrow(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    for key in ("t", "x"):
        ctx.user_data.pop(key, None)
    ctx.user_data["l"] = {"kind": "BORROW", "chain": None, "wallet": None}
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("💵 INR", callback_data="lc:INR"),
                                InlineKeyboardButton("🪙 USDT", callback_data="lc:USDT")],
                               [InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    await update.effective_message.reply_text("BORROW — INR or USDT?", reply_markup=kb)
    return L_CUR


async def l_currency(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    ctx.user_data["l"]["currency"] = q.data.split(":", 1)[1]
    names = sorted({l.person for l in _db(ctx).all_loans()})[:8]
    ctx.user_data["l_names"] = names
    rows = [[InlineKeyboardButton(n, callback_data=f"lp:{i}")] for i, n in enumerate(names)]
    rows.append([InlineKeyboardButton("✖ Cancel", callback_data="cancel")])
    await q.edit_message_text(f"BORROW {ctx.user_data['l']['currency']}\n\nBorrow from? Type the name"
                              + (" or pick one:" if names else ":"), reply_markup=InlineKeyboardMarkup(rows))
    return L_PERSON


async def _after_person(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    l = ctx.user_data["l"]
    if l["currency"] == "USDT":
        text, kb, nxt = (f"From {l['person']}\n\nWhich chain did the USDT arrive on? "
                         "(or Skip wallet)"), _loan_chain_kb(), L_CHAIN
    else:
        text, kb, nxt = f"From {l['person']}\n\nINR amount?", None, L_AMT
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
    # reuse the existing spelling if the name matches ignoring case
    existing = {n.lower(): n for n in ctx.user_data.get("l_names", [])}
    ctx.user_data["l"]["person"] = existing.get(name.lower(), name)
    return await _after_person(update, ctx)


async def l_chain(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    l = ctx.user_data["l"]
    l["chain"] = q.data.split(":", 1)[1]
    verb = "received it in" if l["kind"] == "BORROW" else "are repaying from"
    await q.edit_message_text(f"{CHAINS[l['chain']][0]} — which of your wallets {verb}? "
                              "Pick, type an address, or Skip:",
                              reply_markup=_wallet_kb(ctx, l["chain"], prefix="lw", skip="lskip"))
    return L_WALLET


async def _ask_loan_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    l = ctx.user_data["l"]
    where = f"Wallet: {l['wallet']}\n\n" if l["wallet"] else "No wallet\n\n"
    extra = ""
    if l["kind"] == "REPAY":
        extra = f" (you owe {_amt(l['currency'], _owed(ctx, l['person'], l['currency']))})"
    text = f"{where}{l['currency']} amount{extra}?"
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
             f"{'From' if l['kind'] == 'BORROW' else 'To'}: {l['person']}",
             f"Amount: {_amt(cur, value)}"]
    if l["wallet"]:
        lines.append(f"Wallet: {l['wallet']} ({CHAINS[l['chain']][0]})")
    if l["kind"] == "REPAY":
        owed = _owed(ctx, l["person"], cur)
        if value > owed:
            lines.append(f"\n⚠️ More than you owe ({_amt(cur, owed)}).")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data="lsave"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    await update.message.reply_text("\n".join(lines), reply_markup=kb)
    return L_CONFIRM


async def l_save(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    l = ctx.user_data.pop("l")
    for key in ("l_names", "r_choices", "x_choices"):
        ctx.user_data.pop(key, None)
    db = _db(ctx)
    before = _wallet_balance(ctx, l["chain"], l["wallet"]) if l["wallet"] else None
    lid = db.add_loan(_now(), l["kind"], l["currency"], l["person"], l["chain"], l["wallet"], l["amount"])
    cur = l["currency"]
    owed = _owed(ctx, l["person"], cur)
    verb = "Borrowed" if l["kind"] == "BORROW" else "Repaid"
    prep = "from" if l["kind"] == "BORROW" else "to"
    lines = [f"✅ Saved L{lid}: {verb} {_amt(cur, l['amount'])} {prep} {l['person']}"]
    lines.append(f"You owe {l['person']}: {_amt(cur, owed)}" if owed > 0
                 else f"✅ {l['person']} fully settled ({cur})" if owed == 0
                 else f"⚠️ You overpaid {l['person']} by {_amt(cur, -owed)}")
    if l["wallet"]:
        after = _wallet_balance(ctx, l["chain"], l["wallet"])
        if before is None:
            lines.append(f"🆕 New wallet {fmt.short_addr(l['wallet'])}: {fmt.usdt(after)}")
        else:
            lines.append(f"Wallet {fmt.short_addr(l['wallet'])}: {fmt.usdt(before)} → {fmt.usdt(after)}")
    if cur == "INR":
        lines.append(f"INR balance: {fmt.inr(inr_balance(db.all_trades(), db.all_loans()))}")
    await q.edit_message_text("\n".join(lines))
    return ConversationHandler.END


async def begin_repay(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    for key in ("t", "x", "l"):
        ctx.user_data.pop(key, None)
    debts = [(k, v) for k, v in sorted(outstanding(_db(ctx).all_loans()).items()) if v > 0]
    if not debts:
        await update.effective_message.reply_text("You don't owe anyone. 🎉")
        return ConversationHandler.END
    ctx.user_data["r_choices"] = [k for k, _ in debts]
    rows = [[InlineKeyboardButton(f"{p} · {_amt(c, v)}", callback_data=f"rp:{i}")]
            for i, ((p, c), v) in enumerate(debts[:10])]
    rows.append([InlineKeyboardButton("✖ Cancel", callback_data="cancel")])
    await update.effective_message.reply_text("REPAY — who are you paying back?",
                                              reply_markup=InlineKeyboardMarkup(rows))
    return R_PICK


async def r_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    person, cur = ctx.user_data["r_choices"][int(q.data.split(":", 1)[1])]
    ctx.user_data["l"] = {"kind": "REPAY", "currency": cur, "person": person, "chain": None, "wallet": None}
    if cur == "USDT":
        await q.edit_message_text(f"Repay {person} (USDT)\n\nWhich chain are you sending from? (or Skip wallet)",
                                  reply_markup=_loan_chain_kb())
        return L_CHAIN
    return await _ask_loan_amount(update, ctx)


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    for key in ("t", "x", "x_choices", "l", "l_names", "r_choices"):
        ctx.user_data.pop(key, None)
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
    trades = _db(ctx).all_trades()
    state = replay(trades)
    start, end = day_range(_now().date())
    s = summarize(in_period(trades, start, end), state)
    await update.effective_message.reply_text(_summary_text(f"📅 Today ({start:%d %b %Y})", s))


async def month(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    ym = _parse_month(ctx.args or [])
    if ym is None:
        await update.effective_message.reply_text("Usage: /month 2026-11")
        return
    trades = _db(ctx).all_trades()
    state = replay(trades)
    start, end = month_range(*ym)
    s = summarize(in_period(trades, start, end), state)
    await update.effective_message.reply_text(_summary_text(f"🗓 {start:%B %Y}", s))


async def pnl(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    trades = _db(ctx).all_trades()
    state = replay(trades)
    now = _now()
    d0, d1 = day_range(now.date())
    m0, m1 = month_range(now.year, now.month)
    t_profit = summarize(in_period(trades, d0, d1), state).profit
    m_profit = summarize(in_period(trades, m0, m1), state).profit
    a_profit = sum(state.profit.values(), start=0)
    await update.effective_message.reply_text(
        "📈 Realized profit\n"
        f"Today: {fmt.inr(t_profit)}\n"
        f"{now:%B}: {fmt.inr(m_profit)}\n"
        f"All time: {fmt.inr(a_profit)}\n\n"
        f"{_position_line(state)}\n"
        f"INR balance: {fmt.inr(inr_balance(trades, _db(ctx).all_loans()))}"
    )


async def holdings(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    db = _db(ctx)
    trades, transfers, loans = db.all_trades(), db.all_transfers(), db.all_loans()
    state = replay(trades)
    per_chain = holdings_by_chain(trades, transfers, loans)
    per_wallet = holdings_by_wallet(trades, transfers, loans)
    debts = outstanding(loans)
    lines = ["💼 Holdings (in your wallets)"]
    for code, (name, _) in CHAINS.items():
        lines.append(f"\n{name}: {fmt.usdt(per_chain.get(code, 0))}")
        for (chain, wallet), bal in sorted(per_wallet.items(), key=lambda kv: -kv[1]):
            if chain == code and bal != 0:
                lines.append(f"   {fmt.short_addr(wallet)}  {fmt.usdt(bal)}")
    owed_usdt = sum((v for (_, c), v in debts.items() if c == "USDT"), start=0)
    owed_inr = sum((v for (_, c), v in debts.items() if c == "INR"), start=0)
    lines.append(f"\nIn wallets: {fmt.usdt(sum(per_wallet.values(), start=0))}")
    lines.append(f"INR balance: {fmt.inr(inr_balance(trades, loans))}")
    if debts:
        lines.append("\n🤝 You owe")
        for (person, cur), amt in sorted(debts.items()):
            lines.append(f"   {person}: {fmt.usdt(amt) if cur == 'USDT' else fmt.inr(amt)}")
        lines.append(f"\nOwn USDT (excluding borrowed): {fmt.usdt(state.inventory)}")
        lines.append(f"Own INR (excluding borrowed): {fmt.inr(inr_balance(trades, loans) - owed_inr)}")
    lines.append(_position_line(state))
    if any(v < 0 for v in per_wallet.values()):
        lines.append("\n⚠️ A negative wallet means more was sent from it than received into it "
                     "(e.g. you moved funds between your own wallets, or a BUY is missing).")
    await update.effective_message.reply_text("\n".join(lines))


async def history(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    n = 10
    if ctx.args and ctx.args[0].isdigit():
        n = max(1, min(50, int(ctx.args[0])))
    trades, transfers, loans = _db(ctx).all_trades(), _db(ctx).all_transfers(), _db(ctx).all_loans()
    if not trades and not transfers and not loans:
        await update.effective_message.reply_text("No entries yet.")
        return
    state = replay(trades)
    entries = sorted(list(trades) + list(transfers) + list(loans), key=lambda e: e.created_at)[-n:]
    lines = [f"📜 Last {len(entries)} entries"]
    for e in reversed(entries):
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
    trades, transfers, loans = db.all_trades(), db.all_transfers(), db.all_loans()
    state = replay(trades)
    if label == "all":
        period, period_x, period_l = trades, transfers, loans
    else:
        y, m = map(int, label.split("-"))
        start, end = month_range(y, m)
        period = in_period(trades, start, end)
        period_x = [x for x in transfers if start <= x.created_at < end]
        period_l = [l for l in loans if start <= l.created_at < end]
    return write_statement(period, state, cfg.reports_dir, label, period_x, period_l, outstanding(loans))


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


# ---------- undo last entry (typo safety net) ----------

async def undo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    last = _db(ctx).last_entry()
    if last is None:
        await update.effective_message.reply_text("Nothing to undo.")
        return
    kind, e = last
    if kind == "loan":
        desc = f"L{e.id} {_loan_desc(e)} ({e.created_at:%d %b %H:%M})"
    elif kind == "trade":
        desc = (f"#{e.id} {e.side} {CHAINS[e.chain][0]} {fmt.usdt(e.usdt)} "
                f"@ {fmt.price(e.price_inr)} ({e.created_at:%d %b %H:%M})")
    else:
        desc = (f"T{e.id} TRANSFER {fmt.usdt(e.usdt)} {fmt.short_addr(e.from_address)} → "
                f"{fmt.short_addr(e.to_address)} ({e.created_at:%d %b %H:%M})")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Delete it", callback_data=f"undo:{kind}:{e.id}"),
                                InlineKeyboardButton("Keep", callback_data="undo:no")]])
    await update.effective_message.reply_text(f"Delete last entry?\n{desc}", reply_markup=kb)


async def undo_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    parts = q.data.split(":")
    if parts[1] == "no":
        await q.edit_message_text("Kept.")
        return
    kind, entry_id = parts[1], int(parts[2])
    db = _db(ctx)
    last = db.last_entry()
    if last is None or last[0] != kind or last[1].id != entry_id:
        await q.edit_message_text("That's no longer the last entry — nothing deleted.")
        return
    if kind == "loan":
        db.delete_loan(entry_id)
        await q.edit_message_text(f"Deleted L{entry_id}.")
    elif kind == "trade":
        db.delete_trade(entry_id)
        await q.edit_message_text(f"Deleted #{entry_id}.")
    else:
        db.delete_transfer(entry_id)
        await q.edit_message_text(f"Deleted transfer T{entry_id}.")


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

    menu_texts = [BTN_BUY, BTN_SELL, BTN_TRANSFER, BTN_BORROW, BTN_REPAY, BTN_HOLD, BTN_TODAY, BTN_MONTH, BTN_PNL, BTN_HIST, BTN_EXPORT]
    text = filters.TEXT & ~filters.COMMAND & ~filters.Text(menu_texts)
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
    app.add_handler(CallbackQueryHandler(undo_confirm, pattern=r"^undo:"))
    app.add_handler(MessageHandler(filters.Text([BTN_TODAY]), today))
    app.add_handler(MessageHandler(filters.Text([BTN_MONTH]), month))
    app.add_handler(MessageHandler(filters.Text([BTN_PNL]), pnl))
    app.add_handler(MessageHandler(filters.Text([BTN_HOLD]), holdings))
    app.add_handler(MessageHandler(filters.Text([BTN_HIST]), history))
    app.add_handler(MessageHandler(filters.Text([BTN_EXPORT]), export))
