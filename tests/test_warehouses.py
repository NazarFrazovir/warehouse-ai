"""Склади: окремі каталоги, залишки й накладні (автозапчастини, продукти, ...)."""

from __future__ import annotations

import pytest
from conftest import FakeExtractor, add_products, tiny_jpeg
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_codes_brand import REAL_INVOICE

from warehouse.api import create_app
from warehouse.backends import NativeBackend
from warehouse.config import Settings
from warehouse.db import ensure_default_warehouse
from warehouse.forecast import compute_reorder
from warehouse.matching import ProductMatcher
from warehouse.models import Invoice, Product, StockMovement, Warehouse
from warehouse.reports import metrics, stock_report, supplier_spend
from warehouse.seed import seed_demo
from warehouse.services import InvoiceService
from warehouse.services.warehouses import (
    create_warehouse, detect_warehouse, get_default, list_warehouses, update_warehouse,
)

MILK = "Молоко Галичина 2,5% 0,9л"
KEFIR = "Кефір Галичина 2,5% 0,9л"
SHOCK = "Амортизатор задній Sprinter"
FILTER = "Фільтр масляний VW 2.0 TDI"


def _inv(lines, supplier="Опт", edrpou="11111111", number="1", unit="шт"):
    return {"supplier_name": supplier, "supplier_edrpou": edrpou, "number": number, "date": "2026-11-20",
            "total": round(sum(q * p for _, q, p in lines), 2),
            "lines": [{"name": n, "unit": unit, "quantity": q, "price": p, "amount": round(q * p, 2)} for n, q, p in lines]}


def _svc(session, settings, payload=None):
    return InvoiceService(session, NativeBackend(session), FakeExtractor(payload or _inv([(MILK, 1, 10)])), settings)


def _ingest(svc, payload, warehouse_id=None, color=(255, 255, 255)):
    svc.extractor.payload = payload
    return svc.ingest(tiny_jpeg(color), warehouse_id=warehouse_id)


@pytest.fixture
def two(session):
    """Два склади з наповненими каталогами: продукти та запчастини."""
    foods = get_default(session)
    update_warehouse(session, foods.id, name="Продукти")
    parts = create_warehouse(session, "Автозапчастини")
    add_products(session, MILK, KEFIR, unit="шт", warehouse_id=foods.id)
    add_products(session, SHOCK, brand="Sachs", sku="101 497", unit="шт", warehouse_id=parts.id)
    add_products(session, FILTER, brand="Mann", sku="W 712/95", unit="шт", warehouse_id=parts.id)
    return foods, parts


# ------------------------------------------------------------------ основа
def test_default_warehouse_exists_and_new_rows_inherit_it(session, settings):
    default = get_default(session)
    (p,) = add_products(session, MILK)
    assert p.warehouse_id == default.id
    inv = _ingest(_svc(session, settings), _inv([(MILK, 1, 10)]))
    assert inv.warehouse_id == default.id and inv.warehouse_source == "default"       # склад один — питати нема про що


def test_rows_without_warehouse_are_migrated_to_default(session):
    (p,) = add_products(session, MILK)
    default = get_default(session)
    session.execute(text("UPDATE products SET warehouse_id = NULL"))                   # як у базі до появи складів
    session.commit()
    ensure_default_warehouse(session.get_bind())
    session.expire_all()
    assert session.get(Product, p.id).warehouse_id == default.id


def test_warehouse_crud_rules(session):
    default = get_default(session)
    parts = create_warehouse(session, "  Автозапчастини ")
    assert parts.name == "Автозапчастини"
    with pytest.raises(ValueError, match="уже існує"):
        create_warehouse(session, "автозапчастини")                                    # без урахування регістру
    with pytest.raises(ValueError):
        create_warehouse(session, "   ")
    update_warehouse(session, parts.id, name="Запчастини")
    with pytest.raises(ValueError, match="основний"):
        update_warehouse(session, default.id, is_default=False)                       # завжди є основний
    with pytest.raises(ValueError, match="не можна архівувати"):
        update_warehouse(session, default.id, active=False)
    update_warehouse(session, parts.id, is_default=True)                               # основним стає інший
    assert get_default(session).id == parts.id and not session.get(Warehouse, default.id).is_default
    update_warehouse(session, default.id, active=False)
    assert [w.name for w in list_warehouses(session)] == ["Запчастини"]                # архівний ховається
    assert len(list_warehouses(session, include_archived=True)) == 2
    with pytest.raises(LookupError):
        update_warehouse(session, 999, name="X")


