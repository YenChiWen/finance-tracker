"""SQLAlchemy 資料模型。設計說明見 docs/DATA_MODEL.md。

金額一律以整數（新台幣元）儲存；交易金額恆為正，方向由交易種類決定。
"""

from __future__ import annotations

import datetime as dt
import json
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import false as sa_false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class AccountType(StrEnum):
    BANK = "bank"
    CREDIT_CARD = "credit_card"
    CASH = "cash"
    STORED_VALUE = "stored_value"
    LOAN = "loan"
    PROPERTY = "property"
    OTHER_ASSET = "other_asset"


ACCOUNT_TYPE_LABELS = {
    AccountType.BANK: "銀行",
    AccountType.CREDIT_CARD: "信用卡",
    AccountType.CASH: "現金",
    AccountType.STORED_VALUE: "儲值／電子支付",
    AccountType.LOAN: "貸款",
    AccountType.PROPERTY: "不動產",
    AccountType.OTHER_ASSET: "其他資產",
}


ACCOUNT_TYPE_ICONS = {
    AccountType.BANK: "🏦",
    AccountType.CREDIT_CARD: "💳",
    AccountType.CASH: "💵",
    AccountType.STORED_VALUE: "📱",
    AccountType.LOAN: "🧾",
    AccountType.PROPERTY: "🏠",
    AccountType.OTHER_ASSET: "💎",
}

# 價值會變動、需要不定期「更新價值」的資產（市值調整不算收入或支出）
VALUED_TYPES = {AccountType.PROPERTY, AccountType.OTHER_ASSET}

# 可以選擇「不追蹤餘額」的帳戶類型
UNTRACKABLE_TYPES = {AccountType.CASH, AccountType.STORED_VALUE}

# 負債類帳戶：畫面上輸入正數（欠多少），資料庫存負數
LIABILITY_TYPES = {AccountType.CREDIT_CARD, AccountType.LOAN}


class CategoryKind(StrEnum):
    EXPENSE = "expense"
    INCOME = "income"


class TxType(StrEnum):
    EXPENSE = "expense"
    INCOME = "income"
    TRANSFER = "transfer"
    # 市值調整：只改變某個資產帳戶的價值，不是現金流（不算收入或支出）。金額可正可負。
    ADJUSTMENT = "adjustment"


TX_TYPE_LABELS = {
    TxType.EXPENSE: "支出",
    TxType.INCOME: "收入",
    TxType.TRANSFER: "轉帳",
    TxType.ADJUSTMENT: "價值調整",
}


