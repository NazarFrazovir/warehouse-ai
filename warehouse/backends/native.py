"""Власний облік: каталог і рух товарів живуть у нашій БД."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import RECEIPT, Product, StockMovement
from .base import BackendError, CatalogItem, InventoryBackend, MovementRecord, ReceiptDoc


class NativeBackend(InventoryBackend):
    name = "native"
    catalog_is_external = False

    def __init__(self, session: Session):
        self.session = session

    def id_of(self, product) -> str:
        return str(product.id)

    def list_products(self) -> list[CatalogItem]:
        rows = self.session.scalars(select(Product).where(Product.active.is_(True))).all()
        return [CatalogItem(str(p.id), p.name, p.unit, p.barcode, p.sku, p.brand, p.category) for p in rows]

    def get_stock(self) -> dict[str, float]:
        rows = self.session.execute(
            select(StockMovement.product_id, func.coalesce(func.sum(StockMovement.qty), 0.0)).group_by(
                StockMovement.product_id
            )
        ).all()
        return {str(pid): float(qty) for pid, qty in rows}

    def get_movements(self, since: datetime) -> list[MovementRecord]:
        rows = self.session.scalars(select(StockMovement).where(StockMovement.occurred_at >= since)).all()
        return [MovementRecord(str(m.product_id), m.qty, m.kind, m.occurred_at, m.unit_price) for m in rows]

    def create_receipt(self, doc: ReceiptDoc) -> str:
        # Ідемпотентність: повторне підтвердження тієї ж накладної не дублює рух
        exists = self.session.scalar(
            select(func.count()).select_from(StockMovement).where(StockMovement.invoice_id == doc.local_invoice_id)
        )
        if exists:
            return f"native-{doc.local_invoice_id}"
        if not doc.lines:
            raise BackendError("Немає рядків для приходу")
        occurred = datetime.combine(doc.doc_date, datetime.min.time())
        for ln in doc.lines:
            self.session.add(
                StockMovement(
                    product_id=int(ln.product_id),
                    qty=ln.qty,
                    kind=RECEIPT,
                    unit_price=ln.price,
                    occurred_at=occurred,
                    invoice_id=doc.local_invoice_id,
                    note=f"Накладна {doc.number or doc.local_invoice_id}",
                )
            )
        self.session.flush()
        return f"native-{doc.local_invoice_id}"
