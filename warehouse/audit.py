"""Журнал змін: хто, коли і що змінив. Лише додавання записів — змінити чи видалити запис через API неможливо.

Ім'я виконавця береться з заголовка X-Actor (веб-панель) або з Telegram-id; воно **не автентифіковане** — це підпис для зручності
розбору, а не захист від підробки. Реальний захист — окремі облікові записи (у планах).
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from sqlalchemy.orm import Session

from .models import AuditLog

_actor: ContextVar[str] = ContextVar("actor", default="система")


def set_actor(name: str | None):
    """Задає виконавця для поточного запиту/обробника. Повертає токен для скидання."""
    clean = " ".join((name or "").split())[:60] or "web"
    return _actor.set(clean)


def current_actor() -> str:
    return _actor.get()


def log(session: Session, action: str, entity: str, entity_id: int | None = None, summary: str = "",
        details: dict[str, Any] | None = None, invoice_id: int | None = None) -> AuditLog:
    """Додає запис у поточну транзакцію (коміт робить викликач, тож запис і зміна зберігаються разом або не зберігаються взагалі)."""
    row = AuditLog(actor=current_actor(), action=action, entity=entity, entity_id=entity_id,
                   summary=summary[:300], details=details or None, invoice_id=invoice_id)
    session.add(row)
    return row


def changed(old: dict[str, Any], new: dict[str, Any]) -> dict[str, list]:
    """{поле: [було, стало]} лише для змінених полів."""
    return {k: [old.get(k), v] for k, v in new.items() if old.get(k) != v}
