"""把年度現金流量表與資產負債表匯出成 Excel（.xlsx），排版仿照原本的年度總表。"""

import datetime as dt
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session

from app.services import reports as report_svc

MONEY = '#,##0;[Red]-#,##0;"–"'
BOLD = Font(bold=True)
TITLE = Font(bold=True, size=14)
FILLS = {
    "income": PatternFill("solid", fgColor="E3F4EA"),
    "expense": PatternFill("solid", fgColor="FBE5E5"),
    "net": PatternFill("solid", fgColor="E4ECFB"),
    "act": PatternFill("solid", fgColor="F0F0F0"),
}
TOP = Border(top=Side(style="thin", color="999999"))


def _sheet_setup(ws, title: str, headers: list[str]) -> None:
    ws.append([title])
    ws["A1"].font = TITLE
    ws.append(["項目", *headers])
    for c in ws[2]:
        c.font = BOLD
        c.alignment = Alignment(horizontal="center")
    ws.freeze_panes = "B3"
    ws.column_dimensions["A"].width = 30
    for i in range(2, len(headers) + 2):
        ws.column_dimensions[get_column_letter(i)].width = 12


def _band(ws, label: str, fill: str) -> None:
    ws.append([label])
    for c in ws[ws.max_row]:
        c.font = BOLD
        c.fill = FILLS[fill]
    ws.merge_cells(start_row=ws.max_row, start_column=1, end_row=ws.max_row, end_column=ws.max_column)


def _row(ws, label: str, values: list, *, total: bool = False, bold: bool = False, indent: int = 0) -> None:
    vals = [v for v in values]
    if total:
        vals.append(sum(v or 0 for v in values))
    ws.append([("　" * indent) + label, *vals])
    for c in ws[ws.max_row][1:]:
        c.number_format = MONEY
    if bold:
        for c in ws[ws.max_row]:
            c.font = BOLD
            c.border = TOP


def cash_flow_sheet(ws, db: Session, user_id: int, year: int) -> None:
    rep = report_svc.yearly(db, user_id, year)
    act = report_svc.year_activities(db, user_id, rep)
    _sheet_setup(ws, f"{year} 年現金流量表", [f"{m}月" for m in range(1, 13)] + ["全年"])
    _band(ws, "現金流入（收入）", "income")
    for r in rep.income_rows:
        _row(ws, r.label, r.months, total=True)
    _row(ws, "收入總計", rep.income_total.months, total=True, bold=True)
    _band(ws, "現金流出（支出）", "expense")
    for r in rep.expense_rows:
        _row(ws, r.label, r.months, total=True)
    _row(ws, "支出總計", rep.expense_total.months, total=True, bold=True)
    _band(ws, "結算", "net")
    _row(ws, "收支淨額", rep.net.months, total=True, bold=True)
    _band(ws, "財務與投資活動（不算收支，但錢有進出帳戶）", "act")
    for r in act.rows:
        _row(ws, r.label, r.months, total=True)
    _row(ws, "活動合計", act.total.months, total=True, bold=True)
    _row(ws, "帳戶現金實際增減", act.cash_change.months, total=True, bold=True)


def balance_sheet_sheet(ws, db: Session, user_id: int, year: int) -> None:
    bs = report_svc.balance_sheet(db, user_id, year)
    _sheet_setup(ws, f"{year} 年資產負債表（月底）", [f"{m}月底" for m in bs.months])

    def groups(gs, fill, title):
        _band(ws, title, fill)
        for g in gs:
            _row(ws, g.label, [v if ok else None for v, ok in zip(g.subtotal, g.started)], bold=True)
            for line in g.accounts:
                _row(ws, line.label, line.values, indent=1)

    blank = lambda vs: [v if ok else None for v, ok in zip(vs, bs.has_data)]  # noqa: E731
    groups(bs.assets, "income", "資產")
    _row(ws, "資產合計", blank(bs.total_assets), bold=True)
    groups(bs.liabilities, "expense", "負債")
    _row(ws, "負債合計", blank(bs.total_liabilities), bold=True)
    _band(ws, "淨值", "net")
    _row(ws, "淨值", blank(bs.net_worth), bold=True)


def year_workbook(db: Session, user_id: int, year: int) -> bytes:
    wb = Workbook()
    cash_flow_sheet(wb.active, db, user_id, year)
    wb.active.title = "現金流量表"
    balance_sheet_sheet(wb.create_sheet("資產負債表"), db, user_id, year)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def filename(year: int) -> str:
    return f"記帳本_{year}_年度總表_{dt.date.today():%Y%m%d}.xlsx"
