from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from conftest import FakeExtractor, tiny_jpeg

from warehouse.backends import NativeBackend, OneCODataBackend
from warehouse.bot.telegram_bot import WarehouseBot, format_invoice, invoice_keyboard
from warehouse.config import Settings
from warehouse.evaluation import evaluate_matching
from warehouse.extraction.base import ExtractionError
from warehouse.extraction.claude import ClaudeExtractor, MockExtractor
from warehouse.forecast import compute_reorder
from warehouse.seed import seed_demo


# ---------------------------------------------------------------- якість зіставлення (регресійний захист)
def test_matching_quality_does_not_regress():
    s = evaluate_matching().summary()
    assert s["auto_precision_pct"] == 100.0, "автоматичні рішення не повинні бути хибними"
    assert s["false_auto_on_unknown_pct"] == 0.0, "товар, якого немає в каталозі, не можна «знаходити» автоматично"
    assert s["auto_rate_pct"] >= 85.0
    assert s["top1_accuracy_pct"] >= 94.0
    assert s["top3_recall_pct"] >= 98.0


# ---------------------------------------------------------------- демо-дані
def test_seed_demo_produces_meaningful_alerts(session, settings):
    seed_demo(session)
    items = compute_reorder(session, NativeBackend(session), settings)
    by_status = {st: [i for i in items if i.status == st] for st in ("out", "reorder", "ok")}
    assert by_status["out"] and by_status["reorder"] and by_status["ok"]
    assert any(i.name.startswith("Хліб") for i in by_status["out"])
    with pytest.raises(RuntimeError):
        seed_demo(session)  # повторне завантаження не дублює дані


# ---------------------------------------------------------------- Claude-екстрактор (клієнт підмінено)
def _fake_client(payload=None, *, text=None, stop_reason="end_turn", raises=None):
    import json

    client = MagicMock()
    if raises:
        client.messages.create.side_effect = raises
    else:
        body = text if text is not None else json.dumps(payload)
        client.messages.create.return_value = SimpleNamespace(
            stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=body)])
    return client


def test_claude_extractor_builds_vision_request_and_parses():
    client = _fake_client({"supplier_name": "X", "lines": [{"name": "Молоко", "quantity": "2,5", "price": 10}]})
    out = ClaudeExtractor(None, "claude-sonnet-5-5", client=client).extract(tiny_jpeg(), "image/jpeg")
    assert out.lines[0].quantity == 2.5
    kw = client.messages.create.call_args.kwargs
    assert kw["output_config"]["format"]["type"] == "json_schema"       # структурований вивід
    assert "tool_choice" not in kw and "tools" not in kw                # примусовий tool_choice нові моделі відхиляють (400)
    assert kw["messages"][0]["content"][0]["type"] == "image"
    assert kw["model"] == "claude-sonnet-5-5"


def test_claude_extractor_sends_pdf_as_document():
    client = _fake_client({"lines": []})
    ClaudeExtractor(None, "m", client=client).extract(b"%PDF-1.4", "application/pdf")
    assert client.messages.create.call_args.kwargs["messages"][0]["content"][0]["type"] == "document"


def test_claude_extractor_errors_are_explicit():
    with pytest.raises(ExtractionError, match="ANTHROPIC_API_KEY"):
        ClaudeExtractor(None, "m")
    ex = lambda c: ClaudeExtractor(None, "m", client=c).extract(tiny_jpeg(), "image/jpeg")  # noqa: E731
    with pytest.raises(ExtractionError, match="некоректний JSON"):
        ex(_fake_client(text="вибачте, не можу"))
    with pytest.raises(ExtractionError, match="некоректну структуру"):
        ex(_fake_client({"lines": [{"name": "x"}]}))
    with pytest.raises(ExtractionError, match="refusal"):
        ex(_fake_client(text="{}", stop_reason="refusal"))
    with pytest.raises(ExtractionError, match="завелика"):
        ex(_fake_client(text='{"lines": [', stop_reason="max_tokens"))


def test_null_currency_defaults_to_uah():
    client = _fake_client({"currency": None, "lines": [{"name": "x", "quantity": 1}]})
    assert ClaudeExtractor(None, "m", client=client).extract(tiny_jpeg(), "image/jpeg").currency == "UAH"


