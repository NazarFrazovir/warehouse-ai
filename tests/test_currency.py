"""Валюта накладної: UAH / EUR / USD. Суми різних валют не конвертуються й не змішуються у звітах."""

from __future__ import annotations

import pytest
from conftest import FakeExtractor, add_products, tiny_jpeg
from fastapi.testclient import TestClient

from warehouse.api import create_app
from warehouse.backends import NativeBackend
from warehouse.config import Settings
from warehouse.currency import normalize_currency, symbol
from warehouse.models import Invoice
from warehouse.reports import dead_stock, price_changes, stock_report, supplier_spend
from warehouse.services import InvoiceService
from warehouse.services.invoices import set_invoice_currency

MILK = "Молоко Галичина 2,5% 0,9л"


def _payload(currency, number="1", price=40.0, qty=10, supplier="Опт", date="2026-11-20"):
    amount = round(price * qty, 2)
    return {"supplier_name": supplier, "supplier_edrpou": "12345678", "number": number, "date": date, "total": amount,
            "currency": currency, "lines": [{"name": MILK, "unit": "шт", "quantity": qty, "price": price, "amount": amount}]}


def _ingest(session, settings, payload, color=(255, 255, 255)):
    svc = InvoiceService(session, NativeBackend(session), FakeExtractor(payload), settings)
    return svc, svc.ingest(tiny_jpeg(color))


def test_normalize_currency():
    assert [normalize_currency(x) for x in ("€", "євро", "EUR", " eur ", "$", "USD", "дол.", "грн", "₴", "UAH")] == \
        ["EUR", "EUR", "EUR", "EUR", "USD", "USD", "USD", "UAH", "UAH", "UAH"]
    assert normalize_currency(None) == normalize_currency("") == "UAH"      # на українській накладній типово гривня
    assert normalize_currency("PLN") is None                                 # невідома — не вгадуємо
    assert (symbol("EUR"), symbol("USD"), symbol("UAH")) == ("€", "$", "₴")


def test_ingest_uses_recognised_currency(session, settings):
    add_products(session, MILK)
    _, inv = _ingest(session, settings, _payload("€"))
    assert inv.currency == "EUR"
    _, inv = _ingest(session, settings, _payload(None, number="2"), (1, 1, 1))
    assert inv.currency == "UAH"


def test_unknown_currency_falls_back_with_warning(session, settings):
    add_products(session, MILK)
    _, inv = _ingest(session, settings, _payload("PLN"))
    assert inv.currency == "UAH" and any("PLN" in w and "не розпізнано" in w for w in inv.warnings)


def test_set_currency(session, settings):
    add_products(session, MILK)
    _, inv = _ingest(session, settings, _payload("UAH"))
    assert set_invoice_currency(session, inv.id, "usd").currency == "USD"
    assert set_invoice_currency(session, inv.id, "€").currency == "EUR"
    with pytest.raises(ValueError, match="Підтримуються"):
        set_invoice_currency(session, inv.id, "PLN")
    with pytest.raises(LookupError):
        set_invoice_currency(session, 999, "EUR")


def test_currency_of_confirmed_invoice_cannot_change(session, settings):
    add_products(session, MILK)
    svc, inv = _ingest(session, settings, _payload("EUR"))
    svc.confirm(inv.id)
    with pytest.raises(ValueError, match="змінити не можна"):
        set_invoice_currency(session, inv.id, "UAH")
    assert session.get(Invoice, inv.id).currency == "EUR"


# ------------------------------------------------------------------ звіти: валюти не змішуються
def _confirm_all(session, settings, *payloads):
    svc = InvoiceService(session, NativeBackend(session), FakeExtractor(payloads[0]), settings)
    for i, pl in enumerate(payloads):
        svc.extractor.payload = pl
        n = int(pl["number"])                       # різні накладні — різні фото, інакше це справді дубль
        inv = svc.ingest(tiny_jpeg((n * 7 % 250, n * 13 % 250, 9)))
        svc.confirm(inv.id, create_missing=True)


