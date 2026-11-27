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
    PeriodSummary, Transfer, day_range, holdings_by_chain, holdings_by_wallet, in_period, month_range, replay, summarize,
)
from .reports import write_statement
from .validators import CHAINS, parse_positive_decimal, valid_address

logger = logging.getLogger(__name__)

CHAIN, AMOUNT, PRICE, RECV, SEND, CONFIRM = range(6)
T_FCHAIN, T_FROM, T_TCHAIN, T_TO, T_AMT, T_CONFIRM = range(10, 16)

BTN_BUY, BTN_SELL, BTN_TRANSFER = "🟢 BUY", "🔴 SELL", "🔁 Transfer"
BTN_HOLD, BTN_TODAY, BTN_MONTH, BTN_PNL = "💼 Holdings", "📅 Today", "🗓 Month", "📈 P&L"
BTN_HIST, BTN_EXPORT = "📜 History", "📤 Export"

MENU = ReplyKeyboardMarkup(
    [[BTN_BUY, BTN_SELL, BTN_TRANSFER], [BTN_HOLD, BTN_PNL], [BTN_TODAY, BTN_MONTH], [BTN_HIST, BTN_EXPORT]],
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


# ---------- basic ----------

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "USDT ⇄ INR ledger.\n\n"
        "BUY = you receive USDT, pay INR.\nSELL = you send USDT, receive INR.\n"
        "TRANSFER = move USDT between your own wallets (no profit effect).\n\n"
        "Commands: /buy /sell /transfer /holdings /pnl /today /month [YYYY-MM] "
        "/history [n] /export [YYYY-MM|all] /undo /cancel",
        reply_markup=MENU,
    )


# ---------- trade entry conversation ----------