def _walk_objects(node):
    if isinstance(node, dict):
        if node.get("type") == "object":
            yield node
        for v in node.values():
            yield from _walk_objects(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_objects(v)


@pytest.mark.parametrize("name", ["invoice", "ranker"])
def test_schemas_obey_structured_output_limits(name):
    """Живого виклику API в тестах немає — тому перевіряємо схему на вимоги structured outputs."""
    from warehouse.extraction.claude import INVOICE_SCHEMA
    from warehouse.matching.ranker import SCHEMA

    schema = INVOICE_SCHEMA if name == "invoice" else SCHEMA
    forbidden = {"minimum", "maximum", "multipleOf", "minLength", "maxLength", "default", "$ref", "oneOf", "patternProperties"}
    seen = []

    def check(node):
        if isinstance(node, dict):
            assert not (forbidden & node.keys()), f"непідтримуване слово в схемі: {forbidden & node.keys()}"
            assert not isinstance(node.get("type"), list), "масив типів не з підтримуваного підмножини — використайте anyOf"
            for v in node.values():
                check(v)
        elif isinstance(node, list):
            for v in node:
                check(v)

    check(schema)
    for obj in _walk_objects(schema):
        seen.append(obj)
        assert obj["additionalProperties"] is False                       # обов'язково для кожного об'єкта
        assert set(obj["required"]) == set(obj["properties"])             # усі поля обов'язкові (відсутнє = null)
    assert seen


def test_mock_extractor_is_arithmetically_consistent():
    from warehouse.extraction import validate_invoice

    _, w, lw = validate_invoice(MockExtractor().extract(b"", "image/jpeg"))
    assert w == [] and lw == {}


# ---------------------------------------------------------------- діагностика 1С
METADATA = """<?xml version="1.0"?><edmx:Edmx xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx"><edmx:DataServices>
<Schema xmlns="http://schemas.microsoft.com/ado/2008/09/edm">
<EntityType Name="Catalog_Номенклатура"><Property Name="Ref_Key"/><Property Name="Description"/><Property Name="Артикул"/></EntityType>
<EntityType Name="Catalog_Контрагенты"><Property Name="Ref_Key"/></EntityType>
<EntityType Name="Document_ПоступлениеТоваровУслуг"><Property Name="Date"/></EntityType>
<EntityType Name="Document_ПоступлениеТоваровУслуг_Товары"><Property Name="Номенклатура_Key"/></EntityType>
<EntityType Name="AccumulationRegister_ТоварыНаСкладах"><Property Name="Period"/></EntityType>
<EntityType Name="Catalog_Банки"><Property Name="Ref_Key"/></EntityType>
</Schema></edmx:DataServices></edmx:Edmx>"""


def test_onec_metadata_discovery():
    ents = OneCODataBackend.parse_metadata(METADATA)
    assert ents["Catalog_Номенклатура"] == ["Ref_Key", "Description", "Артикул"]
    sug = OneCODataBackend.suggest_mapping(ents)
    assert sug["catalog (номенклатура)"] == ["Catalog_Номенклатура"]
    assert sug["receipt (поступлення)"] == ["Document_ПоступлениеТоваровУслуг"]  # табличну частину не пропонуємо
    assert "Catalog_Банки" not in sum(sug.values(), [])


# ---------------------------------------------------------------- Telegram
INV = {
    "id": 5, "status": "needs_review", "supplier_name": "ТОВ <b>Hack</b>", "number": "1", "date": "2026-11-20",
    "total": 1200.0, "currency": "UAH", "warnings": ["Сума <script>"],
    "lines": [
        {"raw_name": "мол. галич. <i>2.5", "product_name": "Молоко Галичина 2,5% 0,9л", "match_status": "auto",
         "match_confidence": 0.95, "qty": 24, "unit": "шт", "price": 38.5, "warning": None},
        {"raw_name": "щось", "product_name": None, "match_status": "unmatched", "match_confidence": 0, "qty": 1,
         "unit": None, "price": None, "warning": "увага"},
    ],
}


def test_bot_summary_escapes_ocr_text():
    text = format_invoice(INV)
    assert "<b>Hack</b>" not in text and "&lt;b&gt;Hack" in text
    assert "<script>" not in text and "<i>2.5" not in text
    assert "✅" in text and "➕" in text and "товар не знайдено" in text


def test_bot_keyboard_depends_on_status():
    def labels(inv, url="http://localhost:8000"):
        return [b.text for row in invoice_keyboard(inv, url).inline_keyboard for b in row]

    assert "➕ Невідомі → нові товари" in labels(INV)
    assert labels({**INV, "status": "ready"})[0] == "✅ Оприбуткувати"
    assert "🔁 Повторити передачу" in labels({**INV, "status": "sync_failed"})
    assert not any("панелі" in x for x in labels(INV))                       # localhost-посилання Telegram відхилив би
    assert any("панелі" in x for x in labels(INV, "https://warehouse.example.com"))


def _bot(tmp_path, allowed="42"):
    cfg = Settings(database_url=f"sqlite:///{tmp_path}/bot.db", upload_dir=str(tmp_path / "up"), extractor="mock",
                   telegram_allowed_user_ids=allowed, use_llm_ranker=False, _env_file=None)
    return WarehouseBot(cfg, extractor=MockExtractor())


def _update(user_id=42, **msg_kw):
    msg = MagicMock()
    msg.reply_text = AsyncMock()
    msg.reply_html = AsyncMock()
    status = MagicMock()
    status.edit_text = AsyncMock()
    msg.reply_text.return_value = status
    for k, v in msg_kw.items():
        setattr(msg, k, v)
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id), effective_message=msg, message=msg, callback_query=None), status


