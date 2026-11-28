"""Вимірювання якості: зіставлення товарів та розпізнавання накладних."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from sqlalchemy.orm import Session

from .db import init_db, make_engine, make_session_factory
from .matching import ProductMatcher
from .matching.matcher import Ranker
from .models import Product


def load_demo_catalog() -> list[dict]:
    return json.loads(resources.files("warehouse.data").joinpath("demo_catalog.json").read_text("utf-8"))


def load_matching_cases() -> list[dict]:
    return json.loads(resources.files("warehouse.data").joinpath("matching_cases.json").read_text("utf-8"))


@dataclass
class MatchingReport:
    total: int = 0
    positives: int = 0
    negatives: int = 0
    auto: int = 0                 # скільки позитивних випадків система закрила сама
    auto_correct: int = 0
    auto_wrong: int = 0
    suggested_correct_top1: int = 0
    in_top3: int = 0
    false_auto_negatives: int = 0  # товар якого немає в каталозі, а система «знайшла» його сама
    failures: list[dict] = field(default_factory=list)

    def summary(self) -> dict:
        def pct(a, b):
            return round(100 * a / b, 1) if b else None

        return {
            "cases": self.total,
            "positives": self.positives,
            "negatives": self.negatives,
            "auto_rate_pct": pct(self.auto, self.positives),                     # частка без участі людини
            "auto_precision_pct": pct(self.auto_correct, self.auto),             # з них правильних
            "top1_accuracy_pct": pct(self.auto_correct + self.suggested_correct_top1, self.positives),
            "top3_recall_pct": pct(self.in_top3, self.positives),                # правильний товар є серед підказок
            "false_auto_on_unknown_pct": pct(self.false_auto_negatives, self.negatives),
            "auto_wrong": self.auto_wrong,
        }


def evaluate_matching(ranker: Ranker | None = None, cases: list[dict] | None = None) -> MatchingReport:
    engine = make_engine("sqlite://")
    init_db(engine)
    cases = cases if cases is not None else load_matching_cases()
    rep = MatchingReport()
    with make_session_factory(engine)() as s:
        for item in load_demo_catalog():
            s.add(Product(name=item["name"], unit=item["unit"], sku=item.get("sku"), brand=item.get("brand")))
        s.commit()
        names = {p.id: p.name for p in s.query(Product)}
        matcher = ProductMatcher(s, ranker=ranker)
        for c in cases:
            r = matcher.match(c["q"], brand=c.get("brand"), supplier_sku=c.get("code"))
            rep.total += 1
            expect = c["expect"]
            got = names.get(r.product_id)
            if expect is None:
                rep.negatives += 1
                if r.status == "auto":
                    rep.false_auto_negatives += 1
                    rep.failures.append({"q": c["q"], "expect": None, "got": got, "status": r.status})
                continue
            rep.positives += 1
            if any(names[x["product_id"]] == expect for x in r.candidates[:3]):
                rep.in_top3 += 1
            if r.status == "auto":
                rep.auto += 1
                if got == expect:
                    rep.auto_correct += 1
                else:
                    rep.auto_wrong += 1
                    rep.failures.append({"q": c["q"], "expect": expect, "got": got, "status": r.status})
            else:
                if got == expect:
                    rep.suggested_correct_top1 += 1
                else:
                    rep.failures.append({"q": c["q"], "expect": expect, "got": got, "status": r.status,
                                         "top": [x["name"] for x in r.candidates[:3]]})
    return rep


# ---------------------------------------------------------------------- розпізнавання накладних
def evaluate_extraction(extractor, folder: str) -> dict:
    """Папка з парами `<name>.jpg|png|pdf` + `<name>.json` (еталон у форматі ExtractedInvoice).

    Метрики по полях: постачальник/номер/дата/разом (точний збіг) та по рядках (кількість, ціна, сума).
    Рядки порівнюються за порядком — еталон має слідувати порядку в накладній.
    """
    from .extraction import prepare_image, validate_invoice
    from .schemas import ExtractedInvoice

    root = Path(folder)
    stats = {k: [0, 0] for k in ("supplier_edrpou", "number", "date", "total", "line_count", "qty", "price", "amount")}
    arithmetic_flagged = 0
    docs = 0

    def hit(key, ok):
        stats[key][1] += 1
        stats[key][0] += int(ok)

    for img in sorted(p for p in root.iterdir() if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".pdf", ".heic"}):
        truth_path = img.with_suffix(".json")
        if not truth_path.exists():
            continue
        truth = ExtractedInvoice.model_validate_json(truth_path.read_text("utf-8"))
        data, media = prepare_image(img.read_bytes())
        got, warnings, line_warn = validate_invoice(extractor.extract(data, media))
        docs += 1
        arithmetic_flagged += int(bool(warnings or line_warn))
        for key in ("supplier_edrpou", "number", "date"):
            hit(key, getattr(got, key) == getattr(truth, key))
        hit("total", got.total is not None and truth.total is not None and abs(got.total - truth.total) < 0.01)
        hit("line_count", len(got.lines) == len(truth.lines))
        for g, t in zip(got.lines, truth.lines):
            hit("qty", abs(g.quantity - t.quantity) < 1e-6)
            hit("price", g.price is not None and t.price is not None and abs(g.price - t.price) < 0.005)
            hit("amount", g.amount is not None and t.amount is not None and abs(g.amount - t.amount) < 0.01)

    return {
        "documents": docs,
        "flagged_for_review_pct": round(100 * arithmetic_flagged / docs, 1) if docs else None,
        "field_accuracy_pct": {k: (round(100 * a / b, 1) if b else None) for k, (a, b) in stats.items()},
    }