async def begin_trade(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").lower()
    side = "BUY" if "buy" in text else "SELL"
    ctx.user_data.pop("x", None)
    ctx.user_data["t"] = {"side": side}
    await update.effective_message.reply_text(f"{side} — choose chain:", reply_markup=_chain_kb("chain"))
    return CHAIN


async def got_chain(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    chain = q.data.split(":", 1)[1]
    ctx.user_data["t"]["chain"] = chain
    await q.edit_message_text(f"{ctx.user_data['t']['side']} on {CHAINS[chain][0]}\n\n"
                              f"Receiving address — where funds are received:")
    return RECV


async def got_recv(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    addr = update.message.text.strip()
    chain = ctx.user_data["t"]["chain"]
    if not valid_address(chain, addr):
        await update.message.reply_text(f"That isn't a valid {CHAINS[chain][0]} address. Try again:")
        return RECV
    ctx.user_data["t"]["recv"] = addr
    await update.message.reply_text(f"Sending address ({CHAINS[chain][0]}) — where funds are sent:")
    return SEND


async def got_send(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    addr = update.message.text.strip()
    t = ctx.user_data["t"]
    if not valid_address(t["chain"], addr):
        await update.message.reply_text(f"That isn't a valid {CHAINS[t['chain']][0]} address. Try again:")
        return SEND
    t["send"] = addr
    ctx.user_data["kp"] = ""
    await update.message.reply_text(_kp_text("USDT amount", ""), reply_markup=KEYPAD, parse_mode="HTML")
    return AMOUNT


# ---------- number pad (Telegram can't force the phone's numeric keyboard) ----------

KEYPAD = InlineKeyboardMarkup([
    [InlineKeyboardButton(d, callback_data=f"kp:{d}") for d in "123"],
    [InlineKeyboardButton(d, callback_data=f"kp:{d}") for d in "456"],
    [InlineKeyboardButton(d, callback_data=f"kp:{d}") for d in "789"],
    [InlineKeyboardButton(".", callback_data="kp:."), InlineKeyboardButton("0", callback_data="kp:0"),
     InlineKeyboardButton("⌫", callback_data="kp:del")],
    [InlineKeyboardButton("✖ Cancel", callback_data="cancel"), InlineKeyboardButton("✅ Done", callback_data="kp:ok")],
])


def _kp_text(label: str, buf: str) -> str:
    return f"{label}:\n\n<code>{buf or '0'}</code>\n\n(tap the pad, or type the number)"


def _kp_press(buf: str, key: str) -> str:
    if key == "del":
        return buf[:-1]
    if key == "." and "." in buf:
        return buf
    if len(buf) >= 14:
        return buf
    if key == "." and not buf:
        return "0."
    if key == "0" and buf == "0":
        return buf
    if key.isdigit() and buf == "0":
        return key
    return buf + key


async def _keypad_step(update: Update, ctx: ContextTypes.DEFAULT_TYPE, label: str, state: int) -> tuple[bool, object]:
    """Handle one pad press. Returns (done, Decimal|None)."""
    q = update.callback_query
    key = q.data.split(":", 1)[1]
    buf = ctx.user_data.get("kp", "")
    if key == "ok":
        value = parse_positive_decimal(buf)
        if value is None:
            await q.answer("Enter a number greater than 0", show_alert=True)
            return False, None
        await q.answer()
        return True, value
    await q.answer()
    new = _kp_press(buf, key)
    if new != buf:
        ctx.user_data["kp"] = new
        await q.edit_message_text(_kp_text(label, new), reply_markup=KEYPAD, parse_mode="HTML")
    return False, None


def _confirm_view(t: dict) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data="save"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    text = (f"Confirm {t['side']}\n"
            f"Chain: {CHAINS[t['chain']][0]}\n"
            f"Receiving: {t['recv']}\n"
            f"Sending: {t['send']}\n"
            f"Amount: {fmt.usdt(t['usdt'])}\n"
            f"Price: {fmt.price(t['price'])}\n"
            f"Total: {fmt.inr(t['usdt'] * t['price'])}")
    return text, kb


async def amount_pad(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    done, value = await _keypad_step(update, ctx, "USDT amount", AMOUNT)
    if not done:
        return AMOUNT
    ctx.user_data["t"]["usdt"] = value
    ctx.user_data["kp"] = ""
    await update.callback_query.edit_message_text(
        f"Amount: {fmt.usdt(value)}\n\n" + _kp_text("Price in INR per USDT", ""),
        reply_markup=KEYPAD, parse_mode="HTML")
    return PRICE


async def got_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    value = parse_positive_decimal(update.message.text)
    if value is None:
        await update.message.reply_text("Enter a positive number, e.g. 1500 or 1500.50")
        return AMOUNT
    ctx.user_data["t"]["usdt"] = value
    ctx.user_data["kp"] = ""
    await update.message.reply_text(_kp_text("Price in INR per USDT", ""), reply_markup=KEYPAD, parse_mode="HTML")
    return PRICE


async def price_pad(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    done, value = await _keypad_step(update, ctx, "Price in INR per USDT", PRICE)
    if not done:
        return PRICE
    ctx.user_data["t"]["price"] = value
    ctx.user_data.pop("kp", None)
    text, kb = _confirm_view(ctx.user_data["t"])
    await update.callback_query.edit_message_text(text, reply_markup=kb)
    return CONFIRM


async def got_price(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    value = parse_positive_decimal(update.message.text)
    if value is None:
        await update.message.reply_text("Enter a positive price, e.g. 89.25")
        return PRICE
    ctx.user_data["t"]["price"] = value
    ctx.user_data.pop("kp", None)
    text, kb = _confirm_view(ctx.user_data["t"])
    await update.message.reply_text(text, reply_markup=kb)
    return CONFIRM


async def save_trade(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    t = ctx.user_data.pop("t")
    db = _db(ctx)
    trade_id = db.add_trade(_now(), t["side"], t["chain"], t["usdt"], t["price"], t["recv"], t["send"])
    state = replay(db.all_trades())
    lines = [f"✅ Saved #{trade_id}: {t['side']} {fmt.usdt(t['usdt'])} @ {fmt.price(t['price'])} "
             f"on {CHAINS[t['chain']][0]}"]
    if t["side"] == "SELL":
        lines.append(f"Profit on this trade: {fmt.inr(state.profit.get(trade_id, 0))}")
        if trade_id in state.shortfall:
            lines.append(f"⚠️ {fmt.usdt(state.shortfall[trade_id])} sold beyond recorded holdings — "
                         "no cost basis, booked at zero profit. Add the missing BUY if this is a gap.")
    lines.append(f"Holdings: {fmt.usdt(state.inventory)} @ avg {fmt.inr(state.avg_cost)}")
    await q.edit_message_text("\n".join(lines))
    return ConversationHandler.END


# ---------- transfer between own wallets ----------

def _wallet_kb(ctx: ContextTypes.DEFAULT_TYPE, chain: str, exclude: str | None = None) -> InlineKeyboardMarkup:
    """Buttons for wallets already used on this chain, biggest balance first."""
    db = _db(ctx)
    balances = holdings_by_wallet(db.all_trades(), db.all_transfers())
    wallets = [(w, b) for (c, w), b in sorted(balances.items(), key=lambda kv: -kv[1])
               if c == chain and w != exclude][:8]
    ctx.user_data["x_choices"] = [w for w, _ in wallets]
    rows = [[InlineKeyboardButton(f"{fmt.short_addr(w)} · {fmt.usdt(b)}", callback_data=f"xw:{i}")]
            for i, (w, b) in enumerate(wallets)]
    rows.append([InlineKeyboardButton("✖ Cancel", callback_data="cancel")])
    return InlineKeyboardMarkup(rows)


async def begin_transfer(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.pop("t", None)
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
    db = _db(ctx)
    bal = holdings_by_wallet(db.all_trades(), db.all_transfers()).get((x["from_chain"], x["from"]), 0)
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


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    for key in ("t", "x", "x_choices", "kp"):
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
        f"Holding {fmt.usdt(state.inventory)} @ avg cost {fmt.inr(state.avg_cost)}"
    )


async def holdings(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    trades, transfers = _db(ctx).all_trades(), _db(ctx).all_transfers()
    state = replay(trades)
    per_chain = holdings_by_chain(trades, transfers)
    per_wallet = holdings_by_wallet(trades, transfers)
    lines = ["💼 Holdings (net bought − sold)"]
    for code, (name, _) in CHAINS.items():
        lines.append(f"\n{name}: {fmt.usdt(per_chain.get(code, 0))}")
        for (chain, wallet), bal in sorted(per_wallet.items(), key=lambda kv: -kv[1]):
            if chain == code and bal != 0:
                lines.append(f"   {fmt.short_addr(wallet)}  {fmt.usdt(bal)}")
    lines.append(f"\nTotal: {fmt.usdt(state.inventory)}")
    lines.append(f"Avg cost: {fmt.inr(state.avg_cost)}")
    lines.append(f"Cost value: {fmt.inr(state.inventory * state.avg_cost)}")
    if any(v < 0 for v in per_wallet.values()):
        lines.append("\n⚠️ A negative wallet means more was sent from it than received into it "
                     "(e.g. you moved funds between your own wallets, or a BUY is missing).")
    await update.effective_message.reply_text("\n".join(lines))


async def history(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    n = 10
    if ctx.args and ctx.args[0].isdigit():
        n = max(1, min(50, int(ctx.args[0])))
    trades, transfers = _db(ctx).all_trades(), _db(ctx).all_transfers()
    if not trades and not transfers:
        await update.effective_message.reply_text("No entries yet.")
        return
    state = replay(trades)
    entries = sorted(list(trades) + list(transfers), key=lambda e: e.created_at)[-n:]
    lines = [f"📜 Last {len(entries)} entries"]
    for e in reversed(entries):
        if isinstance(e, Transfer):
            lines.append(f"T{e.id} {e.created_at:%d %b %H:%M} TRANSFER {fmt.usdt(e.usdt)}\n"
                         f"   {fmt.short_addr(e.from_address)} ({CHAINS[e.from_chain][0]}) → "
                         f"{fmt.short_addr(e.to_address)} ({CHAINS[e.to_chain][0]})")
            continue
        line = (f"#{e.id} {e.created_at:%d %b %H:%M} {e.side} {CHAINS[e.chain][0]} "
                f"{fmt.usdt(e.usdt)} @ {fmt.price(e.price_inr)} = {fmt.inr(e.inr)}")
        if e.side == "SELL":
            line += f" | P&L {fmt.inr(state.profit.get(e.id, 0))}"
        line += f"\n   recv {fmt.short_addr(e.receiving_address)} · send {fmt.short_addr(e.sending_address)}"
        lines.append(line)
    await update.effective_message.reply_text("\n".join(lines))


# ---------- export / statements ----------

def build_statement(ctx_or_app_data: dict, label: str) -> tuple[str, str]:
    db: Database = ctx_or_app_data["db"]
    cfg: Config = ctx_or_app_data["config"]
    trades, transfers = db.all_trades(), db.all_transfers()
    state = replay(trades)
    if label == "all":
        period, period_x = trades, transfers
    else:
        y, m = map(int, label.split("-"))
        start, end = month_range(y, m)
        period = in_period(trades, start, end)
        period_x = [x for x in transfers if start <= x.created_at < end]
    return write_statement(period, state, cfg.reports_dir, label, period_x)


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
    if kind == "trade":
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
    if kind == "trade":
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

    menu_texts = [BTN_BUY, BTN_SELL, BTN_TRANSFER, BTN_HOLD, BTN_TODAY, BTN_MONTH, BTN_PNL, BTN_HIST, BTN_EXPORT]
    text = filters.TEXT & ~filters.COMMAND & ~filters.Text(menu_texts)
    # One conversation for trades and transfers, so starting one resets the other.
    conv = ConversationHandler(
        entry_points=[
            CommandHandler(["buy", "sell"], begin_trade),
            MessageHandler(filters.Text([BTN_BUY, BTN_SELL]), begin_trade),
            CommandHandler("transfer", begin_transfer),
            MessageHandler(filters.Text([BTN_TRANSFER]), begin_transfer),
        ],
        states={
            CHAIN: [CallbackQueryHandler(got_chain, pattern=r"^chain:")],
            AMOUNT: [CallbackQueryHandler(amount_pad, pattern=r"^kp:"), MessageHandler(text, got_amount)],
            PRICE: [CallbackQueryHandler(price_pad, pattern=r"^kp:"), MessageHandler(text, got_price)],
            RECV: [MessageHandler(text, got_recv)],
            SEND: [MessageHandler(text, got_send)],
            CONFIRM: [CallbackQueryHandler(save_trade, pattern=r"^save$")],
            T_FCHAIN: [CallbackQueryHandler(x_from_chain, pattern=r"^xfc:")],
            T_FROM: [CallbackQueryHandler(x_from_pick, pattern=r"^xw:"), MessageHandler(text, x_from_text)],
            T_TCHAIN: [CallbackQueryHandler(x_to_chain, pattern=r"^xtc:")],
            T_TO: [CallbackQueryHandler(x_to_pick, pattern=r"^xw:"), MessageHandler(text, x_to_text)],
            T_AMT: [MessageHandler(text, x_amount)],
            T_CONFIRM: [CallbackQueryHandler(x_save, pattern=r"^xsave$")],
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
