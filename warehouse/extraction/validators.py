"""Арифметична самоперевірка розпізнаної накладної.

LLM/OCR можуть помилитись в цифрах. Накладна має внутрішню надлишковість
(кількість × ціна = сума, сума рядків = разом), яку використовуємо як детектор помилок:
рядки з розбіжністю потрапляють на ручну перевірку, а не в облік.
"""

from __future__ import annotations

from ..schemas import ExtractedInvoice


def _close(a: float, b: float, rel: float = 0.01, abs_: float = 0.02) -> bool:
    return abs(a - b) <= max(abs_, rel * max(abs(a), abs(b)))


def validate_invoice(inv: ExtractedInvoice) -> tuple[ExtractedInvoice, list[str], dict[int, str]]:
    """Повертає (накладна з доповненими полями, загальні попередження, попередження по індексах рядків)."""
    warnings: list[str] = []
    line_warnings: dict[int, str] = {}

    if not inv.lines:
        warnings.append("Не знайдено жодного товарного рядка")

    for i, ln in enumerate(inv.lines):
        qty, price, amount = ln.quantity, ln.price, ln.amount
        if qty <= 0:
            line_warnings[i] = "Кількість ≤ 0"
            continue
        if price is None and amount is not None:
            ln.price = round(amount / qty, 4)  # відновлюємо ціну
        elif amount is None and price is not None:
            ln.amount = round(qty * price, 2)
        elif price is not None and amount is not None and not _close(qty * price, amount):
            line_warnings[i] = (
                f"Не сходиться арифметика: {qty:g} × {price:g} = {qty * price:.2f}, а в накладній {amount:.2f}"
            )

    if inv.total is not None and inv.lines:
        amounts = [ln.amount for ln in inv.lines if ln.amount is not None]
        if len(amounts) == len(inv.lines):
            s = sum(amounts)
            s_with_vat = sum(ln.amount * (1 + (ln.vat_rate or 0) / 100) for ln in inv.lines)  # type: ignore[operator]
            if not (_close(s, inv.total) or _close(s_with_vat, inv.total)):
                warnings.append(f"Сума рядків ({s:.2f}) не дорівнює «Разом» ({inv.total:.2f}) — перевірте розпізнавання")

    if not inv.supplier_name and not inv.supplier_edrpou:
        warnings.append("Не вдалося визначити постачальника")
    return inv, warnings, line_warnings
