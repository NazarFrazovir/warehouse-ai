"""Файловий обмін з 1С — запасний варіант, коли OData недоступний (стара версія, база не опублікована, політика безпеки).

Каталог обміну:
  in/catalog.csv   (1С → ми)   id;name;unit;barcode;sku[;brand]
  in/stock.csv     (1С → ми)   id;qty
  in/movements.csv (1С → ми)   id;qty;date;kind           (необов'язково; kind: sale|receipt|writeoff)
  out/receipt_<N>.csv (ми → 1С) один файл на накладну, рядок на товар

Кодування UTF-8 (з BOM або без), роздільник «;», десятковий роздільник — крапка або кома.
CSV такого вигляду завантажується стандартною обробкою «Завантаження даних з табличного документа»
або короткою обробкою-імпортером на стороні 1С.
"""

from __future__ import annotations

import csv
import os
from datetime import datetime
from pathlib import Path

from .base import BackendError, CatalogItem, InventoryBackend, MovementRecord, ReceiptDoc


def _num(s: str) -> float:
    return float(str(s).strip().replace(" ", "").replace(" ", "").replace(",", ".") or 0)


class OneCFileBackend(InventoryBackend):
    name = "onec_file"
    catalog_is_external = True

    def __init__(self, exchange_dir: str):
        self.root = Path(exchange_dir)
        (self.root / "in").mkdir(parents=True, exist_ok=True)
        (self.root / "out").mkdir(parents=True, exist_ok=True)

    def _read(self, name: str, required: bool = True) -> list[dict[str, str]]:
        path = self.root / "in" / name
        if not path.exists():
            if required:
                raise BackendError(f"Немає файлу {path} — вивантажте його з 1С")
            return []
        with path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f, delimiter=";"))

    def list_products(self) -> list[CatalogItem]:
        return [
            CatalogItem(
                id=r["id"].strip(),
                name=r["name"].strip(),
                unit=(r.get("unit") or "шт").strip(),
                barcode=(r.get("barcode") or "").strip() or None,
                sku=(r.get("sku") or "").strip() or None,
                brand=(r.get("brand") or "").strip() or None,
            )
            for r in self._read("catalog.csv")
        ]

    def get_stock(self) -> dict[str, float]:
        stock: dict[str, float] = {}
        for r in self._read("stock.csv"):
            stock[r["id"].strip()] = stock.get(r["id"].strip(), 0.0) + _num(r["qty"])
        return stock

    def get_movements(self, since: datetime) -> list[MovementRecord]:
        out = []
        for r in self._read("movements.csv", required=False):
            when = datetime.fromisoformat(r["date"].strip()[:19])
            if when >= since:
                qty = _num(r["qty"])
                kind = (r.get("kind") or ("receipt" if qty > 0 else "sale")).strip()
                out.append(MovementRecord(r["id"].strip(), qty, kind, when))
        return out

    def create_receipt(self, doc: ReceiptDoc) -> str:
        if not doc.lines:
            raise BackendError("Немає рядків для документа")
        name = f"receipt_{doc.local_invoice_id}.csv"
        path = self.root / "out" / name
        if path.exists():  # ідемпотентність
            return name
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["doc_id", "date", "number", "supplier", "edrpou", "product_id", "qty", "price", "amount"])
            for ln in doc.lines:
                w.writerow(
                    [
                        doc.local_invoice_id, doc.doc_date.isoformat(), doc.number or "", doc.supplier_name or "",
                        doc.supplier_edrpou or "", ln.product_id, ln.qty,
                        "" if ln.price is None else ln.price, "" if ln.amount is None else ln.amount,
                    ]
                )
        os.replace(tmp, path)  # атомарно: 1С ніколи не побачить напівзаписаний файл
        return name
