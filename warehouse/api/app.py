from __future__ import annotations

import hmac
import logging
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from importlib import resources
from urllib.parse import unquote

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import __version__, audit, costing, reports
from ..backends import BackendError, build_backend, sync_catalog
from ..backends.base import InventoryBackend
from ..config import Settings, get_settings
from ..db import init_db, make_engine, make_session_factory
from ..extraction import ImageError
from ..extraction.base import ExtractionError
from ..extraction.claude import build_extractor
from ..forecast import compute_reorder
from ..matching.normalize import is_code_like, normalize_code, parse_name
from ..matching.ranker import ClaudeRanker
from ..models import ADJUSTMENT, SALE, WRITEOFF, AuditLog, Invoice, Product, StockMovement, Warehouse
from ..schemas import ConfirmIn, InvoicePatch, MovementIn, ProductIn, ProductPatch, WarehouseIn, WarehousePatch
from ..services import AnomaliesNeedAck, InvoiceService, NeedsDecision
from ..services.invoices import describe_line_factor, set_invoice_currency, set_invoice_fx
from ..services.warehouses import (
    create_warehouse, list_warehouses, update_warehouse, warehouse_stats,
)
from .serializers import audit_to_dict, invoice_to_dict, product_to_dict

MAX_UPLOAD = 25 * 1024 * 1024
log = logging.getLogger("warehouse")


class _Unavailable:
    """Розпізнавання недоступне (немає ключа): решта системи працює."""

    def __init__(self, reason: str):
        self.reason = reason

    def extract(self, data, media_type):
        raise ExtractionError(self.reason)


