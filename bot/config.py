import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class Config:
    bot_token: str
    owner_id: int
    db_path: str
    reports_dir: str


def load_config() -> Config:
    token = os.environ.get("BOT_TOKEN", "").strip()
    owner = os.environ.get("OWNER_ID", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN is not set (see .env.example)")
    if not owner.isdigit():
        raise SystemExit("OWNER_ID must be your numeric Telegram user ID (see .env.example)")
    return Config(
        bot_token=token,
        owner_id=int(owner),
        db_path=os.environ.get("DB_PATH", "data/ledger.db"),
        reports_dir=os.environ.get("REPORTS_DIR", "data/reports"),
    )
