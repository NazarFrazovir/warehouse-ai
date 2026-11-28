"""Універсальність: артикули, бренди, запчастини — а не лише продукти."""

from __future__ import annotations

from conftest import FakeExtractor, add_products, tiny_jpeg
from sqlalchemy import create_engine, text

from warehouse.backends import NativeBackend
from warehouse.db import add_missing_columns, init_db, make_session_factory
from warehouse.matching import ProductMatcher
from warehouse.matching.normalize import compose_name, is_code_like, normalize_code
from warehouse.models import Product
from warehouse.services import InvoiceService


def _parts(session):
    return add_products(session, "Щітки склоочисника комплект Aerotwin", brand="Bosch", sku="3 397 014 615")[0:1] + \
        add_products(session, "Прокладка випускного колектора VAG 2.0 TDI", brand="Elring", sku="703.851") + \
        add_products(session, "Амортизатор задній Sprinter", brand="Sachs", sku="101 497") + \
        add_products(session, "Амортизатор задній Crafter", brand="Monroe", sku="101497")


def test_code_normalisation():
    assert normalize_code("3 397 014 615") == normalize_code("3397014615") == "3397014615"
    assert normalize_code("W 712/95") == normalize_code("w-712.95") == "w71295"
    assert normalize_code("В-123") == normalize_code("B-123")           # кирилична «В» = латинська B
    assert normalize_code(None) == ""
    assert is_code_like("101497") and not is_code_like("123") and not is_code_like("abcd")


def test_compose_name_does_not_duplicate_brand():
    assert compose_name("Фільтр Mann масляний", "MANN") == "Фільтр Mann масляний"
    assert compose_name("Фільтр масляний", "Mann") == "Фільтр масляний Mann"


def test_article_match_ignores_spacing_and_name(session):
    bosch, *_ = _parts(session)
    r = ProductMatcher(session).match("К-Т СКЛООЧ. AEROTWIN", supplier_sku="3 397 014 615", brand="BOSCH")
    assert (r.product_id, r.method, r.status) == (bosch.id, "sku", "auto")
    r2 = ProductMatcher(session).match("щось інакше написане", supplier_sku="3397014615", brand="Bosch")
    assert r2.product_id == bosch.id


def test_same_number_different_brands_is_resolved_by_brand(session):
    _, _, sachs, monroe = _parts(session)
    m = ProductMatcher(session)
    assert m.match("Амортизатор", supplier_sku="101 497", brand="SACHS").product_id == sachs.id
    assert m.match("Амортизатор", supplier_sku="101497", brand="Monroe").product_id == monroe.id


def test_same_number_without_brand_is_ambiguous_not_guessed(session):
    _parts(session)
    r = ProductMatcher(session).match("Амортизатор", supplier_sku="101497")
    assert r.status == "suggested" and len(r.candidates) == 2


def test_same_number_other_manufacturer_is_not_auto_matched(session):
    _parts(session)
    r = ProductMatcher(session).match("К-Т СКЛООЧ. AEROTWIN", supplier_sku="3 397 014 615", brand="VALEO")
    assert r.status != "auto"       # номер збігся, але це інший виробник → інший товар


def test_code_match_with_unrelated_name_needs_confirmation(session):
    add_products(session, "Щітки склоочисника", sku="ABC12345")
    r = ProductMatcher(session).match("Зовсім інший товар", supplier_sku="ABC12345")
    assert r.method == "sku" and r.status == "suggested"      # збіг номера без підтвердження назвою/брендом


def test_article_inside_the_name(session):
    (oil,) = add_products(session, "Фільтр масляний", brand="Mann", sku="W 712/95")
    r = ProductMatcher(session).match("MANN W712/95 фільтр масл.")
    assert (r.product_id, r.method) == (oil.id, "sku_in_name")


def test_short_codes_are_not_used(session):
    add_products(session, "Болт", sku="12")
    r = ProductMatcher(session).match("Болт М8 12 шт")
    assert r.method != "sku" and r.method != "sku_in_name"


def test_brand_conflict_lowers_fuzzy_score(session):
    add_products(session, "Колодки гальмівні передні", brand="Brembo")
    ok = ProductMatcher(session).match("Колодки гальмівні передні", brand="BREMBO")
    bad = ProductMatcher(session).match("Колодки гальмівні передні", brand="ATE")
    assert ok.status == "auto" and bad.status != "auto"


def test_brand_makes_names_comparable(session):
    # у накладній бренд окремою колонкою, у каталозі — частина назви
    (p,) = add_products(session, "Свічка запалювання NGK")
    r = ProductMatcher(session).match("Свічка запалювання", brand="NGK")
    assert r.product_id == p.id and r.status == "auto"


