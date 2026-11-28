from __future__ import annotations

import pytest

from warehouse.config import Settings
from warehouse.db import init_db, make_engine, make_session_factory
from warehouse.matching.normalize import parse_name
from warehouse.models import Product
from warehouse.schemas import ExtractedInvoice


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url="sqlite://", upload_dir=str(tmp_path / "uploads"), onec_exchange_dir=str(tmp_path / "exchange"),
        extractor="mock", use_llm_ranker=False, _env_file=None,
    )


@pytest.fixture
def session():
    engine = make_engine("sqlite://")
    init_db(engine)
    with make_session_factory(engine)() as s:
        yield s


def add_products(session, *names, **kw) -> list[Product]:
    out = []
    for n in names:
        p = Product(name=n, norm_name=parse_name(n).norm, **kw)
        session.add(p)
        out.append(p)
    session.commit()
    return out


class FakeExtractor:
    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0

    def extract(self, data, media_type):
        self.calls += 1
        return ExtractedInvoice.model_validate(self.payload)


def tiny_jpeg(color=(255, 255, 255), size=(64, 64)) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def invoice_payload():
    return {
        "supplier_name": 'ТОВ "Галичина-Опт"',
        "supplier_edrpou": "12345678",
        "number": "РН-1",
        "date": "2026-11-20",
        "total": 1200.0,
        "lines": [
            {"name": "мол. галич. 2.5 0,9л", "unit": "шт", "quantity": 24, "price": 38.5, "amount": 924.0},
            {"name": "Сир кисломолочний 9% 360г", "unit": "шт", "quantity": 10, "price": 27.6, "amount": 276.0},
        ],
    }
