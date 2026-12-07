"""快捷鍵（參考 iPhone 捷徑）：一個快捷鍵是一串「動作」，按一下依序執行。

- 每個動作的欄位可以先填好固定值，或勾「每次詢問」，執行時才問
- 沒有要詢問的欄位、也沒勾「執行前確認」時，按一下就用今天的日期全部記下，記完可以整串復原
- 任何一步失敗，前面已經記下的會自動撤銷，不會留下半套

動作清單在 ACTIONS：涵蓋記帳本裡所有會新增紀錄的功能。要加新功能時，在這裡加一個 Action 就好。
"""

import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Shortcut
from app.services.common import ServiceError


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: str = "text"  # text / amount / decimal / account / valued_account / stock_account / fx_account / category_expense /
    #                     category_income / loan / pledge / property / currency / choice
    required: bool = False  # 執行時一定要有值
    choices: tuple = ()  # kind == "choice"：(值, 標籤)
    hint: str = ""


@dataclass(frozen=True)
class Action:
    key: str
    label: str
    group: str
    icon: str
    fields: tuple[Field, ...]
    run: Callable  # (db, user_id, values, date, shortcut_name) -> (訊息, 紀錄種類, 紀錄 id)
    desc: str = ""


# ---------------------------------------------------------------- 各動作的執行方式


def _tx(type_):
    def run(db, uid, v, date, name):
        from app.services import transactions as tx_svc

        tx = tx_svc.create(db, uid, date=date, type_=type_, amount=v.get("amount"), account_id=_int(v.get("account_id")),
                           to_account_id=_int(v.get("to_account_id")), category_id=_int(v.get("category_id")),
                           note=v.get("note") or name)
        return f"{tx.category.name if tx.category else name} {tx.amount:,}", "tx", tx.id
    return run


def _revalue(db, uid, v, date, name):
    from app.services import transactions as tx_svc

    tx = tx_svc.revalue(db, uid, _int(v.get("account_id")), date, v.get("value", ""), note=v.get("note") or "")
    if tx is None:
        return "價值沒有變動", None, None
    return f"更新價值（差額 {tx.amount:+,}）", "tx", tx.id


def _stock(db, uid, v, date, name):
    from app.models import STOCK_KIND_LABELS
    from app.services import stocks

    t = stocks.create(db, uid, kind=v.get("kind") or "buy", date=date, account_id=_int(v.get("account_id")),
                      symbol=v.get("symbol", ""), name=v.get("name", "") or stocks.names(db, uid).get((v.get("symbol") or "").upper(), ""),
                      shares=v.get("shares", ""), price=v.get("price", ""), fee=v.get("fee", ""), tax="",
                      amount=v.get("amount", ""), note=v.get("note", ""))
    return f"{STOCK_KIND_LABELS.get(t.kind, '')} {t.symbol} {t.amount:,}", "stock", t.id


def _stock_price(db, uid, v, date, name):
    from app.services import stocks

    stocks.set_price(db, uid, v.get("symbol", ""), date, v.get("price", ""))
    return f"{(v.get('symbol') or '').upper()} 股價 {v.get('price')}", None, None


def _subscription(db, uid, v, date, name):
    from app.services import subscriptions as sub_svc

    s = sub_svc.create(db, uid, date=date, account_id=_int(v.get("account_id")), symbol=v.get("symbol", ""),
                       name=v.get("name", ""), count="1", shares=v.get("shares", ""), price=v.get("price", ""),
                       deducted=v.get("deducted", ""), result="pending", refund_date=None, refund="", note=v.get("note", ""))
    return f"申購 {s.symbol} 扣款 {s.deducted:,}", "subscription", s.id


def _deposit(db, uid, v, date, name):
    from app.services import stock_deposits as dep_svc

    amount = str(v.get("amount") or "").strip()
    if amount and v.get("direction") == "out":
        amount = f"-({amount})"
    d = dep_svc.create(db, uid, account_id=v.get("account_id"), date=date, amount=amount, note=v.get("note", ""))
    return f"投入本金 {d.amount:+,}", "deposit", d.id