async def test_bot_denies_unknown_user_and_tells_their_id(tmp_path):
    bot = _bot(tmp_path)
    upd, _ = _update(user_id=7)
    await bot.on_file(upd, None)
    assert "7" in upd.message.reply_html.call_args.args[0]
    upd.message.reply_text.assert_not_called()           # фото чужого користувача не обробляється


async def test_bot_photo_to_summary(tmp_path):
    bot = _bot(tmp_path)
    tg_file = MagicMock()
    tg_file.download_as_bytearray = AsyncMock(return_value=bytearray(tiny_jpeg()))
    photo = MagicMock()
    photo.get_file = AsyncMock(return_value=tg_file)
    upd, status = _update(photo=[photo], document=None)
    await bot.on_file(upd, None)
    sent = status.edit_text.call_args
    assert "Галичина-Опт" in sent.args[0] and sent.kwargs["parse_mode"] == "HTML"
    assert sent.kwargs["reply_markup"].inline_keyboard                    # є кнопки


async def test_bot_confirm_button(tmp_path):
    bot = _bot(tmp_path)
    with bot.SessionLocal() as s:
        inv = bot._service(s).ingest(tiny_jpeg())
        inv_id = inv.id
    q = MagicMock(data=f"new:{inv_id}")
    q.answer, q.edit_message_text = AsyncMock(), AsyncMock()
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=42), callback_query=q)
    await bot.on_button(upd, None)
    assert "Оприбутковано" in q.edit_message_text.call_args.args[0]
    with bot.SessionLocal() as s:
        assert NativeBackend(s).get_stock()                                # залишки з'явились


def test_demo_mode_is_flagged_on_every_invoice(session, settings):
    from warehouse.services import InvoiceService

    inv = InvoiceService(session, NativeBackend(session), MockExtractor(), settings).ingest(tiny_jpeg())
    assert inv.warnings[0].startswith("ДЕМО-РЕЖИМ")           # видно і в панелі, і в Telegram
    real = InvoiceService(session, NativeBackend(session), FakeExtractor({"supplier_name": "X", "lines": []}), settings).ingest(tiny_jpeg((1, 1, 1)))
    assert not any("ДЕМО" in w for w in real.warnings)


def test_bot_summary_shows_brand_and_code():
    inv = {**INV, "lines": [{**INV["lines"][0], "brand": "SACHS", "supplier_sku": "101 497", "article": None}]}
    assert "SACHS · 101 497" in format_invoice(inv)


# ---------------------------------------------------------------- помилки Anthropic API → зрозумілі повідомлення
def _sdk_client(handler):
    import anthropic

    httpx2 = pytest.importorskip("httpx2")
    return anthropic.Anthropic(api_key="sk-ant-test", max_retries=0,
                               http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)))


