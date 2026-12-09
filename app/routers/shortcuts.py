"""快捷鍵：設定頁、編輯動作清單、執行（直接記下或先問）、復原。"""

import datetime as dt
import json
import re

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_db
from app.models import CategoryKind, User
from app.services import accounts as account_svc
from app.services import categories as category_svc
from app.services import shortcuts as svc
from app.services.common import ServiceError
from app.web import done, opt_date, templates

router = APIRouter(prefix="/shortcuts")

ICONS = ["⚡", "👪", "🏠", "🏛️", "💳", "💰", "💸", "📈", "🎫", "💱", "🍱", "⛽", "🎁", "📱", "🚗", "🧾"]


def _choices(db: Session, user: User) -> dict:
    """各種下拉選單的選項：{欄位種類: [(值, 標籤), ...]}"""
    from app.services import fx, loans, pledges, properties, stocks

    accounts = account_svc.list_accounts(db, user.id, active_only=True)
    open_loans = [l for l in loans.list_loans(db, user.id) if not loans.state_of(l).is_closed]
    acc = lambda items: [(str(a.id), f"{a.icon} {a.name}") for a in items]  # noqa: E731
    return {
        "account": acc(accounts),
        "valued_account": acc([a for a in accounts if a.is_valued]),
        "stock_account": acc(stocks.settlement_accounts(db, user.id)),
        "fx_account": acc(fx.funding_accounts(db, user.id)),
        "category_expense": [(str(c.id), c.full_name) for c in
                             category_svc.list_categories(db, user.id, CategoryKind.EXPENSE, active_only=True)],
        "category_income": [(str(c.id), c.full_name) for c in
                            category_svc.list_categories(db, user.id, CategoryKind.INCOME, active_only=True)],
        "loan": [(str(l.id), l.name + ("（借出）" if l.is_lend else "")) for l in open_loans],
        "pledge": [(str(st.pledge.id), f"{st.pledge.symbol} {st.pledge.date:%Y/%m/%d} 借 {st.pledge.principal:,}")
                   for st in pledges.states(db, user.id)],
        "property": [(str(p.id), p.name) for p in properties.list_properties(db, user.id)],
        "currency": list(fx.CURRENCIES),
        # 貸款下拉選單分兩區：自己借的（繳款）和借給別人的（收款），不要穿插
        "loan_groups": [(title, items) for title, items in (
            ("繳款（借入）", [(str(l.id), l.name) for l in open_loans if not l.is_lend]),
            ("收款（借出）", [(str(l.id), l.name) for l in open_loans if l.is_lend]),
        ) if items],
    }


def _label_of(choices: dict, field, value) -> str:
    if field.kind == "choice":
        return dict(field.choices).get(value, value)
    if field.kind in choices:
        return dict(choices[field.kind]).get(str(value), value)
    return value


def _summary(steps: list[dict], choices: dict) -> str:
    parts = []
    for st in steps:
        action = svc.ACTIONS.get(st["action"])
        if not action:
            continue
        shown = []
        for f in action.fields:
            if f.name == "note":
                continue
            if f.name in st["ask"]:
                shown.append(f"{f.label}？")
            elif f.name in st["values"]:
                v = st["values"][f.name]
                shown.append(f"{int(v):,}" if f.kind == "amount" and v.isdigit() else str(_label_of(choices, f, v)))
        parts.append(f"{action.label}：{' · '.join(shown[:4])}")
    return "；".join(parts)


# ---------------------------------------------------------------- 編輯表單


def _parse_steps(data: dict) -> list[dict]:
    """表單欄位：s{i}_action、s{i}_v_{欄位}、s{i}_ask_{欄位}。"""
    idx = sorted({int(m.group(1)) for k in data for m in [re.match(r"s(\d+)_action$", k)] if m})
    steps = []
    for i in idx:
        p = f"s{i}_"
        steps.append({
            "action": data[f"{p}action"],
            "values": {k[len(p) + 2:]: v for k, v in data.items() if k.startswith(p + "v_")},
            "ask": [k[len(p) + 4:] for k in data if k.startswith(p + "ask_")],
        })
    return steps


def _editor(request, db, user, *, form: dict, sc=None, error=None):
    return templates.TemplateResponse(request, "partials/shortcut_sheet.html", {
        "user": user, "form": form, "sc": sc, "error": error, "icons": ICONS, "choices": _choices(db, user),
        "actions": svc.ACTIONS, "groups": _groups(),
    })


def _groups() -> list[tuple[str, list]]:
    out: dict[str, list] = {}
    for a in svc.ACTIONS.values():
        out.setdefault(a.group, []).append(a)
    return list(out.items())


@router.get("")
def shortcuts_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    choices = _choices(db, user)
    items = [(sc, _summary(svc.steps_of(sc), choices), svc.needs_input(sc)) for sc in svc.list_all(db, user.id)]
    return templates.TemplateResponse(request, "shortcuts.html", {"user": user, "items": items})


