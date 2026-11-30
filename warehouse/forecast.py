"""Прогноз дозамовлення.

Модель навмисно проста й пояснювана (власник має розуміти, чому система радить саме так):

    avg_daily      = витрата (продаж + списання) за останні N днів / кількість днів спостереження
    safety_stock   = 1.65 · σ(добової витрати) · √(термін поставки)        # ≈95% рівень сервісу
    reorder_point  = avg_daily · термін поставки + safety_stock           (не менше min_stock)
    рекомендація   = avg_daily · (термін поставки + дні покриття) + safety_stock − залишок
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .backends.base import InventoryBackend
from .config import Settings
from .db import utcnow
from .models import OUTGOING_KINDS, Product

Z_95 = 1.65
STATUS_ORDER = {"out": 0, "reorder": 1, "ok": 2}


@dataclass
class ReorderItem:
    product_id: int
    name: str
    unit: str
    stock: float
    avg_daily: float
    days_left: float | None
    stockout_date: str | None
    reorder_point: float
    recommended_qty: int
    lead_time_days: int
    status: str  # out | reorder | ok
    warehouse: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def compute_reorder(
    session: Session, backend: InventoryBackend, settings: Settings, now: datetime | None = None,
    warehouse_id: int | None = None,
) -> list[ReorderItem]:
    now = now or utcnow()
    today = now.date()
    window = settings.forecast_window_days
    since = datetime.combine(today - timedelta(days=window - 1), datetime.min.time())

    pq = select(Product).where(Product.active.is_(True))
    if warehouse_id is not None:
        pq = pq.where(Product.warehouse_id == warehouse_id)
    products = session.scalars(pq).all()
    by_backend_id = {bid: p for p in products if (bid := backend.id_of(p))}
    stock = backend.get_stock()
    moves = backend.get_movements(since)

    daily_out: dict[str, dict[date, float]] = defaultdict(lambda: defaultdict(float))
    first_seen: dict[str, date] = {}
    for m in moves:
        d = m.occurred_at.date()
        first_seen[m.product_id] = min(first_seen.get(m.product_id, d), d)
        if m.qty < 0 and m.kind in OUTGOING_KINDS:
            daily_out[m.product_id][d] += -m.qty

    items: list[ReorderItem] = []
    for bid, p in by_backend_id.items():
        qty = stock.get(bid, 0.0)
        has_history = bid in first_seen
        if not (qty or has_history or p.min_stock):
            continue  # товар без руху й залишку — не шумимо

        span = 1
        if has_history:
            span = max(1, min(window, (today - first_seen[bid]).days + 1))
        series = [daily_out[bid].get((today - timedelta(days=i)), 0.0) for i in range(span)]
        avg = sum(series) / span
        sigma = statistics.pstdev(series) if span > 1 else 0.0

        lead = p.lead_time_days or settings.default_lead_time_days
        safety = Z_95 * sigma * math.sqrt(lead)
        rop = max(avg * lead + safety, p.min_stock or 0.0)

        if qty <= 0 and (avg > 0 or p.min_stock):
            status = "out"
        elif (avg > 0 or p.min_stock) and qty <= rop:
            status = "reorder"
        else:
            status = "ok"

        days_left = qty / avg if avg > 0 and qty > 0 else (0.0 if status == "out" else None)
        rec = 0
        if status in ("out", "reorder"):
            need = avg * (lead + settings.forecast_cover_days) + safety - qty
            rec = max(0, math.ceil(max(need, (p.min_stock or 0) - qty)))

        items.append(
            ReorderItem(
                product_id=p.id,
                name=p.name,
                unit=p.unit,
                stock=round(qty, 3),
                avg_daily=round(avg, 3),
                days_left=None if days_left is None else round(days_left, 1),
                stockout_date=(today + timedelta(days=int(days_left))).isoformat() if days_left else None,
                reorder_point=round(rop, 2),
                recommended_qty=rec,
                lead_time_days=lead,
                status=status,
                warehouse=p.warehouse.name if p.warehouse else None,
            )
        )
    items.sort(key=lambda i: (STATUS_ORDER[i.status], i.days_left if i.days_left is not None else 1e9))
    return items
