"""Життєвий цикл накладної: фото → розпізнавання → зіставлення → підтвердження → бекенд обліку."""

from __future__ import annotations

import hashlib
import uuid
from datetime import date
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit
from ..anomalies import detect as detect_anomalies
from ..backends.base import BackendError, CatalogItem, InventoryBackend, ReceiptDoc, ReceiptLine
from ..config import Settings
from ..currency import CURRENCIES, normalize_currency, symbol
from ..db import utcnow
from ..extraction import InvoiceExtractor, prepare_image, validate_invoice
from ..matching import ProductMatcher
from ..matching.matcher import Ranker
from ..matching.normalize import compose_name, parse_name
from ..models import Invoice, InvoiceLine, Product, ProductAlias, Supplier, Warehouse
from ..schemas import ExtractedInvoice, ExtractedLine
from ..units import norm_unit, pack_warning
from .factors import learn_factor, resolve_factor
from .warehouses import detect_warehouse, get_default, list_warehouses

EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "application/pdf": ".pdf"}


class AnomaliesNeedAck(Exception):
    """Є серйозні аномалії: оприбуткувати можна лише після явного підтвердження «я перевірив»."""

    def __init__(self, anomalies: list[dict]):
        super().__init__(f"Потрібне підтвердження: {len(anomalies)} підозрілих моментів")
        self.anomalies = anomalies


def refresh_anomalies(session: Session, inv: Invoice, settings: Settings | None = None) -> list[dict]:
    """Перераховує аномалії (після зміни складу, валюти, курсу). «Готова в один клік» тут теж втрачається."""
    inv.anomalies = detect_anomalies(session, inv, settings)
    if inv.status == "ready" and any(a["severity"] in ("high", "medium") for a in inv.anomalies):
        inv.status = "needs_review"
    return inv.anomalies


def _clip(value: str | None, n: int) -> str | None:
    return value[:n] if value else value


class NeedsDecision(Exception):
    """Є рядки без товару — користувач має обрати: товар зі списку, «новий» або «пропустити»."""

    def __init__(self, line_ids: list[int], factor_line_ids: list[int] | None = None):
        self.line_ids = line_ids                          # рядки без товару
        self.factor_line_ids = factor_line_ids or []      # рядки, де потрібно вказати фасування
        super().__init__(f"Потрібне рішення для рядків: {line_ids + self.factor_line_ids}")


