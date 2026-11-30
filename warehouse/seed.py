"""Демо-дані: каталог, 30 днів продажів із різним запасом (щоб алерти й прогноз було що показувати) та історія закупівель."""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from .db import utcnow
from .evaluation import load_demo_catalog
from .models import ADJUSTMENT, RECEIPT, SALE, Invoice, InvoiceLine, Product, StockMovement, Supplier, Warehouse


def seed_demo(session: Session, seed: int = 42) -> dict[str, int]:
    if session.query(Product).count():
        raise RuntimeError("База не порожня — демо-дані завантажуються лише в порожню базу")
    rng = random.Random(seed)
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)

    supplier = Supplier(name='ТОВ "Галичина-Опт"', edrpou="12345678")
    session.add(supplier)

    # склади: основний (наявний) перейменовуємо на «Продукти», решту створюємо
    default = session.query(Warehouse).filter(Warehouse.is_default.is_(True)).one()
    default.name, default.icon, default.color = "Продукти", "🍎", "blue"
    warehouses = {"Продукти": default}
    for name, icon, color in (("Автозапчастини", "🔧", "orange"), ("Інструмент і господарські", "🧰", "aqua")):
        warehouses[name] = Warehouse(name=name, icon=icon, color=color)
        session.add(warehouses[name])
    session.flush()

    products: list[tuple[Product, dict]] = []
    for item in load_demo_catalog():
        p = Product(name=item["name"], unit=item["unit"], sku=item.get("sku"), brand=item.get("brand"),
                    warehouse_id=warehouses[item.get("warehouse", "Продукти")].id,
                    lead_time_days=2 if item["avg_daily"] >= 10 else 3, min_stock=0)
        session.add(p)
        products.append((p, item))
    session.flush()

    for p, item in products:
        avg = item["avg_daily"]
        sold_total = 0.0
        for d in range(30, 0, -1):
            qty = max(0, round(rng.gauss(avg, avg * 0.3)))
            if qty:
                sold_total += qty
                session.add(StockMovement(product_id=p.id, qty=-qty, kind=SALE, occurred_at=today - timedelta(days=d)))
        # початковий запас підібрано так, щоб зараз лишилось days_of_stock · avg_daily
        opening = sold_total + avg * item["days_of_stock"]
        session.add(StockMovement(product_id=p.id, qty=round(opening), kind=ADJUSTMENT,
                                  occurred_at=today - timedelta(days=31), note="Початковий залишок"))

    # історія закупівель: у кількох товарів ціна росла — для звіту про зміну цін
    for n, (days_ago, bump) in enumerate([(25, 1.0), (12, 1.09)]):
        inv = Invoice(supplier_id=supplier.id, supplier_name=supplier.name, supplier_edrpou=supplier.edrpou,
                      number=f"РН-{100 + n}", warehouse_id=default.id, warehouse_source="chosen", doc_date=(today - timedelta(days=days_ago)).date(), status="confirmed",
                      source="demo", confirmed_at=utcnow(), warnings=[])
        for pos, (p, item) in enumerate(products[:6], 1):
            price = round(20 + 3.7 * pos + rng.random() * 4, 2) * (bump if pos <= 3 else 1.0)
            qty = rng.choice([12, 24, 36])
            inv.lines.append(InvoiceLine(position=pos, raw_name=p.name, unit="шт", qty=qty, price=round(price, 2),
                                         amount=round(price * qty, 2), product_id=p.id, suggested_product_id=p.id,
                                         match_status="auto", match_confidence=1.0, match_method="exact_name",
                                         resolution="accepted"))
        inv.total = round(sum(ln.amount for ln in inv.lines), 2)
        session.add(inv)

    session.commit()
    return {"products": len(products), "movements": session.query(StockMovement).count()}
