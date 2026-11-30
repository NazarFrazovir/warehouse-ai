from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, event, select
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, utcnow

# Види руху товару
RECEIPT = "receipt"          # прихід за накладною
SALE = "sale"                # продаж
WRITEOFF = "writeoff"        # списання (брак, термін придатності)
ADJUSTMENT = "adjustment"    # інвентаризація (±)
OUTGOING_KINDS = (SALE, WRITEOFF)


class Warehouse(Base):
    """Склад = окремий каталог товарів зі своїми накладними й залишками (напр. «Автозапчастини», «Продукти»)."""

    __tablename__ = "warehouses"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    color: Mapped[str | None] = mapped_column(String(12))     # blue | orange | aqua | magenta | violet | gray
    icon: Mapped[str | None] = mapped_column(String(8))       # емодзі
    default_markup_pct: Mapped[float | None] = mapped_column(Float)    # типова націнка для товарів складу, %
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Supplier(Base):
    __tablename__ = "suppliers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    edrpou: Mapped[str | None] = mapped_column(String(16), unique=True)
    external_id: Mapped[str | None] = mapped_column(String(64), index=True)  # Ref_Key контрагента в 1С


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    norm_name: Mapped[str] = mapped_column(String(255), default="")
    unit: Mapped[str] = mapped_column(String(16), default="шт")
    barcode: Mapped[str | None] = mapped_column(String(32), index=True)
    sku: Mapped[str | None] = mapped_column(String(64))                       # артикул / код виробника
    sku_norm: Mapped[str | None] = mapped_column(String(64), index=True)      # нормалізований (заповнюється автоматично)
    brand: Mapped[str | None] = mapped_column(String(64))
    category: Mapped[str | None] = mapped_column(String(64))
    external_id: Mapped[str | None] = mapped_column(String(64), unique=True)  # Ref_Key номенклатури в 1С
    min_stock: Mapped[float] = mapped_column(Float, default=0)
    lead_time_days: Mapped[int | None] = mapped_column(Integer)  # термін поставки; None = за замовчуванням
    sale_price: Mapped[float | None] = mapped_column(Float)      # роздрібна ціна, ₴ за одиницю обліку
    markup_pct: Mapped[float | None] = mapped_column(Float)      # цільова націнка товару, %; None = типова для складу
    active: Mapped[bool] = mapped_column(default=True)
    warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id"), index=True)

    warehouse: Mapped[Warehouse | None] = relationship()
    aliases: Mapped[list[ProductAlias]] = relationship(back_populates="product", cascade="all, delete-orphan")


