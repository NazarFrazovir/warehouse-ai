from __future__ import annotations

from ..models import Invoice, InvoiceLine, Product


def product_to_dict(p: Product) -> dict:
    return {
        "id": p.id, "name": p.name, "unit": p.unit, "barcode": p.barcode, "sku": p.sku, "brand": p.brand,
        "category": p.category, "warehouse_id": p.warehouse_id, "min_stock": p.min_stock, "lead_time_days": p.lead_time_days,
        "external_id": p.external_id, "sale_price": p.sale_price, "markup_pct": p.markup_pct,
    }


def line_to_dict(ln: InvoiceLine) -> dict:
    return {
        "id": ln.id, "position": ln.position, "raw_name": ln.raw_name, "supplier_sku": ln.supplier_sku,
        "article": ln.article, "brand": ln.brand,
        "barcode": ln.barcode, "unit": ln.unit, "qty": ln.qty, "price": ln.price, "amount": ln.amount,
        "vat_rate": ln.vat_rate,
        "match_status": ln.match_status, "match_confidence": ln.match_confidence, "match_method": ln.match_method,
        "candidates": ln.candidates or [],
        "product_id": ln.product_id, "product_name": ln.product.name if ln.product else None,
        "product_unit": ln.product.unit if ln.product else None,
        "pack_qty": ln.pack_qty, "unit_factor": ln.unit_factor, "factor_source": ln.factor_source,
        "factor_needed": bool(ln.factor_needed),
        "base_qty": round(ln.qty * (ln.unit_factor or 1.0), 6),
        "resolution": ln.resolution, "warning": ln.warning,
    }


def invoice_to_dict(inv: Invoice, lines: bool = True) -> dict:
    d = {
        "id": inv.id, "status": inv.status, "source": inv.source,
        "supplier_name": inv.supplier_name, "supplier_edrpou": inv.supplier_edrpou, "supplier_id": inv.supplier_id,
        "number": inv.number, "date": inv.doc_date.isoformat() if inv.doc_date else None,
        "total": inv.total, "currency": inv.currency,
        "warehouse_id": inv.warehouse_id, "warehouse_name": inv.warehouse.name if inv.warehouse else None,
        "warehouse_source": inv.warehouse_source,
        "fx_rate": inv.fx_rate, "anomalies": inv.anomalies or [], "anomalies_acked_at": inv.anomalies_acked_at.isoformat() if inv.anomalies_acked_at else None,
        "warnings": inv.warnings or [], "external_doc_id": inv.external_doc_id, "sync_error": inv.sync_error,
        "created_at": inv.created_at.isoformat(), "line_count": len(inv.lines),
        "needs_attention": sum(1 for ln in inv.lines if ln.match_status != "auto" or ln.warning),
    }
    if lines:
        d["lines"] = [line_to_dict(ln) for ln in inv.lines]
    return d


def audit_to_dict(r) -> dict:
    return {"id": r.id, "at": r.at.isoformat(), "actor": r.actor, "action": r.action, "entity": r.entity, "entity_id": r.entity_id,
            "invoice_id": r.invoice_id, "summary": r.summary, "details": r.details}
