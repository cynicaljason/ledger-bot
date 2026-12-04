"""SQLite storage. One file, easy to copy off the server."""
import os
import sqlite3
import threading
from datetime import datetime
from decimal import Decimal

from .ledger import Loan, Trade, Transfer

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TEXT NOT NULL,             -- ISO 8601, IST
    side              TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    chain             TEXT NOT NULL,
    usdt              TEXT NOT NULL,             -- Decimal as text, no float rounding
    price_inr         TEXT NOT NULL,
    receiving_address TEXT NOT NULL,
    sending_address   TEXT NOT NULL,
    note              TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_created ON trades (created_at);
CREATE TABLE IF NOT EXISTS transfers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT NOT NULL,
    from_chain   TEXT NOT NULL,
    from_address TEXT NOT NULL,
    to_chain     TEXT NOT NULL,
    to_address   TEXT NOT NULL,
    usdt         TEXT NOT NULL,
    note         TEXT
);
CREATE TABLE IF NOT EXISTS loans (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('BORROW', 'REPAY')),
    currency   TEXT NOT NULL CHECK (currency IN ('INR', 'USDT')),
    person     TEXT NOT NULL,
    chain      TEXT,
    wallet     TEXT,
    amount     TEXT NOT NULL,
    note       TEXT
);
"""


class Database:
    def __init__(self, path: str):
        if os.path.dirname(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def add_trade(self, created_at: datetime, side: str, chain: str, usdt: Decimal,
                  price_inr: Decimal, receiving_address: str, sending_address: str,
                  note: str | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO trades (created_at, side, chain, usdt, price_inr, "
                "receiving_address, sending_address, note) VALUES (?,?,?,?,?,?,?,?)",
                (created_at.isoformat(timespec="seconds"), side, chain, str(usdt),
                 str(price_inr), receiving_address, sending_address, note),
            )
            self._conn.commit()
            return cur.lastrowid

    def all_trades(self) -> list[Trade]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM trades ORDER BY created_at, id").fetchall()
        return [self._to_trade(r) for r in rows]

    def last_trade(self) -> Trade | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 1").fetchone()
        return self._to_trade(row) if row else None

    def delete_trade(self, trade_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM trades WHERE id = ?", (trade_id,))
            self._conn.commit()

    # ----- transfers between our own wallets -----

    def add_transfer(self, created_at: datetime, from_chain: str, from_address: str,
                     to_chain: str, to_address: str, usdt: Decimal, note: str | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO transfers (created_at, from_chain, from_address, to_chain, to_address, usdt, note) "
                "VALUES (?,?,?,?,?,?,?)",
                (created_at.isoformat(timespec="seconds"), from_chain, from_address, to_chain,
                 to_address, str(usdt), note),
            )
            self._conn.commit()
            return cur.lastrowid

    def all_transfers(self) -> list[Transfer]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM transfers ORDER BY created_at, id").fetchall()
        return [self._to_transfer(r) for r in rows]

    def last_transfer(self) -> Transfer | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM transfers ORDER BY id DESC LIMIT 1").fetchone()
        return self._to_transfer(row) if row else None

    def delete_transfer(self, transfer_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM transfers WHERE id = ?", (transfer_id,))
            self._conn.commit()

    # ----- loans (borrow / repay) -----

    def add_loan(self, created_at: datetime, kind: str, currency: str, person: str,
                 chain: str | None, wallet: str | None, amount: Decimal, note: str | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO loans (created_at, kind, currency, person, chain, wallet, amount, note) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (created_at.isoformat(timespec="seconds"), kind, currency, person, chain, wallet,
                 str(amount), note),
            )
            self._conn.commit()
            return cur.lastrowid

    def all_loans(self) -> list[Loan]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM loans ORDER BY created_at, id").fetchall()
        return [self._to_loan(r) for r in rows]

    def last_loan(self) -> Loan | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM loans ORDER BY id DESC LIMIT 1").fetchone()
        return self._to_loan(row) if row else None

    def delete_loan(self, loan_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM loans WHERE id = ?", (loan_id,))
            self._conn.commit()

    def last_entry(self) -> tuple[str, Trade | Transfer | Loan] | None:
        """Most recently recorded entry across trades, transfers and loans."""
        candidates = [(k, e) for k, e in (("trade", self.last_trade()), ("transfer", self.last_transfer()),
                                           ("loan", self.last_loan())) if e is not None]
        if not candidates:
            return None
        return max(candidates, key=lambda ke: ke[1].created_at)

    @staticmethod
    def _to_loan(r: sqlite3.Row) -> Loan:
        return Loan(
            id=r["id"],
            created_at=datetime.fromisoformat(r["created_at"]),
            kind=r["kind"],
            currency=r["currency"],
            person=r["person"],
            chain=r["chain"],
            wallet=r["wallet"],
            amount=Decimal(r["amount"]),
            note=r["note"],
        )

    @staticmethod
    def _to_transfer(r: sqlite3.Row) -> Transfer:
        return Transfer(
            id=r["id"],
            created_at=datetime.fromisoformat(r["created_at"]),
            from_chain=r["from_chain"],
            from_address=r["from_address"],
            to_chain=r["to_chain"],
            to_address=r["to_address"],
            usdt=Decimal(r["usdt"]),
            note=r["note"],
        )

    @staticmethod
    def _to_trade(r: sqlite3.Row) -> Trade:
        return Trade(
            id=r["id"],
            created_at=datetime.fromisoformat(r["created_at"]),
            side=r["side"],
            chain=r["chain"],
            usdt=Decimal(r["usdt"]),
            price_inr=Decimal(r["price_inr"]),
            receiving_address=r["receiving_address"],
            sending_address=r["sending_address"],
            note=r["note"],
        )