def _pledge_new(db, uid, v, date, name):
    from app.services import pledges

    p = pledges.create(db, uid, date=date, account_id=_int(v.get("account_id")), symbol=v.get("symbol", ""),
                       shares=v.get("shares", ""), principal=v.get("principal", ""),
                       loan_account_id=_int(v.get("loan_account_id")) or _int(v.get("account_id")),
                       rate=v.get("rate", ""), note=v.get("note", ""))
    return f"質押 {p.symbol} 借款 {p.principal:,}", "pledge", p.id


def _pledge_event(db, uid, v, date, name):
    from app.models import PLEDGE_EVENT_LABELS
    from app.services import pledges

    e = pledges.add_event(db, uid, _int(v.get("pledge_id")), kind=v.get("kind") or "interest", date=date,
                          amount=v.get("amount", ""), shares=v.get("shares", ""), account_id=_int(v.get("account_id")),
                          note=v.get("note", ""))
    label = PLEDGE_EVENT_LABELS.get(e.kind, e.kind)
    return f"質押{label} {e.amount:,}" if e.amount else f"質押{label} {e.shares:,} 股", "pledge_event", e.id


def loan_split(db: Session, user_id: int, values: dict, as_of: dt.date) -> tuple[int, int]:
    """貸款這一期要繳的（本金, 利息）：有填金額就用「金額 − 利息」當本金。"""
    from app.services import loans as loan_svc

    loan = loan_svc.get(db, user_id, _int(values.get("loan_id")))
    principal, interest = loan_svc.state_of(loan, as_of).next_split()
    amount = str(values.get("amount") or "").replace(",", "").strip()
    if amount:
        total = int(amount)
        interest = min(interest, total)
        principal = total - interest
    elif principal is None:
        raise ServiceError(f"「{loan.name}」沒有固定的還款方式，要填每期金額")
    return principal, interest


def _loan_payment(db, uid, v, date, name):
    from app.services import loans as loan_svc

    loan = loan_svc.get(db, uid, _int(v.get("loan_id")))
    principal, interest = loan_split(db, uid, v, date)
    pay = loan_svc.add_payment(db, uid, loan.id, date=date, principal=principal, interest=interest, fee=v.get("fee", ""),
                               account_id=_int(v.get("account_id")) or loan.pay_account_id or loan.account_id,
                               note=v.get("note", ""))
    verb = "收款" if loan.is_lend else "繳款"
    return f"{loan.name} {verb} {pay.total:,}（本金 {principal:,}、利息 {interest:,}）", "loan_payment", pay.id


def _fx_exchange(db, uid, v, date, name):
    from app.services import fx

    t = fx.create(db, uid, kind="exchange", date=date, form=v.get("form") or "spot", from_currency=v.get("from_currency"),
                  from_amount=v.get("from_amount", ""), to_currency=v.get("to_currency"), to_amount=v.get("to_amount", ""),
                  rate=v.get("rate", ""), account_id=_int(v.get("account_id")), note=v.get("note", ""))
    return f"換匯 {t.from_currency} → {t.to_currency}", "fx", t.id


def _fx_interest(db, uid, v, date, name):
    from app.services import fx

    t = fx.create(db, uid, kind="interest", date=date, form=v.get("form") or "spot", from_currency=None, from_amount="",
                  to_currency=v.get("to_currency"), to_amount=v.get("to_amount", ""), rate="", account_id=None,
                  note=v.get("note", ""))
    return f"外幣利息 {t.to_currency} {v.get('to_amount')}", "fx", t.id


def _fx_rate(db, uid, v, date, name):
    from app.services import fx

    fx.set_rate(db, uid, v.get("currency", ""), date, v.get("rate", ""))
    return f"{v.get('currency')} 匯率 {v.get('rate')}", None, None