def create_app(settings: Settings | None = None, extractor=None, ranker=None) -> FastAPI:
    cfg = settings or get_settings()
    engine = make_engine(cfg.database_url)
    init_db(engine)
    SessionLocal = make_session_factory(engine)

    async def actor_dep(request: Request) -> None:
        """Підпис дії в журналі з заголовка X-Actor. Це не автентифікація: будь-хто може вказати будь-яке ім'я.
        async — щоб значення потрапило в контекст, у якому виконуються синхронні ендпоінти."""
        audit.set_actor(unquote(request.headers.get("x-actor") or ""))     # кирилиця передається у percent-кодуванні

    app = FastAPI(title="Warehouse AI", version=__version__, dependencies=[Depends(actor_dep)])
    app.state.settings = cfg
    app.state.session_factory = SessionLocal
    app.state._extractor = extractor
    app.state._ranker = ranker

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        log.exception("Необроблена помилка: %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": f"Внутрішня помилка сервера ({type(exc).__name__}: {str(exc)[:200]}). "
                               "Повний traceback — у консолі, де запущено сервер."},
        )

    # ------------------------------------------------------------------ залежності
    def get_session() -> Iterator[Session]:
        with SessionLocal() as s:
            yield s

    def require_key(request: Request) -> None:
        if not cfg.api_key:
            return
        supplied = request.headers.get("x-api-key") or ""
        if not hmac.compare_digest(supplied, cfg.api_key):
            raise HTTPException(401, "Невірний або відсутній API-ключ")

    auth = [Depends(require_key)]

    def get_backend(session: Session = Depends(get_session)) -> InventoryBackend:
        try:
            return build_backend(cfg, session)
        except BackendError as exc:
            raise HTTPException(503, str(exc)) from exc

    def get_service(session: Session = Depends(get_session), backend: InventoryBackend = Depends(get_backend)) -> InvoiceService:
        if app.state._extractor is None:
            try:
                app.state._extractor = build_extractor(cfg)
            except ExtractionError as exc:
                app.state._extractor = _Unavailable(str(exc))   # підтвердження й перегляд працюють і без ключа; лише розпізнавання ні
        r = app.state._ranker
        if r is None and cfg.use_llm_ranker and cfg.anthropic_api_key and cfg.extractor == "claude":
            r = app.state._ranker = ClaudeRanker(cfg.anthropic_api_key, cfg.anthropic_model)
        return InvoiceService(session, backend, app.state._extractor, cfg, ranker=r)

    # ------------------------------------------------------------------ службові
    @app.get("/health")
    def health():
        return {"status": "ok", "version": __version__}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index():
        return resources.files("warehouse.web").joinpath("index.html").read_text("utf-8")

    @app.get("/api/info", dependencies=auth)
    def info():
        return {"version": __version__, "backend": cfg.backend, "extractor": cfg.extractor, "auth_required": bool(cfg.api_key)}

    # ------------------------------------------------------------------ накладні
    @app.post("/api/invoices", dependencies=auth, status_code=201)
    def upload_invoice(file: UploadFile = File(...), warehouse_id: int | None = None, svc: InvoiceService = Depends(get_service)):
        data = file.file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "Файл завеликий (максимум 25 МБ)")
        try:
            inv = svc.ingest(data, source="web", warehouse_id=warehouse_id)
        except ImageError as exc:
            raise HTTPException(400, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ExtractionError as exc:
            raise HTTPException(502, f"Не вдалося розпізнати накладну: {exc}") from exc
        return invoice_to_dict(inv)

    @app.get("/api/invoices", dependencies=auth)
    def list_invoices(status: str | None = None, warehouse_id: int | None = None, limit: int = Query(50, le=200),
                      session: Session = Depends(get_session)):
        q = select(Invoice).order_by(Invoice.id.desc()).limit(limit)
        if status:
            q = q.where(Invoice.status == status)
        if warehouse_id is not None:
            q = q.where(Invoice.warehouse_id == warehouse_id)
        return [invoice_to_dict(i, lines=False) for i in session.scalars(q)]

    def _invoice_or_404(session: Session, invoice_id: int) -> Invoice:
        inv = session.get(Invoice, invoice_id)
        if inv is None:
            raise HTTPException(404, "Накладної не знайдено")
        return inv

    @app.get("/api/invoices/{invoice_id}", dependencies=auth)
    def get_invoice(invoice_id: int, session: Session = Depends(get_session), backend: InventoryBackend = Depends(get_backend)):
        inv = _invoice_or_404(session, invoice_id)
        d = invoice_to_dict(inv)
        if inv.status in ("needs_review", "ready"):          # що станеться з собівартістю й маржею, якщо оприбуткувати
            try:
                preview = costing.preview_invoice(session, backend, inv)
            except BackendError:
                preview = {}
            for ln in d["lines"]:
                ln["cost_preview"] = preview.get(ln["id"])
        return d

    @app.patch("/api/invoices/{invoice_id}", dependencies=auth)
    def update_invoice(invoice_id: int, body: InvoicePatch, session: Session = Depends(get_session),
                       svc: InvoiceService = Depends(get_service)):
        given = body.model_fields_set
        if not ({"currency", "warehouse_id", "fx_rate"} & given):
            raise HTTPException(400, "Вкажіть currency, warehouse_id або fx_rate")
        try:
            inv = None
            if body.currency is not None:
                inv = set_invoice_currency(session, invoice_id, body.currency, cfg)
            if body.warehouse_id is not None:
                inv = svc.change_warehouse(invoice_id, body.warehouse_id)
            if "fx_rate" in given:
                inv = set_invoice_fx(session, invoice_id, body.fx_rate, cfg)
            return invoice_to_dict(inv)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/invoices/{invoice_id}/lines/{line_id}/factor", dependencies=auth)
    def line_factor(invoice_id: int, line_id: int, product_id: int, session: Session = Depends(get_session)):
        try:
            return describe_line_factor(session, invoice_id, line_id, product_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/invoices/{invoice_id}/image", dependencies=auth)
    def invoice_image(invoice_id: int, session: Session = Depends(get_session)):
        inv = _invoice_or_404(session, invoice_id)
        if not inv.image_path:
            raise HTTPException(404, "Немає зображення")
        return FileResponse(inv.image_path)

    @app.post("/api/invoices/{invoice_id}/confirm", dependencies=auth)
    def confirm_invoice(invoice_id: int, body: ConfirmIn | None = None, svc: InvoiceService = Depends(get_service)):
        body = body or ConfirmIn()
        try:
            inv = svc.confirm(invoice_id, body.decisions, create_missing=body.create_missing, factors=body.factors,
                              ack_anomalies=body.ack_anomalies)
        except AnomaliesNeedAck as exc:
            return JSONResponse(
                status_code=409,
                content={"detail": "Є підозрілі моменти — перевірте їх і підтвердіть оприбуткування", "needs_ack": True,
                         "anomalies": exc.anomalies},
            )
        except NeedsDecision as exc:
            return JSONResponse(
                status_code=409,
                content={"detail": "Для частини рядків потрібне рішення", "line_ids": exc.line_ids,
                         "factor_line_ids": exc.factor_line_ids},
            )
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return invoice_to_dict(inv)

    @app.post("/api/invoices/{invoice_id}/retry", dependencies=auth)
    def retry_invoice(invoice_id: int, svc: InvoiceService = Depends(get_service)):
        try:
            return invoice_to_dict(svc.retry_sync(invoice_id))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/invoices/{invoice_id}/reject", dependencies=auth)
    def reject_invoice(invoice_id: int, svc: InvoiceService = Depends(get_service)):
        try:
            return invoice_to_dict(svc.reject(invoice_id))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    # ------------------------------------------------------------------ каталог
    @app.get("/api/products", dependencies=auth)
    def list_products(q: str = "", warehouse_id: int | None = None, limit: int = Query(30, le=200), offset: int = Query(0, ge=0),
                      session: Session = Depends(get_session)):
        stmt = select(Product).where(Product.active.is_(True)).order_by(Product.name).limit(limit).offset(offset)
        if warehouse_id is not None:
            stmt = stmt.where(Product.warehouse_id == warehouse_id)
        code = normalize_code(q)
        tokens = parse_name(q).tokens
        if is_code_like(code) and not tokens:       # введено лише артикул
            stmt = stmt.where(Product.sku_norm.contains(code))
        else:
            for token in tokens:
                stmt = stmt.where(Product.norm_name.contains(token))
        return [product_to_dict(p) for p in session.scalars(stmt)]

    @app.post("/api/products", dependencies=auth, status_code=201)
    def create_product(body: ProductIn, session: Session = Depends(get_session), backend: InventoryBackend = Depends(get_backend)):
        if backend.catalog_is_external:
            raise HTTPException(400, "Каталог ведеться в 1С — створіть товар там і виконайте синхронізацію")
        if body.warehouse_id is not None:
            wh = session.get(Warehouse, body.warehouse_id)
            if wh is None or not wh.active:
                raise HTTPException(404, "Склад не знайдено")
        p = Product(**body.model_dump())
        session.add(p)
        session.flush()
        audit.log(session, "product.create", "product", p.id, f"Створено товар «{p.name}»",
                  {"unit": p.unit, "sku": p.sku, "brand": p.brand, "warehouse_id": p.warehouse_id, "sale_price": p.sale_price})
        session.commit()
        return product_to_dict(p)

    @app.patch("/api/products/{product_id}", dependencies=auth)
    def edit_product(product_id: int, body: ProductPatch, session: Session = Depends(get_session),
                     backend: InventoryBackend = Depends(get_backend)):
        p = session.get(Product, product_id)
        if p is None:
            raise HTTPException(404, "Товару не знайдено")
        data = body.model_dump(exclude_unset=True)
        if backend.catalog_is_external:           # каталог — у 1С: тут лише локальні налаштування (мінімум, строк поставки, склад)
            blocked = set(data) - {"min_stock", "lead_time_days", "warehouse_id", "sale_price", "markup_pct"}
            if blocked:
                raise HTTPException(400, "Каталог ведеться в 1С — назву, одиницю, артикул і бренд змінюйте там")
        if data.get("warehouse_id") is not None:
            wh = session.get(Warehouse, data["warehouse_id"])
            if wh is None or not wh.active:
                raise HTTPException(404, "Склад не знайдено")
        for key in ("name", "unit", "sku", "brand"):
            if key in data:
                data[key] = (data[key] or "").strip() or None
                if key in ("name", "unit") and data[key] is None:
                    raise HTTPException(400, "Назва й одиниця не можуть бути порожніми")
        if "warehouse_id" in data and data["warehouse_id"] is None:
            data.pop("warehouse_id")
        before = {k: getattr(p, k) for k in data}
        for key, value in data.items():
            setattr(p, key, value)
        diff = audit.changed(before, {k: getattr(p, k) for k in data})
        if diff:
            audit.log(session, "product.update", "product", p.id, f"Товар «{p.name}»: змінено {audit.labels(diff)}", diff)
        session.commit()
        return product_to_dict(p)

    @app.post("/api/catalog/sync", dependencies=auth)
    def catalog_sync(session: Session = Depends(get_session), backend: InventoryBackend = Depends(get_backend)):
        try:
            return sync_catalog(session, backend)
        except BackendError as exc:
            raise HTTPException(502, str(exc)) from exc

    # ------------------------------------------------------------------ рух, залишки, алерти
    @app.post("/api/movements", dependencies=auth, status_code=201)
    def add_movement(body: MovementIn, session: Session = Depends(get_session), backend: InventoryBackend = Depends(get_backend)):
        if backend.catalog_is_external:
            raise HTTPException(400, "Продажі та списання ведуться в 1С; тут вони лише читаються")
        if session.get(Product, body.product_id) is None:
            raise HTTPException(404, "Товару не знайдено")
        sign, kind = {
            "sale": (-1, SALE), "writeoff": (-1, WRITEOFF),
            "adjustment_plus": (1, ADJUSTMENT), "adjustment_minus": (-1, ADJUSTMENT),
        }[body.kind]
        when = datetime.combine(body.occurred_at or date.today(), datetime.min.time())
        product = session.get(Product, body.product_id)
        price = body.price if body.price is not None else (product.sale_price if kind == SALE else None)
        m = StockMovement(product_id=body.product_id, qty=sign * body.qty, kind=kind, occurred_at=when, note=body.note,
                          unit_price=price if kind == SALE else None)
        session.add(m)
        session.flush()
        audit.log(session, f"movement.{body.kind}", "movement", m.id,
                  f"{ {'sale': 'Продаж', 'writeoff': 'Списання', 'adjustment_plus': 'Коригування +', 'adjustment_minus': 'Коригування −'}[body.kind] }: "
                  f"«{product.name}» {body.qty:g} {product.unit}" + (f" по {price:g} ₴" if kind == SALE and price is not None else ""),
                  {"qty": sign * body.qty, "price": m.unit_price, "note": body.note, "date": when.date().isoformat()})
        session.commit()
        return {"id": m.id}

    def _safe(fn, *a):
        try:
            return fn(*a)
        except BackendError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get("/api/stock", dependencies=auth)
    def stock(warehouse_id: int | None = None, session: Session = Depends(get_session), backend: InventoryBackend = Depends(get_backend)):
        return _safe(reports.stock_report, session, backend, warehouse_id)

    @app.get("/api/alerts", dependencies=auth)
    def alerts(
        all: bool = False, warehouse_id: int | None = None, session: Session = Depends(get_session),
        backend: InventoryBackend = Depends(get_backend)
    ):
        items = _safe(lambda: compute_reorder(session, backend, cfg, warehouse_id=warehouse_id))
        return [i.to_dict() for i in items if all or i.status != "ok"]

    # ------------------------------------------------------------------ звіти
    @app.get("/api/reports/spend", dependencies=auth)
    def report_spend(days: int = 30, warehouse_id: int | None = None, session: Session = Depends(get_session)):
        return reports.supplier_spend(session, since=date.today() - timedelta(days=days), warehouse_id=warehouse_id)

    @app.get("/api/reports/price-changes", dependencies=auth)
    def report_price_changes(min_pct: float = 5.0, warehouse_id: int | None = None, session: Session = Depends(get_session)):
        return reports.price_changes(session, min_pct, warehouse_id)

    @app.get("/api/reports/dead-stock", dependencies=auth)
    def report_dead_stock(days: int = 60, warehouse_id: int | None = None, session: Session = Depends(get_session),
                          backend: InventoryBackend = Depends(get_backend)):
        return _safe(reports.dead_stock, session, backend, days, warehouse_id)

    @app.get("/api/reports/metrics", dependencies=auth)
    def report_metrics(warehouse_id: int | None = None, session: Session = Depends(get_session)):
        return reports.metrics(session, cfg, warehouse_id)

    @app.get("/api/margin", dependencies=auth)
    def margin(days: int = Query(30, ge=1, le=730), warehouse_id: int | None = None, session: Session = Depends(get_session),
               backend: InventoryBackend = Depends(get_backend)):
        return _safe(lambda: costing.margin_report(session, backend, cfg, costing.since_days(days), warehouse_id))

    # ------------------------------------------------------------------ журнал змін (лише читання: змінити чи видалити запис не можна)
    @app.get("/api/audit", dependencies=auth)
    def audit_list(entity: str | None = None, entity_id: int | None = None, invoice_id: int | None = None, action: str | None = None,
                   actor: str | None = None, q: str = "", limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
                   session: Session = Depends(get_session)):
        stmt = select(AuditLog)
        if entity:
            stmt = stmt.where(AuditLog.entity == entity)
        if entity_id is not None:
            stmt = stmt.where(AuditLog.entity_id == entity_id)
        if invoice_id is not None:
            stmt = stmt.where(AuditLog.invoice_id == invoice_id)
        if action:
            stmt = stmt.where(AuditLog.action.startswith(action))
        if actor:
            stmt = stmt.where(AuditLog.actor == actor)
        rows = session.scalars(stmt.order_by(AuditLog.id.desc())).all()
        needle = q.strip().casefold()                         # SQLite lower() не знає кирилиці — фільтруємо в Python
        if needle:
            rows = [r for r in rows if needle in (r.summary or "").casefold() or needle in (r.actor or "").casefold()]
        return {"total": len(rows), "items": [audit_to_dict(r) for r in rows[offset:offset + limit]]}

    # ------------------------------------------------------------------ склади
    def _warehouse_dict(session: Session, w: Warehouse, backend: InventoryBackend | None = None) -> dict:
        d = {"id": w.id, "name": w.name, "color": w.color, "icon": w.icon, "is_default": w.is_default, "active": w.active,
             "default_markup_pct": w.default_markup_pct, **warehouse_stats(session, w.id), "alerts": None}
        if backend is not None and w.active:
            try:
                d["alerts"] = sum(1 for i in compute_reorder(session, backend, cfg, warehouse_id=w.id) if i.status != "ok")
            except BackendError:
                pass                                   # зовнішній облік недоступний — лічильник просто не показуємо
        return d

    @app.get("/api/warehouses", dependencies=auth)
    def get_warehouses(archived: bool = False, session: Session = Depends(get_session), backend: InventoryBackend = Depends(get_backend)):
        return [_warehouse_dict(session, w, backend) for w in list_warehouses(session, include_archived=archived)]

    @app.post("/api/warehouses", dependencies=auth, status_code=201)
    def add_warehouse(body: WarehouseIn, session: Session = Depends(get_session)):
        try:
            return _warehouse_dict(session, create_warehouse(session, body.name, body.color, body.icon))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.patch("/api/warehouses/{warehouse_id}", dependencies=auth)
    def edit_warehouse(warehouse_id: int, body: WarehousePatch, session: Session = Depends(get_session)):
        try:
            return _warehouse_dict(session, update_warehouse(session, warehouse_id, name=body.name, is_default=body.is_default, active=body.active,
                                                           color=body.color, icon=body.icon,
                                                           default_markup_pct=body.default_markup_pct, clear_markup=body.clear_markup))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    return app
