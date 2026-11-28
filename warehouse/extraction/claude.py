"""Розпізнавання накладної через Claude (vision + примусовий structured output через tool use).

OCR і структурування робить одна модель: вона бачить фото цілком (таблиця, штампи, рукописні правки),
тому надійніша за конвеєр «Tesseract → регулярки».
"""

from __future__ import annotations

import base64
from datetime import date

import anthropic

from ..schemas import ExtractedInvoice
from .base import ExtractionError

TOOL_NAME = "record_invoice"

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
- `unit`: the printed unit (шт, кг, л, уп, ящ ...).
- Codes and brand: tables often have separate columns such as «Код», «Артикул», «Бренд/Виробник». Put the code of the row
  into `supplier_sku` (the column named Код / Арт. / Номер) and, if there is a SECOND code column (e.g. both the supplier's code
  and the manufacturer's article), put the manufacturer's number into `article`. Keep digits, dots and spaces exactly as printed
  ("3 397 014 615"). Put the brand column into `brand`, and do NOT repeat it inside `name`. Columns like «Група» or
  «Застосовність» (vehicle model, category) are not part of the product name or code - ignore them unless they are the only
  description available.
- date → ISO format YYYY-MM-DD."""

TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "supplier_name": {"type": ["string", "null"]},
        "supplier_edrpou": {"type": ["string", "null"]},
        "number": {"type": ["string", "null"], "description": "Invoice number"},
        "date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
        "currency": {"type": "string", "default": "UAH"},
        "total": {"type": ["number", "null"], "description": "Grand total as printed (Разом / До сплати)"},
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "supplier_sku": {"type": ["string", "null"], "description": "Code/article column of the row (Код, Арт.)"},
                    "article": {"type": ["string", "null"], "description": "Manufacturer article if a second code column exists"},
                    "brand": {"type": ["string", "null"], "description": "Brand/manufacturer column (Бренд, Виробник)"},
                    "barcode": {"type": ["string", "null"]},
                    "unit": {"type": ["string", "null"]},
                    "quantity": {"type": "number"},
                    "price": {"type": ["number", "null"]},
                    "amount": {"type": ["number", "null"]},
                    "vat_rate": {"type": ["number", "null"], "description": "VAT %, e.g. 20"},
                },
                "required": ["name", "quantity"],
            },
        },
    },
    "required": ["lines"],
}


def explain_api_error(exc: Exception, model: str = "") -> str:
    """Перетворює помилку Anthropic API на пораду, що робити (а не «Internal Server Error»)."""
    if isinstance(exc, anthropic.APITimeoutError):
        return "Anthropic API не відповів вчасно — спробуйте ще раз (або надішліть менше/легше фото)"
    if isinstance(exc, anthropic.APIConnectionError):
        return "Немає з'єднання з api.anthropic.com — перевірте інтернет, VPN/проксі та фаєрвол"
    status = getattr(exc, "status_code", None)
    detail = getattr(exc, "message", None) or str(exc)
    low = detail.lower()
    if status == 401:
        return "Anthropic відхилив ключ API (401). Перевірте ANTHROPIC_API_KEY у файлі .env: без пробілів і лапок, ключ має починатись із sk-ant-"
    if status == 403:
        return f"Ключу API заборонено доступ (403): {detail}"
    if status == 400 and ("credit balance" in low or "billing" in low):
        return "На балансі Anthropic API закінчились кошти. Поповніть баланс: Console → Plans & Billing"
    if status == 404:
        return f"Модель «{model}» недоступна для цього ключа (404). Змініть ANTHROPIC_MODEL у .env"
    if status == 413:
        return "Файл завеликий для API — зробіть фото меншого розміру"
    if status == 429:
        return "Перевищено ліміт запитів Anthropic API (429) — зачекайте хвилину й повторіть"
    if status and status >= 500:
        return f"Сервіс Anthropic тимчасово недоступний ({status}) — повторіть через хвилину"
    return f"Помилка Anthropic API ({status}): {detail[:300]}"


class ClaudeExtractor:
    def __init__(self, api_key: str | None, model: str, client=None):
        if client is None:
            if not api_key:
                raise ExtractionError("Не задано ANTHROPIC_API_KEY (або використайте EXTRACTOR=mock для демо)")
            import anthropic

            client = anthropic.Anthropic(api_key=api_key, max_retries=3, timeout=120)
        self.client = client
        self.model = model

    def extract(self, data: bytes, media_type: str) -> ExtractedInvoice:
        b64 = base64.standard_b64encode(data).decode()
        if media_type == "application/pdf":
            block = {"type": "document", "source": {"type": "base64", "media_type": media_type, "data": b64}}
        else:
            block = {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}}

        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=8000,
                system=SYSTEM_PROMPT,
                tools=[{"name": TOOL_NAME, "description": "Record the extracted invoice", "input_schema": TOOL_SCHEMA}],
                tool_choice={"type": "tool", "name": TOOL_NAME},
                messages=[
                    {
                        "role": "user",
                        "content": [block, {"type": "text", "text": "Extract this invoice."}],
                    }
                ],
            )
        except anthropic.APIError as exc:
            raise ExtractionError(explain_api_error(exc, self.model)) from exc
        for part in response.content:
            if getattr(part, "type", None) == "tool_use" and part.name == TOOL_NAME:
                try:
                    return ExtractedInvoice.model_validate(part.input)
                except Exception as exc:
                    raise ExtractionError(f"Модель повернула некоректну структуру: {exc}") from exc
        raise ExtractionError("Модель не повернула результат розпізнавання")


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
