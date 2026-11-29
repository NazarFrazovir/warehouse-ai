"""Фасування й одиниці: накладна в «ящиках», облік у «штуках»."""

from __future__ import annotations

import pytest
from conftest import FakeExtractor, add_products, tiny_jpeg
from fastapi.testclient import TestClient

from warehouse.api import create_app
from warehouse.backends import NativeBackend
from warehouse.config import Settings
from warehouse.models import Invoice, InvoiceLine, StockMovement, UnitFactor
from warehouse.reports import price_changes, stock_report
from warehouse.services import InvoiceService, NeedsDecision
from warehouse.units import norm_unit, standard_factor

MILK = "Молоко Галичина 2,5% 0,9л"


def _pl(unit="ящ", qty=2, price=480.0, supplier="Опт", edrpou="12345678", number="1", date="2026-11-20", name=MILK, pack_qty=None):
    return {"supplier_name": supplier, "supplier_edrpou": edrpou, "number": number, "date": date, "total": round(qty * price, 2),
            "lines": [{"name": name, "unit": unit, "pack_qty": pack_qty, "quantity": qty, "price": price, "amount": round(qty * price, 2)}]}


def _svc(session, settings, payload, backend=None):
    return InvoiceService(session, backend or NativeBackend(session), FakeExtractor(payload), settings)


def _ingest(svc, payload, color=(255, 255, 255)):
    svc.extractor.payload = payload
    return svc.ingest(tiny_jpeg(color))


def _stock(session, p):
    return NativeBackend(session).get_stock().get(str(p.id), 0.0)


# ------------------------------------------------------------------ стандартні перерахунки
def test_unit_normalisation():
    assert norm_unit("Шт.") == norm_unit("штук") == norm_unit("бут") == "шт"
    assert norm_unit("ящик") == "ящ" and norm_unit("упак.") == "уп" and norm_unit("кг.") == "кг" and norm_unit(None) == ""


@pytest.mark.parametrize("inv_unit,prod_unit,expected", [
    ("шт", "шт", 1.0), ("шт.", "шт", 1.0), ("г", "кг", 0.001), ("кг", "г", 1000.0), ("т", "кг", 1000.0),
    ("мл", "л", 0.001), ("л", "мл", 1000.0), ("дюжина", "шт", 12.0), ("пара", "шт", 2.0),
    ("шт", "л", 1.0), ("л", "шт", 1.0),               # фасована рідина: у житті буденне, не питаємо
    ("щось-незнане", "шт", 1.0), (None, "шт", 1.0),   # невідому одиницю не чіпаємо
])
def test_standard_factors(inv_unit, prod_unit, expected):
    res = standard_factor(inv_unit, prod_unit)
    assert res is not None and res.factor == pytest.approx(expected) and res.needed is False


@pytest.mark.parametrize("inv_unit,prod_unit", [("ящ", "шт"), ("уп", "шт"), ("шт", "кг"), ("кг", "шт"), ("ящ", "кг"), ("кг", "л"), ("ящ", "уп")])
def test_packaging_needs_human(inv_unit, prod_unit):
    assert standard_factor(inv_unit, prod_unit) is None


# ------------------------------------------------------------------ головний сценарій
def test_box_invoice_must_state_the_pack_size_and_stock_is_in_pieces(session, settings):
    (milk,) = add_products(session, MILK, unit="шт")
    svc = _svc(session, settings, _pl())
    inv = _ingest(svc, _pl())
    ln = inv.lines[0]
    assert inv.status == "needs_review" and ln.factor_needed and ln.unit_factor is None
    assert "вкажіть, скільки шт в 1 ящ" in ln.warning

    # без фасування підтвердити не можна, і нічого не змінюється
    with pytest.raises(NeedsDecision) as e:
        svc.confirm(inv.id)
    assert e.value.factor_line_ids == [ln.id] and e.value.line_ids == []
    assert _stock(session, milk) == 0 and session.query(UnitFactor).count() == 0

    inv = svc.confirm(inv.id, factors={ln.id: 12})
    assert inv.status == "confirmed"
    assert _stock(session, milk) == 24                                    # 2 ящ × 12, а не «2»
    move = session.query(StockMovement).one()
    assert move.qty == 24 and move.unit_price == 40.0                     # 480 / 12 за штуку
    ln = inv.lines[0]
    assert (ln.qty, ln.unit, ln.price) == (2, "ящ", 480.0)                # накладна збережена «як надруковано»
    assert (ln.unit_factor, ln.factor_source, ln.factor_needed) == (12.0, "manual", False)


