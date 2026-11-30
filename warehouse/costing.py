"""Собівартість (ковзна середньозважена) і реальна маржа: що справді заробляє, а що лише крутить гроші.

Метод — ковзна середньозважена:
    * прихід: нова середня = (залишок × стара середня + кількість × ціна) / (залишок + кількість);
    * продаж / списання: середню НЕ змінює, а фіксує собівартість проданого (COGS) за середньою на цей момент;
    * коригування (інвентаризація): міняє лише кількість; одиниці оцінюються за поточною середньою.

Усе рахується в гривнях. Закупівля в EUR/USD потрапляє в собівартість лише якщо на накладній вказано курс до ₴;
без курсу вона не береться в середнє (щоб не підмішувати євро до гривень), а лічильник `unknown_batches` про це попереджає.
Ціна продажу — завжди в гривнях.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .backends.base import InventoryBackend
from .config import Settings
from .models import RECEIPT, SALE, Invoice, InvoiceLine, Product, StockMovement

PENDING = ("needs_review", "ready", "sync_failed")

CLASS_LABELS = {
    "earner": "Заробляє",
    "churn": "Крутить гроші",
    "frozen": "Заморожені гроші",
    "loss": "Збитковий",
    "normal": "Звичайний",
    "idle": "Без руху",
    "no_data": "Немає даних",
}


def fx_of(inv: Invoice) -> float | None:
    """Курс до ₴ для накладної: гривня = 1, інакше — введений користувачем (або None)."""
    if (inv.currency or "UAH").upper() == "UAH":
        return 1.0
    return inv.fx_rate if inv.fx_rate and inv.fx_rate > 0 else None


def line_factor(ln: InvoiceLine) -> float | None:
    """Скільки одиниць обліку в одиниці рядка; None — фасування ще не визначено (потрібне підтвердження)."""
    if ln.unit_factor:
        return ln.unit_factor
    return None if ln.factor_needed else 1.0


def line_unit_cost_uah(ln: InvoiceLine, inv: Invoice) -> float | None:
    """Ціна рядка за ОДИНИЦЮ ОБЛІКУ в гривнях (з урахуванням фасування й курсу)."""
    f, fx = line_factor(ln), fx_of(inv)
    if ln.price is None or not f or not fx:
        return None
    return ln.price / f * fx


# ------------------------------------------------------------------ рух і «програвання» історії
@dataclass
class Event:
    when: datetime
    kind: str                     # receipt | sale | writeoff | adjustment
    qty: float                    # зі знаком
    cost: float | None = None     # receipt: собівартість за одиницю в ₴ (None — невідома)
    price: float | None = None    # sale: ціна продажу за одиницю в ₴


@dataclass
class SaleCost:
    when: datetime
    qty: float
    unit_cost: float | None       # собівартість проданого на момент продажу
    price: float | None


@dataclass
class CostState:
    qty: float = 0.0
    avg: float | None = None
    batches: int = 0
    unknown_batches: int = 0      # закупівлі без курсу/ціни: у середнє не потрапили
    last_cost: float | None = None
    min_cost: float | None = None
    max_cost: float | None = None
    sales: list[SaleCost] = field(default_factory=list)


def replay(events: list[Event]) -> CostState:
    st = CostState()
    for e in events:
        if e.kind == RECEIPT:
            if e.cost is None:
                st.qty += e.qty
                st.unknown_batches += 1
                continue
            if st.avg is None:
                st.avg = e.cost
            else:
                base = max(st.qty, 0.0)                    # від'ємний залишок (продаж до приходу) середню не «розбавляє»
                st.avg = (base * st.avg + e.qty * e.cost) / (base + e.qty)
            st.qty += e.qty
            st.batches += 1
            st.last_cost = e.cost
            st.min_cost = e.cost if st.min_cost is None else min(st.min_cost, e.cost)
            st.max_cost = e.cost if st.max_cost is None else max(st.max_cost, e.cost)
        elif e.kind == SALE:
            st.sales.append(SaleCost(e.when, -e.qty, st.avg, e.price))
            st.qty += e.qty
        else:                                              # списання, коригування — лише кількість
            st.qty += e.qty
    return st


def native_events(session: Session, product_ids: list[int]) -> dict[int, list[Event]]:
    """Власний облік: події беремо з руху товару (приходи пов'язані з накладними — звідти валюта й курс)."""
    out: dict[int, list[Event]] = {pid: [] for pid in product_ids}
    if not product_ids:
        return out
    rows = session.execute(
        select(StockMovement, Invoice)
        .join(Invoice, Invoice.id == StockMovement.invoice_id, isouter=True)
        .where(StockMovement.product_id.in_(product_ids))
        .order_by(StockMovement.occurred_at, StockMovement.id)
    ).all()
    for m, inv in rows:
        if m.kind == RECEIPT:
            fx = fx_of(inv) if inv is not None else 1.0
            cost = m.unit_price * fx if (m.unit_price is not None and fx) else None
            out[m.product_id].append(Event(m.occurred_at, RECEIPT, m.qty, cost=cost))
        elif m.kind == SALE:
            out[m.product_id].append(Event(m.occurred_at, SALE, m.qty, price=m.unit_price))
        else:
            out[m.product_id].append(Event(m.occurred_at, m.kind, m.qty))
    return out


def batch_events(session: Session, product_ids: list[int]) -> dict[int, list[Event]]:
    """Зовнішній облік (1С): продажів і залишкових шарів тут немає — лише закупівлі з підтверджених накладних, як партії."""
    out: dict[int, list[Event]] = {pid: [] for pid in product_ids}
    if not product_ids:
        return out
    rows = session.execute(
        select(InvoiceLine, Invoice).join(Invoice, Invoice.id == InvoiceLine.invoice_id)
        .where(Invoice.status == "confirmed", InvoiceLine.product_id.in_(product_ids))
    ).all()
    for ln, inv in rows:
        f = line_factor(ln) or 1.0
        when = datetime.combine(inv.doc_date or inv.created_at.date(), time.min)
        out[ln.product_id].append(Event(when, RECEIPT, ln.qty * f, cost=line_unit_cost_uah(ln, inv)))
    for evs in out.values():
        evs.sort(key=lambda e: e.when)
    return out


def suggested_price(avg_cost: float | None, markup_pct: float | None) -> float | None:
    if avg_cost is None or markup_pct is None:
        return None
    return round(avg_cost * (1 + markup_pct / 100), 2)


def effective_markup(p: Product) -> float | None:
    if p.markup_pct is not None:
        return p.markup_pct
    return p.warehouse.default_markup_pct if p.warehouse else None


def _margin(price: float | None, cost: float | None) -> float | None:
    if price is None or cost is None or price <= 0:
        return None
    return (price - cost) / price * 100


# ------------------------------------------------------------------ звіт про маржу
def margin_report(session: Session, backend: InventoryBackend, settings: Settings, since: datetime,
                  warehouse_id: int | None = None) -> dict:
    q = select(Product).where(Product.active.is_(True)).order_by(Product.name)
    if warehouse_id is not None:
        q = q.where(Product.warehouse_id == warehouse_id)
    products = list(session.scalars(q))
    ids = [p.id for p in products]
    native = not backend.catalog_is_external
    events = native_events(session, ids) if native else batch_events(session, ids)
    stock = backend.get_stock()

    ext_sold: dict[str, float] = {}
    if not native:                                           # у 1С-режимі продажі беремо з регістра, ціни там немає
        for m in backend.get_movements(since):
            if m.qty < 0 and m.kind == SALE:
                ext_sold[m.product_id] = ext_sold.get(m.product_id, 0.0) - m.qty

    rows: list[dict] = []
    for p in products:
        st = replay(events.get(p.id, []))
        bid = backend.id_of(p) or ""
        qty_now = stock.get(bid, 0.0)
        avg = st.avg
        revenue_estimated = False
        revenue = cogs = sold = unpriced_qty = 0.0
        if native:
            for s in (x for x in st.sales if x.when >= since):
                sold += s.qty
                price = s.price
                if price is None and p.sale_price is not None:
                    price, revenue_estimated = p.sale_price, True
                unit_cost = s.unit_cost if s.unit_cost is not None else avg
                if price is None:
                    unpriced_qty += s.qty
                    continue
                revenue += s.qty * price
                if unit_cost is not None:
                    cogs += s.qty * unit_cost
        else:
            sold = ext_sold.get(bid, 0.0)
            if sold and p.sale_price is not None:
                revenue, revenue_estimated = sold * p.sale_price, True
                cogs = sold * avg if avg is not None else 0.0
            elif sold:
                unpriced_qty = sold
        profit = revenue - cogs
        capital = max(qty_now, 0.0) * avg if avg is not None else None
        markup = effective_markup(p)
        realized_price = revenue / (sold - unpriced_qty) if sold - unpriced_qty > 0 else None

        # ---- клас
        if avg is None:
            cls, reason = "no_data", "немає собівартості (жодної закупівлі з ціною й курсом)"
        elif (p.sale_price is not None and p.sale_price < avg) or (realized_price is not None and realized_price < avg):
            cls, reason = "loss", "ціна продажу нижча за собівартість"
        elif capital and capital > 0 and sold == 0:
            cls, reason = "frozen", "є залишок, продажів за період немає"
        elif sold > 0 and revenue > 0:
            mp = profit / revenue * 100
            cls, reason = ("churn", f"маржа {mp:.0f}% нижча за {settings.margin_low_pct:.0f}%") if mp < settings.margin_low_pct else ("normal", "")
        elif sold > 0:
            cls, reason = "no_data", "немає ціни продажу"
        else:
            cls, reason = "idle", ""
        rows.append({
            "product_id": p.id, "name": p.name, "unit": p.unit, "brand": p.brand, "sku": p.sku,
            "warehouse": p.warehouse.name if p.warehouse else None,
            "stock": round(qty_now, 3), "avg_cost": None if avg is None else round(avg, 4),
            "last_cost": None if st.last_cost is None else round(st.last_cost, 4),
            "sale_price": p.sale_price, "markup_pct": markup, "markup_own": p.markup_pct,
            "suggested_price": suggested_price(avg, markup),
            "list_margin_pct": None if _margin(p.sale_price, avg) is None else round(_margin(p.sale_price, avg), 1),
            "sold_qty": round(sold, 3), "revenue": round(revenue, 2), "cogs": round(cogs, 2), "profit": round(profit, 2),
            "margin_pct": round(profit / revenue * 100, 1) if revenue > 0 else None,
            "capital": None if capital is None else round(capital, 2),
            "class": cls, "class_label": CLASS_LABELS[cls], "reason": reason,
            "revenue_estimated": revenue_estimated, "unknown_batches": st.unknown_batches, "batches": st.batches,
        })

    # «заробляє» — товари з нормальною маржею, що дають 80% додатного прибутку (правило Парето)
    candidates = sorted((r for r in rows if r["class"] == "normal" and r["profit"] > 0), key=lambda r: -r["profit"])
    total_positive = sum(r["profit"] for r in candidates)
    acc = 0.0
    for r in candidates:
        if total_positive and acc / total_positive < 0.8:
            r["class"], r["class_label"] = "earner", CLASS_LABELS["earner"]
            r["reason"] = "входить у 80% прибутку"
        acc += r["profit"]

    revenue = sum(r["revenue"] for r in rows)
    cogs = sum(r["cogs"] for r in rows)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["class"]] = counts.get(r["class"], 0) + 1
    return {
        "since": since.date().isoformat(),
        "summary": {
            "revenue": round(revenue, 2), "cogs": round(cogs, 2), "profit": round(revenue - cogs, 2),
            "margin_pct": round((revenue - cogs) / revenue * 100, 1) if revenue > 0 else None,
            "capital": round(sum(r["capital"] or 0 for r in rows), 2),
            "frozen_capital": round(sum(r["capital"] or 0 for r in rows if r["class"] == "frozen"), 2),
            "counts": counts,
            "revenue_estimated": any(r["revenue_estimated"] for r in rows),
            "products_without_cost": counts.get("no_data", 0),
            "unknown_batches": sum(r["unknown_batches"] for r in rows),
            "products_without_price": sum(1 for r in rows if r["sale_price"] is None and r["avg_cost"] is not None),
            "method": "ковзна середньозважена" if native else "середньозважена за партіями (дані з 1С)",
        },
        "items": rows,
    }


