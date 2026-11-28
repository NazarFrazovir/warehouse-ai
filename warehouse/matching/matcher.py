"""Зіставлення рядка накладної з каталогом.

Рівні (від найдешевшого/найточнішого):
  1. штрихкод
  2. артикул постачальника (в межах постачальника)
  3. аліас — назва, яку вже підтверджували раніше (самонавчання)
  4. точний збіг нормалізованої назви
  5. нечіткий пошук: токени (з префіксами для скорочень) + атрибути (%, об'єм, вага) [+ LLM-арбітраж]
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from rapidfuzz import fuzz, process
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Product, ProductAlias
from .normalize import Parsed, parse_name


@dataclass
class MatchResult:
    product_id: int | None
    confidence: float
    method: str | None
    status: str  # auto | suggested | unmatched
    candidates: list[dict] = field(default_factory=list)


class Ranker(Protocol):
    def choose(self, raw_name: str, unit: str | None, candidates: list[dict]) -> "RankerChoice": ...


@dataclass
class RankerChoice:
    product_id: int | None
    confidence: float
    reason: str = ""


@dataclass
class _Indexed:
    id: int
    name: str
    parsed: Parsed


def token_sim(a: str, b: str) -> float:
    """Схожість двох слів. Враховує скорочення типу «галич» → «галичина»."""
    if a == b:
        return 1.0
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 3 and long_.startswith(short):
        return min(0.92, 0.75 + 0.045 * (len(short) - 2))  # 3→0.79 … 6+→0.92
    if min(len(a), len(b)) >= 4:
        r = fuzz.ratio(a, b) / 100
        if r >= 0.8:
            return r
    return 0.0


def _token_score(q: list[str], c: list[str]) -> float:
    if not q or not c:
        return 0.0
    q_cov = sum(max(token_sim(t, u) for u in c) for t in q) / len(q)
    c_cov = sum(max(token_sim(u, t) for t in q) for u in c) / len(c)
    return 0.6 * q_cov + 0.4 * c_cov


def _rel_diff(a: float, b: float) -> float:
    return abs(a - b) / max(a, b)


def _attribute_factor(q: Parsed, c: Parsed) -> tuple[float, float]:
    """(множник, бонус). Конфлікт атрибутів — це інший товар (0,9 л ≠ 1 л, 2,5% ≠ 3,2%)."""
    factor, hits = 1.0, 0

    for qa, ca in ((q.volume_ml, c.volume_ml), (q.weight_g, c.weight_g)):
        if qa is not None and ca is not None:
            if _rel_diff(qa, ca) > 0.02:
                factor *= 0.35
            else:
                hits += 1
    if q.percent is not None and c.percent is not None:
        if abs(q.percent - c.percent) > 1e-9:
            factor *= 0.35
        else:
            hits += 1
    if q.pack is not None and c.pack is not None:
        if q.pack != c.pack:
            factor *= 0.5
        else:
            hits += 1

    # «вільні» числа без одиниць: «мол. галич. 2.5» — 2.5 може бути %, літрами тощо
    if q.loose_numbers:
        def has(nums, *vals) -> bool:
            return any(abs(n - v) < 1e-9 for n in nums for v in vals)

        size_facts: list[float] = []
        if c.volume_ml is not None and q.volume_ml is None:
            size_facts += [c.volume_ml, c.volume_ml / 1000]
        if c.weight_g is not None and q.weight_g is None:
            size_facts += [c.weight_g, c.weight_g / 1000]
        if size_facts and has(q.loose_numbers, *size_facts):
            hits += 1
        # числа, які не пояснюються об'ємом/вагою кандидата, можуть бути відсотком
        unexplained = [n for n in q.loose_numbers if not has([n], *size_facts)]
        if c.percent is not None and q.percent is None and unexplained:
            if has(unexplained, c.percent):
                hits += 1
            else:
                factor *= 0.6  # у кандидата є %, а число з накладної ні з чим не збіглось
    return factor, (0.08 if hits and factor == 1.0 else 0.0)


class ProductMatcher:
    def __init__(
        self,
        session: Session,
        auto_threshold: float = 0.88,
        suggest_threshold: float = 0.60,
        ranker: Ranker | None = None,
    ):
        self.auto = auto_threshold
        self.suggest = suggest_threshold
        self.ranker = ranker

        products = session.scalars(select(Product).where(Product.active.is_(True))).all()
        self.items = {p.id: _Indexed(p.id, p.name, parse_name(p.name)) for p in products}
        self.by_barcode = {p.barcode: p.id for p in products if p.barcode}

        by_norm: dict[str, set[int]] = {}
        prefix_index: dict[str, set[int]] = {}
        for it in self.items.values():
            by_norm.setdefault(it.parsed.norm, set()).add(it.id)
            for t in it.parsed.tokens:
                prefix_index.setdefault(t[:3], set()).add(it.id)
        self.by_norm = {k: next(iter(v)) for k, v in by_norm.items() if len(v) == 1}
        self.prefix_index = prefix_index
        self._ids = list(self.items)
        self._norms = [self.items[i].parsed.norm for i in self._ids]

        self.alias_sup: dict[tuple[int | None, str], int] = {}
        self.alias_sku: dict[tuple[int | None, str], int] = {}
        glob: dict[str, set[int]] = {}
        for a in session.scalars(select(ProductAlias)):
            if a.product_id not in self.items:
                continue
            self.alias_sup[(a.supplier_id, a.alias_norm)] = a.product_id
            glob.setdefault(a.alias_norm, set()).add(a.product_id)
            if a.supplier_sku:
                self.alias_sku[(a.supplier_id, a.supplier_sku)] = a.product_id
        self.alias_global = {k: next(iter(v)) for k, v in glob.items() if len(v) == 1}

    # ------------------------------------------------------------------
    def match(
        self,
        name: str,
        *,
        supplier_id: int | None = None,
        supplier_sku: str | None = None,
        barcode: str | None = None,
        unit: str | None = None,
    ) -> MatchResult:
        q = parse_name(name)

        if barcode and (bc := "".join(ch for ch in barcode if ch.isdigit())) in self.by_barcode:
            return self._exact(self.by_barcode[bc], 1.0, "barcode")
        if supplier_sku and (pid := self.alias_sku.get((supplier_id, supplier_sku.strip()))):
            return self._exact(pid, 0.99, "supplier_sku")
        if (pid := self.alias_sup.get((supplier_id, q.norm))) or (pid := self.alias_global.get(q.norm)):
            return self._exact(pid, 0.97, "alias")
        if (pid := self.by_norm.get(q.norm)) is not None:
            return self._exact(pid, 0.97, "exact_name")

        return self._fuzzy(q, name, unit)

    # ------------------------------------------------------------------
    def _exact(self, pid: int, conf: float, method: str) -> MatchResult:
        it = self.items[pid]
        return MatchResult(pid, conf, method, "auto", [{"product_id": pid, "name": it.name, "score": conf}])

    def _candidate_ids(self, q: Parsed) -> set[int]:
        ids: set[int] = set()
        for t in q.tokens:
            ids |= self.prefix_index.get(t[:3], set())
        if q.norm and self._norms:
            for _, _, idx in process.extract(q.norm, self._norms, scorer=fuzz.WRatio, limit=30):
                ids.add(self._ids[idx])
        return ids

    def _fuzzy(self, q: Parsed, raw: str, unit: str | None) -> MatchResult:
        scored: list[tuple[float, int]] = []
        for pid in self._candidate_ids(q):
            c = self.items[pid].parsed
            base = _token_score(q.tokens, c.tokens)
            if base == 0:
                continue
            factor, bonus = _attribute_factor(q, c)
            scored.append((min(1.0, base * factor + bonus), pid))
        scored.sort(reverse=True)

        candidates = [
            {"product_id": pid, "name": self.items[pid].name, "score": round(s, 3)} for s, pid in scored[:5]
        ]
        if not scored:
            result = MatchResult(None, 0.0, None, "unmatched", [])
        else:
            top_score, top_id = scored[0]
            margin = top_score - scored[1][0] if len(scored) > 1 else 1.0
            conf = top_score
            if conf >= self.auto and margin < 0.05:
                conf = self.auto - 0.01  # два однаково схожі товари — людина має обрати
            result = self._decide(top_id, conf, candidates, "fuzzy")

        # LLM-арбітраж лише для неоднозначних випадків — економить гроші й час
        if self.ranker and candidates and result.status != "auto" and candidates[0]["score"] >= 0.3:
            result = self._arbitrate(raw, unit, candidates, result)
        return result

    def _decide(self, pid: int, conf: float, candidates: list[dict], method: str) -> MatchResult:
        if conf >= self.auto:
            return MatchResult(pid, conf, method, "auto", candidates)
        if conf >= self.suggest:
            return MatchResult(pid, conf, method, "suggested", candidates)
        return MatchResult(None, conf, method, "unmatched", candidates)

    def _arbitrate(self, raw: str, unit: str | None, candidates: list[dict], fallback: MatchResult) -> MatchResult:
        pool = [{**c, "unit": None} for c in candidates]
        try:
            choice = self.ranker.choose(raw, unit, pool)  # type: ignore[union-attr]
        except Exception:
            return fallback  # LLM недоступний — працюємо на нечіткому пошуку
        if choice.product_id in {c["product_id"] for c in candidates}:
            # LLM не може сам «автозатвердити» — максимум «підказка» або «авто» за високої впевненості
            conf = min(choice.confidence, 0.95)
            res = self._decide(choice.product_id, conf, candidates, "llm")
            return res
        if choice.product_id is None and choice.confidence >= 0.7:
            return MatchResult(None, 0.0, "llm", "unmatched", candidates)  # LLM: такого товару в каталозі немає
        return fallback
