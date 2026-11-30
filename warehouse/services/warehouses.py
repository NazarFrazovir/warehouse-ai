"""Склади: керування та автоматичне визначення, на який склад іде накладна.

Склад = окремий каталог товарів зі своїми накладними й залишками. Накладна зі запчастинами зіставляється лише з каталогом
запчастин (тож «Амортизатор» ніколи не сплутається з «Молоко»), а залишки й алерти рахуються по кожному складу окремо.
"""

from __future__ import annotations

from collections import Counter

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit
from ..config import Settings
from ..matching import ProductMatcher
from ..models import Invoice, Product, Warehouse

PENDING = ("needs_review", "ready", "sync_failed")
# кольори — з категоріальної палітри, без червоного/жовтого/зеленого (вони зарезервовані під статуси)
COLORS = ("blue", "orange", "aqua", "violet", "magenta", "gray")
DEFAULT_ICON = "📦"


def _clean_color(color: str | None) -> str | None:
    if color in (None, ""):
        return None
    if color not in COLORS:
        raise ValueError(f"Невідомий колір «{color}»; доступні: {', '.join(COLORS)}")
    return color


def _clean_icon(icon: str | None) -> str | None:
    icon = (icon or "").strip()
    return icon or None
# частка рядків, що зіставились зі складом, і мінімальна перевага над другим складом, за яких автовизначенню довіряємо
MIN_SHARE = 0.34
MIN_MARGIN = 0.15


def list_warehouses(session: Session, include_archived: bool = False) -> list[Warehouse]:
    q = select(Warehouse).order_by(Warehouse.is_default.desc(), Warehouse.name)
    if not include_archived:
        q = q.where(Warehouse.active.is_(True))
    return list(session.scalars(q))


def get_default(session: Session) -> Warehouse:
    w = session.scalar(select(Warehouse).where(Warehouse.is_default.is_(True), Warehouse.active.is_(True)))
    if w is None:
        raise LookupError("Не задано основний склад")
    return w


def _name_taken(session: Session, name: str, except_id: int | None = None) -> bool:
    # порівнюємо в Python: lower() в SQLite знає лише ASCII, тож «Автозапчастини» ≠ «автозапчастини»
    wanted = name.casefold()
    return any(n.casefold() == wanted for i, n in session.execute(select(Warehouse.id, Warehouse.name)) if i != except_id)


def create_warehouse(session: Session, name: str, color: str | None = None, icon: str | None = None) -> Warehouse:
    name = " ".join((name or "").split())
    if not name:
        raise ValueError("Вкажіть назву складу")
    if _name_taken(session, name):
        raise ValueError(f"Склад «{name}» уже існує")
    color = _clean_color(color)
    if color is None:                      # кожен новий склад отримує свій колір, щоб їх було видно на перший погляд
        used = [c for (c,) in session.execute(select(Warehouse.color)) if c]
        color = next((c for c in COLORS[:-1] if c not in used), COLORS[len(used) % (len(COLORS) - 1)])
    w = Warehouse(name=name, color=color, icon=_clean_icon(icon) or DEFAULT_ICON)
    session.add(w)
    session.flush()
    audit.log(session, "warehouse.create", "warehouse", w.id, f"Створено склад «{w.name}»", {"color": w.color, "icon": w.icon})
    session.commit()
    return w


