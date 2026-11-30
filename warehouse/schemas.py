"""Pydantic-схеми: те, що повертає розпізнавання, та DTO для API."""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, Field, field_validator


def _to_float(v):
    """LLM інколи повертає '1 234,50' замість числа."""
    if v is None or isinstance(v, (int, float)):
        return v
    s = str(v).replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


class ExtractedLine(BaseModel):
    name: str
    supplier_sku: str | None = None   # код/артикул у колонці постачальника («Код», «Арт.»)
    article: str | None = None        # окремий артикул/номер виробника, якщо є друга колонка
    brand: str | None = None          # бренд/виробник, якщо винесено в окрему колонку
    barcode: str | None = None
    unit: str | None = None
    pack_qty: float | None = None     # скільки штук в одній упаковці/ящику, якщо це надруковано
    quantity: float
    price: float | None = None
    amount: float | None = None
    vat_rate: float | None = None

    _num = field_validator("quantity", "price", "amount", "vat_rate", "pack_qty", mode="before")(_to_float)


class ExtractedInvoice(BaseModel):
    supplier_name: str | None = None
    supplier_edrpou: str | None = None
    number: str | None = None
    date: dt.date | None = None
    currency: str = "UAH"
    total: float | None = None
    lines: list[ExtractedLine] = Field(default_factory=list)

    _num = field_validator("total", mode="before")(_to_float)

    @field_validator("currency", mode="before")
    @classmethod
    def _default_currency(cls, v):
        return v or "UAH"

    @field_validator("supplier_edrpou", mode="before")
    @classmethod
    def _digits_only(cls, v):
        if v is None:
            return None
        digits = "".join(ch for ch in str(v) if ch.isdigit())
        return digits or None


class MovementIn(BaseModel):
    product_id: int
    qty: float = Field(gt=0, description="Додатне число; знак визначається видом руху")
    kind: str = Field(pattern="^(sale|writeoff|adjustment_plus|adjustment_minus)$")
    occurred_at: dt.date | None = None
    note: str | None = None
    price: float | None = Field(default=None, ge=0, description="Ціна продажу за одиницю обліку, ₴ (лише для sale; інакше — ціна товару)")


class ProductPatch(BaseModel):
    """Часткове оновлення: змінюється лише те, що передано (null для lead_time_days = «за замовчуванням»)."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    unit: str | None = Field(default=None, min_length=1, max_length=16)
    sku: str | None = Field(default=None, max_length=64)
    brand: str | None = Field(default=None, max_length=64)
    min_stock: float | None = Field(default=None, ge=0)
    lead_time_days: int | None = Field(default=None, ge=0, le=365)
    warehouse_id: int | None = None
    active: bool | None = None
    sale_price: float | None = Field(default=None, ge=0, description="Ціна продажу за одиницю обліку, ₴; null — прибрати")
    markup_pct: float | None = Field(default=None, ge=0, le=1000, description="Власна націнка, %; null — брати зі складу")


class ProductIn(BaseModel):
    name: str
    warehouse_id: int | None = None
    unit: str = "шт"
    barcode: str | None = None
    sku: str | None = None
    brand: str | None = None
    category: str | None = None
    min_stock: float = 0
    lead_time_days: int | None = None
    sale_price: float | None = Field(default=None, ge=0)
    markup_pct: float | None = Field(default=None, ge=0, le=1000)


class InvoicePatch(BaseModel):
    currency: str | None = None
    warehouse_id: int | None = None
    fx_rate: float | None = None


class WarehouseIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    color: str | None = None
    icon: str | None = Field(default=None, max_length=8)


class WarehousePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    color: str | None = None
    icon: str | None = Field(default=None, max_length=8)
    is_default: bool | None = None
    active: bool | None = None
    default_markup_pct: float | None = Field(default=None, ge=0, le=1000, description="Типова націнка складу, %; null — не змінювати")
    clear_markup: bool = False


class ConfirmIn(BaseModel):
    # line_id -> product_id | "new" | "skip"
    decisions: dict[int, int | str] = Field(default_factory=dict)
    # line_id -> скільки одиниць обліку в 1 одиниці накладної (1 ящ = 12 шт → 12)
    factors: dict[int, float] = Field(default_factory=dict)
    ack_anomalies: bool = False             # «я перевірив підозрілі моменти» — потрібно, якщо є аномалії високої серйозності
    create_missing: bool = False
