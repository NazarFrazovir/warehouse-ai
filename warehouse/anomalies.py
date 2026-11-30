"""Детектор аномалій: підозрілі моменти в накладній — ДО оприбуткування.

Порівнює з власною історією закупівель (медіана по товару, по постачальнику), а не з абстрактними порогами; пороги — в налаштуваннях.
Серйозність:
    high   — потрібне явне підтвердження («я перевірив»), без нього оприбуткувати не можна;
    medium — виділяється, але не блокує;
    info   — довідка.
Нічого не «виправляє» і не відхиляє автоматично: рішення завжди за людиною, а підтвердження пишеться в журнал.
"""

from __future__ import annotations

import statistics
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Settings
from .costing import fx_of, line_factor, line_unit_cost_uah
from .models import Invoice, InvoiceLine, Product, Supplier

SEVERITY_ORDER = {"high": 0, "medium": 1, "info": 2}


def _a(code: str, severity: str, message: str, line: InvoiceLine | None = None, **detail) -> dict:
    return {"code": code, "severity": severity, "message": message,
            "position": line.position if line else None, "line_id": line.id if line else None, "detail": detail or None}


def _purchase_history(session: Session, product_id: int, exclude_invoice_id: int) -> list[tuple[float, float, int | None]]:
    """[(собівартість за од. обліку в ₴, кількість у од. обліку, постачальник)] з підтверджених накладних, новіші першими."""
    rows = session.execute(
        select(InvoiceLine, Invoice).join(Invoice, Invoice.id == InvoiceLine.invoice_id)
        .where(Invoice.status == "confirmed", InvoiceLine.product_id == product_id, Invoice.id != exclude_invoice_id)
        .order_by(Invoice.doc_date.desc(), Invoice.id.desc()).limit(40)
    ).all()
    out = []
    for ln, inv in rows:
        cost, f = line_unit_cost_uah(ln, inv), line_factor(ln)
        if cost is not None and f:
            out.append((cost, ln.qty * f, inv.supplier_id))
    return out


def _confirmed_totals(session: Session, supplier_id: int | None, exclude: int) -> list[float]:
    """Суми підтверджених накладних у ₴ (лише там, де відомий курс)."""
    q = select(Invoice).where(Invoice.status == "confirmed", Invoice.id != exclude, Invoice.total.is_not(None))
    if supplier_id is not None:
        q = q.where(Invoice.supplier_id == supplier_id)
    out = []
    for inv in session.scalars(q):
        fx = fx_of(inv)
        if fx:
            out.append(inv.total * fx)
    return out