class InvoiceService:
    def __init__(
        self,
        session: Session,
        backend: InventoryBackend,
        extractor: InvoiceExtractor,
        settings: Settings,
        ranker: Ranker | None = None,
    ):
        self.s = session
        self.backend = backend
        self.extractor = extractor
        self.cfg = settings
        self.ranker = ranker

    # ------------------------------------------------------------------ 1. розпізнавання
    def ingest(self, data: bytes, *, source: str = "api", warehouse_id: int | None = None) -> Invoice:
        file_hash = hashlib.sha256(data).hexdigest()
        prepared, media_type = prepare_image(data)

        upload_dir = Path(self.cfg.upload_dir)
        upload_dir.mkdir(parents=True, exist_ok=True)
        path = upload_dir / f"{uuid.uuid4().hex}{EXT.get(media_type, '.bin')}"
        path.write_bytes(prepared)

        extracted = self.extractor.extract(prepared, media_type)
        extracted, warnings, line_warnings = validate_invoice(extracted)
        currency = normalize_currency(extracted.currency)
        if currency is None:
            warnings.append(f"Валюту «{extracted.currency}» не розпізнано — обрано UAH, перевірте й за потреби змініть")
            currency = "UAH"
        if getattr(self.extractor, "is_demo", False):
            warnings.insert(0, "ДЕМО-РЕЖИМ: фото не розпізнавалось — показано вшиту демо-накладну. "
                               "Для реального розпізнавання задайте EXTRACTOR=claude та ANTHROPIC_API_KEY")

        supplier = self._find_supplier(extracted.supplier_edrpou, extracted.supplier_name)

        if warehouse_id is not None:
            wh = self.s.get(Warehouse, warehouse_id)
            if wh is None or not wh.active:
                raise LookupError("Склад не знайдено")
            wh_id, wh_source = wh.id, "chosen"
        else:
            wh_id, wh_source = detect_warehouse(
                self.s, self.cfg,
                [{"name": ln.name, "supplier_sku": ln.supplier_sku, "barcode": ln.barcode, "unit": ln.unit,
                  "brand": ln.brand, "article": ln.article} for ln in extracted.lines],
                supplier.id if supplier else None)
            if wh_source == "default" and len(list_warehouses(self.s)) > 1:
                warnings.append(f"Склад не вдалося визначити автоматично — обрано «{get_default(self.s).name}». Перевірте й за потреби змініть")

        inv = Invoice(
            supplier_id=supplier.id if supplier else None,
            supplier_name=_clip(extracted.supplier_name, 255),
            supplier_edrpou=_clip(extracted.supplier_edrpou, 16),
            number=_clip(extracted.number, 64),
            doc_date=extracted.date,
            total=extracted.total,
            currency=currency,
            warehouse_id=wh_id,
            warehouse_source=wh_source,
            source=source,
            image_path=str(path),
            file_hash=file_hash,
            raw_extraction=extracted.model_dump(mode="json"),
        )

        matcher = ProductMatcher(
            self.s, self.cfg.auto_match_threshold, self.cfg.suggest_threshold,
            ranker=self.ranker if self.cfg.use_llm_ranker else None, warehouse_id=wh_id,
        )
        all_auto = True
        for i, ln in enumerate(extracted.lines):
            fields, ok = self._match_fields(
                matcher, supplier.id if supplier else None, name=ln.name, sku=ln.supplier_sku, barcode=ln.barcode,
                unit=ln.unit, brand=ln.brand, article=ln.article, pack_qty=ln.pack_qty, base_warning=line_warnings.get(i))
            all_auto = all_auto and ok
            inv.lines.append(
                InvoiceLine(
                    position=i + 1,
                    raw_name=_clip(ln.name, 255),
                    supplier_sku=_clip(ln.supplier_sku, 64),
                    article=_clip(ln.article, 64),
                    brand=_clip(ln.brand, 64),
                    barcode=_clip(ln.barcode, 32),
                    unit=_clip(ln.unit, 16),
                    qty=ln.quantity,
                    price=ln.price,
                    amount=ln.amount,
                    vat_rate=ln.vat_rate,
                    pack_qty=ln.pack_qty,
                    **fields,
                )
            )
        inv.warnings = warnings
        inv.status = "ready" if (all_auto and not warnings and extracted.lines) else "needs_review"
        self.s.add(inv)
        self.s.commit()
        refresh_anomalies(self.s, inv, self.cfg)             # підозрілі моменти — ще до того, як щось потрапить у залишки
        audit.log(self.s, "invoice.ingest", "invoice", inv.id,
                  f"Розпізнано накладну №{inv.number or inv.id} від «{inv.supplier_name or 'невідомого постачальника'}»: {len(inv.lines)} {audit.plural(len(inv.lines), 'рядок', 'рядки', 'рядків')}",
                  {"source": source, "warehouse": inv.warehouse.name if inv.warehouse else None, "total": inv.total, "currency": inv.currency,
                   "anomalies": [a["code"] for a in inv.anomalies or []]}, invoice_id=inv.id)
        self.s.commit()
        return inv

    def _match_fields(self, matcher: ProductMatcher, supplier_id: int | None, *, name, sku, barcode, unit, brand, article,
                      pack_qty, base_warning: str | None) -> tuple[dict, bool]:
        """Зіставлення одного рядка + фасування. Спільне для розпізнавання і для зміни складу."""
        res = matcher.match(name, supplier_id=supplier_id, supplier_sku=sku, barcode=barcode, unit=unit, brand=brand, article=article)
        warn, fr = base_warning, None
        if res.product_id:
            prod = self.s.get(Product, res.product_id)
            fr = resolve_factor(self.s, unit, prod, supplier_id, pack_qty)
            if fr.needed:
                u_warn = pack_warning(unit, prod.unit, fr)
                warn = f"{warn}; {u_warn}" if warn else u_warn
        fields = dict(
            suggested_product_id=res.product_id, product_id=res.product_id, match_confidence=round(res.confidence, 3),
            match_method=res.method, match_status=res.status, candidates=res.candidates, warning=warn,
            unit_factor=fr.factor if fr else None, factor_source=fr.source if fr else None, factor_needed=bool(fr and fr.needed),
        )
        return fields, (res.status == "auto" and not warn)

    def change_warehouse(self, invoice_id: int, warehouse_id: int) -> Invoice:
        """Переносить непідтверджену накладну на інший склад і зіставляє рядки заново з його каталогом."""
        inv = self._get(invoice_id)
        if inv.status not in ("needs_review", "ready"):
            raise ValueError("Склад можна змінити лише до підтвердження накладної")
        wh = self.s.get(Warehouse, warehouse_id)
        if wh is None or not wh.active:
            raise LookupError("Склад не знайдено")
        if wh.id == inv.warehouse_id:
            return inv
        # арифметичні попередження від складу не залежать — перераховуємо їх так само, як при розпізнаванні
        probe = ExtractedInvoice(lines=[ExtractedLine(name=l.raw_name, quantity=l.qty, price=l.price, amount=l.amount, vat_rate=l.vat_rate)
                                        for l in inv.lines])
        _, _, line_warnings = validate_invoice(probe)
        matcher = ProductMatcher(self.s, self.cfg.auto_match_threshold, self.cfg.suggest_threshold,
                                 ranker=self.ranker if self.cfg.use_llm_ranker else None, warehouse_id=wh.id)
        all_ok = True
        for i, l in enumerate(inv.lines):
            fields, ok = self._match_fields(matcher, inv.supplier_id, name=l.raw_name, sku=l.supplier_sku, barcode=l.barcode, unit=l.unit,
                                            brand=l.brand, article=l.article, pack_qty=l.pack_qty, base_warning=line_warnings.get(i))
            for k, v in fields.items():
                setattr(l, k, v)
            l.resolution = None
            all_ok = all_ok and ok
        old_wh = inv.warehouse.name if inv.warehouse else None
        inv.warehouse_id, inv.warehouse_source = wh.id, "chosen"
        inv.warnings = [w for w in (inv.warnings or []) if "Склад не вдалося визначити" not in w]
        inv.status = "ready" if (all_ok and not inv.warnings and inv.lines) else "needs_review"
        self.s.flush()
        refresh_anomalies(self.s, inv, self.cfg)             # товари інші — «норму» треба порівнювати заново
        audit.log(self.s, "invoice.warehouse", "invoice", inv.id, f"Накладну №{inv.number or inv.id} перенесено на склад «{wh.name}»",
                  {"warehouse": [old_wh, wh.name]}, invoice_id=inv.id)
        self.s.commit()
        return inv

    # ------------------------------------------------------------------ 2. підтвердження
    def confirm(self, invoice_id: int, decisions: dict | None = None, *, create_missing: bool = False,
                factors: dict | None = None, ack_anomalies: bool = False) -> Invoice:
        inv = self._get(invoice_id)
        if inv.status == "confirmed":
            return inv  # ідемпотентно
        if inv.status == "rejected":
            raise ValueError("Накладну відхилено")

        if inv.status != "sync_failed":  # повторна відправка не перераховує рішення
            decided = self._normalize_decisions(decisions or {})
            fvals = self._normalize_factors(factors or {})
            self._check_decided_warehouse(inv, decided)
            unresolved = [
                ln.id for ln in inv.lines
                if decided.get(ln.id) is None and ln.product_id is None and not create_missing
            ]
            need_factor = self._lines_missing_factor(inv, decided, fvals, create_missing)
            if unresolved or need_factor:          # нічого не змінено — можна безпечно повторити з рішеннями
                raise NeedsDecision(unresolved, need_factor)
            refresh_anomalies(self.s, inv, self.cfg)           # свіжа перевірка: курс чи валюту могли змінити після розпізнавання
            high = [a for a in inv.anomalies or [] if a["severity"] == "high"]
            if high and not ack_anomalies:
                self.s.commit()
                raise AnomaliesNeedAck(high)
            if high:
                inv.anomalies_acked_at = utcnow()
                audit.log(self.s, "invoice.anomaly_ack", "invoice", inv.id,
                          f"Підтверджено підозрілі моменти ({len(high)}) перед оприбуткуванням накладної №{inv.number or inv.id}",
                          {"anomalies": [{"code": a["code"], "message": a["message"]} for a in high]}, invoice_id=inv.id)
            self._apply_decisions(inv, decided, create_missing)
            self._apply_factors(inv, fvals)
            self._ensure_supplier(inv)
            self._learn(inv)
            self._learn_factors(inv)
        was_retry = inv.status == "sync_failed"
        self._push(inv)
        ok = inv.status == "confirmed"
        manual = [{"line": ln.position, "unit": ln.unit, "factor": ln.unit_factor} for ln in inv.lines if ln.factor_source == "manual"]
        audit.log(self.s, "invoice.confirm" if ok else "invoice.sync_failed", "invoice", inv.id,
                  (f"Накладну №{inv.number or inv.id} від «{inv.supplier_name or '—'}» оприбутковано: {len(inv.lines)} {audit.plural(len(inv.lines), 'рядок', 'рядки', 'рядків')}"
                   + (f" на суму {inv.total:,.2f} {symbol(inv.currency)}".replace(",", " ") if inv.total else "")) if ok
                  else f"Накладну №{inv.number or inv.id} збережено, але не передано в облік: {inv.sync_error}",
                  {"retry": was_retry, "warehouse": inv.warehouse.name if inv.warehouse else None,
                   "resolutions": {k: sum(1 for ln in inv.lines if (ln.resolution or "—") == k) for k in {(ln.resolution or "—") for ln in inv.lines}},
                   "manual_pack_sizes": manual, "new_products": [ln.product_id for ln in inv.lines if ln.resolution == "new"],
                   "anomalies_acked": inv.anomalies_acked_at is not None, "external_doc_id": inv.external_doc_id}, invoice_id=inv.id)
        self.s.commit()
        return inv

    def retry_sync(self, invoice_id: int) -> Invoice:
        inv = self._get(invoice_id)
        if inv.status != "sync_failed":
            raise ValueError("Повторна відправка можлива лише для накладних зі статусом sync_failed")
        return self.confirm(invoice_id)

    def reject(self, invoice_id: int) -> Invoice:
        inv = self._get(invoice_id)
        if inv.status == "confirmed":
            raise ValueError("Підтверджену накладну не можна відхилити")
        inv.status = "rejected"
        audit.log(self.s, "invoice.reject", "invoice", inv.id, f"Накладну №{inv.number or inv.id} від «{inv.supplier_name or '—'}» відхилено",
                  invoice_id=inv.id)
        self.s.commit()
        return inv

    # ------------------------------------------------------------------ внутрішнє
    def _get(self, invoice_id: int) -> Invoice:
        inv = self.s.get(Invoice, invoice_id)
        if inv is None:
            raise LookupError(f"Накладної {invoice_id} не існує")
        return inv

    @staticmethod
    def _normalize_factors(raw: dict) -> dict[int, float]:
        out: dict[int, float] = {}
        for k, v in raw.items():
            try:
                f = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"Некоректне фасування для рядка {k}: {v!r}") from None
            if not (0 < f <= 1_000_000):
                raise ValueError(f"Фасування для рядка {k} має бути додатним числом (отримано {v!r})")
            out[int(k)] = f
        return out

    def _check_decided_warehouse(self, inv: Invoice, decided: dict) -> None:
        """Прихід іде на склад накладної: товар з іншого складу сюди оприбуткувати не можна (інакше залишки «переїдуть» мовчки)."""
        for d in decided.values():
            if isinstance(d, int):
                prod = self.s.get(Product, d)
                if prod and inv.warehouse_id and prod.warehouse_id and prod.warehouse_id != inv.warehouse_id:
                    src = self.s.get(Warehouse, prod.warehouse_id)
                    dst = self.s.get(Warehouse, inv.warehouse_id)
                    raise ValueError(f"Товар «{prod.name}» зі складу «{src.name}» не можна оприбуткувати на склад «{dst.name}»")

    def _final_product(self, ln: InvoiceLine, decided: dict, create_missing: bool) -> Product | None:
        """Який товар отримає рядок після підтвердження (без змін у базі). Новий/пропущений → None."""
        d = decided.get(ln.id)
        if d in ("new", "skip"):
            return None
        pid = d if isinstance(d, int) else ln.product_id
        if pid is None:
            return None            # без рішення: «новий» (create_missing) або вже відхилено перевіркою вище
        return self.s.get(Product, pid)

    def _lines_missing_factor(self, inv: Invoice, decided: dict, fvals: dict[int, float], create_missing: bool) -> list[int]:
        missing = []
        for ln in inv.lines:
            prod = self._final_product(ln, decided, create_missing)
            if prod is None or ln.id in fvals:
                continue
            if resolve_factor(self.s, ln.unit, prod, inv.supplier_id, ln.pack_qty).needed:
                missing.append(ln.id)
        return missing

    def _apply_factors(self, inv: Invoice, fvals: dict[int, float]) -> None:
        for ln in inv.lines:
            if ln.product_id is None:
                continue
            prod = self.s.get(Product, ln.product_id)
            fr = resolve_factor(self.s, ln.unit, prod, inv.supplier_id, ln.pack_qty)
            if ln.id in fvals:
                ln.unit_factor, ln.factor_source = fvals[ln.id], "manual"
            else:
                ln.unit_factor, ln.factor_source = (fr.factor if fr.factor is not None else 1.0), fr.source
            ln.factor_needed = False

    def _learn_factors(self, inv: Invoice) -> None:
        """Підтверджене фасування запам'ятовується: наступна накладна від цього постачальника — без питань."""
        for ln in inv.lines:
            if ln.product_id is None or ln.factor_source in (None, "std") or not ln.unit:
                continue
            prod = self.s.get(Product, ln.product_id)
            if norm_unit(ln.unit) != norm_unit(prod.unit):
                learn_factor(self.s, prod.id, inv.supplier_id, ln.unit, ln.unit_factor)
        self.s.flush()

    @staticmethod
    def _normalize_decisions(raw: dict) -> dict[int, int | str]:
        out: dict[int, int | str] = {}
        for k, v in raw.items():
            if isinstance(v, str) and v.isdigit():
                v = int(v)
            if not (isinstance(v, int) or v in ("new", "skip")):
                raise ValueError(f"Некоректне рішення для рядка {k}: {v!r}")
            out[int(k)] = v
        return out

    def _find_supplier(self, edrpou: str | None, name: str | None) -> Supplier | None:
        if edrpou:
            found = self.s.scalar(select(Supplier).where(Supplier.edrpou == edrpou))
            if found:
                return found
        if name:
            wanted = name.strip().casefold()        # у Python: lower() в SQLite не розрізняє регістр кирилиці
            return next((s for s in self.s.scalars(select(Supplier)) if s.name.strip().casefold() == wanted), None)
        return None

    def _ensure_supplier(self, inv: Invoice) -> None:
        if inv.supplier_id or not (inv.supplier_name or inv.supplier_edrpou):
            return
        ext = None
        try:
            ext = self.backend.find_supplier(inv.supplier_edrpou, inv.supplier_name)
        except BackendError:
            pass
        sup = Supplier(name=inv.supplier_name or inv.supplier_edrpou or "—", edrpou=inv.supplier_edrpou, external_id=ext)
        self.s.add(sup)
        self.s.flush()
        inv.supplier_id = sup.id

    def _apply_decisions(self, inv: Invoice, decided: dict[int, int | str], create_missing: bool) -> None:
        for ln in inv.lines:
            d = decided.get(ln.id)
            if d is None:
                if ln.product_id is not None:
                    ln.resolution = "accepted"
                    continue
                d = "new" if create_missing else "skip"
            if d == "skip":
                ln.product_id, ln.resolution = None, "skipped"
            elif d == "new":
                ln.product_id = self._create_product(ln).id
                ln.resolution = "new"
            else:
                if self.s.get(Product, d) is None:
                    raise ValueError(f"Товару {d} не існує")
                ln.product_id = d
                ln.resolution = "accepted" if d == ln.suggested_product_id else "corrected"

    def _create_product(self, ln: InvoiceLine) -> Product:
        ext_id = None
        if self.backend.catalog_is_external:
            try:
                ext_id = self.backend.create_product(
                    CatalogItem("", ln.raw_name, ln.unit or "шт", ln.barcode, ln.article or ln.supplier_sku, brand=ln.brand)
                )
            except BackendError:
                ext_id = None
        p = Product(
            warehouse_id=ln.invoice.warehouse_id,         # новий товар — у каталозі складу накладної
            name=ln.raw_name.strip(),
            unit=ln.unit or "шт",
            barcode="".join(ch for ch in (ln.barcode or "") if ch.isdigit()) or None,
            sku=ln.article or ln.supplier_sku,
            brand=ln.brand,
            external_id=ext_id,
        )
        self.s.add(p)
        self.s.flush()
        return p

    def _learn(self, inv: Invoice) -> None:
        """Самонавчання: кожне підтвердження стає аліасом — наступного разу зіставлення без LLM і без людини."""
        for ln in inv.lines:
            if ln.product_id is None:
                continue
            product = self.s.get(Product, ln.product_id)
            norm = parse_name(compose_name(ln.raw_name, ln.brand)).norm
            sup_cond = ProductAlias.supplier_id.is_(None) if inv.supplier_id is None else ProductAlias.supplier_id == inv.supplier_id
            alias = self.s.scalar(select(ProductAlias).where(ProductAlias.alias_norm == norm, sup_cond))
            if alias:
                alias.product_id = ln.product_id  # виправлення користувача має пріоритет
                alias.times_confirmed += 1
                alias.supplier_sku = ln.supplier_sku or alias.supplier_sku
            elif norm != product.norm_name or ln.supplier_sku or ln.article:
                self.s.add(
                    ProductAlias(
                        product_id=ln.product_id, supplier_id=inv.supplier_id, alias_norm=norm,
                        raw_alias=ln.raw_name, supplier_sku=ln.supplier_sku or ln.article,
                    )
                )
            if ln.article and not product.sku:
                product.sku = ln.article       # артикул виробника поповнює каталог
            if ln.brand and not product.brand:
                product.brand = ln.brand
            if ln.barcode and not product.barcode:
                product.barcode = "".join(ch for ch in ln.barcode if ch.isdigit()) or None
        self.s.flush()

    def _push(self, inv: Invoice) -> None:
        receipt_lines: list[ReceiptLine] = []
        warnings = list(inv.warnings or [])
        if self.backend.catalog_is_external and inv.currency != "UAH":
            msg = f"Валюту документа ({inv.currency}) не передано в {self.backend.name} — перевірте її в створеному документі"
            if msg not in warnings:
                warnings.append(msg)
        for ln in inv.lines:
            if ln.resolution == "skipped" or ln.product_id is None:
                continue
            product = self.s.get(Product, ln.product_id)
            bid = self.backend.id_of(product)
            if not bid:
                msg = f"Рядок {ln.position} «{ln.raw_name}» не передано в {self.backend.name}: товару немає в зовнішній системі"
                if msg not in warnings:
                    warnings.append(msg)
                continue
            factor = ln.unit_factor or 1.0        # у приході — в одиницях товару: 2 ящ × 12 = 24 шт, ціна за штуку
            receipt_lines.append(ReceiptLine(
                bid, round(ln.qty * factor, 6), None if ln.price is None else round(ln.price / factor, 6), ln.amount, product.unit))
        inv.warnings = warnings

        if not receipt_lines:  # нічого оприбутковувати (усе пропущено) — не помилка синхронізації
            inv.warnings = warnings + ["Жодного рядка не оприбутковано"]
            inv.status, inv.sync_error, inv.confirmed_at = "confirmed", None, utcnow()
            return

        supplier = self.s.get(Supplier, inv.supplier_id) if inv.supplier_id else None
        doc = ReceiptDoc(
            local_invoice_id=inv.id,
            number=inv.number,
            doc_date=inv.doc_date or date.today(),
            supplier_name=inv.supplier_name,
            supplier_edrpou=inv.supplier_edrpou,
            supplier_external_id=supplier.external_id if supplier else None,
            lines=receipt_lines,
            currency=inv.currency,
        )
        try:
            inv.external_doc_id = self.backend.create_receipt(doc)
            inv.status, inv.sync_error, inv.confirmed_at = "confirmed", None, utcnow()
        except BackendError as exc:
            inv.status, inv.sync_error = "sync_failed", str(exc)


