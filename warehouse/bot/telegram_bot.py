"""Telegram-бот: сфотографували накладну → бот розпізнав, показав підсумок → «Підтвердити».

Запуск:  warehouse bot   (потрібні TELEGRAM_BOT_TOKEN і TELEGRAM_ALLOWED_USER_IDS)
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import time
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from ..api.serializers import invoice_to_dict
from ..backends import BackendError, build_backend
from ..config import Settings, get_settings
from ..db import init_db, make_engine, make_session_factory
from ..extraction import ImageError
from ..extraction.base import ExtractionError
from ..extraction.claude import build_extractor
from ..forecast import compute_reorder
from ..matching.ranker import ClaudeRanker
from ..reports import stock_report
from .. import audit
from ..services import AnomaliesNeedAck, InvoiceService, NeedsDecision

log = logging.getLogger("warehouse.bot")

ICON = {"auto": "✅", "suggested": "❓", "unmatched": "➕"}


def _money(v) -> str:
    return "—" if v is None else f"{v:,.2f}".replace(",", " ")


def format_invoice(inv: dict, max_lines: int = 25) -> str:
    """Короткий підсумок для чату. Усі тексти з накладної екрануються (вони йдуть з OCR)."""
    e = html.escape
    head = f"🧾 <b>{e(inv['supplier_name'] or 'Постачальник не визначений')}</b>\n"
    head += f"№ {e(inv['number'] or '—')} · {e(inv['date'] or '—')} · разом {_money(inv['total'])} {e(inv['currency'])}\n"
    if inv.get("warehouse_name"):
        how = {"auto": "визначено автоматично", "supplier": "за історією постачальника", "default": "за замовчуванням — перевірте"}.get(inv.get("warehouse_source"), "")
        head += f"🏬 Склад: <b>{e(inv['warehouse_name'])}</b>" + (f" ({how})" if how else "") + "\n"
    out = [head]
    for ln in inv["lines"][:max_lines]:
        target = e(ln["product_name"]) if ln["product_name"] else "<i>товар не знайдено</i>"
        pct = f" {round(ln['match_confidence'] * 100)}%" if ln["match_status"] == "suggested" else ""
        meta = " · ".join(x for x in (ln.get("brand"), ln.get("supplier_sku") or ln.get("article")) if x)
        out.append(f"{ICON[ln['match_status']]} {e(ln['raw_name'])}" + (f"\n    <i>{e(meta)}</i>" if meta else "") + f"\n    → {target}{pct}\n    {ln['qty']:g} {e(ln['unit'] or '')} × {_money(ln['price'])}")
        if ln["warning"]:
            out.append(f"    ⚠️ {e(ln['warning'])}")
    if len(inv["lines"]) > max_lines:
        out.append(f"… і ще {len(inv['lines']) - max_lines} рядків")
    for w in inv["warnings"]:
        out.append(f"\n⚠️ {e(w)}")
    anomalies = [a for a in inv.get("anomalies") or [] if a["severity"] in ("high", "medium")]
    if anomalies:
        out.append("\n🔎 <b>Перевірте перед оприбуткуванням:</b>")
        for a in anomalies[:6]:
            out.append(f"{'🛑' if a['severity'] == 'high' else '⚠️'} {e(a['message'])}")
        if len(anomalies) > 6:
            out.append(f"… і ще {len(anomalies) - 6}")
        if any(a["severity"] == "high" for a in anomalies):
            out.append("<i>Серйозні підозри підтверджуються лише в панелі.</i>")
    return "\n".join(out)


def invoice_keyboard(inv: dict, public_url: str) -> InlineKeyboardMarkup:
    i = inv["id"]
    rows = []
    if inv["status"] == "ready":
        rows.append([InlineKeyboardButton("✅ Оприбуткувати", callback_data=f"ok:{i}")])
    elif inv["status"] in ("needs_review",):
        rows.append([InlineKeyboardButton("✅ Прийняти підказки", callback_data=f"ok:{i}")])
        if any(ln["match_status"] == "unmatched" for ln in inv["lines"]):
            rows.append([InlineKeyboardButton("➕ Невідомі → нові товари", callback_data=f"new:{i}")])
    elif inv["status"] == "sync_failed":
        rows.append([InlineKeyboardButton("🔁 Повторити передачу", callback_data=f"retry:{i}")])
    if inv["status"] in ("ready", "needs_review"):
        rows.append([InlineKeyboardButton("❌ Відхилити", callback_data=f"no:{i}")])
    if public_url and not any(h in public_url for h in ("localhost", "127.0.0.1")):
        rows.append([InlineKeyboardButton("🌐 Відкрити в панелі", url=public_url)])
    return InlineKeyboardMarkup(rows)


class WarehouseBot:
    def __init__(self, settings: Settings, extractor=None):
        self.cfg = settings
        engine = make_engine(settings.database_url)
        init_db(engine)
        self.SessionLocal = make_session_factory(engine)
        self.extractor = extractor or build_extractor(settings)
        self.ranker = (
            ClaudeRanker(settings.anthropic_api_key, settings.anthropic_model)
            if settings.use_llm_ranker and settings.anthropic_api_key and settings.extractor == "claude" else None
        )

    # ----------------------------- допоміжне
    def _service(self, session) -> InvoiceService:
        return InvoiceService(session, build_backend(self.cfg, session), self.extractor, self.cfg, ranker=self.ranker)

    def _allowed(self, update: Update) -> bool:
        user = update.effective_user
        return bool(user and user.id in self.cfg.allowed_user_ids)

    async def _deny(self, update: Update) -> None:
        uid = update.effective_user.id if update.effective_user else "?"
        msg = f"⛔ Немає доступу. Ваш Telegram id: <code>{uid}</code> — передайте його адміністратору."
        target = update.effective_message
        if target:
            await target.reply_html(msg)

    # ----------------------------- команди
    async def start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return await self._deny(update)
        await update.message.reply_html(
            "👋 Надішліть <b>фото накладної</b> (або PDF) — я розпізнаю товари, зіставлю з каталогом і підготую прихід.\n\n"
            "/alerts — що скоро закінчиться\n/stock — залишки\n/id — ваш Telegram id"
        )

    async def my_id(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_html(f"Ваш id: <code>{update.effective_user.id}</code>")

    async def alerts(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return await self._deny(update)
        text = await asyncio.to_thread(self._alerts_text)
        await update.message.reply_html(text or "✅ Усе в нормі, дозамовляти нічого не потрібно.")

    def _alerts_text(self) -> str:
        with self.SessionLocal() as s:
            try:
                items = [i for i in compute_reorder(s, build_backend(self.cfg, s), self.cfg) if i.status != "ok"]
            except BackendError as exc:
                return f"⚠️ Не вдалося отримати залишки: {html.escape(str(exc))}"
        if not items:
            return ""
        lines = ["⚠️ <b>Потрібно дозамовити:</b>"]
        for i in items[:30]:
            left = "закінчився" if i.status == "out" else (f"вистачить на {i.days_left:g} дн." if i.days_left is not None else "нижче мінімуму")
            lines.append(f"• {html.escape(i.name)} — {left}; замовити ≈ <b>{i.recommended_qty} {html.escape(i.unit)}</b>")
        return "\n".join(lines)

    async def stock(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return await self._deny(update)

        def work():
            with self.SessionLocal() as s:
                rows = stock_report(s, build_backend(self.cfg, s))
            rows = [r for r in rows if r["stock"]][:40]
            return "\n".join(f"{html.escape(r['name'])}: <b>{r['stock']:g}</b> {html.escape(r['unit'])}" for r in rows) or "Залишків немає"

        try:
            await update.message.reply_html(await asyncio.to_thread(work))
        except BackendError as exc:
            await update.message.reply_text(f"⚠️ {exc}")

    # ----------------------------- накладні
    async def on_file(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return await self._deny(update)
        msg = update.message
        if msg.photo:
            tg_file = await msg.photo[-1].get_file()          # найбільша з прев'ю
        elif msg.document and (msg.document.mime_type or "").startswith(("image/", "application/pdf")):
            if (msg.document.file_size or 0) > 20 * 1024 * 1024:
                return await msg.reply_text("Файл завеликий (максимум 20 МБ).")
            tg_file = await msg.document.get_file()
        else:
            return await msg.reply_text("Надішліть фото або PDF накладної.")

        status = await msg.reply_text("⏳ Розпізнаю накладну…")
        data = bytes(await tg_file.download_as_bytearray())

        actor = f"telegram:{update.effective_user.id}" if update.effective_user else "telegram"

        def work() -> dict:
            audit.set_actor(actor)
            with self.SessionLocal() as s:
                return invoice_to_dict(self._service(s).ingest(data, source="telegram"))

        try:
            inv = await asyncio.to_thread(work)
        except ImageError as exc:
            return await status.edit_text(f"❌ {exc}")
        except (ExtractionError, BackendError) as exc:
            return await status.edit_text(f"❌ Не вдалося розпізнати: {exc}")
        except Exception:
            log.exception("ingest failed")
            return await status.edit_text("❌ Внутрішня помилка під час розпізнавання. Спробуйте ще раз або зробіть чіткіше фото.")

        await status.edit_text(format_invoice(inv), parse_mode=ParseMode.HTML,
                               reply_markup=invoice_keyboard(inv, self.cfg.public_url))

    async def on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        q = update.callback_query
        if not self._allowed(update):
            return await q.answer("Немає доступу", show_alert=True)
        action, _, raw_id = q.data.partition(":")
        inv_id = int(raw_id)
        actor = f"telegram:{update.effective_user.id}" if update.effective_user else "telegram"

        def work():
            audit.set_actor(actor)
            with self.SessionLocal() as s:
                svc = self._service(s)
                if action in ("ok", "new"):
                    inv = svc.confirm(inv_id, create_missing=(action == "new"))
                elif action == "retry":
                    inv = svc.retry_sync(inv_id)
                elif action == "no":
                    inv = svc.reject(inv_id)
                else:
                    raise ValueError("unknown action")
                return invoice_to_dict(inv)

        try:
            inv = await asyncio.to_thread(work)
        except AnomaliesNeedAck as exc:
            return await q.answer(f"🛑 Є серйозні підозри ({len(exc.anomalies)}): {exc.anomalies[0]['message']}"[:190] + " Відкрийте панель, щоб перевірити й підтвердити.", show_alert=True)
        except NeedsDecision as exc:
            if exc.factor_line_ids and not exc.line_ids:
                return await q.answer(f"У {len(exc.factor_line_ids)} рядк. потрібно вказати фасування (ящик → штуки) — відкрийте панель", show_alert=True)
            return await q.answer(f"{len(exc.line_ids)} рядк. без товару — натисніть «Невідомі → нові» або відкрийте панель", show_alert=True)
        except (LookupError, ValueError, BackendError) as exc:
            return await q.answer(str(exc)[:190], show_alert=True)

        verdict = {"confirmed": "✅ Оприбутковано", "rejected": "❌ Відхилено",
                   "sync_failed": f"⚠️ Не вдалося передати в облік: {html.escape(inv['sync_error'] or '')}"}.get(inv["status"], "")
        await q.answer()
        await q.edit_message_text(f"{verdict}\n\n{format_invoice(inv)}", parse_mode=ParseMode.HTML,
                                  reply_markup=invoice_keyboard(inv, self.cfg.public_url))

    # ----------------------------- щоденні алерти
    async def daily_alerts(self, ctx: ContextTypes.DEFAULT_TYPE):
        text = await asyncio.to_thread(self._alerts_text)
        if not text:
            return
        for chat_id in self.cfg.alert_chat_ids:
            try:
                await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
            except Exception:
                log.exception("не вдалося надіслати алерт у %s", chat_id)

    # ----------------------------- збірка
    def build(self) -> Application:
        if not self.cfg.telegram_bot_token:
            raise SystemExit("Не задано TELEGRAM_BOT_TOKEN")
        if not self.cfg.allowed_user_ids:
            log.warning("TELEGRAM_ALLOWED_USER_IDS порожній — бот нікого не пустить (напишіть боту /id, щоб дізнатись свій id)")
        app = Application.builder().token(self.cfg.telegram_bot_token).build()
        app.add_handler(CommandHandler("start", self.start))
        app.add_handler(CommandHandler("help", self.start))
        app.add_handler(CommandHandler("id", self.my_id))
        app.add_handler(CommandHandler("alerts", self.alerts))
        app.add_handler(CommandHandler("stock", self.stock))
        app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, self.on_file))
        app.add_handler(CallbackQueryHandler(self.on_button, pattern=r"^(ok|new|no|retry):\d+$"))
        if self.cfg.alert_chat_ids and app.job_queue:
            app.job_queue.run_daily(self.daily_alerts, time(self.cfg.telegram_alert_hour, 0, tzinfo=ZoneInfo("Europe/Kyiv")))
        return app


def run_bot(settings: Settings | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    WarehouseBot(settings or get_settings()).build().run_polling()
