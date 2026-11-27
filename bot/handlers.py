"""Telegram handlers: trade entry flow, reports, holdings, export."""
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
    PeriodSummary, day_range, holdings_by_chain, holdings_by_wallet, in_period, month_range, replay, summarize,
)
from .reports import write_statement
from .validators import CHAINS, parse_positive_decimal, valid_address

CHAIN, AMOUNT, PRICE, RECV, SEND, CONFIRM = range(6)

BTN_BUY, BTN_SELL = "🟢 BUY", "🔴 SELL"
BTN_HOLD, BTN_TODAY, BTN_MONTH, BTN_PNL = "💼 Holdings", "📅 Today", "🗓 Month", "📈 P&L"
BTN_HIST, BTN_EXPORT = "📜 History", "📤 Export"

MENU = ReplyKeyboardMarkup(
    [[BTN_BUY, BTN_SELL], [BTN_HOLD, BTN_PNL], [BTN_TODAY, BTN_MONTH], [BTN_HIST, BTN_EXPORT]],
    resize_keyboard=True,
)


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
        "BUY = you receive USDT, pay INR.\nSELL = you send USDT, receive INR.\n\n"
        "Commands: /buy /sell /holdings /pnl /today /month [YYYY-MM] "
        "/history [n] /export [YYYY-MM|all] /undo /cancel",
        reply_markup=MENU,
    )


# ---------- trade entry conversation ----------

async def begin_trade(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").lower()
    side = "BUY" if "buy" in text else "SELL"
    ctx.user_data["t"] = {"side": side}
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(CHAINS["ETH"][0], callback_data="chain:ETH"),
         InlineKeyboardButton(CHAINS["ARB"][0], callback_data="chain:ARB")],
        [InlineKeyboardButton(CHAINS["TRON"][0], callback_data="chain:TRON"),
         InlineKeyboardButton(CHAINS["SOL"][0], callback_data="chain:SOL")],
        [InlineKeyboardButton("✖ Cancel", callback_data="cancel")],
    ])
    await update.effective_message.reply_text(f"{side} — choose chain:", reply_markup=kb)
    return CHAIN


async def got_chain(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    chain = q.data.split(":", 1)[1]
    ctx.user_data["t"]["chain"] = chain
    await q.edit_message_text(f"{ctx.user_data['t']['side']} on {CHAINS[chain][0]}\n\nUSDT amount?")
    return AMOUNT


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
    ctx.user_data["t"]["price"] = value
    chain = CHAINS[ctx.user_data["t"]["chain"]][0]
    await update.message.reply_text(f"Receiving address ({chain}) — where funds are received:")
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
    total = t["usdt"] * t["price"]
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data="save"),
                                InlineKeyboardButton("✖ Cancel", callback_data="cancel")]])
    await update.message.reply_text(
        f"Confirm {t['side']}\n"
        f"Chain: {CHAINS[t['chain']][0]}\n"
        f"Amount: {fmt.usdt(t['usdt'])}\n"
        f"Price: {fmt.price(t['price'])}\n"
        f"Total: {fmt.inr(total)}\n"
        f"Receiving: {t['recv']}\n"
        f"Sending: {t['send']}",
        reply_markup=kb,
    )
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


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data.pop("t", None)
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
    trades = _db(ctx).all_trades()
    state = replay(trades)
    per_chain = holdings_by_chain(trades)
    per_wallet = holdings_by_wallet(trades)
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
    trades = _db(ctx).all_trades()
    if not trades:
        await update.effective_message.reply_text("No trades yet.")
        return
    state = replay(trades)
    lines = [f"📜 Last {min(n, len(trades))} trades"]
    for t in reversed(trades[-n:]):
        line = (f"#{t.id} {t.created_at:%d %b %H:%M} {t.side} {CHAINS[t.chain][0]} "
                f"{fmt.usdt(t.usdt)} @ {fmt.price(t.price_inr)} = {fmt.inr(t.inr)}")
        if t.side == "SELL":
            line += f" | P&L {fmt.inr(state.profit.get(t.id, 0))}"
        line += f"\n   recv {fmt.short_addr(t.receiving_address)} · send {fmt.short_addr(t.sending_address)}"
        lines.append(line)
    await update.effective_message.reply_text("\n".join(lines))


# ---------- export / statements ----------

def build_statement(ctx_or_app_data: dict, label: str) -> tuple[str, str]:
    db: Database = ctx_or_app_data["db"]
    cfg: Config = ctx_or_app_data["config"]
    trades = db.all_trades()
    state = replay(trades)
    if label == "all":
        period = trades
    else:
        y, m = map(int, label.split("-"))
        period = in_period(trades, *month_range(y, m))
    return write_statement(period, state, cfg.reports_dir, label)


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
    t = _db(ctx).last_trade()
    if t is None:
        await update.effective_message.reply_text("Nothing to undo.")
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Delete it", callback_data=f"undo:{t.id}"),
                                InlineKeyboardButton("Keep", callback_data="undo:no")]])
    await update.effective_message.reply_text(
        f"Delete last entry #{t.id}?\n{t.side} {CHAINS[t.chain][0]} {fmt.usdt(t.usdt)} "
        f"@ {fmt.price(t.price_inr)} ({t.created_at:%d %b %H:%M})",
        reply_markup=kb,
    )


async def undo_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    choice = q.data.split(":", 1)[1]
    if choice == "no":
        await q.edit_message_text("Kept.")
        return
    last = _db(ctx).last_trade()
    if last is None or str(last.id) != choice:
        await q.edit_message_text("That's no longer the last entry — nothing deleted.")
        return
    _db(ctx).delete_trade(last.id)
    await q.edit_message_text(f"Deleted #{last.id}.")


# ---------- wiring ----------

def register(app: Application) -> None:
    app.add_handler(TypeHandler(Update, owner_gate), group=-1)

    text = filters.TEXT & ~filters.COMMAND
    conv = ConversationHandler(
        entry_points=[
            CommandHandler(["buy", "sell"], begin_trade),
            MessageHandler(filters.Text([BTN_BUY, BTN_SELL]), begin_trade),
        ],
        states={
            CHAIN: [CallbackQueryHandler(got_chain, pattern=r"^chain:")],
            AMOUNT: [MessageHandler(text, got_amount)],
            PRICE: [MessageHandler(text, got_price)],
            RECV: [MessageHandler(text, got_recv)],
            SEND: [MessageHandler(text, got_send)],
            CONFIRM: [CallbackQueryHandler(save_trade, pattern=r"^save$")],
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
