"""導覽列：哪些項目可以放上去、預設放哪些。使用者可以在「設定」裡自己選。

「設定」不在導覽列裡，固定是右上角的齒輪。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class NavItem:
    key: str
    label: str
    icon: str
    href: str
    prefix: str  # 網址以這個開頭時，這一項亮起來
    desc: str
    parent: str | None = None  # 設定頁裡顯示在哪一項底下（只影響排版）


NAV_ITEMS: list[NavItem] = [
    NavItem("dashboard", "首頁", "🧭", "/dashboard", "/dashboard", "快捷鍵、待處理、淨值、本月收支、股票、本月還要付"),
    NavItem("transactions", "明細", "📒", "/transactions", "/transactions", "每天的收支紀錄，清單或月曆"),
    NavItem("calendar", "月曆", "📅", "/transactions?view=calendar", "/transactions?view=calendar",
            "每天的收支畫在月曆上，點某一天看那天的紀錄", parent="transactions"),
    NavItem("categories", "分類", "🏷️", "/categories", "/categories", "收支分類與圖示", parent="transactions"),
    NavItem("recurring", "固定收支", "🔁", "/recurring", "/recurring", "每月固定的薪資、保險、存款，到期自動記或提醒",
            parent="transactions"),
    NavItem("shortcuts", "快捷鍵", "⚡", "/shortcuts", "/shortcuts", "常記的一筆存成快捷鍵，按一下就記：家用、房貸、信貸、股票"),
    NavItem("reports", "報表", "📊", "/reports/monthly", "/reports", "財務總覽、月收支、現金流量表、資產負債表"),
    NavItem("overview", "財務總覽", "🥧", "/reports/overview", "/reports/overview",
            "資產、負債結構圓餅圖，各月資產變化長條圖", parent="reports"),
    NavItem("cashflow", "現金流量表", "💹", "/reports/yearly", "/reports/yearly",
            "12 個月的收入、支出、淨現金流", parent="reports"),
    NavItem("balance", "資產負債表", "⚖️", "/reports/balance", "/reports/balance",
            "每個月底的資產、負債、淨值", parent="reports"),
    NavItem("fx", "外匯", "💱", "/fx", "/fx", "外幣買賣、持有量、平均成本與現值"),
    NavItem("stocks", "股票", "📈", "/stocks", "/stocks", "買賣、股利、持股、平均成本與損益"),
    NavItem("properties", "不動產", "🏠", "/properties", "/properties", "房屋、土地：購入成本、估價、房貸與淨值"),
    NavItem("loans", "貸款", "🏛️", "/loans", "/loans", "房貸、信貸、個人借貸：餘額、每期應繳、利息"),
    NavItem("accounts", "帳戶", "💳", "/accounts", "/accounts", "現金、銀行、信用卡、電子支付"),
]
NAV_BY_KEY = {item.key: item for item in NAV_ITEMS}

SETTINGS_KEY = "settings"
DEFAULT_NAV = ["transactions", "reports"]
MAX_NAV = len(NAV_ITEMS)  # 上方導覽列不限；手機底部放不下時收進「更多」
MAX_BOTTOM = 5  # 手機底部最多直接放幾個（超過時前 4 個＋「更多」）


def items_for(keys: list[str] | None) -> list[NavItem]:
    """依使用者的選擇排出導覽列（照 NAV_ITEMS 的順序）。"""
    chosen = {k for k in (keys if keys is not None else DEFAULT_NAV) if k in NAV_BY_KEY}
    return [item for item in NAV_ITEMS if item.key in chosen]


def tree() -> list[tuple[NavItem, list[NavItem]]]:
    """設定頁用：[(上層項目, [子項目...]), ...]"""
    tops = [item for item in NAV_ITEMS if item.parent is None]
    return [(top, [i for i in NAV_ITEMS if i.parent == top.key]) for top in tops]


def active_key(path_with_query: str, items: list[NavItem]) -> str | None:
    """目前網址對應哪一項：取前綴最長的那一項。

    設定頁、以及沒有放在導覽列上的帳戶頁（或上層也不在導覽列上的分類頁），亮的是右上角的齒輪（"settings"）。
    """
    if path_with_query.startswith("/settings"):
        return SETTINGS_KEY
    best, best_len = None, -1
    for item in items:
        if path_with_query.startswith(item.prefix) and len(item.prefix) > best_len:
            best, best_len = item.key, len(item.prefix)
    if best is None:
        # 子項目沒放上導覽列時（例如分類），亮它的上層（明細）
        keys = {i.key for i in items}
        for item in NAV_ITEMS:
            if item.parent in keys and path_with_query.startswith(item.prefix):
                return item.parent
    if best is None and path_with_query.startswith(("/accounts", "/categories")):
        return SETTINGS_KEY
    return best
