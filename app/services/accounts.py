"""帳戶與餘額計算。餘額不另外儲存，一律由期初餘額加上交易算出。"""

import datetime as dt

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import UNTRACKABLE_TYPES, Account, AccountType, FxTrade, StockTrade, Transaction, TxType
from app.services.common import ServiceError


def list_accounts(db: Session, user_id: int, active_only: bool = False) -> list[Account]:
    stmt = select(Account).where(Account.user_id == user_id)
    if active_only:
        stmt = stmt.where(Account.is_active.is_(True))
    stmt = stmt.order_by(Account.is_active.desc(), Account.sort_order, Account.id)
    return list(db.scalars(stmt))


def get(db: Session, user_id: int, account_id: int) -> Account:
    acc = db.get(Account, account_id)
    if acc is None or acc.user_id != user_id:
        raise ServiceError("找不到這個帳戶")
    return acc


def get_by_name(db: Session, user_id: int, name: str) -> Account | None:
    return db.scalar(select(Account).where(Account.user_id == user_id, Account.name == name))


def _validate(
    db: Session,
    user_id: int,
    name: str,
    type_: str,
    statement_day: int | None,
    due_day: int | None,
    default_payment_account_id: int | None,
    exclude_id: int | None = None,
) -> str:
    name = name.strip()
    if not name:
        raise ServiceError("請輸入帳戶名稱")
    try:
        AccountType(type_)
    except ValueError as exc:
        raise ServiceError("帳戶類型不正確") from exc
    existing = get_by_name(db, user_id, name)
    if existing and existing.id != exclude_id:
        raise ServiceError(f"帳戶「{name}」已存在")
    for label, day in (("結帳日", statement_day), ("繳款日", due_day)):
        if day is not None and not 1 <= day <= 31:
            raise ServiceError(f"{label}必須在 1 到 31 之間")
    if default_payment_account_id is not None:
        get(db, user_id, default_payment_account_id)
    return name


def create(
    db: Session,
    user_id: int,
    name: str,
    type_: str = AccountType.BANK,
    opening_balance: int = 0,
    opening_date: dt.date | None = None,
    institution: str = "",
    note: str = "",
    statement_day: int | None = None,
    due_day: int | None = None,
    default_payment_account_id: int | None = None,
    sort_order: int | None = None,
    use_fx: bool = False,
    use_stock: bool = False,
    stock_fee_discount: str = "1",
    stock_min_fee: int = 20,
    stock_fixed_fee: int | None = None,
    stock_settle: str = "TWD",
    track_balance: bool = True,
    managed: bool = False,
    commit: bool = True,
) -> Account:
    name = _validate(
        db, user_id, name, type_, statement_day, due_day, default_payment_account_id
    )
    if sort_order is None:
        sort_order = (
            db.scalar(select(func.max(Account.sort_order)).where(Account.user_id == user_id)) or 0
        ) + 1
    is_card = type_ == AccountType.CREDIT_CARD
    acc = Account(
        user_id=user_id,
        name=name,
        type=type_,
        opening_balance=opening_balance,
        opening_date=opening_date,
        institution=institution.strip(),
        note=note,
        statement_day=statement_day if is_card else None,
        due_day=due_day if is_card else None,
        default_payment_account_id=default_payment_account_id if is_card else None,
        sort_order=sort_order,
        use_fx=bool(use_fx) and type_ == AccountType.BANK,
        use_stock=bool(use_stock) and type_ == AccountType.BANK,
        stock_fee_discount=stock_fee_discount or "1",
        stock_min_fee=stock_min_fee if stock_min_fee is not None else 20,
        stock_fixed_fee=stock_fixed_fee,
        stock_settle=stock_settle or "TWD",
        track_balance=bool(track_balance) or type_ not in UNTRACKABLE_TYPES,
        managed=bool(managed) and type_ == AccountType.BANK,
    )
    db.add(acc)
    if commit:
        db.commit()
    else:
        db.flush()
    return acc


