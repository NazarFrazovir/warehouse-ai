"""Одиниці виміру та стандартні перерахунки.

Накладна може бути в «ящиках» чи «упаковках», а облік — у штуках. Тут — лише детермінована частина:
що можна перерахувати автоматично (кг ↔ г, л ↔ мл, дюжина → 12 шт), а що потребує фасування від людини
(1 ящ = ? шт). Фасування, яке вже підтверджували, зберігається окремо (services/factors.py).
"""

from __future__ import annotations

from dataclasses import dataclass

# синоніми → канонічна одиниця
_ALIASES = {
    "шт": "шт", "штук": "шт", "штука": "шт", "pcs": "шт", "pc": "шт", "бут": "шт", "пляш": "шт", "пляшка": "шт",
    "бан": "шт", "банка": "шт", "рул": "шт", "рулон": "шт",
    "ящ": "ящ", "ящик": "ящ", "уп": "уп", "упак": "уп", "упаковка": "уп", "пач": "пач", "пачка": "пач",
    "кор": "кор", "коробка": "кор", "пак": "пак", "пакет": "пак", "блок": "блок", "набір": "набір",
    "комплект": "комплект", "компл": "комплект", "мішок": "мішок", "меш": "мішок", "палета": "палета",
    "кг": "кг", "kg": "кг", "г": "г", "гр": "г", "g": "г", "т": "т", "ц": "ц",
    "л": "л", "l": "л", "мл": "мл", "ml": "мл",
    "пара": "пара", "пар": "пара", "дюжина": "дюжина", "дюж": "дюжина", "десяток": "десяток",
}
MASS = {"кг": 1.0, "г": 0.001, "т": 1000.0, "ц": 100.0}
VOLUME = {"л": 1.0, "мл": 0.001}
FIXED = {"пара": 2.0, "дюжина": 12.0, "десяток": 10.0}                # відомі «кількісні» одиниці, в штуках
PACKS = {"ящ", "уп", "пач", "кор", "пак", "блок", "набір", "комплект", "мішок", "палета"}   # потребують фасування


def norm_unit(unit: str | None) -> str:
    u = (unit or "").lower().strip().strip(".").strip()
    return _ALIASES.get(u, u)


def family(unit: str | None) -> str | None:
    """piece | mass | volume | fixed | pack | None (невідома — не чіпаємо)."""
    u = norm_unit(unit)
    if not u:
        return None
    if u == "шт":
        return "piece"
    if u in MASS:
        return "mass"
    if u in VOLUME:
        return "volume"
    if u in FIXED:
        return "fixed"
    if u in PACKS:
        return "pack"
    return None


@dataclass
class FactorResolution:
    """factor — скільки одиниць ОБЛІКУ в одній одиниці НАКЛАДНОЇ (1 ящ = 12 шт → 12)."""

    factor: float | None
    source: str | None      # std | learned | other_supplier | extracted | manual | None
    needed: bool            # true: людина має підтвердити/вказати фасування


def standard_factor(invoice_unit: str | None, product_unit: str | None) -> FactorResolution | None:
    """Детермінований перерахунок, або None, якщо потрібне фасування від людини."""
    iu, pu = norm_unit(invoice_unit), norm_unit(product_unit)
    if not iu or iu == pu:
        return FactorResolution(1.0, None, False)
    fi, fp = family(iu), family(pu)
    if fi is None:                                               # невідома одиниця в накладній — довіряємо обліку
        return FactorResolution(1.0, None, False)
    if fi == fp == "mass":
        return FactorResolution(MASS[iu] / MASS[pu], "std", False)
    if fi == fp == "volume":
        return FactorResolution(VOLUME[iu] / VOLUME[pu], "std", False)
    if fi == "fixed" and pu == "шт":
        return FactorResolution(FIXED[iu], "std", False)
    if {fi, fp} == {"piece", "volume"}:                          # «шт» проти «л»: фасована рідина, у житті буденне
        return FactorResolution(1.0, None, False)
    return None


def pack_warning(invoice_unit: str | None, product_unit: str | None, res: FactorResolution) -> str:
    iu, pu = norm_unit(invoice_unit) or "?", norm_unit(product_unit) or "?"
    if res.source == "extracted" and res.factor is not None:
        return f"Фасування «1 {iu} = {res.factor:g} {pu}» взято з накладної — перевірте"
    if res.source == "other_supplier" and res.factor is not None:
        return f"У іншого постачальника 1 {iu} = {res.factor:g} {pu} — підтвердіть для цього"
    return f"Накладна в «{iu}», облік у «{pu}» — вкажіть, скільки {pu} в 1 {iu}"
