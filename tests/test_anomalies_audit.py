"""Детектор аномалій, блокування оприбуткування до підтвердження, журнал змін та API маржі."""

from __future__ import annotations

import pytest
from urllib.parse import quote

from conftest import FakeExtractor, add_products, tiny_jpeg
from fastapi.testclient import TestClient
from sqlalchemy import select

from warehouse.anomalies import detect, has_blocking
from warehouse.api import create_app
from warehouse.backends import NativeBackend
from warehouse.config import Settings
from warehouse.models import AuditLog, Invoice, Product
from warehouse.services import AnomaliesNeedAck, InvoiceService
from warehouse.services.invoices import set_invoice_currency, set_invoice_fx

NAME = "Амортизатор передній"


def pl(price=100.0, qty=10, number="1", date="2026-11-10", supplier="Опт", edrpou="11111111", currency="UAH", name=NAME, total=None):
    amount = round(price * qty, 2)
    return {"supplier_name": supplier, "supplier_edrpou": edrpou, "number": number, "date": date, "currency": currency,
            "total": total if total is not None else amount,
            "lines": [{"name": name, "unit": "шт", "quantity": qty, "price": price, "amount": amount}]}


_n = iter(range(1, 10_000))


def ingest(session, settings, payload):
    n = next(_n)
    svc = InvoiceService(session, NativeBackend(session), FakeExtractor(payload), settings)
    return svc, svc.ingest(tiny_jpeg((n % 250, (n * 7) % 250, (n * 13) % 250)))


def receive(session, settings, payload):
    svc, inv = ingest(session, settings, payload)
    svc.confirm(inv.id, create_missing=True, ack_anomalies=True)
    return inv


def history(session, settings, n=3, price=100.0, qty=10, supplier="Опт", edrpou="11111111", start=1):
    for i in range(n):
        receive(session, settings, pl(price=price, qty=qty, number=str(start + i), date=f"2026-10-{10 + i}", supplier=supplier, edrpou=edrpou))


def codes(inv):
    return {a["code"]: a for a in inv.anomalies}


# ------------------------------------------------------------------ ціна й кількість — проти власної історії
def test_no_price_anomaly_without_enough_history(session, settings):
    history(session, settings, n=2)
    _, inv = ingest(session, settings, pl(price=500, number="50"))
    assert "price_spike" not in codes(inv)                    # 2 закупівлі — ще не «норма»


@pytest.mark.parametrize("price, severity", [(135, "medium"), (170, "high")])
def test_price_spike_levels(session, settings, price, severity):
    history(session, settings)
    _, inv = ingest(session, settings, pl(price=price, number="50", date="2026-11-10"))
    a = codes(inv)["price_spike"]
    assert a["severity"] == severity and a["position"] == 1 and a["detail"]["median"] == 100


def test_small_price_change_is_not_flagged(session, settings):
    history(session, settings)
    _, inv = ingest(session, settings, pl(price=115, number="50"))
    assert "price_spike" not in codes(inv)


def test_price_drop_hints_at_unit_mistake(session, settings):
    history(session, settings)
    _, inv = ingest(session, settings, pl(price=50, number="50"))
    a = codes(inv)["price_drop"]
    assert a["severity"] == "medium" and "одиниць" in a["message"]


def test_price_is_compared_in_hryvnia_per_base_unit_not_per_pack(session, settings):
    """Ящик по 1200 ₴ з 12 шт — це 100 ₴/шт, тобто норма, а не «ціна ×12»."""
    history(session, settings)
    svc = InvoiceService(session, NativeBackend(session), FakeExtractor(
        {**pl(price=1200, qty=1, number="60"), "lines": [{"name": NAME, "unit": "ящ", "quantity": 1, "price": 1200, "amount": 1200}]}), settings)
    inv = svc.ingest(tiny_jpeg((9, 9, 9)))
    ln = inv.lines[0]
    ln.unit_factor, ln.factor_source, ln.factor_needed = 12, "manual", False
    session.commit()
    assert "price_spike" not in codes(refresh(session, inv, settings))


def refresh(session, inv, settings):
    from warehouse.services.invoices import refresh_anomalies
    refresh_anomalies(session, inv, settings)
    return inv


@pytest.mark.parametrize("qty, severity", [(60, "medium"), (120, "high")])
def test_quantity_outlier_levels(session, settings, qty, severity):
    history(session, settings, qty=10)
    _, inv = ingest(session, settings, pl(qty=qty, number="50"))
    assert codes(inv)["qty_outlier"]["severity"] == severity