# ------------------------------------------------------------------ вплив накладної на собівартість (до оприбуткування)
def preview_invoice(session: Session, backend: InventoryBackend, inv: Invoice) -> dict[int, dict]:
    """Для кожного рядка непідтвердженої накладної: як зміниться собівартість і маржа, якщо оприбуткувати."""
    if inv.status not in PENDING:
        return {}
    pids = sorted({ln.product_id for ln in inv.lines if ln.product_id})
    native = not backend.catalog_is_external
    events = native_events(session, pids) if native else batch_events(session, pids)
    stock = backend.get_stock()
    out: dict[int, dict] = {}
    for ln in inv.lines:
        p = session.get(Product, ln.product_id) if ln.product_id else None
        f = line_factor(ln)
        cost = line_unit_cost_uah(ln, inv)
        if p is None or cost is None or not f or ln.qty <= 0:
            continue
        st = replay(events.get(p.id, []))
        qty_now = stock.get(backend.id_of(p) or "", 0.0)
        before = st.avg
        q = ln.qty * f
        base = max(qty_now, 0.0)
        after = cost if before is None else (base * before + q * cost) / (base + q)
        out[ln.id] = {
            "unit_cost": round(cost, 4), "avg_before": None if before is None else round(before, 4), "avg_after": round(after, 4),
            "change_pct": None if not before else round((after - before) / before * 100, 1),
            "sale_price": p.sale_price,
            "margin_before": None if _margin(p.sale_price, before) is None else round(_margin(p.sale_price, before), 1),
            "margin_after": None if _margin(p.sale_price, after) is None else round(_margin(p.sale_price, after), 1),
            "suggested_price": suggested_price(after, effective_markup(p)),
        }
    return out


def since_days(days: int) -> datetime:
    return datetime.combine(date.today(), time.min) - timedelta(days=max(days - 1, 0))