def update(db: Session, user_id: int, account_id: int, **fields) -> Account:
    acc = get(db, user_id, account_id)
    name = _validate(
        db,
        user_id,
        fields.get("name", acc.name),
        fields.get("type_", acc.type),
        fields.get("statement_day", acc.statement_day),
        fields.get("due_day", acc.due_day),
        fields.get("default_payment_account_id", acc.default_payment_account_id),
        exclude_id=acc.id,
    )
    acc.name = name
    if "type_" in fields:
        acc.type = fields["type_"]
    for key in (
        "opening_balance",
        "opening_date",
        "institution",
        "note",
        "statement_day",
        "due_day",
        "default_payment_account_id",
        "is_active",
        "sort_order",
        "use_fx",
        "use_stock",
        "stock_fee_discount",
        "stock_min_fee",
        "stock_fixed_fee",
        "stock_settle",
        "track_balance",
        "managed",
    ):
        if key in fields:
            setattr(acc, key, fields[key])
    if acc.type != AccountType.CREDIT_CARD:
        acc.statement_day = acc.due_day = acc.default_payment_account_id = None
    if acc.type not in UNTRACKABLE_TYPES:
        acc.track_balance = True
    if acc.type != AccountType.BANK:
        acc.use_fx = False
        acc.use_stock = False
        acc.managed = False
    if _settle_changed(acc):
        # 交割方式改了：外國股票的錢改從外幣部位（或新台幣）進出，外幣不能因此不夠
        from app.services import fx

        db.flush()
        try:
            fx._check_book(db, user_id)
        except ServiceError as exc:
            db.rollback()
            raise ServiceError(f"改成外幣交割之後外幣不夠：{exc}") from exc
    db.commit()
    return acc


def _settle_changed(acc) -> bool:
    from sqlalchemy import inspect

    return inspect(acc).attrs.stock_settle.history.has_changes()


def transaction_count(db: Session, user_id: int, account_id: int) -> int:
    """這個帳戶被多少筆紀錄用到（明細加上換匯）。"""
    tx = db.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.user_id == user_id,
            (Transaction.account_id == account_id) | (Transaction.to_account_id == account_id),
        )
    ) or 0
    fx = db.scalar(
        select(func.count()).select_from(FxTrade).where(
            FxTrade.user_id == user_id, FxTrade.account_id == account_id
        )
    ) or 0
    stock = db.scalar(
        select(func.count()).select_from(StockTrade).where(
            StockTrade.user_id == user_id, StockTrade.account_id == account_id
        )
    ) or 0
    from app.models import (
        RecurringRule,
        StockDeposit,
        StockPledge,
        StockPledgeEvent,
        StockRebate,
        StockSubscription,
    )

    pledge = db.scalar(
        select(func.count()).select_from(StockPledge).where(
            StockPledge.user_id == user_id,
            (StockPledge.account_id == account_id) | (StockPledge.loan_account_id == account_id),
        )
    ) or 0
    pledge += db.scalar(
        select(func.count()).select_from(StockPledgeEvent).where(
            StockPledgeEvent.user_id == user_id, StockPledgeEvent.account_id == account_id
        )
    ) or 0
    extras = (
        (
            db.scalar(
                select(func.count()).select_from(StockRebate).where(
                    StockRebate.user_id == user_id, StockRebate.account_id == account_id
                )
            ) or 0
        )
        + (
            db.scalar(
                select(func.count()).select_from(StockSubscription).where(
                    StockSubscription.user_id == user_id, StockSubscription.account_id == account_id
                )
            ) or 0
        )
        + (
            db.scalar(
                select(func.count()).select_from(StockDeposit).where(
                    StockDeposit.user_id == user_id, StockDeposit.account_id == account_id
                )
            ) or 0
        )
        + (
            db.scalar(
                select(func.count()).select_from(RecurringRule).where(
                    RecurringRule.user_id == user_id,
                    (RecurringRule.account_id == account_id) | (RecurringRule.to_account_id == account_id),
                )
            ) or 0
        )
    )
    from app.services import loans, properties

    return (tx + fx + stock + pledge + extras + loans.count_for_account(db, user_id, account_id)
            + properties.count_for_account(db, user_id, account_id))


def delete(db: Session, user_id: int, account_id: int) -> None:
    """只有沒有任何交易的帳戶可以刪除；有交易的請改用停用。"""
    acc = get(db, user_id, account_id)
    if transaction_count(db, user_id, account_id):
        raise ServiceError("這個帳戶已經有交易紀錄，不能刪除；可以改成停用，歷史資料會保留")
    for other in list_accounts(db, user_id):
        if other.default_payment_account_id == acc.id:
            other.default_payment_account_id = None
    db.delete(acc)
    db.commit()