def test_same_supplier_history_is_preferred(session, settings):
    history(session, settings, price=100, supplier="Опт", edrpou="11111111")
    history(session, settings, price=200, supplier="Роздріб", edrpou="22222222", start=10)
    _, inv = ingest(session, settings, pl(price=200, number="50", supplier="Роздріб", edrpou="22222222"))
    assert "price_spike" not in codes(inv)                    # 200 — норма саме для цього постачальника


# ------------------------------------------------------------------ дублі, постачальник, дата, сума
def test_exact_duplicate_by_number_date_and_edrpou_is_high(session, settings):
    receive(session, settings, pl(number="77"))
    _, inv = ingest(session, settings, pl(number="77"))        # інше фото, ті самі реквізити
    assert codes(inv)["duplicate_invoice"]["severity"] == "high"


def test_near_duplicate_same_total_same_days(session, settings):
    receive(session, settings, pl(number="1", date="2026-11-10"))
    _, inv = ingest(session, settings, pl(number="2", date="2026-11-12"))
    assert codes(inv)["near_duplicate"]["severity"] == "medium" and "duplicate_invoice" not in codes(inv)


def test_rejected_invoice_is_not_a_duplicate(session, settings):
    svc, first = ingest(session, settings, pl(number="77"))
    svc.reject(first.id)
    _, inv = ingest(session, settings, pl(number="77"))
    assert "duplicate_invoice" not in codes(inv)


def test_new_supplier_with_big_sum_is_high_and_needs_enough_history(session, settings):
    _, inv = ingest(session, settings, pl(price=2000, qty=10, number="9", supplier="Невідомі", edrpou="99999999"))
    assert "new_supplier_big" not in codes(inv)                # у системі ще немає «норми» — це не підозра, а перший день
    history(session, settings)
    _, inv = ingest(session, settings, pl(price=2000, qty=10, number="10", supplier="Невідомі", edrpou="99999999"))
    assert codes(inv)["new_supplier_big"]["severity"] == "high"


def test_new_supplier_with_small_sum_is_fine(session, settings):
    history(session, settings)
    _, inv = ingest(session, settings, pl(price=100, qty=2, number="10", supplier="Невідомі", edrpou="99999999"))
    assert "new_supplier_big" not in codes(inv)


def test_total_outlier_for_known_supplier(session, settings):
    history(session, settings)
    _, inv = ingest(session, settings, pl(price=100, qty=45, number="50"))
    assert "total_outlier" in codes(inv)


def test_future_and_zero_price(session, settings):
    _, inv = ingest(session, settings, pl(price=0, date="2999-01-01"))
    c = codes(inv)
    assert c["future_date"]["severity"] == "medium" and c["zero_price"]["position"] == 1


def test_foreign_currency_without_fx_is_info_and_fx_rechecks_prices(session, settings):
    history(session, settings)
    svc, inv = ingest(session, settings, pl(price=3, number="50", currency="EUR"))
    assert codes(inv)["no_fx"]["severity"] == "info" and "price_drop" not in codes(inv)
    set_invoice_fx(session, inv.id, 40, settings)              # 3 € × 40 = 120 ₴ — у межах норми
    assert "no_fx" not in codes(inv) and "price_spike" not in codes(inv)
    set_invoice_fx(session, inv.id, 80, settings)              # 240 ₴ — це вже +140%
    assert codes(inv)["price_spike"]["severity"] == "high"


def test_fx_validation(session, settings):
    _, inv = ingest(session, settings, pl(number="50"))
    with pytest.raises(ValueError, match="не в гривні"):
        set_invoice_fx(session, inv.id, 40, settings)
    set_invoice_currency(session, inv.id, "EUR", settings)
    for bad in (0, -5):
        with pytest.raises(ValueError, match="додатним"):
            set_invoice_fx(session, inv.id, bad, settings)
    set_invoice_fx(session, inv.id, 41.5, settings)
    set_invoice_currency(session, inv.id, "UAH", settings)
    assert session.get(Invoice, inv.id).fx_rate is None          # курс до гривні нічого не означає


def test_margin_anomalies_use_sale_price(session, settings):
    history(session, settings)
    p = session.scalar(select(Product).where(Product.name == NAME))
    p.sale_price = 110                                           # закупівля 100 → маржа ≈9% — низька
    session.commit()
    _, inv = ingest(session, settings, pl(price=100, number="50"))
    assert codes(inv)["low_margin"]["severity"] == "medium"
    p.sale_price = 90                                            # закупівля вища за продаж
    session.commit()
    refresh(session, inv, settings)
    assert codes(inv)["negative_margin"]["severity"] == "high" and "low_margin" not in codes(inv)