def set_invoice_currency(session: Session, invoice_id: int, currency: str, settings: Settings | None = None) -> Invoice:
    """Змінює валюту накладної (суми НЕ конвертуються — змінюється лише їхній підпис/валюта документа)."""
    code = normalize_currency(currency)
    if code not in CURRENCIES:
        raise ValueError("Підтримуються валюти: UAH (₴), EUR (€), USD ($)")
    inv = session.get(Invoice, invoice_id)
    if inv is None:
        raise LookupError(f"Накладної {invoice_id} не існує")
    if inv.status in ("confirmed", "rejected"):
        raise ValueError("Валюту підтвердженої або відхиленої накладної змінити не можна")
    old = inv.currency
    inv.currency = code
    if code == "UAH":
        inv.fx_rate = None                       # курс до гривні не потрібен
    session.flush()
    refresh_anomalies(session, inv, settings)
    if old != code:
        audit.log(session, "invoice.currency", "invoice", inv.id, f"Валюту накладної №{inv.number or inv.id} змінено: {old} → {code}",
                  {"currency": [old, code]}, invoice_id=inv.id)
    session.commit()
    return inv


def set_invoice_fx(session: Session, invoice_id: int, fx_rate: float | None, settings: Settings | None = None) -> Invoice:
    """Курс до гривні для накладної в EUR/USD: потрібен для собівартості та перевірки цін. None — прибрати."""
    inv = session.get(Invoice, invoice_id)
    if inv is None:
        raise LookupError(f"Накладної {invoice_id} не існує")
    if inv.status in ("confirmed", "rejected"):
        raise ValueError("Курс підтвердженої або відхиленої накладної змінити не можна")
    if (inv.currency or "UAH") == "UAH":
        raise ValueError("Курс потрібен лише для накладних не в гривні")
    if fx_rate is not None and not (0 < fx_rate <= 1_000_000):
        raise ValueError("Курс має бути додатним числом")
    old = inv.fx_rate
    inv.fx_rate = fx_rate
    session.flush()
    refresh_anomalies(session, inv, settings)
    if old != fx_rate:
        audit.log(session, "invoice.fx_rate", "invoice", inv.id,
                  f"Курс {inv.currency}→₴ для накладної №{inv.number or inv.id}: {old if old is not None else '—'} → {fx_rate if fx_rate is not None else '—'}",
                  {"fx_rate": [old, fx_rate]}, invoice_id=inv.id)
    session.commit()
    return inv


def describe_line_factor(session: Session, invoice_id: int, line_id: int, product_id: int) -> dict:
    """Для інтерфейсу: як перераховується рядок, якщо обрати цей товар (єдине джерело логіки — тут, а не в JS)."""
    inv = session.get(Invoice, invoice_id)
    line = session.get(InvoiceLine, line_id)
    prod = session.get(Product, product_id)
    if inv is None or line is None or line.invoice_id != inv.id:
        raise LookupError("Рядок накладної не знайдено")
    if prod is None:
        raise LookupError("Товару не знайдено")
    fr = resolve_factor(session, line.unit, prod, inv.supplier_id, line.pack_qty)
    return {"factor": fr.factor, "source": fr.source, "needed": fr.needed, "unit": line.unit, "product_unit": prod.unit,
            "warning": pack_warning(line.unit, prod.unit, fr) if fr.needed else None}