def _property_value(db, uid, v, date, name):
    from app.services import properties

    pv = properties.set_value(db, uid, _int(v.get("property_id")), date=date, value=v.get("value", ""), note=v.get("note", ""))
    return f"不動產估價 {pv.value:,}", "property_value", pv.id


# ---------------------------------------------------------------- 動作清單

NOTE = Field("note", "備註")
STOCK_KINDS = (("buy", "買進"), ("sell", "賣出"), ("cash_dividend", "現金股利"), ("stock_dividend", "股票股利"))

ACTIONS: dict[str, Action] = {a.key: a for a in [
    Action("expense", "支出", "收支", "💸", (
        Field("amount", "金額", "amount", True), Field("account_id", "帳戶", "account", True),
        Field("category_id", "分類", "category_expense", True), NOTE), _tx("expense")),
    Action("income", "收入", "收支", "💰", (
        Field("amount", "金額", "amount", True), Field("account_id", "帳戶", "account", True),
        Field("category_id", "分類", "category_income", True), NOTE), _tx("income")),
    Action("transfer", "轉帳", "收支", "🔄", (
        Field("amount", "金額", "amount", True), Field("account_id", "轉出帳戶", "account", True),
        Field("to_account_id", "轉入帳戶", "account", True), NOTE), _tx("transfer"),
        "銀行互轉、提款、繳卡費"),
    Action("revalue", "更新資產價值", "收支", "📐", (
        Field("account_id", "帳戶", "valued_account", True), Field("value", "目前價值", "amount", True), NOTE),
        _revalue, "不動產、其他資產帳戶：記一筆價值調整補上差額，不算收入或支出"),
    Action("stock_trade", "股票買賣／股利", "股票", "📈", (
        Field("kind", "種類", "choice", True, STOCK_KINDS), Field("account_id", "交割帳戶", "stock_account", True),
        Field("symbol", "股票代號", "text", True), Field("name", "名稱"),
        Field("shares", "股數", "amount"), Field("price", "價格", "decimal"),
        Field("amount", "股利金額", "amount", hint="現金股利才需要"),
        Field("fee", "手續費", "amount", hint="空白＝依帳戶設定自動算"), NOTE), _stock),
    Action("stock_price", "更新股價", "股票", "🏷️", (
        Field("symbol", "股票代號", "text", True), Field("price", "股價", "decimal", True)), _stock_price),
    Action("subscription", "股票申購", "股票", "🎫", (
        Field("account_id", "扣款帳戶", "stock_account", True), Field("symbol", "股票代號", "text", True),
        Field("name", "名稱"), Field("shares", "股數", "amount", True), Field("price", "承銷價", "decimal", True),
        Field("deducted", "扣款金額", "amount", hint="空白＝承銷價 × 股數 + 70"), NOTE), _subscription),
    Action("deposit", "投入本金", "股票", "🏦", (
        Field("direction", "方向", "choice", True, (("in", "入金"), ("out", "領回"))),
        Field("amount", "金額", "amount", True), Field("account_id", "證券戶", "stock_account", True), NOTE), _deposit),
    Action("pledge_new", "股票質押借款", "股票", "🔒", (
        Field("account_id", "股票所在帳戶", "stock_account", True), Field("symbol", "股票代號", "text", True),
        Field("shares", "質押股數", "amount", True), Field("principal", "借款金額", "amount", True),
        Field("loan_account_id", "撥款帳戶", "account"), Field("rate", "年利率 %", "decimal"), NOTE), _pledge_new),
    Action("pledge_event", "質押還款／付息", "股票", "🔓", (
        Field("pledge_id", "質押", "pledge", True),
        Field("kind", "種類", "choice", True, (("interest", "付息"), ("repay", "還款"), ("add", "增加擔保"), ("release", "解除擔保"))),
        Field("amount", "金額", "amount"), Field("shares", "股數", "amount", hint="增加／解除擔保才需要"),
        Field("account_id", "帳戶", "account"), NOTE), _pledge_event),
    Action("loan_payment", "貸款繳款／收款", "貸款", "🏛️", (
        Field("loan_id", "貸款", "loan", True),
        Field("amount", "每期金額", "amount", hint="空白＝依本期應繳；利息依餘額算，本金＝金額 − 利息"),
        Field("account_id", "扣款／入帳帳戶", "account", hint="空白＝貸款設定的帳戶"),
        Field("fee", "手續費", "amount"), NOTE), _loan_payment),
    Action("fx_exchange", "換匯", "外匯", "💱", (
        Field("from_currency", "付出幣別", "currency", True), Field("from_amount", "付出金額", "decimal", True),
        Field("to_currency", "取得幣別", "currency", True), Field("to_amount", "取得金額", "decimal", True),
        Field("account_id", "新台幣扣款／入帳帳戶", "fx_account"), Field("rate", "匯率", "decimal"),
        Field("form", "形式", "choice", False, (("spot", "即期"), ("cash", "現鈔"))), NOTE), _fx_exchange),
    Action("fx_interest", "外幣利息", "外匯", "🪙", (
        Field("to_currency", "幣別", "currency", True), Field("to_amount", "利息金額", "decimal", True), NOTE), _fx_interest),
    Action("fx_rate", "更新匯率", "外匯", "📉", (
        Field("currency", "幣別", "currency", True), Field("rate", "匯率", "decimal", True)), _fx_rate),
    Action("property_value", "不動產估價", "不動產", "🏠", (
        Field("property_id", "不動產", "property", True), Field("value", "估價", "amount", True), NOTE), _property_value),
]}