class ProductAlias(Base):
    """Те, як товар називається у конкретного постачальника. Наповнюється самонавчанням."""

    __tablename__ = "product_aliases"
    __table_args__ = (UniqueConstraint("alias_norm", "supplier_id", name="uq_alias_supplier"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"))
    alias_norm: Mapped[str] = mapped_column(String(255), index=True)
    raw_alias: Mapped[str] = mapped_column(String(255))
    supplier_sku: Mapped[str | None] = mapped_column(String(64), index=True)
    times_confirmed: Mapped[int] = mapped_column(Integer, default=1)

    product: Mapped[Product] = relationship(back_populates="aliases")


class UnitFactor(Base):
    """Запам'ятоване фасування: у цього постачальника 1 «ящ» цього товару = 12 «шт»."""

    __tablename__ = "unit_factors"
    __table_args__ = (UniqueConstraint("product_id", "supplier_id", "unit_norm", name="uq_unit_factor"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"))
    unit_norm: Mapped[str] = mapped_column(String(16))
    factor: Mapped[float] = mapped_column(Float)
    times_confirmed: Mapped[int] = mapped_column(Integer, default=1)


class AuditLog(Base):
    """Журнал змін: лише додається, ніколи не редагується."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(40), index=True)          # invoice.confirm, product.update, ...
    entity: Mapped[str] = mapped_column(String(20), index=True)          # invoice | product | warehouse | movement
    entity_id: Mapped[int | None] = mapped_column(Integer, index=True)
    invoice_id: Mapped[int | None] = mapped_column(Integer, index=True)  # щоб показати історію накладної одним запитом
    summary: Mapped[str] = mapped_column(String(300))
    details: Mapped[dict | None] = mapped_column(JSON)


class StockMovement(Base):
    __tablename__ = "stock_movements"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    qty: Mapped[float] = mapped_column(Float)  # зі знаком: + прихід, − видаток
    kind: Mapped[str] = mapped_column(String(16))
    unit_price: Mapped[float | None] = mapped_column(Float)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"))
    note: Mapped[str | None] = mapped_column(String(255))


class Invoice(Base):
    __tablename__ = "invoices"

    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"))
    supplier_name: Mapped[str | None] = mapped_column(String(255))
    supplier_edrpou: Mapped[str | None] = mapped_column(String(16))
    number: Mapped[str | None] = mapped_column(String(64))
    doc_date: Mapped[date | None] = mapped_column(Date)
    total: Mapped[float | None] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(8), default="UAH")

    # new | needs_review | ready | confirmed | sync_failed | rejected
    status: Mapped[str] = mapped_column(String(16), default="needs_review", index=True)
    warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id"), index=True)
    # chosen — обрав користувач | auto — за вмістом накладної | supplier — за історією постачальника | default — не вдалося визначити
    warehouse_source: Mapped[str | None] = mapped_column(String(12))
    source: Mapped[str] = mapped_column(String(16), default="api")
    image_path: Mapped[str | None] = mapped_column(String(512))
    file_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    raw_extraction: Mapped[dict | None] = mapped_column(JSON)
    fx_rate: Mapped[float | None] = mapped_column(Float)              # курс до ₴ для накладних в EUR/USD (вводить користувач)
    anomalies: Mapped[list | None] = mapped_column(JSON)              # підозрілі моменти, виявлені до оприбуткування
    anomalies_acked_at: Mapped[datetime | None] = mapped_column(DateTime)

    external_doc_id: Mapped[str | None] = mapped_column(String(128))  # документ в 1С
    sync_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)

    warehouse: Mapped[Warehouse | None] = relationship()
    lines: Mapped[list[InvoiceLine]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", order_by="InvoiceLine.position"
    )


class InvoiceLine(Base):
    __tablename__ = "invoice_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)

    raw_name: Mapped[str] = mapped_column(String(255))
    supplier_sku: Mapped[str | None] = mapped_column(String(64))
    article: Mapped[str | None] = mapped_column(String(64))
    brand: Mapped[str | None] = mapped_column(String(64))
    barcode: Mapped[str | None] = mapped_column(String(32))
    unit: Mapped[str | None] = mapped_column(String(16))
    qty: Mapped[float] = mapped_column(Float)
    price: Mapped[float | None] = mapped_column(Float)
    amount: Mapped[float | None] = mapped_column(Float)
    vat_rate: Mapped[float | None] = mapped_column(Float)

    # фасування: рядок зберігається «як надруковано», а в облік іде qty × unit_factor (в одиницях товару)
    pack_qty: Mapped[float | None] = mapped_column(Float)            # прочитано з накладної («ящ 12 шт»)
    unit_factor: Mapped[float | None] = mapped_column(Float)         # скільки одиниць обліку в 1 одиниці накладної
    factor_source: Mapped[str | None] = mapped_column(String(16))    # std | learned | other_supplier | extracted | manual
    factor_needed: Mapped[bool | None] = mapped_column(Boolean)      # потрібне підтвердження людини

    # результат зіставлення (не змінюється після розпізнавання)
    suggested_product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"))
    match_confidence: Mapped[float] = mapped_column(Float, default=0)
    match_method: Mapped[str | None] = mapped_column(String(16))
    match_status: Mapped[str] = mapped_column(String(12), default="unmatched")  # auto | suggested | unmatched
    candidates: Mapped[list] = mapped_column(JSON, default=list)
    warning: Mapped[str | None] = mapped_column(String(255))

    # рішення користувача
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"))
    resolution: Mapped[str | None] = mapped_column(String(12))  # accepted | corrected | new | skipped

    invoice: Mapped[Invoice] = relationship(back_populates="lines")
    product: Mapped[Product | None] = relationship(foreign_keys=[product_id])


def _default_warehouse_id(connection) -> int | None:
    return connection.execute(
        select(Warehouse.id).where(Warehouse.is_default.is_(True), Warehouse.active.is_(True)).limit(1)
    ).scalar()


@event.listens_for(Product, "before_insert")
@event.listens_for(Invoice, "before_insert")
def _ensure_warehouse(mapper, connection, target) -> None:
    """Товар і накладна завжди належать складу; якщо не вказано — це склад за замовчуванням."""
    if target.warehouse_id is None:
        target.warehouse_id = _default_warehouse_id(connection)


@event.listens_for(Product, "before_insert")
@event.listens_for(Product, "before_update")
def _derive_search_fields(mapper, connection, target: Product) -> None:
    """norm_name і sku_norm завжди узгоджені з name/brand/sku — не залежить від того, хто створив товар."""
    from .matching.normalize import compose_name, normalize_code, parse_name

    target.norm_name = parse_name(compose_name(target.name, target.brand)).norm
    target.sku_norm = normalize_code(target.sku) or None