def test_confirmed_pack_size_is_remembered_per_supplier(session, settings):
    (milk,) = add_products(session, MILK, unit="шт")
    svc = _svc(session, settings, _pl())
    first = _ingest(svc, _pl())
    svc.confirm(first.id, factors={first.lines[0].id: 12})
    row = session.query(UnitFactor).one()
    assert (row.unit_norm, row.factor, row.supplier_id) == ("ящ", 12.0, first.supplier_id)

    second = _ingest(svc, _pl(qty=3, number="2", date="2026-11-25"), (1, 2, 3))
    ln = second.lines[0]
    assert (ln.unit_factor, ln.factor_source, ln.factor_needed) == (12.0, "learned", False)
    assert second.status == "ready" and ln.warning is None                # вдруге питань немає
    svc.confirm(second.id)                                                # без жодних factors
    assert _stock(session, milk) == 24 + 36


def test_pack_size_of_another_supplier_is_only_a_suggestion(session, settings):
    (milk,) = add_products(session, MILK, unit="шт")
    svc = _svc(session, settings, _pl())
    a = _ingest(svc, _pl())
    svc.confirm(a.id, factors={a.lines[0].id: 12})

    other = _pl(supplier="Інший Опт", edrpou="87654321", number="9")
    b = _ingest(svc, other, (9, 9, 9))
    ln = b.lines[0]
    assert (ln.unit_factor, ln.factor_source, ln.factor_needed) == (12.0, "other_supplier", True)   # підставлено, але не прийнято мовчки
    assert "підтвердіть" in ln.warning
    with pytest.raises(NeedsDecision):
        svc.confirm(b.id)
    svc.confirm(b.id, factors={ln.id: 6})                                 # у цього постачальника ящик інший
    assert _stock(session, milk) == 24 + 12
    assert {(r.supplier_id is not None, r.factor) for r in session.query(UnitFactor)} == {(True, 12.0), (True, 6.0)}


def test_pack_size_printed_on_the_invoice_is_suggested_not_trusted(session, settings):
    (milk,) = add_products(session, MILK, unit="шт")
    svc = _svc(session, settings, _pl(unit="уп", pack_qty=10))
    inv = _ingest(svc, _pl(unit="уп", pack_qty=10))
    ln = inv.lines[0]
    assert (ln.unit_factor, ln.factor_source, ln.factor_needed) == (10.0, "extracted", True)
    assert "взято з накладної" in ln.warning
    with pytest.raises(NeedsDecision):
        svc.confirm(inv.id)                                               # прочитане моделлю — теж підтверджується
    svc.confirm(inv.id, factors={ln.id: 10})
    assert _stock(session, milk) == 20


def test_weight_and_volume_are_converted_automatically(session, settings):
    (sugar,) = add_products(session, "Цукор білий 1кг", unit="кг")
    svc = _svc(session, settings, _pl(unit="г", qty=500, price=0.04, name="Цукор білий 1кг"))
    inv = _ingest(svc, _pl(unit="г", qty=500, price=0.04, name="Цукор білий 1кг"))
    ln = inv.lines[0]
    assert ln.unit_factor == pytest.approx(0.001) and not ln.factor_needed and ln.warning is None
    svc.confirm(inv.id)
    assert _stock(session, sugar) == pytest.approx(0.5)
    assert session.query(StockMovement).one().unit_price == pytest.approx(40.0)     # 0,04 ₴/г = 40 ₴/кг


def test_new_product_is_created_in_the_invoice_unit(session, settings):
    svc = _svc(session, settings, _pl(name="Щось нове"))
    inv = _ingest(svc, _pl(name="Щось нове"))
    assert not inv.lines[0].factor_needed                                 # товару ще немає — нема з чим конвертувати
    inv = svc.confirm(inv.id, create_missing=True)
    prod = session.get(type(inv.lines[0].product), inv.lines[0].product_id)
    assert prod.unit == "ящ" and _stock(session, prod) == 2


