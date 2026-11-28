from __future__ import annotations

from typing import Protocol

from ..schemas import ExtractedInvoice


class InvoiceExtractor(Protocol):
    def extract(self, data: bytes, media_type: str) -> ExtractedInvoice:
        """Витягує структуровані дані з зображення/PDF накладної."""
        ...


class ExtractionError(RuntimeError):
    pass
