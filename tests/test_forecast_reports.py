from __future__ import annotations

from datetime import datetime, timedelta

from conftest import FakeExtractor, add_products, tiny_jpeg

from warehouse.backends import NativeBackend
from warehouse.forecast import compute_reorder
from warehouse.models import RECEIPT, SALE, StockMovement
from warehouse.reports import dead_stock, metrics, price_changes, stock_report, supplier_spend
from warehouse.services import InvoiceService

NOW = datetime(2026, 11, 28, 12, 0)


def _mv(session, p, qty, days_ago, kind=SALE, price=None):
    session.add(StockMovement(product_id=p.id, qty=qty, kind=kind, unit_price=price,
                              occurred_at=NOW - timedelta(days=days_ago)))


def test_reorder_flags_product_that_runs_out(session, settings):
    (milk,) = add_products(session, "Молоко", lead_time_days=3)
    _mv(session, milk, 100, 9, RECEIPT)
    for d in range(10):
        _mv(session, milk, -8, d)  # 8/добу; лишилось 20 → ~2.5 доби
    session.commit()
    (item,) = compute_reorder(session, NativeBackend(session), settings, now=NOW)
    assert item.status == "reorder"
    assert item.stock == 20 and 7.9 < item.avg_daily < 8.1
    assert 2 <= item.days_left <= 3
    assert item.recommended_qty >= 8 * (3 + settings.forecast_cover_days) - 20 - 1


def test_out_of_stock(session, settings):
    (p,) = add_products(session, "Хліб")
    _mv(session, p, 10, 5, RECEIPT)
    _mv(session, p, -10, 1)
    session.commit()
    (item,) = compute_reorder(session, NativeBackend(session), settings, now=NOW)
    assert item.status == "out" and item.recommended_qty > 0


def test_healthy_stock_is_ok_and_sorted_last(session, settings):
    a, b = add_products(session, "Сіль", "Цукор")
    _mv(session, a, 500, 20, RECEIPT)
    _mv(session, a, -1, 3)
    _mv(session, b, 10, 5, RECEIPT)
    _mv(session, b, -9, 1)
    session.commit()
    items = compute_reorder(session, NativeBackend(session), settings, now=NOW)
    assert [i.name for i in items] == ["Цукор", "Сіль"]
    assert items[1].status == "ok" and items[1].recommended_qty == 0


def test_min_stock_triggers_alert_without_history(session, settings):
    (p,) = add_products(session, "Пакети", min_stock=50)
    _mv(session, p, 20, 3, RECEIPT)
    session.commit()
    (item,) = compute_reorder(session, NativeBackend(session), settings, now=NOW)
    assert item.status == "reorder" and item.recommended_qty >= 30


def test_untouched_products_are_silent(session, settings):
    add_products(session, "Невикористаний")
    assert compute_reorder(session, NativeBackend(session), settings, now=NOW) == []


def test_writeoff_counts_as_consumption_adjustment_does_not(session, settings):
    (p,) = add_products(session, "Йогурт")
    _mv(session, p, 100, 5, RECEIPT)
    _mv(session, p, -10, 2, "writeoff")
    _mv(session, p, -50, 2, "adjustment")
    session.commit()
    (item,) = compute_reorder(session, NativeBackend(session), settings, now=NOW)
    assert round(item.avg_daily * 6) == 10  # 6 днів спостереження: від першого руху до сьогодні включно


def _confirmed(session, settings, payload):
    svc = InvoiceService(session, NativeBackend(session), FakeExtractor(payload), settings)
    inv = svc.ingest(tiny_jpeg(color=(len(payload["number"]), int(payload["lines"][0]["price"]) % 255, 5)))
    return svc.confirm(inv.id, create_missing=True)


def test_reports_and_metrics(session, settings, invoice_payload):
    add_products(session, "Молоко Галичина 2,5% 0,9л")
    _confirmed(session, settings, invoice_payload)

    second = {**invoice_payload, "number": "РН-2", "date": "2026-11-25", "total": 1032.0,
              "lines": [{"name": "Молоко Галичина 2,5% 0,9л", "unit": "шт", "quantity": 24, "price": 43.0, "amount": 1032.0}]}
    _confirmed(session, settings, second)

    spend = supplier_spend(session)
    assert spend[0]["invoices"] == 2 and spend[0]["amount"] == round(924 + 276 + 1032, 2)

    changes = price_changes(session)
    assert changes[0]["previous_price"] == 38.5 and changes[0]["current_price"] == 43.0
    assert changes[0]["change_pct"] == 11.7

    rows = stock_report(session, NativeBackend(session))
    milk = next(r for r in rows if r["name"].startswith("Молоко"))
    assert milk["stock"] == 48 and milk["value"] == round(48 * 43.0, 2)

    m = metrics(session, settings)
    assert m["invoices_confirmed"] == 2 and m["lines_confirmed"] == 3
    assert m["auto_match_rate_pct"] == round(100 * 2 / 3, 1)  # 1-ша накладна: 1 авто + 1 новий; 2-га: 1 авто
    assert m["auto_precision_pct"] == 100.0
    assert m["saved_minutes"] > 0


def test_dead_stock(session, settings):
    a, b = add_products(session, "Повільний", "Ходовий")
    _mv(session, a, 10, 50, RECEIPT)
    _mv(session, b, 10, 50, RECEIPT)
    _mv(session, b, -3, 1)
    session.commit()
    rows = dead_stock(session, NativeBackend(session), days=60)
    assert [r["product"] for r in rows] == ["Повільний"]