def test_skipped_line_needs_no_pack_size(session, settings):
    add_products(session, MILK, unit="шт")
    svc = _svc(session, settings, _pl())
    inv = _ingest(svc, _pl())
    inv = svc.confirm(inv.id, {inv.lines[0].id: "skip"})
    assert inv.status == "confirmed"


def test_invalid_pack_size_is_rejected(session, settings):
    add_products(session, MILK, unit="шт")
    svc = _svc(session, settings, _pl())
    inv = _ingest(svc, _pl())
    for bad in (0, -3, "abc", 10**9):
        with pytest.raises(ValueError):
            svc.confirm(inv.id, factors={inv.lines[0].id: bad})
    assert session.get(Invoice, inv.id).status == "needs_review"


# ------------------------------------------------------------------ звіти та зовнішній облік
def test_prices_are_comparable_across_boxes_and_pieces(session, settings):
    add_products(session, MILK, unit="шт")
    svc = _svc(session, settings, _pl())
    a = _ingest(svc, _pl())
    svc.confirm(a.id, factors={a.lines[0].id: 12})                         # 480 ₴/ящ = 40 ₴/шт
    b = _ingest(svc, _pl(unit="шт", qty=24, price=44.0, number="2", date="2026-11-25"), (5, 5, 5))
    svc.confirm(b.id)
    ch = price_changes(session)
    assert len(ch) == 1 and (ch[0]["previous_price"], ch[0]["current_price"], ch[0]["change_pct"]) == (40.0, 44.0, 10.0)
    row = next(r for r in stock_report(session, NativeBackend(session)) if r["name"] == MILK)
    assert row["stock"] == 48 and row["last_price"] == 44.0 and row["value"] == round(48 * 44.0, 2)


class _Capture(NativeBackend):
    catalog_is_external = True
    name = "capture"
    docs: list = []

    def create_receipt(self, doc):
        self.docs.append(doc)
        return super().create_receipt(doc)


def test_external_backend_receives_converted_quantity_and_price(session, settings):
    add_products(session, MILK, unit="шт")
    svc = _svc(session, settings, _pl(), backend=_Capture(session))
    inv = _ingest(svc, _pl())
    svc.confirm(inv.id, factors={inv.lines[0].id: 12})
    line = _Capture.docs[-1].lines[0]
    assert (line.qty, line.price, line.amount, line.unit) == (24.0, 40.0, 960.0, "шт")   # сума документа не змінилась


# ------------------------------------------------------------------ API
@pytest.fixture
def client(tmp_path):
    cfg = Settings(database_url="sqlite://", upload_dir=str(tmp_path / "up"), extractor="claude", use_llm_ranker=False, _env_file=None)
    ex = FakeExtractor(_pl())
    app = create_app(cfg, extractor=ex)
    with app.state.session_factory() as s:
        add_products(s, MILK, unit="шт")
    return TestClient(app), ex


def test_api_flow_with_pack_size(client):
    c, _ = client
    inv = c.post("/api/invoices", files={"file": ("n.jpg", tiny_jpeg(), "image/jpeg")}).json()
    ln = inv["lines"][0]
    assert ln["factor_needed"] and ln["product_unit"] == "шт" and ln["base_qty"] == 2.0

    r = c.post(f"/api/invoices/{inv['id']}/confirm", json={})
    assert r.status_code == 409 and r.json()["factor_line_ids"] == [ln["id"]] and r.json()["line_ids"] == []

    # інтерфейс запитує, як рахувати, якщо обрати цей товар
    d = c.get(f"/api/invoices/{inv['id']}/lines/{ln['id']}/factor", params={"product_id": ln["product_id"]}).json()
    assert d["needed"] and d["factor"] is None and d["product_unit"] == "шт" and d["unit"] == "ящ"
    assert c.get(f"/api/invoices/{inv['id']}/lines/999/factor", params={"product_id": 1}).status_code == 404

    r = c.post(f"/api/invoices/{inv['id']}/confirm", json={"factors": {str(ln["id"]): 12}})
    assert r.status_code == 200 and r.json()["lines"][0]["base_qty"] == 24.0
    assert {s["name"]: s["stock"] for s in c.get("/api/stock").json()}[MILK] == 24
    assert c.post(f"/api/invoices/{inv['id']}/confirm", json={"factors": {"1": 0}}).status_code == 200   # вже підтверджена — ідемпотентно