# ------------------------------------------------------------------ ізоляція каталогів
def test_matching_is_limited_to_the_warehouse_catalog(session, two):
    foods, parts = two
    assert ProductMatcher(session, warehouse_id=foods.id).match(MILK).status == "auto"
    r = ProductMatcher(session, warehouse_id=parts.id).match(MILK)
    assert r.status == "unmatched" and r.product_id is None                            # молоко не існує серед запчастин
    assert ProductMatcher(session).match(MILK).status == "auto"                        # без складу — весь каталог (як раніше)


def test_invoice_lines_match_only_the_chosen_warehouse(session, settings, two):
    foods, parts = two
    svc = _svc(session, settings)
    in_foods = _ingest(svc, _inv([(MILK, 5, 40)]), foods.id)
    in_parts = _ingest(svc, _inv([(MILK, 5, 40)], number="2"), parts.id, (3, 3, 3))
    assert in_foods.lines[0].match_status == "auto" and in_foods.warehouse_source == "chosen"
    assert in_parts.lines[0].match_status == "unmatched" and in_parts.warehouse_id == parts.id


def test_unknown_or_archived_warehouse_is_rejected(session, settings, two):
    foods, parts = two
    svc = _svc(session, settings)
    with pytest.raises(LookupError):
        _ingest(svc, _inv([(MILK, 1, 1)]), 999)
    update_warehouse(session, parts.id, active=False)
    with pytest.raises(LookupError):
        _ingest(svc, _inv([(SHOCK, 1, 1)]), parts.id)


# ------------------------------------------------------------------ автовизначення
def test_warehouse_is_detected_from_the_invoice_content(session, settings, two):
    foods, parts = two
    svc = _svc(session, settings)
    a = _ingest(svc, _inv([(MILK, 5, 40), (KEFIR, 3, 38)]))
    assert (a.warehouse_id, a.warehouse_source) == (foods.id, "auto")
    b = _ingest(svc, _inv([("Амортизатор Sprinter зад.", 2, 900), ("Фільтр масл. VW 2.0 TDI", 4, 300)], number="2"), None, (7, 7, 7))
    assert (b.warehouse_id, b.warehouse_source) == (parts.id, "auto")
    assert all(ln.match_status != "unmatched" for ln in b.lines)                       # і зіставлено вже з потрібним каталогом


def test_inconclusive_detection_falls_back_to_default_with_a_warning(session, settings, two):
    foods, parts = two
    inv = _ingest(_svc(session, settings), _inv([("Зовсім невідомий товар QZ-77", 1, 5)]))
    assert (inv.warehouse_id, inv.warehouse_source) == (foods.id, "default")
    assert any("Склад не вдалося визначити" in w and "Продукти" in w for w in inv.warnings)
    assert inv.status == "needs_review"


def test_supplier_history_decides_when_the_catalog_is_still_empty(session, settings):
    foods = get_default(session)
    update_warehouse(session, foods.id, name="Продукти")
    add_products(session, MILK, unit="шт", warehouse_id=foods.id)
    parts = create_warehouse(session, "Автозапчастини")                                # каталог порожній
    svc = _svc(session, settings)
    first = _ingest(svc, _inv([("Щітки склоочисника Aero", 2, 20)], supplier="Автодеталі", edrpou="55555555"), parts.id)
    svc.confirm(first.id, create_missing=True)                                         # «навчили»: цей постачальник возить запчастини
    second = _ingest(svc, _inv([("Зовсім інша деталь ZZ-1", 1, 50)], supplier="Автодеталі", edrpou="55555555", number="9"), None, (4, 4, 4))
    assert (second.warehouse_id, second.warehouse_source) == (parts.id, "supplier")
    assert not any("Склад не вдалося визначити" in w for w in second.warnings)


