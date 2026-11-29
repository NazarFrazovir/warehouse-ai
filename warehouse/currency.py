"""Валюти накладної: гривня, євро, долар."""

from __future__ import annotations

CURRENCIES = {"UAH": "₴", "EUR": "€", "USD": "$"}

_ALIASES = {
    "uah": "UAH", "грн": "UAH", "грн.": "UAH", "₴": "UAH", "hrn": "UAH", "гривня": "UAH", "гривні": "UAH", "гривень": "UAH",
    "eur": "EUR", "€": "EUR", "євро": "EUR", "euro": "EUR", "eu": "EUR",
    "usd": "USD", "$": "USD", "долар": "USD", "дол": "USD", "дол.": "USD", "долари": "USD", "доларів": "USD", "us$": "USD",
}


def normalize_currency(value) -> str | None:
    """'€' / 'євро' / 'eur' → 'EUR'. Порожнє → 'UAH' (типове для української накладної). Невідоме → None."""
    s = str(value or "").strip().lower()
    if not s:
        return "UAH"
    return _ALIASES.get(s)


def symbol(code: str | None) -> str:
    return CURRENCIES.get(code or "UAH", code or "")
