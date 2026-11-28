from warehouse.extraction import validate_invoice
from warehouse.extraction.images import prepare_image
from warehouse.schemas import ExtractedInvoice

from conftest import tiny_jpeg


def _inv(**kw):
    base = {"supplier_name": "X", "lines": [{"name": "a", "quantity": 2, "price": 10, "amount": 20}]}
    base.update(kw)
    return ExtractedInvoice.model_validate(base)


def test_consistent_invoice_has_no_warnings():
    _, w, lw = validate_invoice(_inv(total=20))
    assert w == [] and lw == {}


def test_line_arithmetic_mismatch_flagged():
    inv = _inv(lines=[{"name": "a", "quantity": 2, "price": 10, "amount": 25}])
    _, _, lw = validate_invoice(inv)
    assert 0 in lw and "арифметика" in lw[0]


def test_total_mismatch_flagged():
    _, w, _ = validate_invoice(_inv(total=999))
    assert any("Разом" in x for x in w)


def test_total_with_vat_accepted():
    inv = _inv(total=24, lines=[{"name": "a", "quantity": 2, "price": 10, "amount": 20, "vat_rate": 20}])
    _, w, _ = validate_invoice(inv)
    assert w == []


def test_missing_price_is_derived():
    inv = _inv(lines=[{"name": "a", "quantity": 4, "amount": 100}])
    out, _, _ = validate_invoice(inv)
    assert out.lines[0].price == 25


def test_missing_amount_is_derived():
    inv = _inv(lines=[{"name": "a", "quantity": 4, "price": 2.5}])
    out, _, _ = validate_invoice(inv)
    assert out.lines[0].amount == 10


def test_numbers_with_comma_strings_are_parsed():
    inv = ExtractedInvoice.model_validate({"lines": [{"name": "a", "quantity": "1 000,5", "price": "2,50"}]})
    assert inv.lines[0].quantity == 1000.5 and inv.lines[0].price == 2.5


def test_edrpou_digits_only():
    assert ExtractedInvoice.model_validate({"supplier_edrpou": "ЄДРПОУ 1234-5678", "lines": []}).supplier_edrpou == "12345678"


def test_empty_invoice_warns():
    _, w, _ = validate_invoice(ExtractedInvoice(lines=[]))
    assert any("жодного" in x for x in w)


def test_prepare_image_downsizes_large_photo():
    big = tiny_jpeg(size=(5000, 3000))
    out, media = prepare_image(big)
    from PIL import Image
    import io

    assert media == "image/jpeg" and max(Image.open(io.BytesIO(out)).size) <= 2400


def test_prepare_image_rejects_garbage():
    import pytest

    from warehouse.extraction import ImageError

    with pytest.raises(ImageError):
        prepare_image(b"not an image")


def test_pdf_passthrough():
    out, media = prepare_image(b"%PDF-1.4 fake")
    assert media == "application/pdf" and out.startswith(b"%PDF")
