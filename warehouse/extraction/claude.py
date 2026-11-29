"""Розпізнавання накладної через Claude (vision + структурований JSON-вивід).

OCR і структурування робить одна модель: вона бачить фото цілком (таблиця, штампи, рукописні правки),
тому надійніша за конвеєр «Tesseract → регулярки».
"""

from __future__ import annotations

import base64
from datetime import date

from ..llm import call_json, explain_api_error, nullable  # noqa: F401  (explain_api_error — для зворотної сумісності)
from ..schemas import ExtractedInvoice
from .base import ExtractionError

SYSTEM_PROMPT = """You extract data from photos/scans of supplier invoices (видаткова накладна, \
товарно-транспортна накладна, рахунок-фактура) used by shops, workshops, auto-parts stores, building-supply and other small businesses in Ukraine \
(the goods can be anything: groceries, car parts, tools, clothing, chemicals ...). \
Documents are in Ukrainian or Russian, may be skewed, crumpled or photographed at an angle.

Rules:
- Copy product names EXACTLY as printed (do not translate, expand abbreviations or fix typos).
- Numbers: decimal comma → dot, no thousand separators. Never invent a number you cannot read; use null.
- One invoice row = one item in `lines`. Skip header, subtotal, VAT summary and signature rows.
- `price` is the unit price as printed; `amount` is the line total as printed. Do not compute them yourself.
- `supplier_*` is the party that SELLS/ships the goods (постачальник/продавець), not the buyer (покупець/одержувач).
- `supplier_edrpou`: the supplier's ЄДРПОУ (8 digits) or ІПН/РНОКПП if that is all that is shown.
- `unit`: the printed unit (шт, кг, л, уп, ящ ...). Keep it exactly as printed; do not convert quantities.
- `pack_qty`: ONLY if the document itself states how many pieces are in one package/box (e.g. «ящ 12 шт», «уп. 6×0,5л»,
  a column «Кількість в упаковці»). Never guess it; use null when not printed.
- Codes and brand: tables often have separate columns such as «Код», «Артикул», «Бренд/Виробник». Put the code of the row
  into `supplier_sku` (the column named Код / Арт. / Номер) and, if there is a SECOND code column (e.g. both the supplier's code
  and the manufacturer's article), put the manufacturer's number into `article`. Keep digits, dots and spaces exactly as printed
  ("3 397 014 615"). Put the brand column into `brand`, and do NOT repeat it inside `name`. Columns like «Група» or
  «Застосовність» (vehicle model, category) are not part of the product name or code - ignore them unless they are the only
  description available.
- `currency`: ISO code of the invoice currency. Look at symbols and headers (₴, грн → UAH; €, євро → EUR; $, дол. → USD,
  e.g. a column header «Ціна, EUR»). If nothing is stated, use UAH.
- date → ISO format YYYY-MM-DD."""

def _line_schema() -> dict:
    props = {
        "name": {"type": "string", "description": "Product name exactly as printed"},
        "supplier_sku": nullable("string", "Code/article column of the row (Код, Арт.)"),
        "article": nullable("string", "Manufacturer article if a second code column exists"),
        "brand": nullable("string", "Brand/manufacturer column (Бренд, Виробник)"),
        "barcode": nullable("string"),
        "unit": nullable("string"),
        "pack_qty": nullable("number", "Items per package if printed, e.g. 12 for «ящ (12 шт)» or «уп. 6×0.5л»; null if not stated"),
        "quantity": {"type": "number"},
        "price": nullable("number", "Unit price as printed"),
        "amount": nullable("number", "Line total as printed"),
        "vat_rate": nullable("number", "VAT %, e.g. 20"),
    }
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_INVOICE_PROPS = {
    "supplier_name": nullable("string"),
    "supplier_edrpou": nullable("string"),
    "number": nullable("string", "Invoice number"),
    "date": nullable("string", "YYYY-MM-DD"),
    "currency": {"type": "string", "description": "UAH, EUR or USD (UAH if not stated)"},
    "total": nullable("number", "Grand total as printed (Разом / До сплати)"),
    "lines": {"type": "array", "items": _line_schema()},
}

# Усі поля обов'язкові (відсутнє значення = null), additionalProperties: false — вимоги structured outputs.
INVOICE_SCHEMA = {
    "type": "object",
    "properties": _INVOICE_PROPS,
    "required": list(_INVOICE_PROPS),
    "additionalProperties": False,
}


class ClaudeExtractor:
    def __init__(self, api_key: str | None, model: str, client=None):
        if client is None:
            if not api_key:
                raise ExtractionError("Не задано ANTHROPIC_API_KEY (або використайте EXTRACTOR=mock для демо)")
            import anthropic

            client = anthropic.Anthropic(api_key=api_key, max_retries=3, timeout=180)
        self.client = client
        self.model = model

    def extract(self, data: bytes, media_type: str) -> ExtractedInvoice:
        b64 = base64.standard_b64encode(data).decode()
        kind = "document" if media_type == "application/pdf" else "image"
        block = {"type": kind, "source": {"type": "base64", "media_type": media_type, "data": b64}}

        payload = call_json(
            self.client,
            model=self.model,
            schema=INVOICE_SCHEMA,
            system=SYSTEM_PROMPT,
            content=[block, {"type": "text", "text": "Extract this invoice as JSON."}],
        )
        try:
            return ExtractedInvoice.model_validate(payload)
        except Exception as exc:
            raise ExtractionError(f"Модель повернула некоректну структуру: {exc}") from exc


class MockExtractor:
    """Демо без API-ключа: завжди повертає одну й ту саму накладну (різні назви, як у житті)."""

    is_demo = True

    def extract(self, data: bytes, media_type: str) -> ExtractedInvoice:
        return ExtractedInvoice.model_validate(
            {
                "supplier_name": 'ТОВ "Галичина-Опт"',
                "supplier_edrpou": "12345678",
                "number": "РН-0001234",
                "date": date.today().isoformat(),
                "total": 1473.6,
                "lines": [
                    {"name": "мол. галич. 2.5 0,9л", "unit": "шт", "quantity": 24, "price": 38.5, "amount": 924.0},
                    {"name": "Йогурт Яготин. пит. полун. 290г", "unit": "шт", "quantity": 12, "price": 22.8, "amount": 273.6},
                    {"name": "Сир кисломолочний 9% 360г", "unit": "шт", "quantity": 10, "price": 27.6, "amount": 276.0},
                ],
            }
        )


def build_extractor(settings) -> "ClaudeExtractor | MockExtractor":
    if settings.extractor == "mock":
        return MockExtractor()
    return ClaudeExtractor(settings.anthropic_api_key, settings.anthropic_model)
