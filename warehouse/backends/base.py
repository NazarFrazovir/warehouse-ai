"""Єдиний інтерфейс до системи обліку.

Ядро (розпізнавання, зіставлення, алерти, звіти) знає тільки про InventoryBackend.
Що за ним — власна БД чи 1С/BAS — визначається налаштуванням BACKEND.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime


class BackendError(RuntimeError):
    """Помилка зовнішньої системи (1С недоступна, не знайдено контрагента тощо)."""


@dataclass
class CatalogItem:
    id: str                      # ідентифікатор у бекенді (Ref_Key в 1С)
    name: str
    unit: str = "шт"
    barcode: str | None = None
    sku: str | None = None
    brand: str | None = None
    category: str | None = None


@dataclass
class MovementRecord:
    product_id: str              # ідентифікатор у бекенді
    qty: float                   # зі знаком
    kind: str                    # receipt | sale | writeoff | adjustment
    occurred_at: datetime
    unit_price: float | None = None


@dataclass
class ReceiptLine:
    product_id: str              # ідентифікатор у бекенді
    qty: float
    price: float | None
    amount: float | None = None
    unit: str | None = None


@dataclass
class ReceiptDoc:
    local_invoice_id: int        # для ідемпотентності та коментаря в документі
    number: str | None
    doc_date: date
    supplier_name: str | None
    supplier_edrpou: str | None
    supplier_external_id: str | None
    lines: list[ReceiptLine] = field(default_factory=list)
    currency: str = "UAH"


class InventoryBackend(ABC):
    name: str = "base"
    #: чи є каталог у бекенді «майстром» (1С): тоді його треба синхронізувати локально
    catalog_is_external: bool = False

    @abstractmethod
    def list_products(self) -> list[CatalogItem]: ...

    @abstractmethod
    def get_stock(self) -> dict[str, float]:
        """Поточні залишки: {backend_product_id: qty}."""

    @abstractmethod
    def get_movements(self, since: datetime) -> list[MovementRecord]: ...

    @abstractmethod
    def create_receipt(self, doc: ReceiptDoc) -> str:
        """Створює прихідний документ. Повертає його ідентифікатор у бекенді."""

    def create_product(self, item: CatalogItem) -> str | None:
        """Створює товар у бекенді. None = бекенд не вміє/не дозволено (товар лишається лише локально)."""
        return None

    def find_supplier(self, edrpou: str | None, name: str | None) -> str | None:
        """Ідентифікатор постачальника у бекенді (для 1С — Ref_Key контрагента)."""
        return None

    def id_of(self, product) -> str | None:
        """Ідентифікатор локального Product у бекенді."""
        return product.external_id
