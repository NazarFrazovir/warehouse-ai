"""Спільний виклик Claude з гарантованим JSON (structured outputs: `output_config.format`).

Чому не tool use з примусовим `tool_choice`: нові моделі (Sonnet 5.5, Opus 5.5, Fable) його не підтримують (400).
Структурований вивід працює на всіх актуальних моделях і гарантує схему-валідний JSON.
"""

from __future__ import annotations

import json

import anthropic

from .extraction.base import ExtractionError


def explain_api_error(exc: Exception, model: str = "") -> str:
    """Перетворює помилку Anthropic API на пораду, що робити (а не «Internal Server Error»)."""
    if isinstance(exc, anthropic.APITimeoutError):
        return "Anthropic API не відповів вчасно — спробуйте ще раз (або надішліть менше/легше фото)"
    if isinstance(exc, anthropic.APIConnectionError):
        return "Немає з'єднання з api.anthropic.com — перевірте інтернет, VPN/проксі та фаєрвол"
    status = getattr(exc, "status_code", None)
    detail = getattr(exc, "message", None) or str(exc)
    low = detail.lower()
    if status == 401:
        return "Anthropic відхилив ключ API (401). Перевірте ANTHROPIC_API_KEY у файлі .env: без пробілів і лапок, ключ має починатись із sk-ant-"
    if status == 403:
        return f"Ключу API заборонено доступ (403): {detail}"
    if status == 400 and ("credit balance" in low or "billing" in low):
        return "На балансі Anthropic API закінчились кошти. Поповніть баланс: Console → Plans & Billing"
    if status == 404:
        return f"Модель «{model}» недоступна для цього ключа (404). Змініть ANTHROPIC_MODEL у .env"
    if status == 413:
        return "Файл завеликий для API — зробіть фото меншого розміру"
    if status == 429:
        return "Перевищено ліміт запитів Anthropic API (429) — зачекайте хвилину й повторіть"
    if status and status >= 500:
        return f"Сервіс Anthropic тимчасово недоступний ({status}) — повторіть через хвилину"
    return f"Помилка Anthropic API ({status}): {detail[:300]}"


def nullable(json_type: str, description: str | None = None) -> dict:
    """Поле, що може бути null. `anyOf` — з підтримуваного підмножини JSON Schema."""
    out: dict = {"anyOf": [{"type": json_type}, {"type": "null"}]}
    if description:
        out["description"] = description
    return out


def call_json(client, *, model: str, schema: dict, system: str, content, max_tokens: int = 16000) -> dict:
    """Один запит → JSON за схемою. Усі збої стають ExtractionError зі зрозумілим текстом."""
    try:
        response = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            output_config={"format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.APIError as exc:
        raise ExtractionError(explain_api_error(exc, model)) from exc

    if response.stop_reason == "refusal":
        raise ExtractionError("Модель відмовилась обробити цей файл (refusal). Спробуйте інше фото")
    if response.stop_reason == "max_tokens":
        raise ExtractionError("Відповідь обірвалась — накладна завелика. Завантажте її частинами (по сторінках)")
    text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), None)
    if not text:
        raise ExtractionError("Модель не повернула результат розпізнавання")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ExtractionError(f"Модель повернула некоректний JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ExtractionError("Модель повернула не об'єкт JSON")
    return data
