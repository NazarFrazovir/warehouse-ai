from conftest import add_products

from warehouse.matching import ProductMatcher, RankerChoice
from warehouse.models import Product, ProductAlias, Supplier


def _m(session, **kw):
    return ProductMatcher(session, **kw)


def test_killer_feature_abbreviated_name(session):
    (milk,) = add_products(session, "Молоко Галичина 2,5% 0,9л")
    add_products(session, "Молоко Галичина 3,2% 0,9л", "Молоко Яготинське 2,5% 0,9л")
    r = _m(session).match("мол. галич. 2.5 0,9л")
    assert r.product_id == milk.id and r.status == "auto"


def test_abbreviated_without_volume_is_auto_when_unambiguous(session):
    (milk,) = add_products(session, "Молоко Галичина 2,5% 0,9л")
    add_products(session, "Молоко Галичина 3,2% 0,9л")
    r = _m(session).match("мол. галич. 2.5")
    assert r.product_id == milk.id and r.status == "auto"


def test_ambiguous_variants_require_human(session):
    add_products(session, "Молоко Галичина 2,5% 0,9л", "Молоко Галичина 2,5% 1л")
    r = _m(session).match("мол. галич. 2.5")
    assert r.status == "suggested"  # дві однаково схожі позиції — не вгадуємо
    assert len(r.candidates) == 2


def test_different_fat_percent_is_not_matched(session):
    add_products(session, "Молоко Галичина 2,5% 0,9л")
    r = _m(session).match("Молоко Галичина 3,2% 0,9л")
    assert r.status != "auto"


def test_different_volume_is_not_matched(session):
    add_products(session, "Вода Моршинська 0,5л", "Вода Моршинська 1,5л")
    r = _m(session).match("Вода Моршинська 1.5 л")
    assert r.status == "auto"
    assert r.candidates[0]["name"].endswith("1,5л")


def test_unknown_product_is_unmatched(session):
    add_products(session, "Молоко Галичина 2,5% 0,9л")
    r = _m(session).match("Шуруповерт Bosch 18V")
    assert r.status == "unmatched" and r.product_id is None


def test_barcode_beats_name(session):
    (p,) = add_products(session, "Щось зовсім інше", barcode="4820000000011")
    r = _m(session).match("Невідома назва", barcode="4820000000011")
    assert (r.product_id, r.method, r.confidence) == (p.id, "barcode", 1.0)


def test_supplier_sku_match(session):
    (p,) = add_products(session, "Йогурт Яготинський 290г")
    sup = Supplier(name="Опт")
    session.add(sup)
    session.flush()
    session.add(ProductAlias(product_id=p.id, supplier_id=sup.id, alias_norm="x", raw_alias="x", supplier_sku="A-77"))
    session.commit()
    r = _m(session).match("щось інакше написане", supplier_id=sup.id, supplier_sku="A-77")
    assert (r.product_id, r.method) == (p.id, "supplier_sku")


def test_learned_alias_is_reused(session):
    (p,) = add_products(session, "Горілка Хортиця Класична 0,5л")
    session.add(ProductAlias(product_id=p.id, supplier_id=None, alias_norm="хорт кл 0.5", raw_alias="хорт кл 0.5"))
    session.commit()
    r = _m(session).match("Хорт. кл. 0,5")
    assert (r.product_id, r.method, r.status) == (p.id, "alias", "auto")


def test_typo_tolerance(session):
    (p,) = add_products(session, "Молоко Галичина 2,5% 0,9л")
    r = _m(session).match("Милоко Галичина 2.5% 0.9л")
    assert r.product_id == p.id and r.status in ("auto", "suggested")


def test_empty_catalog(session):
    r = _m(session).match("щось")
    assert r.status == "unmatched"


def test_inactive_products_ignored(session):
    (p,) = add_products(session, "Молоко Галичина 2,5% 0,9л")
    p.active = False
    session.commit()
    assert _m(session).match("Молоко Галичина 2,5% 0,9л").status == "unmatched"


class _Ranker:
    def __init__(self, choice):
        self.choice, self.calls = choice, 0

    def choose(self, raw_name, unit, candidates):
        self.calls += 1
        return self.choice(candidates)


def test_llm_ranker_only_called_for_ambiguous(session):
    add_products(session, "Молоко Галичина 2,5% 0,9л")
    ranker = _Ranker(lambda c: RankerChoice(c[0]["product_id"], 0.9))
    m = _m(session, ranker=ranker)
    m.match("Молоко Галичина 2,5% 0,9л")  # точний збіг
    assert ranker.calls == 0
    add_products(session, "Йогурт Яготинський 290г", "Йогурт Яготинський 150г")
    m = _m(session, ranker=ranker)
    r = m.match("йог. ягот.")
    assert ranker.calls == 1 and r.method == "llm"


def test_llm_ranker_failure_falls_back(session):
    add_products(session, "Йогурт Яготинський 290г", "Йогурт Яготинський 150г")

    def boom(_):
        raise RuntimeError("API down")

    r = _m(session, ranker=_Ranker(boom)).match("йог. ягот.")
    assert r.method == "fuzzy"  # система продовжує працювати без LLM


def test_llm_can_declare_no_match(session):
    add_products(session, "Молоко Галичина 2,5% 0,9л", "Молоко Яготинське 2,5% 0,9л")
    r = _m(session, ranker=_Ranker(lambda c: RankerChoice(None, 0.9))).match("Молоко козяче")
    assert r.status == "unmatched" and r.method == "llm"