# 舊格式（第一版只有三種）轉成新的動作
_LEGACY = {"stock": "stock_trade", "loan": "loan_payment"}


def _int(v) -> int | None:
    s = str(v or "").strip()
    return int(s) if s.isdigit() else None


# ---------------------------------------------------------------- 讀寫


def steps_of(sc: Shortcut) -> list[dict]:
    """[{"action": key, "values": {...}, "ask": [...]}]"""
    data = json.loads(sc.data or "{}")
    if "steps" in data:
        return data["steps"]
    # 第一版：action 欄位 + 平的欄位
    action = sc.action
    if action == "tx":
        action = data.get("type") or "expense"
    action = _LEGACY.get(action, action)
    return [{"action": action, "values": {k: v for k, v in data.items() if v not in (None, "")}, "ask": []}]


def list_all(db: Session, user_id: int) -> list[Shortcut]:
    stmt = select(Shortcut).where(Shortcut.user_id == user_id).order_by(Shortcut.sort_order, Shortcut.id)
    return list(db.scalars(stmt))


def get(db: Session, user_id: int, sc_id: int) -> Shortcut:
    sc = db.get(Shortcut, sc_id)
    if sc is None or sc.user_id != user_id:
        raise ServiceError("找不到這個快捷鍵")
    return sc


def clean_steps(steps: list[dict]) -> list[dict]:
    out = []
    for st in steps:
        action = ACTIONS.get(st.get("action"))
        if action is None:
            continue
        names = {f.name for f in action.fields}
        values = {k: str(v).strip() for k, v in (st.get("values") or {}).items() if k in names and str(v or "").strip()}
        ask = [k for k in st.get("ask") or [] if k in names]
        out.append({"action": action.key, "values": values, "ask": ask})
    return out


def missing(step: dict) -> list[str]:
    """必填但沒有固定值、也沒有設成每次詢問的欄位。"""
    action = ACTIONS[step["action"]]
    return [f.label for f in action.fields if f.required and f.name not in step["values"] and f.name not in step["ask"]]