def test_spend_is_grouped_by_currency(session, settings):
    add_products(session, MILK)
    _confirm_all(session, settings, _payload("UAH", "1", 40, 10), _payload("EUR", "2", 1, 100, date="2026-11-21"))
    rows = supplier_spend(session)
    assert {(r["currency"], r["amount"]) for r in rows} == {("UAH", 400.0), ("EUR", 100.0)}   # а не хибні 500


def test_price_change_is_not_computed_across_currencies(session, settings):
    add_products(session, MILK)
    # 40 ₴ → 1 € — це не «падіння на 97,5%»
    _confirm_all(session, settings, _payload("UAH", "1", 40, 10), _payload("EUR", "2", 1, 10, date="2026-11-21"))
    assert price_changes(session) == []
    # а в межах однієї валюти зміна рахується і несе свою валюту
    _confirm_all(session, settings, _payload("EUR", "3", 1.2, 10, date="2026-11-25"))
    ch = price_changes(session)
    assert len(ch) == 1 and ch[0]["currency"] == "EUR" and ch[0]["change_pct"] == 20.0


def test_stock_value_carries_its_currency(session, settings):
    add_products(session, MILK)
    _confirm_all(session, settings, _payload("USD", "1", 2, 10))
    row = next(r for r in stock_report(session, NativeBackend(session)) if r["name"] == MILK)
    assert (row["currency"], row["last_price"], row["value"]) == ("USD", 2.0, 20.0)
    frozen = dead_stock(session, NativeBackend(session), days=1)
    assert frozen and frozen[0]["currency"] == "USD"


# ------------------------------------------------------------------ зовнішній облік (1С)
class _External(NativeBackend):
    catalog_is_external = True
    name = "onec_test"


def test_non_uah_to_external_backend_warns(session, settings):
    add_products(session, MILK)
    svc = InvoiceService(session, _External(session), FakeExtractor(_payload("EUR")), settings)
    inv = svc.confirm(svc.ingest(tiny_jpeg()).id)
    assert inv.status == "confirmed" and any("Валюту документа (EUR) не передано" in w for w in inv.warnings)
    svc2 = InvoiceService(session, _External(session), FakeExtractor(_payload("UAH", "9")), settings)
    inv2 = svc2.confirm(svc2.ingest(tiny_jpeg((3, 3, 3))).id)
    assert not any("Валюту документа" in w for w in inv2.warnings)


# ------------------------------------------------------------------ API
@pytest.fixture
def client(tmp_path):
    cfg = Settings(database_url="sqlite://", upload_dir=str(tmp_path / "up"), extractor="claude", anthropic_api_key=None,
                   use_llm_ranker=False, _env_file=None)
    app = create_app(cfg)          # без ключа: розпізнавання недоступне, решта працює
    return TestClient(app), app


def _make_invoice(app, currency="UAH", status="needs_review"):
    with app.state.session_factory() as s:
        inv = Invoice(supplier_name="X", currency=currency, status=status, warnings=[])
        s.add(inv)
        s.commit()
        return inv.id


def test_api_patch_currency(client):
    c, app = client
    iid = _make_invoice(app)
    r = c.patch(f"/api/invoices/{iid}", json={"currency": "EUR"})
    assert r.status_code == 200 and r.json()["currency"] == "EUR"
    assert c.get(f"/api/invoices/{iid}").json()["currency"] == "EUR"
    assert c.patch(f"/api/invoices/{iid}", json={"currency": "PLN"}).status_code == 400
    assert c.patch("/api/invoices/999", json={"currency": "EUR"}).status_code == 404
    done = _make_invoice(app, status="confirmed")
    r = c.patch(f"/api/invoices/{done}", json={"currency": "USD"})
    assert r.status_code == 400 and "змінити не можна" in r.json()["detail"]


def test_review_works_without_recognition_key(client):
    c, app = client
    iid = _make_invoice(app)
    assert c.patch(f"/api/invoices/{iid}", json={"currency": "USD"}).status_code == 200     # без ключа API
    assert c.post(f"/api/invoices/{iid}/confirm", json={"create_missing": True}).status_code == 200
    r = c.post("/api/invoices", files={"file": ("n.jpg", tiny_jpeg(), "image/jpeg")})
    assert r.status_code == 502 and "ANTHROPIC_API_KEY" in r.json()["detail"]                 # а розпізнати не вдається — із причиною