def test_detection_needs_a_clear_winner(session, settings, two):
    foods, parts = two
    # один рядок із продуктів і один із запчастин — перемоги немає, довіряти не можна
    lines = [{"name": MILK}, {"name": SHOCK, "brand": "Sachs"}]
    wid, source = detect_warehouse(session, settings, lines, None)
    assert source == "default" and wid == foods.id


# ------------------------------------------------------------------ зміна складу
def test_changing_warehouse_rematches_the_lines(session, settings, two):
    foods, parts = two
    svc = _svc(session, settings)
    inv = _ingest(svc, _inv([(MILK, 5, 40)]), foods.id)
    assert inv.lines[0].match_status == "auto"
    inv = svc.change_warehouse(inv.id, parts.id)
    ln = inv.lines[0]
    assert (inv.warehouse_id, inv.warehouse_source) == (parts.id, "chosen")
    assert ln.match_status == "unmatched" and ln.product_id is None and inv.status == "needs_review"
    inv = svc.change_warehouse(inv.id, foods.id)                                        # і назад
    assert inv.lines[0].match_status == "auto" and inv.status == "ready"


def test_change_warehouse_keeps_arithmetic_warnings_and_drops_the_detection_warning(session, settings, two):
    foods, parts = two
    payload = _inv([("Невідомий товар QZ", 3, 100)])
    payload["lines"][0]["amount"] = 999                                                 # OCR помилився
    inv = _ingest(_svc(session, settings), payload)
    assert any("Склад не вдалося визначити" in w for w in inv.warnings)
    inv = _svc(session, settings).change_warehouse(inv.id, parts.id)
    assert "арифметика" in inv.lines[0].warning and not any("Склад не вдалося" in w for w in inv.warnings)


def test_warehouse_cannot_change_after_confirmation(session, settings, two):
    foods, parts = two
    svc = _svc(session, settings)
    inv = _ingest(svc, _inv([(MILK, 5, 40)]), foods.id)
    svc.confirm(inv.id)
    with pytest.raises(ValueError, match="до підтвердження"):
        svc.change_warehouse(inv.id, parts.id)
    with pytest.raises(LookupError):
        svc.change_warehouse(_ingest(svc, _inv([(MILK, 1, 1)], number="3"), foods.id, (8, 8, 8)).id, 999)


# ------------------------------------------------------------------ залишки не «переїжджають»
def test_a_product_from_another_warehouse_cannot_be_received_here(session, settings, two):
    foods, parts = two
    svc = _svc(session, settings)
    inv = _ingest(svc, _inv([("Щось", 5, 40)]), foods.id)
    shock = session.query(Product).filter_by(name=SHOCK).one()
    with pytest.raises(ValueError, match="зі складу «Автозапчастини» не можна оприбуткувати на склад «Продукти»"):
        svc.confirm(inv.id, {inv.lines[0].id: shock.id})
    assert session.get(Invoice, inv.id).status == "needs_review" and session.query(StockMovement).count() == 0


def test_new_products_are_created_in_the_invoice_warehouse(session, settings, two):
    foods, parts = two
    svc = _svc(session, settings)
    inv = _ingest(svc, _inv([("Свічка запалювання NGK", 4, 120)]), parts.id)
    svc.confirm(inv.id, create_missing=True)
    assert session.query(Product).filter_by(name="Свічка запалювання NGK").one().warehouse_id == parts.id