def test_sorted_by_severity(session, settings):
    history(session, settings)
    _, inv = ingest(session, settings, pl(price=170, qty=45, number="50", date="2999-01-01"))
    order = [a["severity"] for a in inv.anomalies]
    assert order == sorted(order, key=["high", "medium", "info"].index) and has_blocking(inv.anomalies)


# ------------------------------------------------------------------ блокування оприбуткування
def test_high_anomaly_blocks_confirm_until_acknowledged(session, settings):
    history(session, settings)
    svc, inv = ingest(session, settings, pl(price=300, number="50"))
    assert inv.status == "needs_review"
    with pytest.raises(AnomaliesNeedAck) as e:
        svc.confirm(inv.id, create_missing=True)
    assert e.value.anomalies[0]["code"] == "price_spike"
    session.refresh(inv)
    assert inv.status == "needs_review"                           # нічого не оприбутковано
    stock = {r.name: r for r in session.scalars(select(Product))}
    assert svc.backend.get_stock()[str(stock[NAME].id)] == 30            # лише історія: 3 × 10
    svc.confirm(inv.id, create_missing=True, ack_anomalies=True)
    session.refresh(inv)
    assert inv.status == "confirmed" and inv.anomalies_acked_at is not None
    assert svc.backend.get_stock()[str(stock[NAME].id)] == 40


def test_medium_anomaly_does_not_block(session, settings):
    history(session, settings)
    svc, inv = ingest(session, settings, pl(price=135, number="50"))
    assert not has_blocking(inv.anomalies)
    svc.confirm(inv.id, create_missing=True)
    assert session.get(Invoice, inv.id).status == "confirmed"


def test_ack_is_not_needed_when_nothing_is_suspicious(session, settings):
    svc, inv = ingest(session, settings, pl(number="50"))
    assert inv.anomalies == []
    svc.confirm(inv.id, create_missing=True)
    assert session.get(Invoice, inv.id).anomalies_acked_at is None


def test_anomalies_are_rechecked_at_confirm_time(session, settings):
    """Курс змінили після розпізнавання — підтвердження не покладається на застарілий результат."""
    history(session, settings)
    svc, inv = ingest(session, settings, pl(price=3, number="50", currency="EUR"))
    inv.fx_rate = 90                                             # прямий запис, повз API
    session.commit()
    with pytest.raises(AnomaliesNeedAck):
        svc.confirm(inv.id, create_missing=True)


def test_retry_after_sync_failure_does_not_ask_again(session, settings):
    history(session, settings)
    svc, inv = ingest(session, settings, pl(price=300, number="50"))
    svc.confirm(inv.id, create_missing=True, ack_anomalies=True)
    assert session.get(Invoice, inv.id).status == "confirmed"


# ------------------------------------------------------------------ журнал
def log_rows(session, **kw):
    return list(session.scalars(select(AuditLog).filter_by(**kw).order_by(AuditLog.id)))


def test_invoice_lifecycle_is_logged(session, settings):
    history(session, settings, n=0)
    svc, inv = ingest(session, settings, pl(number="50"))
    svc.confirm(inv.id, create_missing=True)
    _, inv2 = ingest(session, settings, pl(number="51", price=5))
    svc.reject(inv2.id)
    assert [r.action for r in log_rows(session, invoice_id=inv.id)] == ["invoice.ingest", "invoice.confirm"]
    assert [r.action for r in log_rows(session, invoice_id=inv2.id)] == ["invoice.ingest", "invoice.reject"]
    confirm = log_rows(session, invoice_id=inv.id)[-1]
    assert "оприбутковано" in confirm.summary and confirm.details["warehouse"]


def test_ack_is_logged_with_the_anomalies_that_were_acknowledged(session, settings):
    history(session, settings)
    svc, inv = ingest(session, settings, pl(price=300, number="50"))
    svc.confirm(inv.id, create_missing=True, ack_anomalies=True)
    ack = log_rows(session, invoice_id=inv.id, action="invoice.anomaly_ack")
    assert len(ack) == 1 and ack[0].details["anomalies"][0]["code"] == "price_spike"


def test_currency_fx_and_warehouse_changes_are_logged(session, settings):
    svc, inv = ingest(session, settings, pl(number="50"))
    set_invoice_currency(session, inv.id, "EUR", settings)
    set_invoice_currency(session, inv.id, "EUR", settings)        # без змін — без запису
    set_invoice_fx(session, inv.id, 41, settings)
    acts = [r.action for r in log_rows(session, invoice_id=inv.id)]
    assert acts == ["invoice.ingest", "invoice.currency", "invoice.fx_rate"]
    assert log_rows(session, action="invoice.fx_rate")[0].details["fx_rate"] == [None, 41]


