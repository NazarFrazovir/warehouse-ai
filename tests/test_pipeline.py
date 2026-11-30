from __future__ import annotations

import pytest
from conftest import FakeExtractor, add_products, tiny_jpeg

from warehouse.backends import BackendError, NativeBackend
from warehouse.models import Invoice, Product, ProductAlias, StockMovement, Supplier
from warehouse.services import AnomaliesNeedAck, InvoiceService, NeedsDecision


def make_service(session, settings, payload, backend=None):
    return InvoiceService(session, backend or NativeBackend(session), FakeExtractor(payload), settings)


def test_full_flow_updates_stock_and_learns(session, settings, invoice_payload):
    (milk,) = add_products(session, "Молоко Галичина 2,5% 0,9л")
    svc = make_service(session, settings, invoice_payload)

    inv = svc.ingest(tiny_jpeg())
    assert inv.status == "needs_review"  # другий рядок невідомий
    assert [ln.match_status for ln in inv.lines] == ["auto", "unmatched"]
    assert inv.lines[0].product_id == milk.id

    inv = svc.confirm(inv.id, create_missing=True)
    assert inv.status == "confirmed" and inv.external_doc_id
    stock = NativeBackend(session).get_stock()
    assert stock[str(milk.id)] == 24
    assert session.query(Product).count() == 2  # створено «Сир кисломолочний»
    assert session.query(Supplier).count() == 1

    # самонавчання: нова накладна від того ж постачальника зіставляється без участі людини
    inv2 = svc.ingest(tiny_jpeg(color=(1, 2, 3)))
    assert [ln.match_status for ln in inv2.lines] == ["auto", "auto"]
    assert [ln.match_method for ln in inv2.lines] == ["alias", "exact_name"]  # новий товар названо як у накладній


def test_confirm_is_idempotent(session, settings, invoice_payload):
    add_products(session, "Молоко Галичина 2,5% 0,9л")
    svc = make_service(session, settings, invoice_payload)
    inv = svc.ingest(tiny_jpeg())
    svc.confirm(inv.id, create_missing=True)
    svc.confirm(inv.id, create_missing=True)
    assert session.query(StockMovement).count() == 2  # не 4


def test_unresolved_lines_block_confirm(session, settings, invoice_payload):
    add_products(session, "Молоко Галичина 2,5% 0,9л")
    svc = make_service(session, settings, invoice_payload)
    inv = svc.ingest(tiny_jpeg())
    with pytest.raises(NeedsDecision) as e:
        svc.confirm(inv.id)
    assert e.value.line_ids == [inv.lines[1].id]
    assert session.get(Invoice, inv.id).status == "needs_review"


def test_user_correction_overrides_and_is_remembered(session, settings, invoice_payload):
    milk, other = add_products(session, "Молоко Галичина 2,5% 0,9л", "Кефір Галичина 1л")
    svc = make_service(session, settings, invoice_payload)
    inv = svc.ingest(tiny_jpeg())
    decisions = {inv.lines[0].id: other.id, inv.lines[1].id: "skip"}  # людина виправила підказку
    inv = svc.confirm(inv.id, decisions)
    assert inv.lines[0].resolution == "corrected" and inv.lines[1].resolution == "skipped"
    alias = session.query(ProductAlias).filter_by(product_id=other.id).one()
    assert alias.raw_alias.startswith("мол. галич")
    # наступного разу система вже знає виправлення
    inv2 = svc.ingest(tiny_jpeg(color=(9, 9, 9)))
    assert inv2.lines[0].product_id == other.id and inv2.lines[0].match_method == "alias"


def test_duplicate_invoice_is_flagged(session, settings, invoice_payload):
    add_products(session, "Молоко Галичина 2,5% 0,9л")
    svc = make_service(session, settings, invoice_payload)
    first = svc.ingest(tiny_jpeg())
    second = svc.ingest(tiny_jpeg())  # те саме фото
    assert any(a["code"] == "duplicate_invoice" and a["severity"] == "high" for a in second.anomalies)
    assert not any(a["code"] == "duplicate_invoice" for a in first.anomalies)
    assert second.status == "needs_review"          # дубль не може бути «готовим в один клік»
    with pytest.raises(AnomaliesNeedAck):             # і без явного «я перевірив» не оприбутковується
        svc.confirm(second.id, create_missing=True)
    assert svc.confirm(second.id, create_missing=True, ack_anomalies=True).status == "confirmed"


def test_arithmetic_error_goes_to_review(session, settings, invoice_payload):
    add_products(session, "Молоко Галичина 2,5% 0,9л", "Сир кисломолочний 9% 360г")
    invoice_payload["lines"][0]["amount"] = 999  # OCR помилився
    svc = make_service(session, settings, invoice_payload)
    inv = svc.ingest(tiny_jpeg())
    assert inv.status == "needs_review"
    assert "арифметика" in inv.lines[0].warning


def test_clean_invoice_is_ready_for_one_click(session, settings, invoice_payload):
    add_products(session, "Молоко Галичина 2,5% 0,9л", "Сир кисломолочний 9% 360г")
    invoice_payload["total"] = 1200.0
    svc = make_service(session, settings, invoice_payload)
    inv = svc.ingest(tiny_jpeg())
    assert inv.status == "ready"
    assert svc.confirm(inv.id).status == "confirmed"


def test_unit_mismatch_warns(session, settings, invoice_payload):
    add_products(session, "Молоко Галичина 2,5% 0,9л", unit="кг")  # накладна каже «шт»
    svc = make_service(session, settings, invoice_payload)
    inv = svc.ingest(tiny_jpeg())
    assert "вкажіть, скільки кг в 1 шт" in inv.lines[0].warning   # шт → кг: потрібне фасування


def test_pieces_vs_litres_is_not_a_warning(session, settings, invoice_payload):
    add_products(session, "Молоко Галичина 2,5% 0,9л", unit="л")
    inv = make_service(session, settings, invoice_payload).ingest(tiny_jpeg())
    assert not inv.lines[0].warning


class FlakyBackend(NativeBackend):
    fail = True

    def create_receipt(self, doc):
        if self.fail:
            raise BackendError("1С недоступна")
        return super().create_receipt(doc)


def test_backend_failure_keeps_data_and_can_be_retried(session, settings, invoice_payload):
    add_products(session, "Молоко Галичина 2,5% 0,9л", "Сир кисломолочний 9% 360г")
    backend = FlakyBackend(session)
    svc = make_service(session, settings, invoice_payload, backend)
    inv = svc.ingest(tiny_jpeg())
    inv = svc.confirm(inv.id)
    assert inv.status == "sync_failed" and "недоступна" in inv.sync_error
    assert session.query(StockMovement).count() == 0

    backend.fail = False
    inv = svc.retry_sync(inv.id)
    assert inv.status == "confirmed" and session.query(StockMovement).count() == 2


def test_reject(session, settings, invoice_payload):
    svc = make_service(session, settings, invoice_payload)
    inv = svc.ingest(tiny_jpeg())
    assert svc.reject(inv.id).status == "rejected"
    with pytest.raises(ValueError):
        svc.confirm(inv.id)


def test_all_skipped_is_not_a_sync_error(session, settings, invoice_payload):
    svc = make_service(session, settings, invoice_payload)
    inv = svc.ingest(tiny_jpeg())
    inv = svc.confirm(inv.id, {ln.id: "skip" for ln in inv.lines})
    assert inv.status == "confirmed" and inv.external_doc_id is None
    assert any("Жодного рядка" in w for w in inv.warnings)
