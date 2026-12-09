"""分類：最多兩層（大類 > 小類）。預設只有大類，小類由使用者自己加。"""

from sqlalchemy import func, select, update as sql_update
from sqlalchemy.orm import Session

from app.models import Category, CategoryKind, Transaction
from app.services.common import ServiceError

# 新使用者的預設分類：刻意精簡，需要更細再自己加
DEFAULT_CATEGORIES: dict[str, list[tuple[str, str]]] = {
    CategoryKind.EXPENSE: [
        ("🍱", "飲食"),
        ("🚌", "交通"),
        ("🛍️", "購物"),
        ("🏠", "居住"),
        ("🎬", "娛樂"),
        ("💊", "醫療"),
        ("🛡️", "保險"),
        ("👪", "家庭"),
        ("📚", "學習"),
        ("💸", "其他"),
    ],
    CategoryKind.INCOME: [
        ("💼", "薪資"),
        ("🎁", "獎金"),
        ("📈", "投資收益"),
        ("💰", "其他收入"),
    ],
}

# 分類圖示的候選清單（編輯分類時可以點選）
ICON_CHOICES = [
    "🍱", "☕", "🍜", "🍺", "🛒", "🚌", "🚗", "⛽", "🅿️", "🚕", "✈️",
    "🛍️", "👕", "💄", "📱", "💻", "🏠", "💡", "📶", "🎬", "🎮", "🎵",
    "📖", "🏋️", "💊", "🏥", "🛡️", "👪", "🎁", "🐶", "📚", "🎓", "💸",
    "🧾", "🏦", "💼", "📈", "💰", "❓",
]

# 匯入工具自動建立分類時，依名稱套用圖示
KNOWN_ICONS = {name: icon for groups in DEFAULT_CATEGORIES.values() for icon, name in groups}
KNOWN_ICONS.update({"待確認": "❓", "咖啡飲料": "☕", "加油": "⛽", "大眾運輸": "🚌", "停車": "🅿️"})

PATH_SEP = ">"


def seed_defaults(db: Session, user_id: int) -> None:
    for kind, groups in DEFAULT_CATEGORIES.items():
        for i, (icon, name) in enumerate(groups):
            db.add(Category(user_id=user_id, kind=kind, name=name, icon=icon, sort_order=i))
    db.flush()


def list_categories(
    db: Session, user_id: int, kind: str | None = None, active_only: bool = False
) -> list[Category]:
    """依「大類、小類」順序排好的清單（大類後面緊接它的小類）。"""
    stmt = select(Category).where(Category.user_id == user_id)
    if kind:
        stmt = stmt.where(Category.kind == kind)
    cats = list(db.scalars(stmt).unique())
    if active_only:
        inactive_tops = {c.id for c in cats if c.parent_id is None and not c.is_active}
        cats = [c for c in cats if c.is_active and c.parent_id not in inactive_tops]
    tops = sorted((c for c in cats if c.parent_id is None), key=lambda c: (c.kind, c.sort_order, c.id))
    children: dict[int, list[Category]] = {}
    for c in cats:
        if c.parent_id is not None:
            children.setdefault(c.parent_id, []).append(c)
    ordered: list[Category] = []
    for top in tops:
        ordered.append(top)
        ordered.extend(sorted(children.get(top.id, []), key=lambda c: (c.sort_order, c.id)))
    return ordered


def tree(db: Session, user_id: int, kind: str, active_only: bool = False) -> list[tuple[Category, list[Category]]]:
    """[(大類, [小類...]), ...]"""
    result: list[tuple[Category, list[Category]]] = []
    for c in list_categories(db, user_id, kind, active_only):
        if c.parent_id is None:
            result.append((c, []))
        elif result and result[-1][0].id == c.parent_id:
            result[-1][1].append(c)
    return result


def usage_counts(db: Session, user_id: int, live_only: bool = False) -> dict[int, int]:
    """每個分類被多少筆交易使用。預設含已刪除的交易（刪分類時要一起搬）；live_only 只算還在的。"""
    stmt = (select(Transaction.category_id, func.count())
            .where(Transaction.user_id == user_id, Transaction.category_id.is_not(None)))
    if live_only:
        stmt = stmt.where(Transaction.deleted_at.is_(None))
    rows = db.execute(stmt.group_by(Transaction.category_id))
    return {cid: n for cid, n in rows}


def recent_transactions(db: Session, user_id: int, category_ids: list[int], limit: int = 50) -> list[Transaction]:
    """分類（含子分類）底下最近的紀錄，給分類頁的小視窗用。"""
    return list(db.scalars(
        select(Transaction)
        .where(Transaction.user_id == user_id, Transaction.deleted_at.is_(None),
               Transaction.category_id.in_(category_ids))
        .order_by(Transaction.date.desc(), Transaction.id.desc())
        .limit(limit)
    ))


def get(db: Session, user_id: int, category_id: int) -> Category:
    cat = db.get(Category, category_id)
    if cat is None or cat.user_id != user_id:
        raise ServiceError("找不到這個分類")
    return cat


def _find(db: Session, user_id: int, kind: str, parent_id: int | None, name: str) -> Category | None:
    stmt = select(Category).where(
        Category.user_id == user_id, Category.kind == kind, Category.name == name
    )
    stmt = stmt.where(
        Category.parent_id.is_(None) if parent_id is None else Category.parent_id == parent_id
    )
    return db.scalars(stmt).unique().first()


def _next_order(db: Session, user_id: int, kind: str, parent_id: int | None) -> int:
    stmt = select(func.max(Category.sort_order)).where(
        Category.user_id == user_id, Category.kind == kind
    )
    stmt = stmt.where(
        Category.parent_id.is_(None) if parent_id is None else Category.parent_id == parent_id
    )
    return (db.scalar(stmt) or 0) + 1