def update_warehouse(session: Session, warehouse_id: int, *, name: str | None = None,
                     is_default: bool | None = None, active: bool | None = None,
                     color: str | None = None, icon: str | None = None, default_markup_pct: float | None = None,
                     clear_markup: bool = False) -> Warehouse:
    w = session.get(Warehouse, warehouse_id)
    if w is None:
        raise LookupError("Склад не знайдено")
    before = {"name": w.name, "color": w.color, "icon": w.icon, "is_default": w.is_default, "active": w.active,
              "default_markup_pct": w.default_markup_pct}
    if default_markup_pct is not None:
        if not (0 <= default_markup_pct <= 1000):
            raise ValueError("Націнка має бути від 0 до 1000 %")
        w.default_markup_pct = default_markup_pct
    elif clear_markup:
        w.default_markup_pct = None
    if name is not None:
        name = " ".join(name.split())
        if not name:
            raise ValueError("Вкажіть назву складу")
        if _name_taken(session, name, except_id=w.id):
            raise ValueError(f"Склад «{name}» уже існує")
        w.name = name
    if color is not None:
        w.color = _clean_color(color)
    if icon is not None:
        w.icon = _clean_icon(icon) or DEFAULT_ICON
    if is_default is True:
        if not w.active and active is not True:
            raise ValueError("Архівний склад не може бути основним")
        for other in session.scalars(select(Warehouse).where(Warehouse.is_default.is_(True), Warehouse.id != w.id)):
            other.is_default = False
        w.is_default = True
    elif is_default is False and w.is_default:
        raise ValueError("Має бути один основний склад — призначте основним інший")
    if active is False:
        if w.is_default:
            raise ValueError("Основний склад не можна архівувати — спершу призначте основним інший")
        w.active = False
    elif active is True:
        w.active = True
    after = {"name": w.name, "color": w.color, "icon": w.icon, "is_default": w.is_default, "active": w.active,
             "default_markup_pct": w.default_markup_pct}
    diff = audit.changed(before, after)
    if diff:
        what = ("архівовано" if before["active"] and not w.active else "відновлено" if not before["active"] and w.active
                else "змінено " + audit.labels(diff))
        audit.log(session, "warehouse.update", "warehouse", w.id, f"Склад «{w.name}»: {what}", diff)
    session.commit()
    return w


def warehouse_stats(session: Session, warehouse_id: int) -> dict:
    products = session.scalar(select(func.count()).select_from(Product).where(Product.warehouse_id == warehouse_id, Product.active.is_(True)))
    total = session.scalar(select(func.count()).select_from(Invoice).where(Invoice.warehouse_id == warehouse_id))
    pending = session.scalar(select(func.count()).select_from(Invoice).where(Invoice.warehouse_id == warehouse_id, Invoice.status.in_(PENDING)))
    return {"products": products or 0, "invoices_total": total or 0, "invoices_pending": pending or 0}


# ---------------------------------------------------------------------- автовизначення складу
def supplier_history_warehouse(session: Session, supplier_id: int | None) -> int | None:
    """На який склад цей постачальник найчастіше возить товар (за підтвердженими накладними)."""
    if supplier_id is None:
        return None
    ids = [w for w in session.scalars(
        select(Invoice.warehouse_id).join(Warehouse, Warehouse.id == Invoice.warehouse_id)
        .where(Invoice.supplier_id == supplier_id, Invoice.status == "confirmed", Warehouse.active.is_(True))) if w]
    if not ids:
        return None
    wid, n = Counter(ids).most_common(1)[0]
    return wid if n / len(ids) >= 0.6 else None


def detect_warehouse(session: Session, cfg: Settings, lines: list[dict], supplier_id: int | None) -> tuple[int, str]:
    """Повертає (id складу, джерело): auto — за вмістом рядків, supplier — за історією постачальника, default — не визначено.

    За вмістом: рядки зіставляються з каталогом кожного складу; перемагає склад, де зіставилось помітно більше. Це працює,
    коли каталоги вже наповнені. Для порожнього складу допомагає історія постачальника: де він уже оприбутковувався.
    """
    warehouses = list_warehouses(session)
    default = get_default(session)
    if len(warehouses) <= 1:
        return default.id, "default"

    scores: dict[int, float] = {}
    for w in warehouses:
        has_catalog = session.scalar(select(func.count()).select_from(Product).where(Product.warehouse_id == w.id, Product.active.is_(True)))
        if not has_catalog or not lines:
            scores[w.id] = 0.0
            continue
        matcher = ProductMatcher(session, cfg.auto_match_threshold, cfg.suggest_threshold, warehouse_id=w.id)
        pts = 0.0
        for ln in lines:
            r = matcher.match(ln["name"], supplier_id=supplier_id, supplier_sku=ln.get("supplier_sku"), barcode=ln.get("barcode"),
                              unit=ln.get("unit"), brand=ln.get("brand"), article=ln.get("article"))
            pts += 1.0 if r.status == "auto" else 0.5 if r.status == "suggested" else 0.0
        scores[w.id] = pts / len(lines)

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    best_id, best = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0.0
    if best >= MIN_SHARE and best - second >= MIN_MARGIN:
        return best_id, "auto"
    hist = supplier_history_warehouse(session, supplier_id)
    if hist:
        return hist, "supplier"
    return default.id, "default"
