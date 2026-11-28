from __future__ import annotations

import pytest
from conftest import FakeExtractor, add_products, tiny_jpeg
from fastapi.testclient import TestClient

from warehouse.api import create_app
from warehouse.config import Settings


@pytest.fixture
def make_client(tmp_path, invoice_payload):
    def _make(**overrides):
        cfg = Settings(database_url="sqlite://", upload_dir=str(tmp_path / "up"), extractor="mock",
                       use_llm_ranker=False, _env_file=None, **overrides)
        app = create_app(cfg, extractor=FakeExtractor(invoice_payload))
        return TestClient(app), app
    return _make


@pytest.fixture
def client(make_client):
    return make_client()[0]


def _upload(client, color=(255, 255, 255)):
    return client.post("/api/invoices", files={"file": ("inv.jpg", tiny_jpeg(color), "image/jpeg")})


def _seed(app, *names):
    with app.state.session_factory() as s:
        add_products(s, *names)


def test_health_and_panel(client):
    assert client.get("/health").json()["status"] == "ok"
    html = client.get("/").text
    assert "capture=\"environment\"" in html  # камера
    assert "accept=\"image/*,application/pdf\" multiple" in html  # галерея


def test_upload_review_confirm_flow(make_client):
    client, app = make_client()
    _seed(app, "Молоко Галичина 2,5% 0,9л")

    r = _upload(client)
    assert r.status_code == 201
    inv = r.json()
    assert inv["status"] == "needs_review" and inv["lines"][0]["match_status"] == "auto"
    assert inv["lines"][0]["product_name"] == "Молоко Галичина 2,5% 0,9л"

    # без рішення по невідомому рядку — 409 з переліком рядків
    r = client.post(f"/api/invoices/{inv['id']}/confirm", json={})
    assert r.status_code == 409 and r.json()["line_ids"] == [inv["lines"][1]["id"]]

    r = client.post(f"/api/invoices/{inv['id']}/confirm", json={"decisions": {str(inv["lines"][1]["id"]): "new"}})
    assert r.status_code == 200 and r.json()["status"] == "confirmed"

    stock = {row["name"]: row["stock"] for row in client.get("/api/stock").json()}
    assert stock["Молоко Галичина 2,5% 0,9л"] == 24

    assert client.get(f"/api/invoices/{inv['id']}/image").status_code == 200
    assert client.get("/api/invoices?status=confirmed").json()[0]["id"] == inv["id"]


def test_rejects_non_image(client):
    r = client.post("/api/invoices", files={"file": ("x.txt", b"hello", "text/plain")})
    assert r.status_code == 400


def test_not_found(client):
    assert client.get("/api/invoices/999").status_code == 404
    assert client.post("/api/invoices/999/confirm", json={}).status_code == 404


def test_product_search_and_create(client):
    client.post("/api/products", json={"name": "Йогурт Яготинський 290г", "unit": "шт"})
    client.post("/api/products", json={"name": "Кефір Галичина 1л"})
    found = client.get("/api/products", params={"q": "йог яготин"}).json()
    assert [p["name"] for p in found] == ["Йогурт Яготинський 290г"]


def test_product_search_by_article_and_brand(client):
    client.post("/api/products", json={"name": "Амортизатор задній", "brand": "Sachs", "sku": "101 497"})
    client.post("/api/products", json={"name": "Фільтр масляний", "brand": "Mann", "sku": "W 712/95"})
    assert [p["brand"] for p in client.get("/api/products", params={"q": "101497"}).json()] == ["Sachs"]
    assert [p["name"] for p in client.get("/api/products", params={"q": "W 712/95"}).json()] == ["Фільтр масляний"]
    assert [p["name"] for p in client.get("/api/products", params={"q": "mann фільтр"}).json()] == ["Фільтр масляний"]


def test_movements_feed_alerts(make_client):
    client, app = make_client()
    p = client.post("/api/products", json={"name": "Хліб", "min_stock": 5}).json()
    client.post("/api/movements", json={"product_id": p["id"], "qty": 20, "kind": "adjustment_plus"})
    client.post("/api/movements", json={"product_id": p["id"], "qty": 18, "kind": "sale"})
    alerts = client.get("/api/alerts").json()
    assert alerts[0]["name"] == "Хліб" and alerts[0]["status"] == "reorder" and alerts[0]["recommended_qty"] > 0


def test_invalid_movement_kind(client):
    p = client.post("/api/products", json={"name": "Хліб"}).json()
    assert client.post("/api/movements", json={"product_id": p["id"], "qty": 1, "kind": "teleport"}).status_code == 422
    assert client.post("/api/movements", json={"product_id": p["id"], "qty": -1, "kind": "sale"}).status_code == 422


def test_reports_endpoints(make_client):
    client, app = make_client()
    _seed(app, "Молоко Галичина 2,5% 0,9л")
    inv = _upload(client).json()
    client.post(f"/api/invoices/{inv['id']}/confirm", json={"create_missing": True})
    assert client.get("/api/reports/spend").json()[0]["amount"] == 1200.0
    m = client.get("/api/reports/metrics").json()
    assert m["invoices_confirmed"] == 1 and m["lines_confirmed"] == 2
    assert client.get("/api/reports/price-changes").json() == []
    assert client.get("/api/reports/dead-stock").status_code == 200


def test_api_key_protection(make_client):
    client, _ = make_client(api_key="s3cret")
    assert client.get("/health").status_code == 200       # health і панель відкриті
    assert client.get("/").status_code == 200
    assert client.get("/api/invoices").status_code == 401
    assert client.get("/api/invoices", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/invoices", params={"key": "s3cret"}).status_code == 401   # ключ у URL не приймаємо
    assert client.get("/api/invoices", headers={"X-API-Key": "s3cret"}).status_code == 200


def test_1c_mode_is_read_only_for_catalog_and_movements(make_client, tmp_path):
    client, _ = make_client(backend="onec_file", onec_exchange_dir=str(tmp_path / "ex"))  # каталог/рух ведуться в 1С
    assert client.post("/api/products", json={"name": "X"}).status_code == 400
    assert client.post("/api/movements", json={"product_id": 1, "qty": 1, "kind": "sale"}).status_code == 400
    # без файлів від 1С — зрозуміла помилка, а не 500
    r = client.get("/api/stock")
    assert r.status_code == 502 and "stock.csv" in r.json()["detail"]