@router.get("/new")
def new_shortcut(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _editor(request, db, user, form={"name": "", "icon": "⚡", "confirm": False, "steps": []})


@router.get("/{sc_id}/edit")
def edit_shortcut(request: Request, sc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    sc = svc.get(db, user.id, sc_id)
    form = {"name": sc.name, "icon": sc.icon, "confirm": not sc.auto, "steps": svc.steps_of(sc)}
    return _editor(request, db, user, form=form, sc=sc)


@router.post("/form")
async def edit_steps(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """加入、移除、上移動作：把目前的表單送回來，改完重新畫。"""
    data = dict(await request.form())
    steps = _parse_steps(data)
    op = data.get("op", "")
    if op.startswith("add:") and op[4:] in svc.ACTIONS:
        steps.append({"action": op[4:], "values": {}, "ask": []})
    elif op.startswith("remove:") and op[7:].isdigit():
        i = int(op[7:])
        if 0 <= i < len(steps):
            steps.pop(i)
    elif op.startswith("up:") and op[3:].isdigit():
        i = int(op[3:])
        if 0 < i < len(steps):
            steps[i - 1], steps[i] = steps[i], steps[i - 1]
    sc_id = data.get("sc_id", "")
    sc = svc.get(db, user.id, int(sc_id)) if sc_id.isdigit() else None
    form = {"name": data.get("name", ""), "icon": data.get("icon", "⚡"), "confirm": bool(data.get("confirm")), "steps": steps}
    return _editor(request, db, user, form=form, sc=sc)


async def _save(request: Request, db: Session, user: User, sc_id: int | None):
    data = dict(await request.form())
    steps = _parse_steps(data)
    form = {"name": data.get("name", ""), "icon": data.get("icon", "⚡"), "confirm": bool(data.get("confirm")), "steps": steps}
    try:
        svc.save(db, user.id, sc_id, name=form["name"], icon=form["icon"], confirm=form["confirm"], steps=steps)
    except ServiceError as exc:
        db.rollback()
        return _editor(request, db, user, form=form, sc=svc.get(db, user.id, sc_id) if sc_id else None, error=str(exc))
    return done(request, "/shortcuts")


@router.post("")
async def create_shortcut(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return await _save(request, db, user, None)


@router.post("/reorder")
def reorder_shortcuts(ids: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db)):
    svc.reorder(db, user.id, [int(x) for x in ids.split(",") if x.strip().isdigit()])
    return HTMLResponse("", status_code=204)


@router.post("/undo")
def undo_shortcut(request: Request, records: str = Form("[]"), user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
    try:
        svc.undo(db, user.id, [tuple(r) for r in json.loads(records)])
        ctx = {"message": "已復原", "ok": True}
    except (ServiceError, ValueError) as exc:
        db.rollback()
        ctx = {"message": str(exc) or "無法復原", "ok": False}
    return templates.TemplateResponse(request, "partials/shortcut_toast.html", ctx)


@router.post("/{sc_id}")
async def update_shortcut(request: Request, sc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return await _save(request, db, user, sc_id)


@router.post("/{sc_id}/delete")
def delete_shortcut(request: Request, sc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    svc.delete(db, user.id, sc_id)
    return done(request, "/shortcuts")


# ---------------------------------------------------------------- 執行


def _run_sheet(request, db, user, sc, *, date=None, answers=None, error=None):
    """執行前的表單：日期，加上每一步要問的欄位（設定成「執行前確認」時，所有欄位都列出來可以改）。"""
    steps = []
    for i, st in enumerate(svc.steps_of(sc)):
        action = svc.ACTIONS.get(st["action"])
        if not action:
            continue
        names = [f.name for f in action.fields] if not sc.auto else st["ask"]
        given = (answers[i] if answers and i < len(answers) else {})
        fields = [(f, given.get(f.name, st["values"].get(f.name, ""))) for f in action.fields if f.name in names]
        steps.append({"i": i, "action": action, "fields": fields})
    return templates.TemplateResponse(request, "partials/shortcut_run_sheet.html", {
        "user": user, "sc": sc, "steps": steps, "choices": _choices(db, user), "error": error,
        "date": (date or dt.date.today()).isoformat(),
    })


@router.get("/{sc_id}/run")
def run_form(request: Request, sc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _run_sheet(request, db, user, svc.get(db, user.id, sc_id))


@router.post("/{sc_id}/run")
async def run_shortcut(request: Request, sc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    sc = svc.get(db, user.id, sc_id)
    data = dict(await request.form())
    from_sheet = data.get("from_sheet") == "1"
    n = len(svc.steps_of(sc))
    answers = [{k[len(f"a{i}_"):]: v for k, v in data.items() if k.startswith(f"a{i}_")} for i in range(n)]
    date = opt_date(data.get("date", "")) or dt.date.today()
    try:
        result = svc.run(db, user.id, sc, date, answers)
    except ServiceError as exc:
        if from_sheet:
            return _run_sheet(request, db, user, sc, date=date, answers=answers, error=str(exc))
        return templates.TemplateResponse(request, "partials/shortcut_toast.html",
                                          {"message": f"{sc.name}：{exc}", "ok": False})
    ctx = {"message": f"已記下「{sc.name}」：" + "；".join(result["messages"]), "ok": True,
           "records": json.dumps(result["records"]) if result["records"] else None, "oob": from_sheet}
    response = templates.TemplateResponse(request, "partials/shortcut_toast.html", ctx)
    if from_sheet:
        response.headers["HX-Trigger-After-Swap"] = "closeSheet"
    return response