def create(
    db: Session, user_id: int, kind: str, name: str, parent_id: int | None = None, icon: str = ""
) -> Category:
    name = name.strip()
    if not name:
        raise ServiceError("請輸入分類名稱")
    if kind not in (CategoryKind.EXPENSE, CategoryKind.INCOME):
        raise ServiceError("分類種類不正確")
    if parent_id is not None:
        parent = get(db, user_id, parent_id)
        if parent.parent_id is not None:
            raise ServiceError("分類最多兩層")
        if parent.kind != kind:
            raise ServiceError("上層分類的種類不同")
    if _find(db, user_id, kind, parent_id, name):
        raise ServiceError(f"分類「{name}」已存在")
    cat = Category(
        user_id=user_id,
        kind=kind,
        name=name,
        parent_id=parent_id,
        icon=icon.strip()[:16],
        sort_order=_next_order(db, user_id, kind, parent_id),
    )
    db.add(cat)
    db.commit()
    return cat


def update(db: Session, user_id: int, category_id: int, name: str, icon: str | None = None) -> Category:
    cat = get(db, user_id, category_id)
    name = name.strip()
    if not name:
        raise ServiceError("請輸入分類名稱")
    existing = _find(db, user_id, cat.kind, cat.parent_id, name)
    if existing and existing.id != cat.id:
        raise ServiceError(f"分類「{name}」已存在")
    cat.name = name
    if icon is not None:
        cat.icon = icon.strip()[:16]
    db.commit()
    return cat


def rename(db: Session, user_id: int, category_id: int, name: str) -> Category:
    return update(db, user_id, category_id, name)


def set_active(db: Session, user_id: int, category_id: int, active: bool) -> Category:
    cat = get(db, user_id, category_id)
    cat.is_active = active
    db.commit()
    return cat


def move_order(db: Session, user_id: int, category_id: int, direction: int) -> None:
    """和同一層的前一個或後一個分類交換位置。direction：-1 往上、1 往下。"""
    cat = get(db, user_id, category_id)
    siblings = [
        c for c in list_categories(db, user_id, cat.kind) if c.parent_id == cat.parent_id
    ]
    i = next(i for i, c in enumerate(siblings) if c.id == cat.id)
    j = i + direction
    if not 0 <= j < len(siblings):
        return
    siblings[i], siblings[j] = siblings[j], siblings[i]
    for order, c in enumerate(siblings):
        c.sort_order = order
    db.commit()


def children_of(db: Session, user_id: int, category_id: int) -> list[Category]:
    return list(
        db.scalars(
            select(Category).where(Category.user_id == user_id, Category.parent_id == category_id)
        ).unique()
    )


def delete(db: Session, user_id: int, category_id: int, move_to_id: int | None = None) -> int:
    """刪除分類（大類會連同小類一起刪）。

    有交易使用時，必須指定 move_to_id，把這些交易改到另一個分類。回傳搬移的交易筆數。
    """
    cat = get(db, user_id, category_id)
    doomed = [cat] + children_of(db, user_id, cat.id)
    doomed_ids = [c.id for c in doomed]
    used = db.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.category_id.in_(doomed_ids))
    ) or 0

    if used:
        if move_to_id is None:
            raise ServiceError(f"有 {used} 筆交易使用這個分類，請選擇要把它們移到哪個分類")
        target = get(db, user_id, move_to_id)
        if target.id in doomed_ids:
            raise ServiceError("不能移到要刪除的分類")
        if target.kind != cat.kind:
            raise ServiceError("只能移到同樣是支出或收入的分類")
        db.execute(
            sql_update(Transaction)
            .where(Transaction.category_id.in_(doomed_ids))
            .values(category_id=target.id)
        )
    for c in sorted(doomed, key=lambda c: c.parent_id is None):  # 先刪小類
        db.delete(c)
    db.commit()
    return used


def reset_to_defaults(db: Session, user_id: int) -> None:
    """還沒有任何交易時，把分類換回精簡的預設分類。"""
    if db.scalar(select(func.count()).select_from(Transaction).where(Transaction.user_id == user_id)):
        raise ServiceError("已經有交易紀錄，不能重設分類；請逐一刪除或停用")
    for c in sorted(
        db.scalars(select(Category).where(Category.user_id == user_id)).unique(),
        key=lambda c: c.parent_id is None,
    ):
        db.delete(c)
    db.flush()
    seed_defaults(db, user_id)
    db.commit()


def get_or_create_path(db: Session, user_id: int, kind: str, path: str) -> Category:
    """依「大類>小類」路徑找分類，不存在就建立。給匯入工具使用。"""
    parts = [p.strip() for p in path.split(PATH_SEP) if p.strip()]
    if not 1 <= len(parts) <= 2:
        raise ServiceError(f"分類路徑格式不正確：{path}")
    top = _find(db, user_id, kind, None, parts[0])
    if top is None:
        top = Category(
            user_id=user_id, kind=kind, name=parts[0], icon=KNOWN_ICONS.get(parts[0], ""),
            sort_order=_next_order(db, user_id, kind, None),
        )
        db.add(top)
        db.flush()
    if len(parts) == 1:
        return top
    child = _find(db, user_id, kind, top.id, parts[1])
    if child is None:
        child = Category(
            user_id=user_id, kind=kind, name=parts[1], parent_id=top.id,
            icon=KNOWN_ICONS.get(parts[1], ""), sort_order=_next_order(db, user_id, kind, top.id),
        )
        db.add(child)
        db.flush()
    return child