def _fmt(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ")


def detect(session: Session, inv: Invoice, settings: Settings | None = None) -> list[dict]:
    cfg = settings or Settings(_env_file=None)
    out: list[dict] = []
    today = date.today()
    fx = fx_of(inv)
    supplier = session.get(Supplier, inv.supplier_id) if inv.supplier_id else None
    min_hist = cfg.anomaly_min_history

    # ---------- дублікати
    others = select(Invoice).where(Invoice.id != inv.id, Invoice.status != "rejected")
    exact = session.scalar(others.where(
        (Invoice.file_hash == inv.file_hash) & Invoice.file_hash.is_not(None)
        | ((Invoice.number == inv.number) & (Invoice.doc_date == inv.doc_date)
           & (Invoice.supplier_edrpou == inv.supplier_edrpou) & Invoice.number.is_not(None))))
    if exact:
        out.append(_a("duplicate_invoice", "high",
                      f"Схоже на дублікат накладної №{exact.id} — перевірте, щоб не оприбуткувати двічі", duplicate_of=exact.id))
    elif inv.supplier_id is not None and inv.total and inv.doc_date:
        near = session.scalar(others.where(
            Invoice.supplier_id == inv.supplier_id, Invoice.total.is_not(None),
            Invoice.doc_date.between(inv.doc_date - timedelta(days=3), inv.doc_date + timedelta(days=3))))
        if near and abs((near.total or 0) - inv.total) < 0.01:
            out.append(_a("near_duplicate", "medium",
                          f"Така сама сума {_fmt(inv.total)} від цього постачальника в ті самі дні (накладна №{near.id}) — можливий дубль",
                          duplicate_of=near.id))

    # ---------- постачальник
    if supplier and inv.supplier_edrpou and supplier.edrpou and supplier.edrpou != inv.supplier_edrpou:
        out.append(_a("supplier_identity", "medium",
                      f"Назва збігається з постачальником «{supplier.name}» (ЄДРПОУ {supplier.edrpou}), а на накладній ЄДРПОУ {inv.supplier_edrpou} — "
                      "перевірте реквізити", known=supplier.edrpou, invoice=inv.supplier_edrpou))
    confirmed_total = len(_confirmed_totals(session, None, inv.id))
    supplier_totals = _confirmed_totals(session, inv.supplier_id, inv.id) if inv.supplier_id else []
    total_uah = inv.total * fx if (inv.total and fx) else None
    if total_uah is not None:
        if not supplier_totals and confirmed_total >= min_hist and total_uah >= cfg.anomaly_new_supplier_amount:
            name = inv.supplier_name or "невідомий"
            out.append(_a("new_supplier_big", "high",
                          f"Новий постачальник «{name}» із накладною на {_fmt(total_uah)} ₴ — раніше накладних від нього не було",
                          total_uah=round(total_uah, 2)))
        elif len(supplier_totals) >= min_hist:
            med = statistics.median(supplier_totals)
            if med > 0 and total_uah >= cfg.anomaly_total_factor * med:
                out.append(_a("total_outlier", "medium",
                              f"Сума {_fmt(total_uah)} ₴ у {total_uah / med:.1f}× більша за типову для цього постачальника (≈{_fmt(med)} ₴)",
                              median=round(med, 2)))

    # ---------- дата
    if inv.doc_date:
        if inv.doc_date > today:
            out.append(_a("future_date", "medium", f"Дата накладної {inv.doc_date.isoformat()} — у майбутньому"))
        elif (today - inv.doc_date).days > cfg.anomaly_stale_days:
            out.append(_a("stale_date", "info", f"Накладна давня: {inv.doc_date.isoformat()} ({(today - inv.doc_date).days} днів тому)"))

    # ---------- валюта без курсу
    if fx is None:
        out.append(_a("no_fx", "info", f"Накладна в {inv.currency}, а курс до ₴ не вказано — ціни не перевірено, собівартість не оновиться"))

    # ---------- рядки
    seen: dict[int, InvoiceLine] = {}
    for ln in inv.lines:
        p = session.get(Product, ln.product_id) if ln.product_id else None
        if ln.price == 0 and ln.qty > 0:
            out.append(_a("zero_price", "medium", f"Рядок {ln.position}: нульова ціна — перевірте розпізнавання", ln))
        if p is None:
            continue
        if p.id in seen:
            out.append(_a("duplicate_lines", "info", f"Товар «{p.name}» зустрічається в рядках {seen[p.id].position} і {ln.position}", ln))
        seen[p.id] = ln

        cost, f = line_unit_cost_uah(ln, inv), line_factor(ln)
        hist = _purchase_history(session, p.id, inv.id)
        same = [h for h in hist if inv.supplier_id is not None and h[2] == inv.supplier_id]
        base = same if len(same) >= min_hist else hist           # спершу порівнюємо з цим же постачальником, інакше з усіма
        unit = p.unit or "од."

        if cost is not None and len(base) >= min_hist:
            med = statistics.median(h[0] for h in base[:10])
            if med > 0:
                pct = (cost - med) / med * 100
                msg = (f"Рядок {ln.position}: ціна {_fmt(cost)} ₴ за {unit} на {pct:+.0f}% відрізняється від типової {_fmt(med)} ₴ "
                       f"(медіана {min(len(base), 10)} закупівель)")
                if pct >= cfg.anomaly_price_up_high_pct:
                    out.append(_a("price_spike", "high", msg, ln, pct=round(pct, 1), median=round(med, 4)))
                elif pct >= cfg.anomaly_price_up_pct:
                    out.append(_a("price_spike", "medium", msg, ln, pct=round(pct, 1), median=round(med, 4)))
                elif pct <= -cfg.anomaly_price_down_pct:
                    out.append(_a("price_drop", "medium", msg + " — не помилка одиниць?", ln, pct=round(pct, 1), median=round(med, 4)))

        if f and len(base) >= min_hist:
            qty_base = ln.qty * f
            med_q = statistics.median(h[1] for h in base[:10])
            if med_q > 0:
                ratio = qty_base / med_q
                msg = f"Рядок {ln.position}: кількість {qty_base:g} {unit} у {ratio:.1f}× більша за типову (≈{med_q:g} {unit})"
                if ratio >= cfg.anomaly_qty_high_factor:
                    out.append(_a("qty_outlier", "high", msg, ln, ratio=round(ratio, 1)))
                elif ratio >= cfg.anomaly_qty_factor:
                    out.append(_a("qty_outlier", "medium", msg, ln, ratio=round(ratio, 1)))

        if cost is not None and p.sale_price:                    # закупівля проти ціни продажу
            margin = (p.sale_price - cost) / p.sale_price * 100
            if cost >= p.sale_price:
                out.append(_a("negative_margin", "high",
                              f"Рядок {ln.position}: закупівля {_fmt(cost)} ₴ не нижча за ціну продажу {_fmt(p.sale_price)} ₴ — продаж стане збитковим",
                              ln, margin=round(margin, 1)))
            elif margin < cfg.margin_low_pct:
                out.append(_a("low_margin", "medium",
                              f"Рядок {ln.position}: за ціни продажу {_fmt(p.sale_price)} ₴ маржа з цієї партії лише {margin:.0f}%", ln, margin=round(margin, 1)))

    out.sort(key=lambda a: (SEVERITY_ORDER[a["severity"]], a["position"] or 0))
    return out


def has_blocking(anomalies: list[dict] | None) -> bool:
    return any(a["severity"] == "high" for a in (anomalies or []))