class TimestampMixin:
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(64), default="")
    # 個人設定（JSON），例如 {"nav": ["transactions", "reports"]}
    preferences: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    # 管理員：只能進 /admin 看、改所有使用者的資料，不能記帳
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())

    @property
    def prefs(self) -> dict:
        try:
            value = json.loads(self.preferences or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    @property
    def nav_keys(self) -> list[str] | None:
        keys = self.prefs.get("nav")
        return keys if isinstance(keys, list) else None


class Account(TimestampMixin, Base):
    __tablename__ = "accounts"
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    type: Mapped[str] = mapped_column(String(16), default=AccountType.BANK)
    institution: Mapped[str] = mapped_column(String(64), default="")
    currency: Mapped[str] = mapped_column(String(3), default="TWD")
    opening_balance: Mapped[int] = mapped_column(Integer, default=0)
    opening_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    # 只有信用卡使用
    statement_day: Mapped[int | None] = mapped_column(Integer, nullable=True)
    due_day: Mapped[int | None] = mapped_column(Integer, nullable=True)
    default_payment_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id"), nullable=True
    )
    # 銀行帳戶的用途勾選：可以用來換匯（之後股票也會加一個類似的勾選）
    use_fx: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # 股票交割戶：可以用來買賣股票；手續費折數（例如 0.6 = 六折）與最低手續費
    use_stock: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    stock_fee_discount: Mapped[str] = mapped_column(String(16), default="1", server_default="1")
    stock_min_fee: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    # 定期定額等優惠的固定手續費（例如 1 元）；None 表示沒有
    stock_fixed_fee: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 外國股票的交割方式：TWD＝台幣交割（從這個帳戶扣新台幣）；FX＝外幣交割（從這個帳戶的外幣部位扣）
    stock_settle: Mapped[str] = mapped_column(String(8), default="TWD", server_default="TWD")
    # 不追蹤餘額（現金、電子支付）：記帳時照樣可以選，但不顯示餘額、不算進資產；
    # 轉進來的錢（提款、儲值）視為花掉，報表裡沒記明細的部分列成「現金零用（未記明細）」
    track_balance: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    # 代管（幫別人操作的帳戶，例如代操股票）：照樣記錄交易，但這個帳戶和它的股票
    # 都不算進你的資產、淨值、收支與現金流；也不顯示餘額（沒有實際的現金紀錄）
    managed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    @property
    def counts(self) -> bool:
        """這個帳戶的餘額要不要算進你的資產與現金。"""
        return self.track_balance and not self.managed

    @property
    def type_label(self) -> str:
        return ACCOUNT_TYPE_LABELS.get(AccountType(self.type), self.type)

    @property
    def icon(self) -> str:
        return ACCOUNT_TYPE_ICONS.get(AccountType(self.type), "💰")

    @property
    def is_liability(self) -> bool:
        return self.type in LIABILITY_TYPES

    @property
    def is_valued(self) -> bool:
        return self.type in VALUED_TYPES


class Category(TimestampMixin, Base):
    __tablename__ = "categories"
    __table_args__ = (UniqueConstraint("user_id", "kind", "parent_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(64))
    icon: Mapped[str] = mapped_column(String(16), default="", server_default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    parent: Mapped[Category | None] = relationship(remote_side=[id], lazy="joined")

    @property
    def full_name(self) -> str:
        return f"{self.parent.name} > {self.name}" if self.parent else self.name

    @property
    def display_icon(self) -> str:
        """自己的圖示 → 上層分類的圖示 → 名稱第一個字。"""
        if self.icon:
            return self.icon
        if self.parent and self.parent.icon:
            return self.parent.icon
        return self.name[:1]

    @property
    def top(self) -> Category:
        return self.parent or self


class Transaction(TimestampMixin, Base):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint(
            "amount > 0 OR (type = 'adjustment' AND amount != 0)", name="ck_tx_amount_positive"
        ),
        CheckConstraint(
            "(type = 'transfer' AND to_account_id IS NOT NULL AND category_id IS NULL)"
            " OR (type = 'adjustment' AND to_account_id IS NULL AND category_id IS NULL)"
            " OR (type IN ('expense', 'income') AND to_account_id IS NULL AND category_id IS NOT NULL)",
            name="ck_tx_shape",
        ),
        Index("ix_transactions_user_deleted_date", "user_id", "deleted_at", "date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    type: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(Integer)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    to_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id"), nullable=True, index=True
    )
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id"), nullable=True, index=True
    )
    note: Mapped[str] = mapped_column(Text, default="")
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    import_source: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)

    account: Mapped[Account] = relationship(foreign_keys=[account_id], lazy="joined")
    to_account: Mapped[Account | None] = relationship(foreign_keys=[to_account_id], lazy="joined")
    category: Mapped[Category | None] = relationship(lazy="joined")

    @property
    def type_label(self) -> str:
        return TX_TYPE_LABELS.get(TxType(self.type), self.type)


# ---------------------------------------------------------------- 外匯


class FxKind(StrEnum):
    EXCHANGE = "exchange"  # 換匯：付出一種貨幣、取得另一種
    INTEREST = "interest"  # 外幣利息：持有量增加，成本為 0


class FxForm(StrEnum):
    SPOT = "spot"  # 即期（存在銀行的外幣帳戶）
    CASH = "cash"  # 現鈔


FX_FORM_LABELS = {FxForm.SPOT: "即期", FxForm.CASH: "現鈔"}