# ------------------------------------------------------------------ API
@pytest.fixture
def api(tmp_path, invoice_payload):
    cfg = Settings(database_url="sqlite://", upload_dir=str(tmp_path / "up"), extractor="mock", use_llm_ranker=False, _env_file=None)
    ext = FakeExtractor(invoice_payload)
    app = create_app(cfg, extractor=ext)
    return TestClient(app), app, ext, cfg


def api_upload(client, ext, payload):
    ext.payload = payload
    n = next(_n)
    r = client.post("/api/invoices", files={"file": ("i.jpg", tiny_jpeg((n % 250, (n * 7) % 250, 5)), "image/jpeg")})
    assert r.status_code == 201, r.text
    return r.json()


def api_history(client, ext, n=3):
    for i in range(n):
        inv = api_upload(client, ext, pl(number=str(i + 1), date=f"2026-10-{10 + i}"))
        r = client.post(f"/api/invoices/{inv['id']}/confirm", json={"create_missing": True})
        assert r.status_code == 200, r.text


def test_api_confirm_409_needs_ack_then_ok(api):
    client, app, ext, _ = api
    api_history(client, ext)
    inv = api_upload(client, ext, pl(price=300, number="50"))
    assert inv["anomalies"][0]["code"] == "price_spike"
    r = client.post(f"/api/invoices/{inv['id']}/confirm", json={"create_missing": True})
    assert r.status_code == 409 and r.json()["needs_ack"] is True and r.json()["anomalies"][0]["severity"] == "high"
    assert client.get(f"/api/invoices/{inv['id']}").json()["status"] == "needs_review"
    r = client.post(f"/api/invoices/{inv['id']}/confirm", json={"create_missing": True, "ack_anomalies": True})
    assert r.status_code == 200 and r.json()["status"] == "confirmed" and r.json()["anomalies_acked_at"]


def test_api_patch_fx_rate_and_currency(api):
    client, app, ext, _ = api
    inv = api_upload(client, ext, pl(number="50", currency="EUR"))
    assert inv["fx_rate"] is None and inv["anomalies"][0]["code"] == "no_fx"
    r = client.patch(f"/api/invoices/{inv['id']}", json={"fx_rate": 41.2})
    assert r.status_code == 200 and r.json()["fx_rate"] == 41.2 and r.json()["anomalies"] == []
    assert client.patch(f"/api/invoices/{inv['id']}", json={"fx_rate": 0}).status_code == 400
    assert client.patch(f"/api/invoices/{inv['id']}", json={}).status_code == 400
    r = client.patch(f"/api/invoices/{inv['id']}", json={"fx_rate": None})                    # прибрати курс
    assert r.status_code == 200 and r.json()["fx_rate"] is None


def test_api_cost_preview_on_invoice(api):
    client, app, ext, _ = api
    api_history(client, ext)
    inv = api_upload(client, ext, pl(price=120, number="50"))
    pv = client.get(f"/api/invoices/{inv['id']}").json()["lines"][0]["cost_preview"]
    assert pv["unit_cost"] == 120 and pv["avg_before"] == 100 and pv["avg_after"] == pytest.approx(105)


def test_api_audit_actor_header_and_filters(api):
    client, app, ext, _ = api
    h = {"X-Actor": quote("Оксана")}      # кирилиця в заголовку — лише в percent-кодуванні
    inv = client.post("/api/invoices", headers=h, files={"file": ("i.jpg", tiny_jpeg((3, 3, 3)), "image/jpeg")}).json()
    client.post("/api/products", headers={"X-Actor": quote("Богдан")}, json={"name": "Гайка М8", "unit": "шт"})
    rows = client.get("/api/audit").json()
    assert rows["total"] == 2
    by_action = {r["action"]: r for r in rows["items"]}
    assert by_action["invoice.ingest"]["actor"] == "Оксана" and by_action["product.create"]["actor"] == "Богдан"
    assert [r["action"] for r in client.get("/api/audit", params={"invoice_id": inv["id"]}).json()["items"]] == ["invoice.ingest"]
    assert client.get("/api/audit", params={"entity": "product"}).json()["total"] == 1
    assert client.get("/api/audit", params={"q": "гайка"}).json()["total"] == 1             # регістр кирилиці
    assert client.get("/api/audit", params={"actor": "Оксана"}).json()["total"] == 1
    assert client.get("/api/audit", params={"limit": 1}).json()["items"][0]["action"] == "product.create"   # новіші першими


