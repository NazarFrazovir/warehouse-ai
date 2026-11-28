from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..matching.normalize import parse_name
from ..models import Product
from .base import InventoryBackend
from .native import NativeBackend
from .onec_file import OneCFileBackend
from .onec_odata import OneCODataBackend, load_mapping


def build_backend(settings: Settings, session: Session) -> InventoryBackend:
    if settings.backend == "native":
        return NativeBackend(session)
    if settings.backend == "onec_odata":
        return OneCODataBackend(
            base_url=settings.onec_base_url,
            user=settings.onec_user,
            password=settings.onec_password,
            mapping=load_mapping(settings.onec_mapping_file),
            organization_key=settings.onec_organization_key,
            warehouse_key=settings.onec_warehouse_key,
            verify_ssl=settings.onec_verify_ssl,
        )
    if settings.backend == "onec_file":
        return OneCFileBackend(settings.onec_exchange_dir)
    raise ValueError(f"Невідомий BACKEND: {settings.backend}")


def sync_catalog(session: Session, backend: InventoryBackend) -> dict[str, int]:
    """Підтягує каталог із зовнішньої системи (1С) в локальну таблицю товарів.

    Локальна таблиця — це кеш для швидкого зіставлення; майстер-копія в 1С. Зв'язок — Product.external_id.
    Товари, яких більше немає в 1С (або помічені на видалення), деактивуються, але не видаляються
    (на них можуть посилатись старі накладні й аліаси).
    """
    if not backend.catalog_is_external:
        return {"created": 0, "updated": 0, "deactivated": 0}

    items = backend.list_products()
    existing = {p.external_id: p for p in session.scalars(select(Product).where(Product.external_id.is_not(None)))}
    created = updated = 0
    for it in items:
        norm = parse_name(it.name).norm
        p = existing.get(it.id)
        if p is None:
            session.add(
                Product(name=it.name, norm_name=norm, unit=it.unit, barcode=it.barcode, sku=it.sku,
                        category=it.category, external_id=it.id)
            )
            created += 1
        else:
            changed = (p.name, p.unit, p.barcode, p.sku, p.active) != (it.name, it.unit, it.barcode, it.sku, True)
            p.name, p.norm_name, p.unit, p.barcode, p.sku, p.active = it.name, norm, it.unit, it.barcode, it.sku, True
            updated += int(changed)
    seen = {it.id for it in items}
    deactivated = 0
    for ext_id, p in existing.items():
        if ext_id not in seen and p.active:
            p.active = False
            deactivated += 1
    session.commit()
    return {"created": created, "updated": updated, "deactivated": deactivated}