def test_stock_alerts_reports_are_per_warehouse(session, settings, two):
    foods, parts = two
    svc = _svc(session, settings)
    svc.confirm(_ingest(svc, _inv([(MILK, 24, 40)], number="1"), foods.id).id)
    svc.confirm(_ingest(svc, _inv([(SHOCK, 2, 900)], number="2", supplier="Автодеталі", edrpou="55555555"), parts.id, (2, 2, 2)).id)
    backend = NativeBackend(session)
    names = lambda rows: {r["name"] for r in rows if r["stock"]}                       # noqa: E731
    assert names(stock_report(session, backend, foods.id)) == {MILK}
    assert names(stock_report(session, backend, parts.id)) == {SHOCK}
    assert names(stock_report(session, backend)) == {MILK, SHOCK}                      # «усі склади»
    assert {r["warehouse"] for r in stock_report(session, backend) if r["stock"]} == {"Продукти", "Автозапчастини"}
    assert {s["supplier"] for s in supplier_spend(session, warehouse_id=parts.id)} == {"Автодеталі"}
    assert {s["supplier"] for s in supplier_spend(session, warehouse_id=foods.id)} == {"Опт"}
    assert metrics(session, settings, foods.id)["invoices_confirmed"] == 1
    assert metrics(session, settings)["invoices_confirmed"] == 2
    items = compute_reorder(session, backend, settings, warehouse_id=parts.id)
    assert all(i.warehouse == "Автозапчастини" for i in items)


# ------------------------------------------------------------------ демо-дані: ваш реальний сценарій
def test_demo_catalog_is_split_and_real_parts_invoice_goes_to_auto_parts(session, settings):
    seed_demo(session)
    names = {w.name: session.query(Product).filter_by(warehouse_id=w.id).count() for w in list_warehouses(session)}
    assert names == {"Продукти": 49, "Автозапчастини": 9, "Інструмент і господарські": 4}
    svc = _svc(session, settings, REAL_INVOICE)
    inv = svc.ingest(tiny_jpeg())                                                       # накладна з вашого фото: Bosch / Elring / Sachs
    assert inv.warehouse.name == "Автозапчастини" and inv.warehouse_source == "auto"
    assert [ln.match_status for ln in inv.lines] == ["auto"] * 3
    dairy = _ingest(svc, _inv([(MILK, 24, 38.5), ("Йогурт Яготин. пит. полун. 290г", 12, 22.8)], number="D1"), None, (6, 6, 6))
    assert dairy.warehouse.name == "Продукти" and dairy.warehouse_source == "auto"


# ------------------------------------------------------------------ API
@pytest.fixture
def api(tmp_path):
    cfg = Settings(database_url="sqlite://", upload_dir=str(tmp_path / "up"), extractor="claude", use_llm_ranker=False, _env_file=None)
    ex = FakeExtractor(_inv([(SHOCK, 2, 900)]))
    app = create_app(cfg, extractor=ex)
    return TestClient(app), ex, app


def test_api_warehouse_crud_and_stats(api):
    c, _, _ = api
    first = c.get("/api/warehouses").json()
    assert len(first) == 1 and first[0]["is_default"] and first[0]["products"] == 0
    r = c.post("/api/warehouses", json={"name": "Автозапчастини"})
    assert r.status_code == 201 and r.json()["name"] == "Автозапчастини" and not r.json()["is_default"]
    assert c.post("/api/warehouses", json={"name": "автозапчастини"}).status_code == 400
    assert c.post("/api/warehouses", json={"name": ""}).status_code == 422
    wid = r.json()["id"]
    assert c.patch(f"/api/warehouses/{wid}", json={"name": "Запчастини"}).json()["name"] == "Запчастини"
    assert c.patch(f"/api/warehouses/{first[0]['id']}", json={"active": False}).status_code == 400            # основний
    assert c.patch("/api/warehouses/999", json={"name": "X"}).status_code == 404
    assert c.patch(f"/api/warehouses/{wid}", json={"active": False}).status_code == 200
    assert [w["name"] for w in c.get("/api/warehouses").json()] == ["Основний склад"]
    assert len(c.get("/api/warehouses", params={"archived": True}).json()) == 2


