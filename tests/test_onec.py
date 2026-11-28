from __future__ import annotations

import json
from datetime import date, datetime
from urllib.parse import unquote

import httpx
import pytest
from conftest import FakeExtractor, tiny_jpeg

from warehouse.backends import BackendError, OneCFileBackend, OneCODataBackend, ReceiptDoc, ReceiptLine, sync_catalog
from warehouse.backends.onec_odata import load_mapping
from warehouse.models import Product
from warehouse.services import InvoiceService

GUID_MILK = "11111111-1111-1111-1111-111111111111"
GUID_KEFIR = "22222222-2222-2222-2222-222222222222"
GUID_SUPPLIER = "99999999-9999-9999-9999-999999999999"


class FakeOneC:
    """Імітація 1С OData: достатньо, щоб перевірити формат запитів і обробку відповідей."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.created_docs: list[dict] = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("refused")
        path = unquote(request.url.path)
        q = {k: unquote(v) for k, v in request.url.params.items()}
        if request.headers.get("authorization") is None:
            return httpx.Response(401, json={"odata.error": {"message": {"value": "Unauthorized"}}})

        if path.endswith("Catalog_ЕдиницыИзмерения"):
            return httpx.Response(200, json={"value": [{"Ref_Key": "u1", "Description": "шт"}]})
        if path.endswith("Catalog_Номенклатура"):
            rows = [
                {"Ref_Key": GUID_MILK, "Description": "Молоко Галичина 2,5% 0,9л", "Артикул": "M-1", "БазоваяЕдиницаИзмерения_Key": "u1"},
                {"Ref_Key": GUID_KEFIR, "Description": "Кефір Галичина 1л", "Артикул": "K-1", "БазоваяЕдиницаИзмерения_Key": "u1"},
            ]
            top, skip = int(q["$top"]), int(q["$skip"])
            return httpx.Response(200, json={"value": rows[skip:skip + top]})
        if path.endswith("Catalog_Контрагенты"):
            ok = "12345678" in q.get("$filter", "")
            return httpx.Response(200, json={"value": [{"Ref_Key": GUID_SUPPLIER}] if ok else []})
        if "Balance" in path:
            return httpx.Response(200, json={"value": [
                {"Номенклатура_Key": GUID_MILK, "КоличествоBalance": 10},
                {"Номенклатура_Key": GUID_MILK, "КоличествоBalance": 5},
            ]})
        if path.endswith("AccumulationRegister_ТоварыНаСкладах"):
            return httpx.Response(200, json={"value": [
                {"Period": "2026-11-27T10:00:00", "Номенклатура_Key": GUID_MILK, "Количество": 4, "RecordType": "Expense"},
                {"Period": "2026-11-26T10:00:00", "Номенклатура_Key": GUID_MILK, "Количество": 24, "RecordType": "Receipt"},
            ]})
        if path.endswith("Document_ПоступлениеТоваровУслуг"):
            if request.method == "GET":
                marker = q["$filter"]
                found = [d for d in self.created_docs if any(f"warehouse-ai#{i}" in marker for i in [d["_id"]])]
                return httpx.Response(200, json={"value": [{"Ref_Key": d["Ref_Key"]} for d in found]})
            body = json.loads(request.content)
            doc = {**body, "Ref_Key": f"doc-{len(self.created_docs) + 1}", "_id": int(body["Комментарий"].split("#")[1].split(" ")[0])}
            self.created_docs.append(doc)
            return httpx.Response(201, json={"Ref_Key": doc["Ref_Key"]})
        return httpx.Response(404, json={"odata.error": {"message": {"value": f"no entity {path}"}}})


@pytest.fixture
def onec():
    return FakeOneC()


@pytest.fixture
def backend(onec):
    return OneCODataBackend(
        "http://1c.local/base", "user", "pw", mapping=load_mapping(),
        organization_key="ORG", warehouse_key="WH", transport=httpx.MockTransport(onec),
    )


def test_catalog_sync_creates_and_maps_products(session, backend):
    res = sync_catalog(session, backend)
    assert res == {"created": 2, "updated": 0, "deactivated": 0}
    milk = session.query(Product).filter_by(external_id=GUID_MILK).one()
    assert milk.unit == "шт" and milk.sku == "M-1" and milk.norm_name == "молоко галичина 2.5% 900мл"
    assert sync_catalog(session, backend)["created"] == 0  # повторна синхронізація не дублює


def test_catalog_sync_deactivates_removed(session, backend, onec):
    sync_catalog(session, backend)
    backend_rows = backend.list_products
    backend.list_products = lambda: [i for i in backend_rows() if i.id == GUID_MILK]
    assert sync_catalog(session, backend)["deactivated"] == 1


def test_stock_is_summed_and_movements_signed(backend):
    assert backend.get_stock() == {GUID_MILK: 15}
    moves = backend.get_movements(datetime(2026, 11, 1))
    assert sorted(m.qty for m in moves) == [-4, 24]


def test_find_supplier_by_edrpou(backend):
    assert backend.find_supplier("12345678", None) == GUID_SUPPLIER
    assert backend.find_supplier("00000000", None) is None


def _doc(inv_id=1, supplier_ext=None):
    return ReceiptDoc(inv_id, "РН-1", date(2026, 11, 20), "ТОВ Опт", "12345678", supplier_ext,
                      [ReceiptLine(GUID_MILK, 24, 38.5, 924.0)])


def test_receipt_is_created_unposted_with_marker(backend, onec):
    ref = backend.create_receipt(_doc())
    body = onec.created_docs[0]
    assert ref == "doc-1"
    assert body["Posted"] is False                      # бухгалтер проводить сам
    assert body["Контрагент_Key"] == GUID_SUPPLIER      # знайдено за ЄДРПОУ
    assert body["Организация_Key"] == "ORG" and body["Склад_Key"] == "WH"
    assert body["Комментарий"].startswith("warehouse-ai#1 ")
    assert body["Товары"][0] == {"LineNumber": "1", "Номенклатура_Key": GUID_MILK, "Количество": 24, "Цена": 38.5, "Сумма": 924.0}
    assert body["Date"] == "2026-11-20T00:00:00"


def test_receipt_is_idempotent(backend, onec):
    first = backend.create_receipt(_doc())
    second = backend.create_receipt(_doc())
    assert first == second and len(onec.created_docs) == 1


def test_missing_supplier_gives_actionable_error(backend):
    d = _doc()
    d.supplier_edrpou, d.supplier_name = "00000000", "Невідомий"
    with pytest.raises(BackendError, match="не знайдено в 1С"):
        backend.create_receipt(d)


def test_auth_error_and_downtime_are_backend_errors(onec):
    b = OneCODataBackend("http://1c.local/base", "", "", transport=httpx.MockTransport(onec))
    with pytest.raises(BackendError, match="401"):
        b.get_stock()
    onec.down = True
    b2 = OneCODataBackend("http://1c.local/base", "u", "p", transport=httpx.MockTransport(onec))
    with pytest.raises(BackendError, match="недоступна"):
        b2.get_stock()


def test_mapping_override_is_merged(tmp_path):
    f = tmp_path / "m.yaml"
    f.write_text("catalog:\n  entity: Catalog_Товари\nreceipt:\n  extra:\n    ВидОперации: Товары\n", "utf-8")
    m = load_mapping(str(f))
    assert m["catalog"]["entity"] == "Catalog_Товари" and m["catalog"]["name"] == "Description"  # решта з дефолту
    assert m["receipt"]["extra"] == {"ВидОперации": "Товары"} and m["receipt"]["entity"] == "Document_ПоступлениеТоваровУслуг"


def test_end_to_end_invoice_to_1c(session, settings, backend, onec, invoice_payload):
    """Фото → розпізнавання → зіставлення з каталогом 1С → непроведений документ у 1С."""
    sync_catalog(session, backend)
    invoice_payload["lines"] = invoice_payload["lines"][:1]
    invoice_payload["total"] = 924.0
    svc = InvoiceService(session, backend, FakeExtractor(invoice_payload), settings)
    inv = svc.ingest(tiny_jpeg())
    assert inv.lines[0].product.external_id == GUID_MILK and inv.status == "ready"

    inv = svc.confirm(inv.id)
    assert inv.status == "confirmed" and inv.external_doc_id == "doc-1"
    assert onec.created_docs[0]["Товары"][0]["Номенклатура_Key"] == GUID_MILK


def test_1c_outage_leaves_invoice_retryable(session, settings, backend, onec, invoice_payload):
    sync_catalog(session, backend)
    invoice_payload["lines"] = invoice_payload["lines"][:1]
    invoice_payload["total"] = 924.0
    svc = InvoiceService(session, backend, FakeExtractor(invoice_payload), settings)
    inv = svc.ingest(tiny_jpeg())
    onec.down = True
    inv = svc.confirm(inv.id)
    assert inv.status == "sync_failed" and "недоступна" in inv.sync_error
    onec.down = False
    assert svc.retry_sync(inv.id).status == "confirmed"
    assert len(onec.created_docs) == 1


def test_new_product_not_in_1c_is_reported(session, settings, backend, invoice_payload):
    sync_catalog(session, backend)
    svc = InvoiceService(session, backend, FakeExtractor(invoice_payload), settings)
    inv = svc.ingest(tiny_jpeg())
    inv = svc.confirm(inv.id, create_missing=True)  # create_product вимкнено → сир лишається локальним
    assert inv.status == "confirmed"
    assert any("не передано" in w and "Сир" in w for w in inv.warnings)


# ------------------------------------------------------------------ файловий обмін
def test_file_exchange_roundtrip(tmp_path):
    ex = tmp_path / "ex"
    (ex / "in").mkdir(parents=True)
    (ex / "in" / "catalog.csv").write_text("id;name;unit;barcode;sku\nA1;Молоко Галичина 2,5% 0,9л;л;4820000000011;M-1\n", "utf-8-sig")
    (ex / "in" / "stock.csv").write_text("id;qty\nA1;12,5\n", "utf-8")
    b = OneCFileBackend(str(ex))
    items = b.list_products()
    assert items[0].barcode == "4820000000011" and items[0].unit == "л"
    assert b.get_stock() == {"A1": 12.5}
    assert b.get_movements(datetime(2020, 1, 1)) == []

    doc = ReceiptDoc(7, "РН-7", date(2026, 11, 20), "ТОВ Опт", "12345678", None, [ReceiptLine("A1", 24, 38.5, 924.0)])
    name = b.create_receipt(doc)
    content = (ex / "out" / name).read_text("utf-8-sig")
    assert "doc_id;date;number" in content and "A1;24" in content
    assert b.create_receipt(doc) == name  # ідемпотентно


def test_file_exchange_missing_file_message(tmp_path):
    with pytest.raises(BackendError, match="catalog.csv"):
        OneCFileBackend(str(tmp_path)).list_products()