# ------------------------------------------------------------------ реальна накладна (фото користувача)
REAL_INVOICE = {
    "supplier_name": None, "number": "VA-00106/01757", "date": "2026-11-25", "total": 90.78,
    "lines": [
        {"name": "К-Т СКЛООЧ. AEROTWIN", "supplier_sku": "3 397 014 615", "brand": "BOSCH", "quantity": 1, "price": 20.84, "amount": 20.84},
        {"name": "Прокладка, випускний колектор VAG 2.0TDI CDBA/CDCA/CKTB/CKUB/CKUC/CNEA/CNFA/CNFB/CSHA (вир-во Elrin",
         "supplier_sku": "703.851", "brand": "ELRING", "quantity": 1, "price": 8.60, "amount": 8.60},
        {"name": "Амортизатор підвіски задній масляний", "supplier_sku": "101 497", "brand": "SACHS", "quantity": 2, "price": 30.67, "amount": 61.34},
    ],
}


def _svc(session, settings, payload):
    return InvoiceService(session, NativeBackend(session), FakeExtractor(payload), settings)


def test_real_invoice_matches_catalog_by_article(session, settings):
    bosch, elring, sachs, _ = _parts(session)
    inv = _svc(session, settings, REAL_INVOICE).ingest(tiny_jpeg())
    assert [ln.match_status for ln in inv.lines] == ["auto"] * 3
    assert [ln.product_id for ln in inv.lines] == [bosch.id, elring.id, sachs.id]    # Sachs, а не Monroe з тим самим номером
    assert not any(ln.warning for ln in inv.lines)
    assert inv.warnings == ["Не вдалося визначити постачальника"]                    # на фото його немає — чесно попереджаємо


def test_empty_catalog_new_products_keep_article_and_brand(session, settings):
    svc = _svc(session, settings, REAL_INVOICE)
    inv = svc.ingest(tiny_jpeg())
    assert [ln.match_status for ln in inv.lines] == ["unmatched"] * 3
    svc.confirm(inv.id, create_missing=True)
    sachs = session.query(Product).filter_by(brand="SACHS").one()
    assert sachs.sku == "101 497" and sachs.sku_norm == "101497"

    # інший постачальник, інша назва — той самий артикул і бренд → товар знайдено без людини
    other = {**REAL_INVOICE, "number": "X-1", "supplier_name": "Інший Постачальник", "total": 61.34,
             "lines": [{"name": "Амортизатор Sprinter зад. масл.", "article": "101497", "brand": "Sachs", "quantity": 4, "price": 29.0, "amount": 116.0}]}
    inv2 = _svc(session, settings, other).ingest(tiny_jpeg(color=(5, 5, 5)))
    assert inv2.lines[0].product_id == sachs.id and inv2.lines[0].match_method in ("sku", "supplier_sku")


def test_article_fills_catalog_when_missing(session, settings):
    (p,) = add_products(session, "Фільтр масляний VW 2.0 TDI")
    payload = {"supplier_name": "X", "number": "1", "total": 10.0, "lines": [
        {"name": "Фільтр масляний VW 2.0 TDI", "article": "W 712/95", "brand": "Mann", "quantity": 1, "price": 10, "amount": 10}]}
    svc = _svc(session, settings, payload)
    inv = svc.ingest(tiny_jpeg())
    svc.confirm(inv.id)
    session.refresh(p)
    assert p.sku == "W 712/95" and p.brand == "Mann"      # каталог збагатився з накладної


# ------------------------------------------------------------------ автоматичні похідні поля та міграція
def test_derived_fields_follow_the_product(session):
    (p,) = add_products(session, "Фільтр", brand="Mann", sku="W 712/95")
    assert p.sku_norm == "w71295" and "манн" in p.norm_name   # бренд транслітеровано
    p.sku = "W 719/30"
    session.commit()
    assert p.sku_norm == "w71930"


def test_old_database_is_upgraded_in_place(tmp_path):
    url = f"sqlite:///{tmp_path}/old.db"
    eng = create_engine(url)
    with eng.begin() as c:   # схема «до» цієї зміни
        c.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name VARCHAR(255) NOT NULL, norm_name VARCHAR(255) NOT NULL DEFAULT '', "
                       "unit VARCHAR(16) NOT NULL DEFAULT 'шт', barcode VARCHAR(32), sku VARCHAR(64), category VARCHAR(64), "
                       "external_id VARCHAR(64), min_stock FLOAT NOT NULL DEFAULT 0, lead_time_days INTEGER, active BOOLEAN NOT NULL DEFAULT 1)"))
        c.execute(text("INSERT INTO products (name, sku) VALUES ('Старий товар', 'A-1')"))
    init_db(eng)
    cols = {r[1] for r in eng.connect().execute(text("PRAGMA table_info(products)"))}
    assert {"brand", "sku_norm"} <= cols
    with make_session_factory(eng)() as s:
        assert s.query(Product).one().name == "Старий товар"           # дані збережено
        s.add(Product(name="Новий", brand="Bosch", sku="B-2"))
        s.commit()
    assert add_missing_columns(eng) == []                              # повторний запуск нічого не міняє
