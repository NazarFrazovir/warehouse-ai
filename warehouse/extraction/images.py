"""Підготовка фото: визначення формату, поворот за EXIF, зменшення під ліміти API."""

from __future__ import annotations

import io

from PIL import Image, ImageOps

try:  # HEIC з iPhone — необов'язково
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover
    pass

MAX_SIDE = 2400            # px: достатньо для друкованого тексту
MAX_BYTES = 4_500_000      # ліміт API ≈ 5 МБ на зображення


class ImageError(ValueError):
    pass


def sniff(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"GIF":
        return "image/gif"
    if data.startswith(b"%PDF"):
        return "application/pdf"
    return None


def prepare_image(data: bytes) -> tuple[bytes, str]:
    """Повертає (bytes, media_type), придатні для відправки в Claude.

    PDF повертається як є. Фото: поворот за EXIF, зменшення, перекодування в JPEG за потреби.
    """
    if not data:
        raise ImageError("Порожній файл")
    media = sniff(data)
    if media == "application/pdf":
        if len(data) > 25_000_000:
            raise ImageError("PDF завеликий (>25 МБ)")
        return data, media

    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:
        raise ImageError("Не вдалося відкрити зображення (підтримуються JPEG, PNG, WEBP, HEIC, PDF)") from exc

    needs_recode = media not in ("image/jpeg", "image/png", "image/webp")
    exif_rotated = ImageOps.exif_transpose(img)
    if exif_rotated is not img:
        img, needs_recode = exif_rotated, True
    if max(img.size) > MAX_SIDE:
        img.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        needs_recode = True
    if not needs_recode and len(data) <= MAX_BYTES:
        return data, media  # type: ignore[return-value]

    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    quality = 90
    while True:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        if buf.tell() <= MAX_BYTES or quality <= 50:
            return buf.getvalue(), "image/jpeg"
        quality -= 10
