"""Звіти. Цінові звіти будуються з підтверджених накладних, тому працюють однаково для власного обліку й для 1С."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .backends.base import InventoryBackend
from .config import Settings
from .db import utcnow
from .models import OUTGOING_KINDS, Invoice, InvoiceLine, Product, Supplier

_CONFIRMED = ("confirmed",)


def _confirmed_lines(session: Session, warehouse_id: int | None = None):
    q = (select(InvoiceLine, Invoice).join(Invoice, Invoice.id == InvoiceLine.invoice_id)
         .where(Invoice.status.in_(_CONFIRMED), InvoiceLine.product_id.is_not(None)))
    if warehouse_id is not None:
        q = q.where(Invoice.warehouse_id == warehouse_id)
    return session.execute(q).all()


def _line_amount(ln: InvoiceLine) -> float:
    return ln.amount if ln.amount is not None else (ln.qty * ln.price if ln.price is not None else 0.0)


def _base_price(ln: InvoiceLine) -> float | None:
    """Ціна за одиницю ОБЛІКУ (а не за ящик з накладної), щоб закупівлі в ящиках і в штуках були порівнянні."""
    return None if ln.price is None else ln.price / (ln.unit_factor or 1.0)


def _inv_date(inv: Invoice) -> date:
    return inv.doc_date or inv.created_at.date()


def last_prices(session: Session) -> dict[int, tuple[float, str]]:
    """Остання ціна закупівлі товару разом з валютою, в якій вона вказана."""
    latest: dict[int, tuple[date, int, float, str]] = {}
    for ln, inv in _confirmed_lines(session):
        if ln.price is None:
            continue
        key = (_inv_date(inv), inv.id)
        if ln.product_id not in latest or key > latest[ln.product_id][:2]:
            latest[ln.product_id] = (*key, _base_price(ln), inv.currency or "UAH")
    return {pid: (v[2], v[3]) for pid, v in latest.items()}


def stock_report(session: Session, backend: InventoryBackend, warehouse_id: int | None = None) -> list[dict]:
    stock = backend.get_stock()
    prices = last_prices(session)
    rows = []
    pq = select(Product).where(Product.active.is_(True)).order_by(Product.name)
    if warehouse_id is not None:
        pq = pq.where(Product.warehouse_id == warehouse_id)
    for p in session.scalars(pq):
        qty = stock.get(backend.id_of(p) or "", 0.0)
        price, cur = prices.get(p.id, (None, None))
        rows.append(
            {
                "product_id": p.id, "name": p.name, "unit": p.unit, "warehouse": p.warehouse.name if p.warehouse else None, "stock": round(qty, 3),
                "last_price": price, "currency": cur, "value": round(qty * price, 2) if price is not None else None,
            }
        )
    return rows


def supplier_spend(session: Session, since: date | None = None, until: date | None = None, warehouse_id: int | None = None) -> list[dict]:
    """Витрати по постачальниках. Валюти НЕ змішуються: один постачальник у двох валютах — два рядки."""
    agg: dict[tuple[int | None, str], dict] = defaultdict(lambda: {"invoices": set(), "amount": 0.0})
    for ln, inv in _confirmed_lines(session, warehouse_id):
        d = _inv_date(inv)
        if (since and d < since) or (until and d > until):
            continue
        a = agg[(inv.supplier_id, inv.currency or "UAH")]
        a["invoices"].add(inv.id)
        a["amount"] += _line_amount(ln)
    names = {s.id: s.name for s in session.scalars(select(Supplier))}
    out = [
        {"supplier": names.get(sid, "—"), "currency": cur, "invoices": len(a["invoices"]), "amount": round(a["amount"], 2)}
        for (sid, cur), a in agg.items()
    ]
    return sorted(out, key=lambda r: (r["currency"], -r["amount"]))


def price_changes(session: Session, min_pct: float = 5.0, warehouse_id: int | None = None) -> list[dict]:
    """Де постачальник підняв (або опустив) ціну відносно попередньої закупівлі."""
    history: dict[tuple[int, str], list[tuple[date, int, float, int | None]]] = defaultdict(list)
    for ln, inv in _confirmed_lines(session, warehouse_id):
        if ln.price:  # ціни в різних валютах не порівнюємо: 100 € → 4000 ₴ не є «зростанням на 3900%»
            history[(ln.product_id, inv.currency or "UAH")].append((_inv_date(inv), inv.id, _base_price(ln), inv.supplier_id))
    names = {p.id: p.name for p in session.scalars(select(Product))}
    sup_names = {s.id: s.name for s in session.scalars(select(Supplier))}
    out = []
    for (pid, currency), rows in history.items():
        rows.sort()
        if len(rows) < 2:
            continue
        (_, _, prev, _), (d, _, now_price, sup) = rows[-2], rows[-1]
        pct = (now_price - prev) / prev * 100
        if abs(pct) >= min_pct:
            out.append(
                {"product": names.get(pid), "supplier": sup_names.get(sup, "—"), "date": d.isoformat(),
                 "currency": currency, "previous_price": prev, "current_price": now_price, "change_pct": round(pct, 1)}
            )
    return sorted(out, key=lambda r: -abs(r["change_pct"]))


def dead_stock(session: Session, backend: InventoryBackend, days: int = 60, warehouse_id: int | None = None) -> list[dict]:
    """Є залишок, але жодного продажу/списання за N днів — заморожені гроші."""
    since = utcnow() - timedelta(days=days)
    moved = {m.product_id for m in backend.get_movements(since) if m.qty < 0 and m.kind in OUTGOING_KINDS}
    stock = backend.get_stock()
    prices = last_prices(session)
    out = []
    pq = select(Product).where(Product.active.is_(True))
    if warehouse_id is not None:
        pq = pq.where(Product.warehouse_id == warehouse_id)
    for p in session.scalars(pq):
        bid = backend.id_of(p) or ""
        qty = stock.get(bid, 0.0)
        if qty > 0 and bid not in moved:
            price, cur = prices.get(p.id, (None, None))
            out.append({"product": p.name, "stock": qty, "unit": p.unit, "currency": cur,
                        "frozen_value": round(qty * price, 2) if price is not None else None})
    return sorted(out, key=lambda r: -(r["frozen_value"] or 0))


def metrics(session: Session, settings: Settings, warehouse_id: int | None = None) -> dict:
    """Вимірюваний ефект: частка автозіставлення, точність автоматичних рішень, зекономлений час.

    Модель часу (припущення задаються в налаштуваннях):
      вручну рядок вводиться за MANUAL_SECONDS_PER_LINE секунд;
      якщо підказку прийнято — людина витрачає лише REVIEW_SECONDS_PER_LINE на перевірку;
      якщо виправлено/створено новий — економії по рядку немає.
    """
    iq = select(Invoice)
    if warehouse_id is not None:
        iq = iq.where(Invoice.warehouse_id == warehouse_id)
    invoices = session.scalars(iq).all()
    confirmed = [i for i in invoices if i.status == "confirmed"]
    lines = [ln for i in confirmed for ln in i.lines]
    total = len(lines)
    by_res: dict[str, int] = defaultdict(int)
    for ln in lines:
        by_res[ln.resolution or "none"] += 1

    auto = [ln for ln in lines if ln.match_status == "auto"]
    auto_ok = [ln for ln in auto if ln.resolution == "accepted"]
    sugg = [ln for ln in lines if ln.match_status == "suggested"]
    sugg_ok = [ln for ln in sugg if ln.resolution == "accepted"]

    manual = settings.manual_seconds_per_line
    review = settings.review_seconds_per_line
    saved = by_res["accepted"] * (manual - review)
    baseline = total * manual

    def pct(a: int, b: int) -> float | None:
        return round(100 * a / b, 1) if b else None

    return {
        "invoices_total": len(invoices),
        "invoices_confirmed": len(confirmed),
        "invoices_ready_to_one_click": sum(1 for i in invoices if i.status == "ready"),
        "lines_confirmed": total,
        "auto_match_rate_pct": pct(len(auto), total),
        "auto_precision_pct": pct(len(auto_ok), len(auto)),          # скільки авто-рішень людина не виправила
        "suggestion_accept_rate_pct": pct(len(sugg_ok), len(sugg)),
        "lines_accepted": by_res["accepted"],
        "lines_corrected": by_res["corrected"],
        "lines_new_product": by_res["new"],
        "lines_skipped": by_res["skipped"],
        "manual_baseline_minutes": round(baseline / 60, 1),
        "saved_minutes": round(saved / 60, 1),
        "saved_pct": pct(saved, baseline),
        "assumptions": {"manual_seconds_per_line": manual, "review_seconds_per_line": review},
    }