class FxTrade(TimestampMixin, Base):
    """一筆外匯紀錄。金額一律以「百分之一單位」的整數儲存（USD 12.34 → 1234）。

    牽涉新台幣時，account_id 是扣款或入帳的銀行帳戶，該帳戶的餘額會跟著變動；
    但這不是消費，所以不會出現在明細，也不算收入或支出。
    """

    __tablename__ = "fx_trades"
    __table_args__ = (
        CheckConstraint("to_amount > 0", name="ck_fx_to_positive"),
        CheckConstraint(
            "(kind = 'exchange' AND from_currency IS NOT NULL AND from_amount > 0"
            " AND from_currency != to_currency)"
            " OR (kind = 'interest' AND from_currency IS NULL AND from_amount IS NULL AND account_id IS NULL)",
            name="ck_fx_shape",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(16), default=FxKind.EXCHANGE)
    form: Mapped[str] = mapped_column(String(8), default=FxForm.SPOT)
    from_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    from_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    to_currency: Mapped[str] = mapped_column(String(3))
    to_amount: Mapped[int] = mapped_column(Integer)
    rate: Mapped[str] = mapped_column(String(32), default="")  # 使用者輸入的匯率（顯示用）
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True, index=True)
    note: Mapped[str] = mapped_column(Text, default="")

    account: Mapped[Account | None] = relationship(lazy="joined")