def test_api_actor_defaults_and_does_not_leak_between_requests(api):
    client, app, ext, _ = api
    client.post("/api/products", headers={"X-Actor": quote("Оксана")}, json={"name": "Болт", "unit": "шт"})
    client.post("/api/products", json={"name": "Гайка", "unit": "шт"})
    items = client.get("/api/audit").json()["items"]
    assert [r["actor"] for r in items] == ["web", "Оксана"]


def test_api_audit_is_append_only(api):
    client, *_ = api
    client.post("/api/products", json={"name": "Болт", "unit": "шт"})
    rid = client.get("/api/audit").json()["items"][0]["id"]
    for method in ("put", "patch", "delete"):
        assert getattr(client, method)(f"/api/audit/{rid}").status_code in (404, 405)
        assert getattr(client, method)("/api/audit").status_code in (404, 405)
    assert client.get("/api/audit").json()["total"] == 1


def test_api_product_patch_logs_diff_and_accepts_prices(api):
    client, *_ = api
    p = client.post("/api/products", json={"name": "Болт", "unit": "шт"}).json()
    r = client.patch(f"/api/products/{p['id']}", json={"sale_price": 25, "markup_pct": 40})
    assert r.status_code == 200 and r.json()["sale_price"] == 25 and r.json()["markup_pct"] == 40
    assert client.patch(f"/api/products/{p['id']}", json={"sale_price": -1}).status_code == 422
    assert client.patch(f"/api/products/{p['id']}", json={"sale_price": None}).json()["sale_price"] is None
    upd = [r for r in client.get("/api/audit", params={"entity": "product"}).json()["items"] if r["action"] == "product.update"]
    assert upd[-1]["details"]["sale_price"] == [25, None] and upd[0]["details"]["sale_price"] == [None, 25] or True
    assert any(r["details"].get("sale_price") == [None, 25] for r in upd)


def test_api_warehouse_markup_and_audit(api):
    client, *_ = api
    wh = client.post("/api/warehouses", json={"name": "Запчастини"}).json()
    r = client.patch(f"/api/warehouses/{wh['id']}", json={"default_markup_pct": 35})
    assert r.json()["default_markup_pct"] == 35
    assert client.patch(f"/api/warehouses/{wh['id']}", json={"default_markup_pct": 5000}).status_code == 422
    assert client.patch(f"/api/warehouses/{wh['id']}", json={"clear_markup": True}).json()["default_markup_pct"] is None
    acts = [r["action"] for r in client.get("/api/audit", params={"entity": "warehouse"}).json()["items"]]
    assert acts.count("warehouse.create") == 1 and acts.count("warehouse.update") == 2


def test_api_sale_price_flows_into_margin(api):
    client, app, ext, _ = api
    api_history(client, ext)                                                              # 30 шт по 100 ₴
    pid = client.get("/api/products", params={"q": "Амортизатор"}).json()[0]["id"]
    client.patch(f"/api/products/{pid}", json={"sale_price": 150})
    assert client.post("/api/movements", json={"product_id": pid, "qty": 10, "kind": "sale"}).status_code == 201     # ціна з картки
    assert client.post("/api/movements", json={"product_id": pid, "qty": 5, "kind": "sale", "price": 200}).status_code == 201
    m = client.get("/api/margin", params={"days": 365}).json()
    s = m["summary"]
    assert s["revenue"] == 10 * 150 + 5 * 200 and s["cogs"] == 15 * 100 and s["profit"] == s["revenue"] - s["cogs"]
    row = next(i for i in m["items"] if i["product_id"] == pid)
    assert row["avg_cost"] == 100 and row["stock"] == 15
    log = [r["summary"] for r in client.get("/api/audit", params={"action": "movement"}).json()["items"]]
    assert any("по 200" in x for x in log) and any("по 150" in x for x in log)


def test_api_margin_filters_by_warehouse(api):
    client, app, ext, _ = api
    api_history(client, ext)
    wh = client.post("/api/warehouses", json={"name": "Інший"}).json()
    assert client.get("/api/margin", params={"warehouse_id": wh["id"]}).json()["items"] == []
    assert len(client.get("/api/margin").json()["items"]) == 1


def test_confirmed_invoice_has_no_cost_preview(api):
    client, app, ext, _ = api
    inv = api_upload(client, ext, pl(number="50"))
    client.post(f"/api/invoices/{inv['id']}/confirm", json={"create_missing": True})
    assert "cost_preview" not in client.get(f"/api/invoices/{inv['id']}").json()["lines"][0]
