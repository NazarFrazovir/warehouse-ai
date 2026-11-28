"""Інтеграція з 1С:Підприємство / BAS через стандартний інтерфейс OData.

Базу має бути опубліковано на веб-сервері з увімкненим «Стандартним інтерфейсом OData»
(Адміністрування → Загальні налаштування → Стандартний інтерфейс OData). Код на стороні 1С не потрібен.

Принципи:
  * документ приходу створюється НЕПРОВЕДЕНИМ — бухгалтер перевіряє й проводить сам;
  * ідемпотентність: у коментар документа пишемо маркер `warehouse-ai#<id>` і перед створенням шукаємо його;
  * всі імена сутностей/реквізитів беруться з YAML-відповідності (див. data/onec_mapping.default.yaml).
"""

from __future__ import annotations

import copy
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from importlib import resources
from pathlib import Path

import httpx
import yaml

from ..models import RECEIPT, SALE
from .base import BackendError, CatalogItem, InventoryBackend, MovementRecord, ReceiptDoc


def load_mapping(path: str | None = None) -> dict:
    default = yaml.safe_load(resources.files("warehouse.data").joinpath("onec_mapping.default.yaml").read_text("utf-8"))
    if path:
        p = Path(path)
        if not p.exists():
            raise BackendError(f"Файл відповідності 1С не знайдено: {p}")
        override = yaml.safe_load(p.read_text("utf-8")) or {}
        return _deep_merge(default, override)
    return default


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _lit(value: str) -> str:
    """Екранування рядкового літерала для $filter."""
    return value.replace("'", "''")


