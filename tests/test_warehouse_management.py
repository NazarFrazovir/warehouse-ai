"""Керування складами: колір, іконка, редагування каталогу (мінімальний залишок, строк поставки, перенесення товару)."""

from __future__ import annotations

import pytest
from conftest import add_products
from fastapi.testclient import TestClient

from warehouse.api import create_app
from warehouse.config import Settings
from warehouse.services.warehouses import COLORS, create_warehouse, get_default, update_warehouse


def test_new_warehouses_get_distinct_colors_and_a_default_icon(session):
    created = [create_warehouse(session, f"Склад {i}") for i in range(5)]
    colors = [w.color for w in created]
    assert len(set(colors)) == 5 and set(colors) <= set(COLORS) and "gray" not in colors       # сірий — лише за вибором
    assert all(w.icon == "📦" for w in created)


def test_color_and_icon_can_be_chosen_and_validated(session):
    w = create_warehouse(session, "Автозапчастини", color="orange", icon="🔧")
    assert (w.color, w.icon) == ("orange", "🔧")
    update_warehouse(session, w.id, color="violet", icon="🚗")
    assert (w.color, w.icon) == ("violet", "🚗")
    update_warehouse(session, w.id, icon="  ")                                               # порожня іконка → типова
    assert w.icon == "📦"
    with pytest.raises(ValueError, match="Невідомий колір"):
        create_warehouse(session, "X", color="red")                                           # червоний зарезервовано під статуси
    with pytest.raises(ValueError, match="Невідомий колір"):
        update_warehouse(session, w.id, color="#ff0000")


@pytest.fixture
def client(tmp_path):
    cfg = Settings(database_url="sqlite://", upload_dir=str(tmp_path / "up"), extractor="claude", use_llm_ranker=False, _env_file=None)
    app = create_app(cfg)
    return TestClient(app), app


def test_api_warehouse_color_icon(client):
    c, _ = client
    w = c.post("/api/warehouses", json={"name": "Інструмент", "color": "aqua", "icon": "🧰"}).json()
    assert (w["color"], w["icon"]) == ("aqua", "🧰")
    w = c.patch(f"/api/warehouses/{w['id']}", json={"color": "magenta"}).json()
    assert w["color"] == "magenta" and w["icon"] == "🧰"                                      # інше не зачеплено
    assert c.patch(f"/api/warehouses/{w['id']}", json={"color": "red"}).status_code == 400
    assert c.post("/api/warehouses", json={"name": "Довга іконка", "icon": "123456789"}).status_code == 422
    listed = {x["name"]: x for x in c.get("/api/warehouses").json()}
    assert listed["Інструмент"]["icon"] == "🧰" and listed["Основний склад"]["color"] is None      # старі склади без кольору — клієнт підбере сам


def test_api_edit_product_settings_and_move_between_warehouses(client):
    c, app = client
    parts = c.post("/api/warehouses", json={"name": "Автозапчастини"}).json()["id"]
    p = c.post("/api/products", json={"name": "Амортизатор", "unit": "шт"}).json()
    # мінімальний залишок і строк поставки
    r = c.patch(f"/api/products/{p['id']}", json={"min_stock": 5, "lead_time_days": 7}).json()
    assert (r["min_stock"], r["lead_time_days"]) == (5, 7) and r["name"] == "Амортизатор"
    assert c.patch(f"/api/products/{p['id']}", json={"lead_time_days": None}).json()["lead_time_days"] is None     # «за замовчуванням»
    assert c.patch(f"/api/products/{p['id']}", json={"min_stock": -1}).status_code == 422
    assert c.patch(f"/api/products/{p['id']}", json={"lead_time_days": 9999}).status_code == 422
    # перенесення на інший склад
    moved = c.patch(f"/api/products/{p['id']}", json={"warehouse_id": parts}).json()
    assert moved["warehouse_id"] == parts
    assert [x["name"] for x in c.get("/api/products", params={"warehouse_id": parts}).json()] == ["Амортизатор"]
    assert c.get("/api/products", params={"warehouse_id": get_default_id(app)}).json() == []
    assert c.patch(f"/api/products/{p['id']}", json={"warehouse_id": 999}).status_code == 404
    # назва/артикул/бренд, пошук оновлюється
    r = c.patch(f"/api/products/{p['id']}", json={"name": "  Амортизатор задній  ", "sku": "101 497", "brand": "Sachs"}).json()
    assert (r["name"], r["sku"], r["brand"]) == ("Амортизатор задній", "101 497", "Sachs")
    assert [x["brand"] for x in c.get("/api/products", params={"q": "101497"}).json()] == ["Sachs"]
    assert c.patch(f"/api/products/{p['id']}", json={"name": "   "}).status_code == 400
    assert c.patch("/api/products/999", json={"min_stock": 1}).status_code == 404


def get_default_id(app):
    with app.state.session_factory() as s:
        return get_default(s).id


def test_stock_moves_with_the_product(client):
    c, app = client
    parts = c.post("/api/warehouses", json={"name": "Автозапчастини"}).json()["id"]
    p = c.post("/api/products", json={"name": "Фільтр"}).json()
    c.post("/api/movements", json={"product_id": p["id"], "qty": 10, "kind": "adjustment_plus"})
    c.patch(f"/api/products/{p['id']}", json={"warehouse_id": parts})
    assert {r["name"]: r["stock"] for r in c.get("/api/stock", params={"warehouse_id": parts}).json()}["Фільтр"] == 10
    assert c.get("/api/stock", params={"warehouse_id": get_default_id(app)}).json() == []


def test_products_list_supports_paging(client):
    c, app = client
    with app.state.session_factory() as s:
        add_products(s, *[f"Товар {i:03d}" for i in range(7)])
    first = [p["name"] for p in c.get("/api/products", params={"limit": 3}).json()]
    nxt = [p["name"] for p in c.get("/api/products", params={"limit": 3, "offset": 3}).json()]
    assert first == ["Товар 000", "Товар 001", "Товар 002"] and nxt == ["Товар 003", "Товар 004", "Товар 005"]


def test_external_catalog_only_allows_local_settings(tmp_path):
    cfg = Settings(database_url="sqlite://", upload_dir=str(tmp_path / "up"), extractor="claude", backend="onec_file",
                   onec_exchange_dir=str(tmp_path / "ex"), use_llm_ranker=False, _env_file=None)
    app = create_app(cfg)
    with app.state.session_factory() as s:
        (p,) = add_products(s, "Товар з 1С")
        pid = p.id
    c = TestClient(app)
    assert c.patch(f"/api/products/{pid}", json={"min_stock": 3, "lead_time_days": 5}).status_code == 200      # локальні налаштування
    r = c.patch(f"/api/products/{pid}", json={"name": "Інша назва"})
    assert r.status_code == 400 and "1С" in r.json()["detail"]                                                   # каталог — у 1С
