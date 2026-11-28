from warehouse.matching.normalize import parse_name


def test_extracts_attributes():
    p = parse_name("Молоко Галичина 2,5% 0,9л")
    assert p.percent == 2.5 and p.volume_ml == 900
    assert p.tokens == ["молоко", "галичина"]


def test_volume_units_are_normalised():
    assert parse_name("вода 1.5 л").volume_ml == 1500
    assert parse_name("вода 500мл").volume_ml == 500
    assert parse_name("вода 0,5L").volume_ml == 500


def test_weight_units():
    assert parse_name("цукор 1кг").weight_g == 1000
    assert parse_name("сир 360г").weight_g == 360
    assert parse_name("сир 360 гр.").weight_g == 360


def test_same_product_different_spellings_share_norm():
    assert parse_name("Молоко Галичина 2,5% 0,9л").norm == parse_name("молоко галичина 2.5% 900мл").norm


def test_loose_numbers_kept():
    p = parse_name("мол. галич. 2.5")
    assert p.loose_numbers == [2.5] and p.percent is None


def test_abbreviation_expansion():
    assert "молоко" in parse_name("м-ко 2.5% 1л").tokens


def test_mixed_latin_cyrillic_is_fixed():
    # перша «M» і «o» — латинські
    assert parse_name("Moлоко").tokens == ["молоко"]


def test_ukr_ru_spelling_unified():
    assert parse_name("Хліб").tokens == parse_name("Хлиб").tokens


def test_multipack():
    assert parse_name("Йогурт х6 125г").pack == 6
    assert parse_name("Йогурт 6шт").pack == 6