class OneCODataBackend(InventoryBackend):
    name = "onec_odata"
    catalog_is_external = True

    def __init__(
        self,
        base_url: str,
        user: str = "",
        password: str = "",
        mapping: dict | None = None,
        organization_key: str | None = None,
        warehouse_key: str | None = None,
        verify_ssl: bool = True,
        transport: httpx.BaseTransport | None = None,
    ):
        if not base_url:
            raise BackendError("Не задано ONEC_BASE_URL")
        self.root = base_url.rstrip("/") + "/odata/standard.odata"
        self.map = mapping or load_mapping()
        self.org_key = organization_key
        self.wh_key = warehouse_key
        self.http = httpx.Client(
            auth=(user, password) if user else None,
            timeout=60,
            verify=verify_ssl,
            transport=transport,
            headers={"Accept": "application/json"},
        )
        self._units: dict[str, str] | None = None
        self._unit_refs: dict[str, str] = {}

    # ------------------------------------------------------------------ HTTP
    def _request(self, method: str, entity: str, *, params: dict | None = None, json: dict | None = None) -> dict:
        url = f"{self.root}/{entity}"
        q = {"$format": "json", **(params or {})}
        try:
            r = self.http.request(method, url, params=q, json=json)
        except httpx.HTTPError as exc:
            raise BackendError(f"1С недоступна: {exc}") from exc
        if r.status_code >= 400:
            raise BackendError(f"1С відповіла {r.status_code}: {self._error_text(r)}")
        return r.json() if r.content else {}

    @staticmethod
    def _error_text(r: httpx.Response) -> str:
        try:
            err = r.json().get("odata.error", {})
            return err.get("message", {}).get("value") or r.text[:300]
        except Exception:
            return r.text[:300]

    def _get_all(self, entity: str, params: dict | None = None, page_size: int = 500) -> list[dict]:
        rows: list[dict] = []
        skip = 0
        while True:
            data = self._request("GET", entity, params={**(params or {}), "$top": page_size, "$skip": skip})
            chunk = data.get("value", [])
            rows += chunk
            if len(chunk) < page_size:
                return rows
            skip += page_size

    # ------------------------------------------------------------------ каталог
    def _load_units(self) -> dict[str, str]:
        if self._units is None:
            c = self.map["catalog"]
            self._units = {}
            if c.get("unit_entity"):
                try:
                    for r in self._get_all(c["unit_entity"]):
                        self._units[r["Ref_Key"]] = str(r.get(c.get("unit_name", "Description"), "шт"))
                except BackendError:
                    pass  # одиниці — другорядні, не ламаємо синхронізацію
        return self._units

    def list_products(self) -> list[CatalogItem]:
        c = self.map["catalog"]
        params = {"$filter": c["filter"]} if c.get("filter") else {}
        units = self._load_units()
        items = []
        for r in self._get_all(c["entity"], params, c.get("page_size", 500)):
            pid = r[c["id"]]
            unit_ref = r.get(c.get("unit_ref") or "", None)
            if unit_ref:
                self._unit_refs[pid] = unit_ref
            items.append(
                CatalogItem(
                    id=pid,
                    name=str(r.get(c["name"], "")).strip(),
                    unit=units.get(unit_ref, "шт"),
                    barcode=(r.get(c["barcode"]) or None) if c.get("barcode") else None,
                    sku=(r.get(c["sku"]) or None) if c.get("sku") else None,
                    brand=(r.get(c["brand"]) or None) if c.get("brand") else None,
                )
            )
        return items

    def create_product(self, item: CatalogItem) -> str | None:
        cfg = self.map["create_product"]
        if not cfg.get("enabled"):
            return None
        c = self.map["catalog"]
        body = {c["name"]: item.name, **cfg.get("extra", {})}
        if item.sku and c.get("sku"):
            body[c["sku"]] = item.sku
        return self._request("POST", c["entity"], json=body)[c["id"]]

    # ------------------------------------------------------------------ контрагенти
    def find_supplier(self, edrpou: str | None, name: str | None) -> str | None:
        c = self.map["counterparties"]
        conds = []
        if edrpou and c.get("edrpou"):
            conds.append(f"{c['edrpou']} eq '{_lit(edrpou)}'")
        if name:
            conds.append(f"{c['name']} eq '{_lit(name)}'")
        for cond in conds:  # спочатку ЄДРПОУ (надійніше), потім точна назва
            rows = self._request("GET", c["entity"], params={"$filter": cond, "$top": 2}).get("value", [])
            if len(rows) == 1:
                return rows[0][c["id"]]
        return None

    # ------------------------------------------------------------------ залишки та рух
    def get_stock(self) -> dict[str, float]:
        s = self.map["stock"]
        stock: dict[str, float] = {}
        for r in self._get_all(s["entity"]):
            pid = r.get(s["product"])
            if pid:
                stock[pid] = stock.get(pid, 0.0) + float(r.get(s["qty"]) or 0)
        return stock

    def get_movements(self, since: datetime) -> list[MovementRecord]:
        m = self.map["movements"]
        flt = f"{m['period']} ge datetime'{since.strftime('%Y-%m-%dT%H:%M:%S')}'"
        out = []
        for r in self._get_all(m["entity"], {"$filter": flt}):
            qty = float(r.get(m["qty"]) or 0)
            expense = r.get(m["record_type"]) == m["expense_value"]
            out.append(
                MovementRecord(
                    product_id=r[m["product"]],
                    qty=-abs(qty) if expense else abs(qty),
                    kind=SALE if expense else RECEIPT,
                    occurred_at=datetime.fromisoformat(str(r[m["period"]])[:19]),
                )
            )
        return out

    # ------------------------------------------------------------------ документ приходу
    def _marker(self, invoice_id: int) -> str:
        return f"warehouse-ai#{invoice_id}"

    def _unit_key(self, product_id: str) -> str | None:
        if product_id not in self._unit_refs:
            c = self.map["catalog"]
            row = self._request("GET", f"{c['entity']}(guid'{product_id}')")
            self._unit_refs[product_id] = row.get(c.get("unit_ref") or "")
        return self._unit_refs[product_id]

    def create_receipt(self, doc: ReceiptDoc) -> str:
        r = self.map["receipt"]
        marker = self._marker(doc.local_invoice_id)

        # ідемпотентність
        found = self._request(
            "GET", r["entity"], params={"$filter": f"substringof('{marker}',{r['comment']})", "$top": 1}
        ).get("value", [])
        if found:
            return found[0]["Ref_Key"]

        supplier = doc.supplier_external_id or self.find_supplier(doc.supplier_edrpou, doc.supplier_name)
        if not supplier:
            raise BackendError(
                f"Постачальника «{doc.supplier_name or doc.supplier_edrpou}» не знайдено в 1С — створіть контрагента "
                "(пошук за ЄДРПОУ або точною назвою) і повторіть відправку"
            )
        if not doc.lines:
            raise BackendError("Немає рядків для документа")

        lm = r["line"]
        lines = []
        for i, ln in enumerate(doc.lines, 1):
            row = {"LineNumber": str(i), lm["product"]: ln.product_id, lm["qty"]: ln.qty}
            if ln.price is not None:
                row[lm["price"]] = ln.price
            if ln.amount is not None:
                row[lm["amount"]] = ln.amount
            if lm.get("unit"):
                row[lm["unit"]] = self._unit_key(ln.product_id)
            lines.append(row)

        comment = f"{marker} | накладна постачальника № {doc.number or '—'}"
        body: dict = {
            r["date"]: f"{doc.doc_date.isoformat()}T00:00:00",
            r["supplier"]: supplier,
            r["comment"]: comment,
            "Posted": bool(r.get("post", False)),
            r["lines_table"]: lines,
            **r.get("extra", {}),
        }
        if self.org_key:
            body[r["organization"]] = self.org_key
        if self.wh_key:
            body[r["warehouse"]] = self.wh_key
        return self._request("POST", r["entity"], json=body)["Ref_Key"]

    # ------------------------------------------------------------------ діагностика (для warehouse onec-discover)
    def ping(self) -> bool:
        """Перевірка з'єднання й автентифікації."""
        try:
            r = self.http.get(f"{self.root}/", params={"$format": "json"})
        except httpx.HTTPError as exc:
            raise BackendError(f"1С недоступна: {exc}") from exc
        if r.status_code in (401, 403):
            raise BackendError("1С відхилила логін/пароль (або користувачу не дозволено OData)")
        if r.status_code >= 400:
            raise BackendError(f"1С відповіла {r.status_code}: {r.text[:200]}")
        return True

    def metadata(self) -> str:
        url = f"{self.root}/$metadata"
        try:
            r = self.http.get(url)
        except httpx.HTTPError as exc:
            raise BackendError(f"1С недоступна: {exc}") from exc
        if r.status_code >= 400:
            raise BackendError(f"1С відповіла {r.status_code}: {r.text[:300]}")
        return r.text

    @staticmethod
    def parse_metadata(xml_text: str) -> dict[str, list[str]]:
        """{ім'я_сутності: [реквізити]} з $metadata."""
        root = ET.fromstring(xml_text)
        result: dict[str, list[str]] = {}
        for et in root.findall(".//{*}EntityType"):
            result[et.get("Name", "")] = [p.get("Name", "") for p in et.findall("{*}Property")]
        return result

    @staticmethod
    def suggest_mapping(entities: dict[str, list[str]]) -> dict[str, list[str]]:
        """Які сутності схожі на потрібні нам (для підказки користувачу)."""
        patterns = {
            "catalog (номенклатура)": r"^Catalog_(Номенклатур|Товар|Nomenclature)",
            "counterparties (контрагенти)": r"^Catalog_(Контрагент|Counterpart)",
            "receipt (поступлення)": r"^Document_(Поступлен|Прихід|Надходжен|ПриходнаяНакладная|ReceiptOfGoods)",
            "stock/movements (регістр залишків)": r"^AccumulationRegister_(ТоварыНаСкладах|Товар|Запас|GoodsInWarehouses)",
        }
        return {
            label: sorted(n for n in entities if re.search(rx, n) and "_" in n and not n.endswith("_Товары"))
            for label, rx in patterns.items()
        }
