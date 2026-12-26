"""Monthly statements written to the server as CSV and Excel."""
import csv
import os

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from .ledger import Capital, Cash, LedgerState, Loan, Trade, Transfer, summarize
from .validators import CHAINS

HEADERS = ["ID", "Date (IST)", "Side", "Chain", "USDT", "Price (INR)", "Total (INR)",
           "Receiving Address", "Sending Address", "Profit (INR)", "Note"]


def _row(t: Trade, state: LedgerState) -> list:
    profit = state.profit.get(t.id)
    return [
        t.id,
        t.created_at.strftime("%Y-%m-%d %H:%M"),
        t.side,
        CHAINS.get(t.chain, (t.chain,))[0],
        float(t.usdt),
        float(t.price_inr),
        round(float(t.inr), 2),
        t.receiving_address,
        t.sending_address,
        round(float(profit), 2) if profit else "",
        t.note or "",
    ]


def write_statement(trades: list[Trade], state: LedgerState, reports_dir: str,
                    label: str, transfers: list[Transfer] = (), loans: list[Loan] = (),
                    debts: dict | None = None, owed_to_me: dict | None = None,
                    cash: list[Cash] = (), capital: list[Capital] = ()) -> tuple[str, str]:
    """Write <reports_dir>/<label>/statement_<label>.{csv,xlsx}; return both paths."""
    folder = os.path.join(reports_dir, label)
    os.makedirs(folder, exist_ok=True)
    csv_path = os.path.join(folder, f"statement_{label}.csv")
    xlsx_path = os.path.join(folder, f"statement_{label}.xlsx")
    rows = [_row(t, state) for t in trades]

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(HEADERS)
        w.writerows(rows)

    s = summarize(trades, state, capital)
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    summary = [
        ("Statement", label),
        ("Buys", s.buys), ("USDT bought", float(s.buy_usdt)), ("INR paid", round(float(s.buy_inr), 2)),
        ("Avg buy price", round(float(s.avg_buy), 4)),
        ("Sells", s.sells), ("USDT sold", float(s.sell_usdt)), ("INR received", round(float(s.sell_inr), 2)),
        ("Avg sell price", round(float(s.avg_sell), 4)),
        ("Net INR (received − paid)", round(float(s.sell_inr - s.buy_inr), 2)),
        ("Realized profit (INR)", round(float(s.profit), 2)),
        ("USDT held at end", float(state.inventory) if label == "all" else ""),
    ]
    for k, v in summary:
        ws.append([k, v])
    for cell in ws["A"]:
        cell.font = Font(bold=True)
    ws.column_dimensions["A"].width = 24
    ws.column_dimensions["B"].width = 18

    tx = wb.create_sheet("Trades")
    tx.append(HEADERS)
    for cell in tx[1]:
        cell.font = Font(bold=True)
    for r in rows:
        tx.append(r)
    widths = [6, 17, 6, 10, 14, 12, 16, 46, 46, 14, 20]
    for i, wdt in enumerate(widths, start=1):
        tx.column_dimensions[get_column_letter(i)].width = wdt
    tx.freeze_panes = "A2"

    xf = wb.create_sheet("Transfers")
    xf.append(["ID", "Date (IST)", "From Chain", "From Wallet", "To Chain", "To Wallet", "USDT", "Note"])
    for cell in xf[1]:
        cell.font = Font(bold=True)
    for x in transfers:
        xf.append([x.id, x.created_at.strftime("%Y-%m-%d %H:%M"), CHAINS.get(x.from_chain, (x.from_chain,))[0],
                   x.from_address, CHAINS.get(x.to_chain, (x.to_chain,))[0], x.to_address,
                   float(x.usdt), x.note or ""])
    for i, wdt in enumerate([6, 17, 10, 46, 10, 46, 14, 20], start=1):
        xf.column_dimensions[get_column_letter(i)].width = wdt
    xf.freeze_panes = "A2"

    ls = wb.create_sheet("Borrow-Repay")
    ls.append(["ID", "Date (IST)", "Type", "Person", "Currency", "Amount", "Chain", "Wallet", "Note"])
    for cell in ls[1]:
        cell.font = Font(bold=True)
    for l in loans:
        ls.append([l.id, l.created_at.strftime("%Y-%m-%d %H:%M"), l.kind, l.person, l.currency,
                   float(l.amount), CHAINS[l.chain][0] if l.chain else "", l.wallet or "", l.note or ""])
    for title, table in (("You still owe (as of export)", debts), ("Still owed to you (as of export)", owed_to_me)):
        if table:
            ls.append([])
            ls.append([title])
            ls.cell(row=ls.max_row, column=1).font = Font(bold=True)
            for (person, cur), amt in sorted(table.items()):
                ls.append(["", "", "", person, cur, float(amt)])
    for i, wdt in enumerate([6, 17, 8, 18, 9, 14, 10, 46, 20], start=1):
        ls.column_dimensions[get_column_letter(i)].width = wdt
    ls.freeze_panes = "A2"

    cs = wb.create_sheet("INR Deposits")
    cs.append(["ID", "Date (IST)", "Type", "Amount (INR)", "Note"])
    for cell in cs[1]:
        cell.font = Font(bold=True)
    for c in cash:
        cs.append([c.id, c.created_at.strftime("%Y-%m-%d %H:%M"), c.kind, float(c.amount), c.note or ""])
    for i, wdt in enumerate([6, 17, 10, 16, 20], start=1):
        cs.column_dimensions[get_column_letter(i)].width = wdt

    us = wb.create_sheet("Own USDT")
    us.append(["ID", "Date (IST)", "Type", "USDT", "Cost Price (INR)", "Chain", "Wallet", "Profit (INR)", "Note"])
    for cell in us[1]:
        cell.font = Font(bold=True)
    for c in capital:
        profit = state.profit.get(f"U{c.id}")
        us.append([c.id, c.created_at.strftime("%Y-%m-%d %H:%M"), c.kind, float(c.usdt), float(c.price_inr),
                   CHAINS[c.chain][0] if c.chain else "", c.wallet or "",
                   round(float(profit), 2) if profit else "", c.note or ""])
    for i, wdt in enumerate([6, 17, 10, 14, 16, 10, 46, 14, 30], start=1):
        us.column_dimensions[get_column_letter(i)].width = wdt
    wb.save(xlsx_path)
    return csv_path, xlsx_path
