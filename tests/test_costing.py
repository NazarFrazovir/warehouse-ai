"""Собівартість (ковзна середньозважена) і реальна маржа."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from conftest import FakeExtractor, add_products, tiny_jpeg

from warehouse.backends import NativeBackend
from warehouse.costing import Event, margin_report, native_events, preview_invoice, replay
from warehouse.db import utcnow
from warehouse.models import RECEIPT, SALE, WRITEOFF, ADJUSTMENT, StockMovement
from warehouse.services import InvoiceService

D0 = datetime(2026, 11, 1)


def ev(day, kind, qty, cost=None, price=None):
    return Event(D0 + timedelta(days=day), kind, qty, cost=cost, price=price)


# ------------------------------------------------------------------ ядро: ковзна середньозважена
def test_weighted_average_over_batches():
    st = replay([ev(0, RECEIPT, 10, cost=100), ev(1, RECEIPT, 10, cost=120)])
    assert st.avg == pytest.approx(110) and st.qty == 20 and st.batches == 2
    assert (st.min_cost, st.max_cost, st.last_cost) == (100, 120, 120)


def test_sale_records_cost_of_goods_but_does_not_change_the_average():
    st = replay([ev(0, RECEIPT, 10, cost=100), ev(1, RECEIPT, 10, cost=120), ev(2, SALE, -5, price=200)])
    assert st.avg == pytest.approx(110) and st.qty == 15
    assert [(s.qty, s.unit_cost, s.price) for s in st.sales] == [(5, pytest.approx(110), 200)]


def test_new_batch_mixes_with_what_is_left_not_with_what_was_sold():
    # 20 шт по 110, продали 5 → лишилось 15 по 110; приходить 5 по 130 → (15·110 + 5·130) / 20 = 115
    st = replay([ev(0, RECEIPT, 10, cost=100), ev(1, RECEIPT, 10, cost=120), ev(2, SALE, -5), ev(3, RECEIPT, 5, cost=130)])
    assert st.avg == pytest.approx(115) and st.qty == 20


def test_cheap_old_batch_stops_influencing_once_it_is_sold_out():
    st = replay([ev(0, RECEIPT, 10, cost=100), ev(1, SALE, -10), ev(2, RECEIPT, 10, cost=200)])
    assert st.avg == pytest.approx(200)                                      # залишок 0 → стара ціна не «тягне» середню


def test_sale_before_any_purchase_and_negative_stock_do_not_poison_the_average():
    st = replay([ev(0, SALE, -5), ev(1, RECEIPT, 10, cost=100)])
    assert st.avg == pytest.approx(100) and st.qty == 5
    assert st.sales[0].unit_cost is None                                     # на момент продажу собівартість була невідома


def test_adjustments_and_writeoffs_change_quantity_only():
    st = replay([ev(0, RECEIPT, 10, cost=100), ev(1, ADJUSTMENT, 5), ev(2, WRITEOFF, -3)])
    assert st.avg == pytest.approx(100) and st.qty == 12 and st.sales == []


def test_batch_without_cost_is_counted_but_not_averaged():
    st = replay([ev(0, RECEIPT, 10, cost=100), ev(1, RECEIPT, 10, cost=None)])
    assert st.avg == pytest.approx(100) and st.unknown_batches == 1 and st.qty == 20 and st.batches == 1


# ------------------------------------------------------------------ із реальних накладних (фасування, курс)
def _pl(price, qty=10, unit="шт", currency="UAH", number="1", date="2026-11-10", name="Амортизатор"):
    return {"supplier_name": "Опт", "supplier_edrpou": "11111111", "number": number, "date": date, "currency": currency,
            "total": round(price * qty, 2), "lines": [{"name": name, "unit": unit, "quantity": qty, "price": price, "amount": round(price * qty, 2)}]}


def _receive(session, settings, payload, factor=None, fx=None, color=(255, 255, 255)):
    svc = InvoiceService(session, NativeBackend(session), FakeExtractor(payload), settings)
    inv = svc.ingest(tiny_jpeg(color))
    if fx:
        inv.fx_rate = fx
        session.commit()
    svc.confirm(inv.id, create_missing=True, factors={inv.lines[0].id: factor} if factor else None, ack_anomalies=True)
    return inv


def _prod(session, name="Амортизатор"):
    from warehouse.models import Product
    return session.query(Product).filter_by(name=name).one()


def test_cost_uses_pack_size_and_ignores_boxes(session, settings):
    add_products(session, "Амортизатор", unit="шт")
    _receive(session, settings, _pl(480, qty=2, unit="ящ"), factor=12)          # 480 ₴/ящ = 40 ₴/шт
    _receive(session, settings, _pl(44, qty=24, unit="шт", number="2", date="2026-11-12"), color=(1, 1, 1))
    p = _prod(session)
    st = replay(native_events(session, [p.id])[p.id])
    assert st.avg == pytest.approx((24 * 40 + 24 * 44) / 48) and st.qty == 48


def test_foreign_currency_needs_a_rate(session, settings):
    add_products(session, "Амортизатор", unit="шт")
    _receive(session, settings, _pl(10, qty=10, currency="EUR"), fx=None)        # курсу немає
    p = _prod(session)
    st = replay(native_events(session, [p.id])[p.id])
    assert st.avg is None and st.unknown_batches == 1 and st.qty == 10
    _receive(session, settings, _pl(10, qty=10, currency="EUR", number="2"), fx=42, color=(2, 2, 2))   # 10 € × 42 = 420 ₴
    st = replay(native_events(session, [p.id])[p.id])
    assert st.avg == pytest.approx(420) and st.unknown_batches == 1


# ------------------------------------------------------------------ звіт про маржу
def _sell(session, product, qty, price, days_ago=1):
    session.add(StockMovement(product_id=product.id, qty=-qty, kind=SALE, unit_price=price, occurred_at=utcnow() - timedelta(days=days_ago)))
    session.commit()


def _report(session, settings, days=30):
    from warehouse.costing import since_days
    return margin_report(session, NativeBackend(session), settings, since_days(days))


def test_margin_report_numbers(session, settings):
    add_products(session, "Амортизатор", unit="шт", sale_price=150)
    _receive(session, settings, _pl(100, qty=10))
    p = _prod(session)
    _sell(session, p, 4, 150)
    row = next(r for r in _report(session, settings)["items"] if r["name"] == "Амортизатор")
    assert (row["avg_cost"], row["sold_qty"], row["revenue"], row["cogs"], row["profit"]) == (100.0, 4.0, 600.0, 400.0, 200.0)
    assert row["margin_pct"] == pytest.approx(33.3, abs=0.1) and row["list_margin_pct"] == pytest.approx(33.3, abs=0.1)
    assert row["capital"] == 600.0 and row["stock"] == 6                         # лишилось 6 × 100


def test_sale_without_price_uses_list_price_and_says_so(session, settings):
    add_products(session, "Амортизатор", unit="шт", sale_price=150)
    _receive(session, settings, _pl(100, qty=10))
    p = _prod(session)
    session.add(StockMovement(product_id=p.id, qty=-2, kind=SALE, unit_price=None, occurred_at=utcnow() - timedelta(days=1)))
    session.commit()
    rep = _report(session, settings)
    row = next(r for r in rep["items"] if r["name"] == "Амортизатор")
    assert row["revenue"] == 300.0 and row["revenue_estimated"] and rep["summary"]["revenue_estimated"]


def test_period_filter(session, settings):
    add_products(session, "Амортизатор", unit="шт")
    _receive(session, settings, _pl(100, qty=20))
    p = _prod(session)
    _sell(session, p, 3, 150, days_ago=2)
    _sell(session, p, 5, 150, days_ago=40)                                        # поза вікном у 30 днів
    assert next(r for r in _report(session, settings, 30)["items"])["sold_qty"] == 3
    assert next(r for r in _report(session, settings, 60)["items"])["sold_qty"] == 8


def _setup_catalog(session, settings):
    """Шість товарів, по одному на кожен клас."""
    specs = [  # name, закупівля, ціна продажу, продано, залишок після продажу
        ("Хіт (висока маржа)", 50, 150, 40, 10), ("Дрібниця (висока маржа)", 50, 120, 2, 10),
        ("Оборот без заробітку", 100, 105, 50, 10), ("Збитковий", 100, 80, 5, 10),
        ("Залежався", 100, 200, 0, 10), ("Без закупівлі", None, 100, 0, 0),
    ]
    for n, cost, price, sold, left in specs:
        add_products(session, n, unit="шт", sale_price=price)
        if cost is None:
            continue
        _receive(session, settings, _pl(cost, qty=sold + left, number=n, name=n), color=(len(n) % 250, len(n) * 3 % 250, 7))
        if sold:
            _sell(session, _prod(session, n), sold, price)


def test_classification(session, settings):
    _setup_catalog(session, settings)
    got = {r["name"]: r["class"] for r in _report(session, settings)["items"]}
    assert got["Хіт (висока маржа)"] == "earner"                                  # дає майже весь прибуток
    assert got["Дрібниця (висока маржа)"] == "normal"                             # маржа хороша, але внесок мізерний
    assert got["Оборот без заробітку"] == "churn"                                 # 5% маржі при великому обороті
    assert got["Збитковий"] == "loss"
    assert got["Залежався"] == "frozen"
    assert got["Без закупівлі"] == "no_data"


def test_summary_and_frozen_capital(session, settings):
    _setup_catalog(session, settings)
    rep = _report(session, settings)
    s = rep["summary"]
    assert s["revenue"] == 40 * 150 + 2 * 120 + 50 * 105 + 5 * 80
    assert s["profit"] == 40 * 100 + 2 * 70 + 50 * 5 + 5 * -20
    assert s["frozen_capital"] == 10 * 100                                        # «Залежався»: 10 шт × 100 ₴
    assert s["counts"]["frozen"] == 1 and s["counts"]["loss"] == 1 and s["products_without_cost"] == 1
    assert s["method"] == "ковзна середньозважена"


def test_markup_suggests_a_price_and_warehouse_default_applies(session, settings):
    from warehouse.models import Warehouse
    add_products(session, "Амортизатор", unit="шт")
    _receive(session, settings, _pl(100, qty=10))
    p = _prod(session)
    row = lambda: next(r for r in _report(session, settings)["items"])             # noqa: E731
    assert row()["suggested_price"] is None                                        # націнку ще не задано
    session.get(Warehouse, p.warehouse_id).default_markup_pct = 30
    session.commit()
    assert row()["suggested_price"] == 130.0 and row()["markup_pct"] == 30
    p.markup_pct = 50                                                              # власна націнка товару важливіша за типову
    session.commit()
    assert row()["suggested_price"] == 150.0 and row()["markup_own"] == 50


# ------------------------------------------------------------------ вплив накладної до оприбуткування
def test_invoice_preview_shows_cost_and_margin_change(session, settings):
    add_products(session, "Амортизатор", unit="шт", sale_price=150)
    _receive(session, settings, _pl(100, qty=10))                                  # на складі 10 по 100
    svc = InvoiceService(session, NativeBackend(session), FakeExtractor(_pl(120, qty=10, number="2")), settings)
    inv = svc.ingest(tiny_jpeg((9, 9, 9)))
    pv = preview_invoice(session, NativeBackend(session), inv)[inv.lines[0].id]
    assert pv["avg_before"] == 100 and pv["avg_after"] == pytest.approx(110) and pv["change_pct"] == pytest.approx(10)
    assert pv["margin_before"] == pytest.approx(33.3, abs=0.1) and pv["margin_after"] == pytest.approx(26.7, abs=0.1)
    svc.confirm(inv.id, create_missing=True, ack_anomalies=True)
    assert preview_invoice(session, NativeBackend(session), inv) == {}             # підтверджена — прогноз не потрібен


class _External(NativeBackend):
    catalog_is_external = True
    name = "ext"


def test_external_backend_uses_batches_and_list_price(session, settings):
    add_products(session, "Амортизатор", unit="шт", sale_price=150)
    svc = InvoiceService(session, _External(session), FakeExtractor(_pl(100, qty=10)), settings)
    inv = svc.ingest(tiny_jpeg())
    svc.confirm(inv.id, create_missing=True, ack_anomalies=True)
    p = _prod(session)
    _sell(session, p, 4, None)
    from warehouse.costing import since_days
    rep = margin_report(session, _External(session), settings, since_days(30))
    row = next(r for r in rep["items"] if r["name"] == "Амортизатор")
    assert rep["summary"]["method"].startswith("середньозважена за партіями")
    assert row["avg_cost"] == 100 and row["revenue"] == 600 and row["revenue_estimated"] and row["profit"] == 200