def save(db: Session, user_id: int, sc_id: int | None, *, name: str, icon: str, confirm: bool,
         steps: list[dict]) -> Shortcut:
    name = (name or "").strip()
    if not name:
        raise ServiceError("請輸入名稱")
    steps = clean_steps(steps)
    if not steps:
        raise ServiceError("至少要加入一個動作")
    for i, st in enumerate(steps, 1):
        lack = missing(st)
        if lack:
            raise ServiceError(f"第 {i} 個動作「{ACTIONS[st['action']].label}」還沒填：{'、'.join(lack)}（或勾「每次詢問」）")
    if sc_id is None:
        order = (db.scalar(select(func.max(Shortcut.sort_order)).where(Shortcut.user_id == user_id)) or 0) + 1
        sc = Shortcut(user_id=user_id, sort_order=order)
        db.add(sc)
    else:
        sc = get(db, user_id, sc_id)
    sc.name, sc.icon = name[:64], (icon or "⚡").strip()[:16] or "⚡"
    sc.auto = not confirm
    sc.action = steps[0]["action"] if len(steps) == 1 else "multi"
    sc.data = json.dumps({"steps": steps}, ensure_ascii=False)
    db.commit()
    return sc


def delete(db: Session, user_id: int, sc_id: int) -> None:
    db.delete(get(db, user_id, sc_id))
    db.commit()


def reorder(db: Session, user_id: int, ids: list[int]) -> None:
    by_id = {sc.id: sc for sc in list_all(db, user_id)}
    for i, sc_id in enumerate(i for i in ids if i in by_id):
        by_id[sc_id].sort_order = i + 1
    db.commit()


def needs_input(sc: Shortcut) -> bool:
    """按下去要不要先跳出表單：有「每次詢問」的欄位，或設定成執行前確認。"""
    return not sc.auto or any(st["ask"] for st in steps_of(sc))


# ---------------------------------------------------------------- 執行


def run(db: Session, user_id: int, sc: Shortcut, date: dt.date | None = None,
        answers: list[dict] | None = None) -> dict:
    """依序執行每個動作。answers：每一步詢問到的值（或確認時改過的值），蓋過預設值。

    回傳 {"messages": [...], "records": [(種類, id), ...]}；中途失敗會撤銷已經記下的，再丟出錯誤。
    """
    date = date or dt.date.today()
    messages, records = [], []
    for i, st in enumerate(steps_of(sc)):
        action = ACTIONS.get(st["action"])
        if action is None:
            raise ServiceError(f"第 {i + 1} 個動作已經不支援")
        values = dict(st["values"])
        if answers and i < len(answers):
            values.update({k: v for k, v in answers[i].items() if v is not None})
        try:
            msg, kind, rec_id = action.run(db, user_id, values, date, sc.name)
        except ServiceError as exc:
            db.rollback()
            undo(db, user_id, records)
            prefix = f"第 {i + 1} 步「{action.label}」：" if len(steps_of(sc)) > 1 else ""
            raise ServiceError(prefix + str(exc)) from exc
        messages.append(msg)
        if kind:
            records.append((kind, rec_id))
    return {"messages": messages, "records": records}


def undo(db: Session, user_id: int, records: list[tuple[str, int]]) -> None:
    """撤銷剛剛記下的紀錄（倒著刪）。"""
    from app.services import fx, loans, pledges, properties, stock_deposits, stocks, subscriptions
    from app.services import transactions as tx_svc

    deleters = {
        "tx": tx_svc.delete, "stock": stocks.delete, "subscription": subscriptions.delete,
        "deposit": stock_deposits.delete, "pledge": pledges.delete, "pledge_event": pledges.delete_event,
        "loan_payment": loans.delete_payment, "fx": fx.delete, "property_value": properties.delete_value,
    }
    for kind, rec_id in reversed(records):
        fn = deleters.get(kind)
        if fn is None:
            raise ServiceError("無法復原")
        fn(db, user_id, int(rec_id))
