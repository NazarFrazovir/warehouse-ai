"""LLM-арбітр для неоднозначних зіставлень (Claude, tool use)."""

from __future__ import annotations

from .matcher import RankerChoice

TOOL_NAME = "choose_product"

SYSTEM = """You match a line from a supplier invoice to an item of the shop's product catalog.
Names are Ukrainian/Russian, often abbreviated ("мол." = молоко, "галич." = Галичина, "пит." = питний).
Decide whether the invoice line is the SAME sellable item (same brand, type, fat %, volume/weight, flavour) as one candidate.
Different size, fat % or flavour = different product. If no candidate is the same item, choose null.
Be conservative: confidence ≥ 0.9 only if you are sure."""

TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "product_id": {"type": ["integer", "null"], "description": "Id of the matching candidate, or null"},
        "confidence": {"type": "number", "description": "0..1"},
        "reason": {"type": "string"},
    },
    "required": ["product_id", "confidence"],
}


class ClaudeRanker:
    def __init__(self, api_key: str | None, model: str, client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key, max_retries=2, timeout=30)
        self.client = client
        self.model = model

    def choose(self, raw_name: str, unit: str | None, candidates: list[dict]) -> RankerChoice:
        listing = "\n".join(f"- id={c['product_id']}: {c['name']}" for c in candidates)
        prompt = f'Invoice line: "{raw_name}"' + (f" (unit: {unit})" if unit else "") + f"\n\nCatalog candidates:\n{listing}"
        resp = self.client.messages.create(
            model=self.model,
            max_tokens=300,
            system=SYSTEM,
            tools=[{"name": TOOL_NAME, "description": "Record the decision", "input_schema": TOOL_SCHEMA}],
            tool_choice={"type": "tool", "name": TOOL_NAME},
            messages=[{"role": "user", "content": prompt}],
        )
        for part in resp.content:
            if getattr(part, "type", None) == "tool_use" and part.name == TOOL_NAME:
                data = part.input
                pid = data.get("product_id")
                return RankerChoice(
                    int(pid) if pid is not None else None,
                    max(0.0, min(1.0, float(data.get("confidence", 0)))),
                    str(data.get("reason", "")),
                )
        return RankerChoice(None, 0.0, "no tool call")