def test_api_invoice_flow_with_warehouses(api):
    c, ex, app = api
    parts = c.post("/api/warehouses", json={"name": "Автозапчастини"}).json()["id"]
    default = next(w["id"] for w in c.get("/api/warehouses").json() if w["is_default"])
    p = c.post("/api/products", json={"name": SHOCK, "brand": "Sachs", "sku": "101497", "warehouse_id": parts}).json()
    assert p["warehouse_id"] == parts
    assert c.post("/api/products", json={"name": "X", "warehouse_id": 999}).status_code == 404

    # завантаження в обраний склад і автовизначення
    inv = c.post("/api/invoices", params={"warehouse_id": parts}, files={"file": ("a.jpg", tiny_jpeg(), "image/jpeg")}).json()
    assert inv["warehouse_id"] == parts and inv["warehouse_name"] == "Автозапчастини" and inv["warehouse_source"] == "chosen"
    assert c.post("/api/invoices", params={"warehouse_id": 999}, files={"file": ("a.jpg", tiny_jpeg(), "image/jpeg")}).status_code == 404

    ex.payload = _inv([(MILK, 5, 40)], number="2")
    other = c.post("/api/invoices", files={"file": ("b.jpg", tiny_jpeg((9, 9, 9)), "image/jpeg")}).json()
    assert other["warehouse_id"] == default                                                  # молока серед запчастин немає
    # зміна складу в перевірці
    moved = c.patch(f"/api/invoices/{other['id']}", json={"warehouse_id": parts}).json()
    assert moved["warehouse_id"] == parts and moved["lines"][0]["match_status"] == "unmatched"
    assert c.patch(f"/api/invoices/{other['id']}", json={}).status_code == 400
    assert c.patch(f"/api/invoices/{other['id']}", json={"warehouse_id": 999}).status_code == 404

    # фільтри
    assert {i["id"] for i in c.get("/api/invoices", params={"warehouse_id": parts}).json()} == {inv["id"], other["id"]}
    assert c.get("/api/invoices", params={"warehouse_id": default}).json() == []
    assert [x["name"] for x in c.get("/api/products", params={"warehouse_id": parts, "q": "амортизатор"}).json()] == [SHOCK]
    assert c.get("/api/products", params={"warehouse_id": default, "q": "амортизатор"}).json() == []

    # підтвердження і розріз залишків
    assert c.post(f"/api/invoices/{inv['id']}/confirm", json={}).status_code == 200
    assert {s["name"]: s["stock"] for s in c.get("/api/stock", params={"warehouse_id": parts}).json()}[SHOCK] == 2
    assert c.get("/api/stock", params={"warehouse_id": default}).json() == []
    assert c.get("/api/reports/spend", params={"warehouse_id": default}).json() == []
    assert c.get("/api/reports/metrics", params={"warehouse_id": parts}).json()["invoices_confirmed"] == 1
    stats = {w["id"]: w for w in c.get("/api/warehouses").json()}
    assert stats[parts]["products"] == 1 and stats[parts]["invoices_total"] == 2 and stats[parts]["invoices_pending"] == 1


def test_api_rejects_wrong_warehouse_product(api):
    c, ex, _ = api
    parts = c.post("/api/warehouses", json={"name": "Автозапчастини"}).json()["id"]
    p = c.post("/api/products", json={"name": SHOCK, "warehouse_id": parts}).json()
    ex.payload = _inv([("Щось", 1, 1)])
    inv = c.post("/api/invoices", files={"file": ("a.jpg", tiny_jpeg(), "image/jpeg")}).json()            # піде на основний склад
    r = c.post(f"/api/invoices/{inv['id']}/confirm", json={"decisions": {str(inv["lines"][0]["id"]): p["id"]}})
    assert r.status_code == 400 and "не можна оприбуткувати" in r.json()["detail"]


def test_supplier_is_found_by_name_regardless_of_cyrillic_case(session, settings):
    """Раніше lower() у SQLite не розрізняв регістр кирилиці — той самий постачальник дублювався (особливо без ЄДРПОУ)."""
    add_products(session, MILK)
    svc = _svc(session, settings)
    first = _ingest(svc, {**_inv([(MILK, 1, 10)], supplier="ФОП Коваленко І.П.", edrpou=None)})
    svc.confirm(first.id)
    second = _ingest(svc, {**_inv([(MILK, 1, 10)], supplier="фоп коваленко і.п.", edrpou=None, number="2")}, None, (4, 4, 4))
    assert second.supplier_id is not None and second.supplier_id == first.supplier_id
