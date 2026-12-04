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
| `/holdings` | USDT per chain and per wallet, total, average cost |
| `/pnl` | Realized profit today / this month / all time |
| `/today`, `/month [YYYY-MM]` | Buy/sell volume, average prices, profit |
| `/history [n]` | Last n trades (default 10) |
| `/export [YYYY-MM\|all]` | Excel + CSV statement, saved on the server and sent to you |
| `/undo` | Delete the most recent entry (for typos) |
| `/cancel` | Abort the entry in progress |

On the 1st of every month at 00:05 IST the bot saves last month's statement to `data/reports/YYYY-MM/` and sends you the Excel file.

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