class FxRate(TimestampMixin, Base):
    """使用者更新的「目前匯率」（1 外幣 = ? 新台幣），用來估算外幣現值。"""

    __tablename__ = "fx_rates"
    __table_args__ = (UniqueConstraint("user_id", "currency", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    currency: Mapped[str] = mapped_column(String(3))
    date: Mapped[dt.date] = mapped_column(Date)
    rate: Mapped[str] = mapped_column(String(32))



# ---------------------------------------------------------------- 股票


class StockKind(StrEnum):
    BUY = "buy"
    SELL = "sell"
    CASH_DIVIDEND = "cash_dividend"  # 現金股利：存入交割戶
    STOCK_DIVIDEND = "stock_dividend"  # 股票股利（配股）：股數增加、成本不變


STOCK_KIND_LABELS = {
    StockKind.BUY: "買進",
    StockKind.SELL: "賣出",
    StockKind.CASH_DIVIDEND: "現金股利",
    StockKind.STOCK_DIVIDEND: "股票股利",
}


class StockTrade(TimestampMixin, Base):
    """一筆股票紀錄。amount 是交割戶實際的新台幣進出（買進含手續費；賣出扣掉手續費與交易稅）。

    跟外匯一樣不是消費：不出現在明細，只影響交割戶餘額與資產負債表。
    """

    __tablename__ = "stock_trades"
    __table_args__ = (
        CheckConstraint("shares >= 0 AND fee >= 0 AND tax >= 0 AND amount >= 0", name="ck_stock_nonneg"),
        Index("ix_stock_trades_user_date", "user_id", "date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(16))
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    symbol: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(64), default="")
    shares: Mapped[int] = mapped_column(Integer, default=0)
    price: Mapped[str] = mapped_column(String(32), default="")
    fee: Mapped[int] = mapped_column(Integer, default=0)
    tax: Mapped[int] = mapped_column(Integer, default=0)
    amount: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    # 外國股票（currency 不是 TWD）：price 是原幣股價；fx_amount／fx_fee／fx_tax 是原幣金額（百分之一單位，
    # 和外匯一樣 USD 12.34 → 1234）；amount 一律是換算後的新台幣（成本、損益、資產負債表都用它）；
    # fx_rate 是這筆用的匯率（1 單位外幣 = 幾元新台幣）。units 是零碎股的實際股數（例如 0.5），整股時是 None
    currency: Mapped[str] = mapped_column(String(3), default="TWD", server_default="TWD")
    units: Mapped[str | None] = mapped_column(String(32), nullable=True)
    fx_rate: Mapped[str] = mapped_column(String(32), default="", server_default="")
    fx_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fx_fee: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fx_tax: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 現金股利存到別的帳戶（不是交割戶）時記在這裡；空的＝存進交割戶
    cash_account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    # 現金股利（選填）：除息日、每股配息，和由「除息日前一天的持股 × 每股配息」算出的理論金額
    ex_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    div_per_share: Mapped[str] = mapped_column(String(32), default="", server_default="")
    div_expected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    div_fee: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 匯費（理論金額已扣掉）

    account: Mapped[Account] = relationship(foreign_keys=[account_id], lazy="joined")
    cash_account: Mapped[Account | None] = relationship(foreign_keys=[cash_account_id], lazy="joined")

    @property
    def cash_to(self) -> int:
        """錢實際進出的帳戶。"""
        return self.cash_account_id or self.account_id

    @property
    def is_foreign(self) -> bool:
        return (self.currency or "TWD") != "TWD"

    @property
    def qty(self):
        """實際股數：整股是 int，零碎股是 Decimal。"""
        from decimal import Decimal

        return Decimal(self.units) if self.units else self.shares

    @property
    def settles_in_fx(self) -> bool:
        """外幣交割：錢從交割戶的外幣部位進出（不是新台幣）。"""
        return self.is_foreign and getattr(self.account, "stock_settle", "TWD") == "FX"


class SubscriptionResult(StrEnum):
    PENDING = "pending"  # 已扣款，還沒抽籤
    LOST = "lost"  # 未中籤：扣掉手續費後退回
    WON = "won"  # 中籤：變成一筆買進


SUBSCRIPTION_RESULT_LABELS = {
    SubscriptionResult.PENDING: "等待抽籤",
    SubscriptionResult.LOST: "未中籤",
    SubscriptionResult.WON: "中籤",
}


class StockSubscription(TimestampMixin, Base):
    """股票申購（抽籤）。

    扣款日從交割戶扣「申購金額＋手續費 20＋中籤工本費 50」；未中籤時退回扣款減手續費。
    中籤時改由連結的那筆買進（trade_id）負責金額，這筆本身不再影響餘額。
    舊資料一天抽好幾檔是合計一筆，用 count 記檔數，symbol 可以空白。
    """

    __tablename__ = "stock_subscriptions"
    __table_args__ = (
        CheckConstraint("deducted > 0 AND count > 0 AND (refund IS NULL OR refund >= 0)", name="ck_subscription_amounts"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)  # 扣款日
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    symbol: Mapped[str] = mapped_column(String(16), default="")
    name: Mapped[str] = mapped_column(String(64), default="")
    count: Mapped[int] = mapped_column(Integer, default=1)  # 檔數
    shares: Mapped[int] = mapped_column(Integer, default=0)  # 申購股數（舊資料不知道時為 0）
    price: Mapped[str] = mapped_column(String(32), default="")  # 承銷價
    deducted: Mapped[int] = mapped_column(Integer)  # 扣款金額（含手續費與工本費）
    result: Mapped[str] = mapped_column(String(16), default=SubscriptionResult.PENDING)
    refund_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    refund: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 未中籤退回的金額
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("stock_trades.id", ondelete="SET NULL"), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")

    account: Mapped[Account] = relationship(lazy="joined")

    @property
    def fee(self) -> int:
        """實際花掉的錢：未中籤＝扣款－退回；其他情況還不確定（中籤的手續費算在買進成本裡）。"""
        if self.result == SubscriptionResult.LOST and self.refund is not None:
            return self.deducted - self.refund
        return 0


class StockPrice(TimestampMixin, Base):
    """使用者更新的股價，用來估算市值。"""

    __tablename__ = "stock_prices"
    __table_args__ = (UniqueConstraint("user_id", "symbol", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    symbol: Mapped[str] = mapped_column(String(16))
    date: Mapped[dt.date] = mapped_column(Date)
    price: Mapped[str] = mapped_column(String(32))


# ---------------------------------------------------------------- 股票質押


class PledgeEventKind(StrEnum):
    REPAY = "repay"  # 還本金
    INTEREST = "interest"  # 付利息（算支出）
    ADD = "add"  # 增加擔保股數
    RELEASE = "release"  # 解除擔保股數


PLEDGE_EVENT_LABELS = {
    PledgeEventKind.REPAY: "還款",
    PledgeEventKind.INTEREST: "付息",
    PledgeEventKind.ADD: "增加擔保",
    PledgeEventKind.RELEASE: "解除擔保",
}


class StockPledge(TimestampMixin, Base):
    """一筆股票質押：用某個交割帳戶裡的股票當擔保借錢，借款撥入 loan_account。"""

    __tablename__ = "stock_pledges"
    __table_args__ = (CheckConstraint("shares > 0 AND principal > 0", name="ck_pledge_positive"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))  # 股票所在的交割帳戶
    symbol: Mapped[str] = mapped_column(String(16))
    shares: Mapped[int] = mapped_column(Integer)  # 一開始質押的股數
    principal: Mapped[int] = mapped_column(Integer)  # 一開始借的金額
    loan_account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))  # 借款撥入的銀行帳戶
    rate: Mapped[str] = mapped_column(String(16), default="")  # 年利率（%）
    lender: Mapped[str] = mapped_column(String(64), default="")
    note: Mapped[str] = mapped_column(Text, default="")

    account: Mapped[Account] = relationship(foreign_keys=[account_id], lazy="joined")
    loan_account: Mapped[Account] = relationship(foreign_keys=[loan_account_id], lazy="joined")
    events: Mapped[list["StockPledgeEvent"]] = relationship(
        back_populates="pledge", cascade="all, delete-orphan", order_by="StockPledgeEvent.date",
        lazy="selectin",
    )


class StockPledgeEvent(TimestampMixin, Base):
    __tablename__ = "stock_pledge_events"
    __table_args__ = (CheckConstraint("amount >= 0 AND shares >= 0", name="ck_pledge_event_nonneg"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    pledge_id: Mapped[int] = mapped_column(ForeignKey("stock_pledges.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(Integer, default=0)  # 還款或利息金額
    shares: Mapped[int] = mapped_column(Integer, default=0)  # 增加或解除的股數
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)  # 付款的銀行帳戶
    note: Mapped[str] = mapped_column(Text, default="")

    pledge: Mapped[StockPledge] = relationship(back_populates="events")
    account: Mapped[Account | None] = relationship(lazy="joined")


# ---------------------------------------------------------------- 不動產


class Property(TimestampMixin, Base):
    """一筆不動產（房屋、土地、車位…）。

    購入：從 pay_account 付出「價金 + 購入費用」（不是消費，不在明細）；
    pay_account 是空的表示開始記帳前就已經持有。
    出售：售價扣掉出售費用，存入 sale_account。
    """

    __tablename__ = "properties"
    __table_args__ = (CheckConstraint("price >= 0 AND costs >= 0", name="ck_property_nonneg"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16), default="home")
    address: Mapped[str] = mapped_column(String(255), default="")
    date: Mapped[dt.date] = mapped_column(Date)  # 購入日
    price: Mapped[int] = mapped_column(Integer)  # 購入價
    costs: Mapped[int] = mapped_column(Integer, default=0)  # 契稅、代書、仲介等購入費用
    pay_account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    sold_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    sale_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sale_costs: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sale_account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")

    pay_account: Mapped[Account | None] = relationship(foreign_keys=[pay_account_id], lazy="joined")
    sale_account: Mapped[Account | None] = relationship(foreign_keys=[sale_account_id], lazy="joined")
    values: Mapped[list["PropertyValue"]] = relationship(
        back_populates="prop", cascade="all, delete-orphan", order_by="PropertyValue.date", lazy="selectin",
    )


PROPERTY_KINDS = {"home": ("自住", "🏠"), "rental": ("出租", "🏘️"), "land": ("土地", "🌾"),
                  "parking": ("車位", "🅿️"), "other": ("其他", "🏢")}


class PropertyValue(TimestampMixin, Base):
    """估價紀錄（實價登錄、銀行鑑價、自己估）。價值變動不算收入或支出。"""

    __tablename__ = "property_values"
    __table_args__ = (UniqueConstraint("property_id", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    property_id: Mapped[int] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date)
    value: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text, default="")

    prop: Mapped[Property] = relationship(back_populates="values")


# ---------------------------------------------------------------- 貸款（房貸、信貸、個人借貸）


class LoanKind(StrEnum):
    MORTGAGE = "mortgage"
    CREDIT = "credit"
    PERSONAL = "personal"


LOAN_KIND_LABELS = {LoanKind.MORTGAGE: "房貸", LoanKind.CREDIT: "信貸", LoanKind.PERSONAL: "個人借貸"}
LOAN_KIND_ICONS = {LoanKind.MORTGAGE: "🏠", LoanKind.CREDIT: "🏦", LoanKind.PERSONAL: "🤝"}


class LoanMethod(StrEnum):
    ANNUITY = "annuity"  # 本息平均攤還
    PRINCIPAL = "principal"  # 本金平均攤還
    FREE = "free"  # 不固定（個人借貸常見）


LOAN_METHOD_LABELS = {LoanMethod.ANNUITY: "本息平均", LoanMethod.PRINCIPAL: "本金平均", LoanMethod.FREE: "不固定"}


class Loan(TimestampMixin, Base):
    """一筆貸款。direction = borrow（我借錢，負債）或 lend（借給別人，資產）。

    撥款：borrow 時借款撥入 account；lend 時從 account 付出。account 是空的表示
    開始記帳前就有的貸款、或直接撥給賣方（不經過你的帳戶）。
    paid_before：開始記帳前已經還掉的本金。
    """

    __tablename__ = "loans"
    __table_args__ = (CheckConstraint("principal > 0 AND paid_before >= 0", name="ck_loan_positive"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default=LoanKind.CREDIT)
    direction: Mapped[str] = mapped_column(String(8), default="borrow")
    name: Mapped[str] = mapped_column(String(64))
    counterparty: Mapped[str] = mapped_column(String(64), default="")  # 銀行或對方
    date: Mapped[dt.date] = mapped_column(Date)
    principal: Mapped[int] = mapped_column(Integer)
    paid_before: Mapped[int] = mapped_column(Integer, default=0)
    rate: Mapped[str] = mapped_column(String(16), default="")  # 年利率（%）
    term_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    grace_months: Mapped[int] = mapped_column(Integer, default=0)  # 寬限期（只繳息）
    method: Mapped[str] = mapped_column(String(16), default=LoanMethod.ANNUITY)
    pay_day: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 每月幾號繳款
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    pay_account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)  # 預設繳款帳戶
    property_id: Mapped[int | None] = mapped_column(ForeignKey("properties.id"), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")

    account: Mapped[Account | None] = relationship(foreign_keys=[account_id], lazy="joined")
    pay_account: Mapped[Account | None] = relationship(foreign_keys=[pay_account_id], lazy="joined")
    prop: Mapped[Property | None] = relationship(lazy="joined")
    payments: Mapped[list["LoanPayment"]] = relationship(
        back_populates="loan", cascade="all, delete-orphan",
        order_by="(LoanPayment.date, LoanPayment.id)", lazy="selectin",
    )

    @property
    def is_lend(self) -> bool:
        return self.direction == "lend"

    @property
    def kind_label(self) -> str:
        return LOAN_KIND_LABELS.get(LoanKind(self.kind), self.kind)

    @property
    def icon(self) -> str:
        return LOAN_KIND_ICONS.get(LoanKind(self.kind), "🧾")


class LoanPayment(TimestampMixin, Base):
    """一次繳款（或收款）：本金 + 利息 + 其他費用。本金減少餘額；利息與費用算支出（借出時算收入）。"""

    __tablename__ = "loan_payments"
    __table_args__ = (
        CheckConstraint("principal >= 0 AND interest >= 0 AND fee >= 0 AND principal + interest + fee > 0",
                        name="ck_loan_payment_amounts"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    loan_id: Mapped[int] = mapped_column(ForeignKey("loans.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    principal: Mapped[int] = mapped_column(Integer, default=0)
    interest: Mapped[int] = mapped_column(Integer, default=0)
    fee: Mapped[int] = mapped_column(Integer, default=0)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")

    loan: Mapped[Loan] = relationship(back_populates="payments")
    account: Mapped[Account | None] = relationship(lazy="joined")

    @property
    def total(self) -> int:
        return self.principal + self.interest + self.fee


# ---------------------------------------------------------------- 固定收支


class RecurringRule(TimestampMixin, Base):
    """每月固定的收支或轉帳（薪資、保險、給家裡、每月存款…）。

    next_date：下一次要記的日期。auto=True 到期自動記下；否則在明細頁提醒，按一下才記。
    貸款繳款請用貸款頁（它會自動拆本金、利息），不要設在這裡。
    """

    __tablename__ = "recurring_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    type: Mapped[str] = mapped_column(String(16), default=TxType.EXPENSE)
    amount: Mapped[int] = mapped_column(Integer)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    to_account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), nullable=True)
    day: Mapped[int] = mapped_column(Integer)  # 每月幾號（大於月底時用月底）
    next_date: Mapped[dt.date] = mapped_column(Date)
    end_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    auto: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str] = mapped_column(Text, default="")

    account: Mapped[Account] = relationship(foreign_keys=[account_id], lazy="joined")
    to_account: Mapped[Account | None] = relationship(foreign_keys=[to_account_id], lazy="joined")
    category: Mapped[Category | None] = relationship(lazy="joined")


class StockDeposit(TimestampMixin, Base):
    """股票的投入本金：存進交割戶拿來買股票的錢（負數＝領回）。合計就是本金，用來算報酬率。

    只是紀錄，不影響帳戶餘額；舊資料不知道日期時 date 為空。
    """

    __tablename__ = "stock_deposits"
    __table_args__ = (CheckConstraint("amount <> 0", name="ck_stock_deposit_amount"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    amount: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text, default="")
    # 股利存到別的帳戶時自動產生的出金／入金：跟著那筆股利一起改、一起刪
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("stock_trades.id", ondelete="CASCADE"), nullable=True,
                                                 index=True)

    account: Mapped[Account] = relationship(lazy="joined")


class ShortcutAction(StrEnum):
    TX = "tx"  # 收入、支出、轉帳
    STOCK = "stock"  # 股票買進、賣出、股利
    LOAN = "loan"  # 貸款繳款（借出的話是收款）


SHORTCUT_ACTION_LABELS = {
    ShortcutAction.TX: "收支／轉帳",
    ShortcutAction.STOCK: "股票",
    ShortcutAction.LOAN: "貸款繳款／收款",
}


class Shortcut(TimestampMixin, Base):
    """快捷鍵：按一下就記一筆固定內容（家用 8,000、房貸、信貸繳款、定期買股票…）。

    auto=True：按下直接用今天的日期記下（可以復原）；False：打開已經填好的表單，確認後才記。
    data：依 action 存要帶入的欄位（JSON）。
    """

    __tablename__ = "shortcuts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    icon: Mapped[str] = mapped_column(String(16), default="⚡")
    action: Mapped[str] = mapped_column(String(16))
    auto: Mapped[bool] = mapped_column(Boolean, default=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    data: Mapped[str] = mapped_column(Text, default="{}")

    @property
    def fields(self) -> dict:
        return json.loads(self.data or "{}")


class StockRebate(TimestampMixin, Base):
    """券商退回的股票手續費（折讓）：錢存進帳戶，算進股票的總報酬，不算一般收入。"""

    __tablename__ = "stock_rebates"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_stock_rebate_amount"),
        Index("ix_stock_rebates_user_date", "user_id", "date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text, default="")

    account: Mapped[Account] = relationship(lazy="joined")
