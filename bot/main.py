import logging
from datetime import time

from telegram import BotCommand
from telegram.ext import Application

from .config import IST, load_config
from .db import Database
from .handlers import daily_summary_job, monthly_job, register, weekly_backup_job

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)

COMMANDS = [
    BotCommand("buy", "Record a BUY (receive USDT, pay INR)"),
    BotCommand("sell", "Record a SELL (send USDT, receive INR)"),
    BotCommand("transfer", "Move USDT between your own wallets"),
    BotCommand("borrow", "Record money borrowed (INR or USDT)"),
    BotCommand("repay", "Repay money you borrowed"),
    BotCommand("lend", "Record money you lent (INR or USDT)"),
    BotCommand("collect", "Record money paid back to you"),
    BotCommand("funds", "Your own INR or USDT in / out"),
    BotCommand("own", "Turn a name's borrow entries into own funds, e.g. /own Jason 96"),
    BotCommand("holdings", "USDT held per chain + avg cost"),
    BotCommand("pnl", "Profit today / this month / all time"),
    BotCommand("today", "Today's summary"),
    BotCommand("month", "Month summary, e.g. /month 2026-11"),
    BotCommand("history", "Last trades, e.g. /history 20"),
    BotCommand("export", "Excel + CSV statement, e.g. /export 2026-11"),
    BotCommand("delete", "Delete any entry, e.g. /delete 12 or /delete T1"),
    BotCommand("undo", "Delete the last entry"),
    BotCommand("backup", "Send the ledger database file now"),
    BotCommand("cancel", "Cancel the current entry"),
]


def build_app() -> Application:
    cfg = load_config()

    async def post_init(app: Application) -> None:
        await app.bot.set_my_commands(COMMANDS)

    app = Application.builder().token(cfg.bot_token).post_init(post_init).build()
    app.bot_data["config"] = cfg
    app.bot_data["db"] = Database(cfg.db_path)
    register(app)
    app.job_queue.run_monthly(monthly_job, when=time(0, 5, tzinfo=IST), day=1, name="monthly_statement")
    app.job_queue.run_daily(daily_summary_job, time(23, 0, tzinfo=IST), name="daily_summary")
    # days: 0 = Sunday in python-telegram-bot v20+
    app.job_queue.run_daily(weekly_backup_job, time(23, 30, tzinfo=IST), days=(0,), name="weekly_backup")
    return app


def main() -> None:
    build_app().run_polling()


if __name__ == "__main__":
    main()
