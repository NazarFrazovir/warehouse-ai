"""Фасування, яке система запам'ятовує: «товар + постачальник + одиниця накладної → скільки одиниць обліку»."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Product, UnitFactor
from ..units import FactorResolution, family, norm_unit, standard_factor


def resolve_factor(
    session: Session, invoice_unit: str | None, product: Product, supplier_id: int | None, pack_qty: float | None = None
) -> FactorResolution:
    """Як перерахувати кількість рядка в одиницю обліку товару.

    Автоматично (needed=False) — лише стандартні перерахунки й фасування, підтверджене для ЦЬОГО постачальника.
    Усе інше — підказка, яку людина має підтвердити: система не вгадує мовчки, бо помилка тут псує залишок.
    """
    std = standard_factor(invoice_unit, product.unit)
    if std is not None:
        return std

    iu = norm_unit(invoice_unit)
    sup_cond = UnitFactor.supplier_id.is_(None) if supplier_id is None else UnitFactor.supplier_id == supplier_id
    exact = session.scalar(select(UnitFactor).where(UnitFactor.product_id == product.id, UnitFactor.unit_norm == iu, sup_cond))
    if exact:
        return FactorResolution(exact.factor, "learned", False)

    others = {round(f.factor, 6) for f in session.scalars(
        select(UnitFactor).where(UnitFactor.product_id == product.id, UnitFactor.unit_norm == iu))}
    if len(others) == 1:                                           # відоме в іншого постачальника — лише підказка
        return FactorResolution(others.pop(), "other_supplier", True)
    if pack_qty and pack_qty > 0 and family(iu) == "pack" and family(product.unit) in ("piece", "fixed", None):
        return FactorResolution(float(pack_qty), "extracted", True)   # прочитано з накладної — теж лише підказка
    return FactorResolution(None, None, True)


def learn_factor(session: Session, product_id: int, supplier_id: int | None, invoice_unit: str | None, factor: float) -> None:
    iu = norm_unit(invoice_unit)
    if not iu or factor is None or factor <= 0:
        return
    sup_cond = UnitFactor.supplier_id.is_(None) if supplier_id is None else UnitFactor.supplier_id == supplier_id
    row = session.scalar(select(UnitFactor).where(UnitFactor.product_id == product_id, UnitFactor.unit_norm == iu, sup_cond))
    if row:
        row.factor = factor              # виправлення користувача має пріоритет
        row.times_confirmed += 1
    else:
        session.add(UnitFactor(product_id=product_id, supplier_id=supplier_id, unit_norm=iu, factor=factor))