def balances(db: Session, user_id: int, as_of: dt.date | None = None) -> dict[int, int]:
    """各帳戶在 as_of 當天結束時的餘額（含當天）。as_of 為 None 表示全部交易。"""
    accounts = list_accounts(db, user_id)
    # 期初日期之前，帳戶還不存在，期初餘額不算進去
    result = {
        a.id: a.opening_balance
        if as_of is None or a.opening_date is None or a.opening_date <= as_of
        else 0
        for a in accounts
    }

    live = [Transaction.user_id == user_id, Transaction.deleted_at.is_(None)]
    if as_of is not None:
        live.append(Transaction.date <= as_of)

    # 從 account_id 流出或流入
    # 收入、價值調整（本身帶正負號）讓帳戶增加；支出、轉出讓帳戶減少
    signed = case(
        (Transaction.type.in_([TxType.INCOME, TxType.ADJUSTMENT]), Transaction.amount),
        else_=-Transaction.amount,
    )
    rows = db.execute(
        select(Transaction.account_id, func.sum(signed)).where(*live).group_by(Transaction.account_id)
    )
    for account_id, total in rows:
        result[account_id] = result.get(account_id, 0) + int(total or 0)

    # 轉入 to_account_id
    rows = db.execute(
        select(Transaction.to_account_id, func.sum(Transaction.amount))
        .where(*live, Transaction.type == TxType.TRANSFER)
        .group_by(Transaction.to_account_id)
    )
    for account_id, total in rows:
        result[account_id] = result.get(account_id, 0) + int(total or 0)

    # 換匯：用新台幣買外幣時從銀行扣款、賣外幣時入帳（不是消費，所以不在明細裡）
    from app.services import fx  # 避免循環匯入

    for account_id, delta in fx.twd_flows(db, user_id, as_of).items():
        result[account_id] = result.get(account_id, 0) + delta

    # 股票：買進從交割戶扣款，賣出與現金股利存入交割戶
    from app.services import stocks

    for account_id, delta in stocks.twd_flows(db, user_id, as_of).items():
        result[account_id] = result.get(account_id, 0) + delta

    # 股票申購：扣款與未中籤退款（中籤的金額在買進那筆）
    from app.services import subscriptions

    for account_id, delta in subscriptions.twd_flows(db, user_id, as_of).items():
        result[account_id] = result.get(account_id, 0) + delta

    # 股票手續費折讓：券商退回的手續費存入帳戶
    from app.services import stock_rebates

    for account_id, delta in stock_rebates.twd_flows(db, user_id, as_of).items():
        result[account_id] = result.get(account_id, 0) + delta

    # 股票質押：借款撥入、還款與付息
    from app.services import pledges

    for account_id, delta in pledges.twd_flows(db, user_id, as_of).items():
        result[account_id] = result.get(account_id, 0) + delta

    # 貸款（撥款、繳款）與不動產（購入、出售）
    from app.services import loans, properties

    for mod in (loans, properties):
        for account_id, delta in mod.twd_flows(db, user_id, as_of).items():
            result[account_id] = result.get(account_id, 0) + delta
    return result


def reorder(db: Session, user_id: int, ids: list[int]) -> None:
    """依照拖曳後的順序重排帳戶。只動到列出的帳戶，它們沿用原本佔用的那些位置，
    所以只排某一組（例如銀行）不會影響其他組的相對順序。"""
    accs = {a.id: a for a in list_accounts(db, user_id) if a.id in set(ids)}
    if len(accs) != len(set(ids)):
        raise ServiceError("找不到帳戶")
    slots = sorted((a.sort_order, a.id) for a in accs.values())
    used = set()
    for (slot, _), acc_id in zip(slots, ids):
        accs[acc_id].sort_order = slot
        used.add(slot)
    if len(used) != len(slots):  # 舊資料可能有重複的 sort_order：重新編號整份清單
        for i, acc in enumerate(sorted(list_accounts(db, user_id),
                                       key=lambda x: (x.sort_order, x.id)), start=1):
            acc.sort_order = i * 10
        return reorder(db, user_id, ids)
    db.commit()
