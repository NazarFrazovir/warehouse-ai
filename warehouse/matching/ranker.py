"""LLM-арбітр для неоднозначних зіставлень (Claude, структурований JSON-вивід)."""

from __future__ import annotations

from ..llm import call_json, nullable
from .matcher import RankerChoice

SYSTEM = """You match a line from a supplier invoice to an item of the shop's product catalog.
The goods can be anything (groceries, car parts, tools, clothing ...). Names are Ukrainian/Russian, often abbreviated
("мол." = молоко, "галич." = Галичина, "пит." = питний). Brand and part numbers matter: the same number from a different
manufacturer is a different product.
Decide whether the invoice line is the SAME sellable item (same brand, type, size/volume/weight, fat %, flavour, model)
as one candidate. Different size, fat %, flavour or brand = different product. If no candidate is the same item, answer null.
Be conservative: confidence >= 0.9 only if you are sure."""

SCHEMA = {
    "type": "object",
    "properties": {
        "product_id": nullable("integer", "Id of the matching candidate, or null if none matches"),
        "confidence": {"type": "number", "description": "0..1"},
        "reason": {"type": "string"},
    },
    "required": ["product_id", "confidence", "reason"],
    "additionalProperties": False,
}


class ClaudeRanker:
    def __init__(self, api_key: str | None, model: str, client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key, max_retries=2, timeout=60)
        self.client = client
        self.model = model

    def choose(self, raw_name: str, unit: str | None, candidates: list[dict]) -> RankerChoice:
        listing = "\n".join(f"- id={c['product_id']}: {c['name']}" for c in candidates)
        prompt = f'Invoice line: "{raw_name}"' + (f" (unit: {unit})" if unit else "") + f"\n\nCatalog candidates:\n{listing}"
        data = call_json(self.client, model=self.model, schema=SCHEMA, system=SYSTEM, content=prompt, max_tokens=8000)
        pid = data.get("product_id")
        return RankerChoice(
            int(pid) if pid is not None else None,
            max(0.0, min(1.0, float(data.get("confidence", 0)))),
            str(data.get("reason", "")),
        )