@pytest.mark.parametrize("status,etype,message,expected", [
    (401, "authentication_error", "invalid x-api-key", "ANTHROPIC_API_KEY"),
    (400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API", "Поповніть баланс"),
    (404, "not_found_error", "model: nope", "ANTHROPIC_MODEL"),
    (429, "rate_limit_error", "slow down", "ліміт запитів"),
    (529, "overloaded_error", "Overloaded", "тимчасово недоступний"),
])
def test_anthropic_errors_become_actionable_messages(status, etype, message, expected):
    httpx2 = pytest.importorskip("httpx2")
    client = _sdk_client(lambda req: httpx2.Response(status, json={"type": "error", "error": {"type": etype, "message": message}}))
    with pytest.raises(ExtractionError, match=expected):
        ClaudeExtractor(None, "claude-sonnet-5-5", client=client).extract(tiny_jpeg(), "image/jpeg")


def test_anthropic_connection_failure_message():
    httpx2 = pytest.importorskip("httpx2")

    def boom(req):
        raise httpx2.ConnectError("no route")

    with pytest.raises(ExtractionError, match="api.anthropic.com"):
        ClaudeExtractor(None, "m", client=_sdk_client(boom)).extract(tiny_jpeg(), "image/jpeg")


def test_real_sdk_request_roundtrip():
    """Запит формується коректно SDK-шною серіалізацією, а JSON-відповідь розбирається в ExtractedInvoice."""
    import json

    httpx2 = pytest.importorskip("httpx2")
    seen = {}
    answer = {"supplier_name": None, "supplier_edrpou": None, "number": None, "date": None, "currency": "UAH", "total": None,
              "lines": [{"name": "К-Т СКЛООЧ.", "supplier_sku": "3 397 014 615", "article": None, "brand": "BOSCH", "barcode": None,
                         "unit": None, "quantity": 1, "price": 20.84, "amount": None, "vat_rate": None}]}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "x", "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "content": [{"type": "text", "text": json.dumps(answer)}]})

    out = ClaudeExtractor(None, "claude-sonnet-5-5", client=_sdk_client(handler)).extract(tiny_jpeg(), "image/jpeg")
    assert out.lines[0].brand == "BOSCH" and out.lines[0].supplier_sku == "3 397 014 615"
    assert "tool_choice" not in seen and seen["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert seen["messages"][0]["content"][0]["source"]["media_type"] == "image/jpeg"


# ---------------------------------------------------------------- LLM-арбітр
def test_ranker_uses_structured_output():
    from warehouse.matching.ranker import ClaudeRanker

    client = _fake_client({"product_id": 7, "confidence": 0.93, "reason": "same"})
    choice = ClaudeRanker(None, "m", client=client).choose("йог", "шт", [{"product_id": 7, "name": "Йогурт"}])
    assert (choice.product_id, choice.confidence) == (7, 0.93)
    assert "tool_choice" not in client.messages.create.call_args.kwargs
    none = ClaudeRanker(None, "m", client=_fake_client({"product_id": None, "confidence": 0.8, "reason": ""})).choose("x", None, [])
    assert none.product_id is None


def test_ranker_failure_is_logged_once_and_not_repeated(session, caplog):
    import logging

    from warehouse.matching import ProductMatcher
    from conftest import add_products

    add_products(session, "Йогурт Яготинський 290г", "Йогурт Яготинський 150г", "Йогурт Галичина 125г")
    calls = []

    class Broken:
        def choose(self, *a):
            calls.append(1)
            raise ExtractionError("Anthropic відхилив ключ API (401)")

    m = ProductMatcher(session, ranker=Broken())
    with caplog.at_level(logging.WARNING, logger="warehouse.matching"):
        r1, r2 = m.match("йог. ягот."), m.match("йогурт галичина")
    assert r1.method == "fuzzy" and len(calls) == 1                       # запасний режим працює, збій не повторюється
    assert "LLM-арбітр вимкнено" in caplog.text and "401" in caplog.text  # і не замовчується


# ---------------------------------------------------------------- API ніколи не віддає голий «Internal Server Error»
def _client_with(extractor, tmp_path):
    from fastapi.testclient import TestClient

    from warehouse.api import create_app

    cfg = Settings(database_url="sqlite://", upload_dir=str(tmp_path / "up"), extractor="claude", use_llm_ranker=False, _env_file=None)
    return TestClient(create_app(cfg, extractor=extractor), raise_server_exceptions=False)


class _Boom:
    def __init__(self, exc):
        self.exc = exc

    def extract(self, data, media_type):
        raise self.exc


def test_upload_reports_extraction_failure_reason(tmp_path):
    c = _client_with(_Boom(ExtractionError("Anthropic відхилив ключ API (401)")), tmp_path)
    r = c.post("/api/invoices", files={"file": ("n.jpg", tiny_jpeg(), "image/jpeg")})
    assert r.status_code == 502 and "ключ API" in r.json()["detail"]


def test_unexpected_crash_returns_json_with_reason(tmp_path):
    c = _client_with(_Boom(RuntimeError("щось несподіване")), tmp_path)
    r = c.post("/api/invoices", files={"file": ("n.jpg", tiny_jpeg(), "image/jpeg")})
    assert r.status_code == 500
    assert "RuntimeError" in r.json()["detail"] and "щось несподіване" in r.json()["detail"]


def test_overlong_fields_from_ocr_do_not_crash(session, settings):
    from warehouse.services import InvoiceService

    payload = {"supplier_name": "П" * 400, "number": "N" * 200, "total": 10.0,
               "lines": [{"name": "Н" * 500, "supplier_sku": "К" * 200, "brand": "Б" * 200, "quantity": 1, "price": 10, "amount": 10}]}
    inv = InvoiceService(session, NativeBackend(session), FakeExtractor(payload), settings).ingest(tiny_jpeg())
    assert len(inv.lines[0].raw_name) == 255 and len(inv.lines[0].supplier_sku) == 64 and len(inv.number) == 64


# ---------------------------------------------------------------- аномалії та журнал у боті
def test_bot_summary_lists_anomalies_and_says_where_to_confirm():
    inv = {**INV, "anomalies": [
        {"code": "price_spike", "severity": "high", "message": "Рядок 1: ціна <b>x</b> на +70% вища", "position": 1},
        {"code": "stale_date", "severity": "info", "message": "давня", "position": None}]}
    text = format_invoice(inv)
    assert "🛑" in text and "&lt;b&gt;x" in text and "лише в панелі" in text
    assert "давня" not in text                                             # info у чаті не показуємо
    assert "🔎" not in format_invoice(INV)


async def test_bot_button_refuses_high_anomaly_and_logs_actor(tmp_path):
    from warehouse.models import AuditLog

    bot = _bot(tmp_path)
    with bot.SessionLocal() as s:
        inv = bot._service(s).ingest(tiny_jpeg())
        inv_id = inv.id
        inv.anomalies = [{"code": "duplicate_invoice", "severity": "high", "message": "дубль", "position": None, "line_id": None, "detail": None}]
        s.commit()
    from unittest.mock import patch
    q = MagicMock(data=f"new:{inv_id}")
    q.answer, q.edit_message_text = AsyncMock(), AsyncMock()
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=42), callback_query=q)
    with patch("warehouse.services.invoices.detect_anomalies",
               return_value=[{"code": "duplicate_invoice", "severity": "high", "message": "дубль", "position": None, "line_id": None, "detail": None}]):
        await bot.on_button(upd, None)
    assert "панел" in q.answer.call_args.args[0] and q.answer.call_args.kwargs.get("show_alert")
    q.edit_message_text.assert_not_called()                                # не оприбутковано
    with bot.SessionLocal() as s:
        assert not NativeBackend(s).get_stock()
        assert not list(s.scalars(select(AuditLog).where(AuditLog.action == "invoice.confirm")))


async def test_bot_actions_are_signed_with_telegram_id(tmp_path):
    from warehouse.models import AuditLog

    bot = _bot(tmp_path)
    with bot.SessionLocal() as s:
        inv_id = bot._service(s).ingest(tiny_jpeg()).id
    q = MagicMock(data=f"new:{inv_id}")
    q.answer, q.edit_message_text = AsyncMock(), AsyncMock()
    await bot.on_button(SimpleNamespace(effective_user=SimpleNamespace(id=42), callback_query=q), None)
    with bot.SessionLocal() as s:
        confirm = s.scalar(select(AuditLog).where(AuditLog.action == "invoice.confirm"))
    assert confirm.actor == "telegram:42"
