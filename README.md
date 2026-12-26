# OTC Ledger Bot

Private Telegram bot for recording USDT ⇄ INR trades and tracking profit.

- **BUY** = you receive USDT and pay INR. **SELL** = you send USDT and receive INR.
- Chains: Ethereum, Arbitrum, Tron, Solana (addresses are checked per chain).
- Each trade records: chain, USDT amount, INR price, receiving address, sending address.
- Profit uses **weighted-average cost**: each BUY updates the average INR cost of the USDT you hold; each SELL books `(sell price − avg cost) × qty`.
- Only the Telegram user in `OWNER_ID` can use it. Everyone else is ignored.

## Commands

| Command | What it does |
|---|---|
| `/buy`, `/sell` | Guided entry: chain → amount → price → receiving address → sending address → confirm |
| `/transfer` | Move USDT between your own wallets (same chain or bridged). Changes per-wallet balances only — not profit, not total |
| `/borrow` | Money borrowed from a person: INR or USDT → name → (USDT: chain + wallet, or Skip) → amount |
| `/repay` | Pick who you're paying back → (USDT: wallet or Skip) → amount. Shows what's still owed |
| `/lend` | Money you lent: INR or USDT → name → (USDT: wallet or Skip) → amount |
| `/collect` | Pick who paid you back → (USDT: wallet or Skip) → amount |
| `/funds` | Your own money in or out. INR: amount → remarks. USDT: chain → wallet → amount → cost price → remarks |
| `/own <name> <price>` | Turn a name's borrow/repay entries into your own funds at that cost price, and drop the debt |
| `/holdings` | USDT per chain and per wallet, INR balance, who you owe, who owes you |
| `/pnl` | Realized profit today / this month / all time |
| `/today`, `/month [YYYY-MM]` | Buy/sell volume, average prices, profit |
| `/history [n]` | Last n trades (default 10) |
| `/export [YYYY-MM\|all]` | Excel + CSV statement, saved on the server and sent to you |
| `/delete <id>` | Delete any entry: `12` = trade #12, `T1` = transfer, `L3` = borrow/lend, `C2` = INR deposit, `U1` = own USDT |
| `/undo` | Delete the most recent entry |
| `/backup` | Send the full ledger database file now |
| `/cancel` | Abort the entry in progress |

Automatic messages:
- **Daily 11:00 pm IST** – summary of the day (only on days with entries).
- **Sunday 11:30 pm IST** – backup of the full ledger database file.
- **1st of month 00:05 IST** – last month's Excel statement (also saved to `data/reports/YYYY-MM/`).

To restore from a backup file: stop the bot, copy the file to `data/ledger.db`, start the bot.

## Deploy on the DigitalOcean server

```bash
# one-time: install Docker
curl -fsSL https://get.docker.com | sh

git clone https://github.com/cynicaljason/ledger-bot.git && cd ledger-bot
cp .env.example .env && nano .env     # paste BOT_TOKEN and OWNER_ID
docker compose up -d --build
docker compose logs -f                # check it started
```

Update after new commits:

```bash
./update.sh
```

All data lives in `./data/` (`ledger.db` and `reports/`). Copy that folder to keep a copy.

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```
