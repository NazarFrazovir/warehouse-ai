"""Нормалізація назв товарів та витяг атрибутів (об'єм, вага, %, фасування).

«Молоко Галичина 2,5% 0,9л» → tokens={молоко, галичина}, percent=2.5, volume_ml=900
«мол. галич. 2.5»           → tokens={мол, галич},        loose_numbers={2.5}
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# латинські «двійники» кирилиці в змішаних словах (типова помилка OCR/набору)
_LAT2CYR = str.maketrans("aceiopxykmt", "асеіорхукмт")
_CYR = re.compile(r"[а-яіїєґ]")
_UKR_RU = str.maketrans({"ё": "е", "ы": "и", "э": "е", "ъ": "", "і": "и", "ї": "и", "є": "е", "ґ": "г"})

# скорочення, які не вирішуються префіксним порівнянням
ABBREVIATIONS = {
    "м-ко": "молоко",
    "в/г": "вищий гатунок",
    "в/с": "вищий гатунок",
    "с/к": "сирокопчена",
    "в/к": "варенокопчена",
    "п/к": "напівкопчена",
    "б/г": "безгазована",
    "с/г": "сильногазована",
    "ж/б": "",
    "с/б": "скло",
    "т/п": "",
    "тетрапак": "",
}

# слова про тару/упаковку: не ідентифікують товар
STOPWORDS = {
    "тм", "ту", "та", "для", "від", "на", "по", "із", "до", "ст", "пет", "пэт",
    "пл", "пляшка", "пакет", "пак", "уп", "упак", "упаковка", "шт", "штук", "банка", "бан", "скло",
}

_NUM = r"(\d+(?:\.\d+)?)"
_NOT_LETTER = r"(?![a-zа-яіїєґ])"
_RE_PERCENT = re.compile(_NUM + r"\s*%")
_RE_VOLUME = re.compile(_NUM + r"\s*(мл|ml|л|l)" + _NOT_LETTER)
_RE_WEIGHT = re.compile(_NUM + r"\s*(кг|kg|гр|г|g)" + _NOT_LETTER)
_RE_PACK = re.compile(r"(?:\b[xх]\s*(\d+)\b|\b(\d+)\s*(?:шт|pcs|ш)" + _NOT_LETTER + ")")
_RE_WORD = re.compile(r"[a-zа-яіїєґ']+")
_RE_NUMBER = re.compile(r"\d+(?:\.\d+)?")


# кириличні «двійники» латиниці в артикулах: «В-123» і «B-123» — один код
_CYR2LAT_CODE = str.maketrans("авекмнорстх", "abekmhopctx")


def normalize_code(value) -> str:
    """Артикул/код у канонічному вигляді: «3 397 014 615» = «3397014615», «W 712/95» = «w71295»."""
    return re.sub(r"[\W_]", "", str(value or "").lower().translate(_CYR2LAT_CODE))


def is_code_like(code: str) -> bool:
    """Достатньо довгий і з цифрою — інакше збіг випадковий («abc», «1», «шт»)."""
    return len(code) >= 4 and any(ch.isdigit() for ch in code)


def compose_name(name: str, brand: str | None = None) -> str:
    """Назва + бренд для порівняння: бренд часто окремою колонкою, а в каталозі — частиною назви (або навпаки)."""
    name = name or ""
    if brand and brand.strip() and brand.strip().lower() not in name.lower():
        return f"{name} {brand.strip()}"
    return name


@dataclass
class Parsed:
    raw: str
    norm: str                        # канонічний рядок для порівняння/аліасів
    tokens: list[str]                # значущі слова
    percent: float | None = None
    volume_ml: float | None = None
    weight_g: float | None = None
    pack: int | None = None
    loose_numbers: list[float] = field(default_factory=list)


_TRANSLIT_MULTI = [("sch", "щ"), ("sh", "ш"), ("ch", "ч"), ("zh", "ж"), ("kh", "х"), ("ts", "ц"),
                   ("yu", "ю"), ("ya", "я"), ("ph", "ф"), ("ck", "к"), ("oo", "у"), ("ee", "и")]
_TRANSLIT = str.maketrans({
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и", "j": "дж",
    "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р", "s": "с", "t": "т",
    "u": "у", "v": "в", "w": "в", "x": "кс", "y": "и", "z": "з",
})


def _translit(word: str) -> str:
    """Латинський бренд → кирилиця (фонетично), щоб «Sandora» і «Сандора» були одним словом."""
    for lat, cyr in _TRANSLIT_MULTI:
        word = word.replace(lat, cyr)
    return word.translate(_TRANSLIT)


def _fix_mixed_script(word: str) -> str:
    if _CYR.search(word) and re.search(r"[a-z]", word):
        return word.translate(_LAT2CYR)
    return word


def parse_name(raw: str) -> Parsed:
    s = raw.lower().replace("’", "'").replace("ʼ", "'").replace("`", "'")
    s = re.sub(r"(?<=\d),(?=\d)", ".", s)  # 2,5 → 2.5
    for abbr, full in ABBREVIATIONS.items():
        s = s.replace(abbr, f" {full} ")

    spans: list[tuple[int, int]] = []

    def take(rx: re.Pattern, text: str):
        found = []
        for m in rx.finditer(text):
            if not any(a <= m.start() < b for a, b in spans):
                spans.append((m.start(), m.end()))
                found.append(m)
        return found

    percent = volume = weight = pack = None
    if (ms := take(_RE_PERCENT, s)):
        percent = float(ms[0].group(1))
    if (ms := take(_RE_VOLUME, s)):
        v = float(ms[0].group(1))
        volume = v * 1000 if ms[0].group(2) in ("л", "l") else v
    if (ms := take(_RE_WEIGHT, s)):
        w = float(ms[0].group(1))
        weight = w * 1000 if ms[0].group(2) in ("кг", "kg") else w
    if (ms := take(_RE_PACK, s)):
        pack = int(ms[0].group(1) or ms[0].group(2))

    # прибираємо вже розпізнані атрибути, лишаємо слова та «вільні» числа
    rest = list(s)
    for a, b in spans:
        for i in range(a, b):
            rest[i] = " "
    rest_s = "".join(rest)
    loose = [float(x) for x in _RE_NUMBER.findall(rest_s)]

    tokens: list[str] = []
    for w_ in _RE_WORD.findall(rest_s):
        w_ = _fix_mixed_script(w_)
        if not _CYR.search(w_):
            w_ = _translit(w_)
        w_ = w_.translate(_UKR_RU).strip("'")
        if len(w_) >= 2 and w_ not in STOPWORDS:
            tokens.append(w_)

    norm_parts = list(tokens)
    if percent is not None:
        norm_parts.append(f"{percent:g}%")
    if volume is not None:
        norm_parts.append(f"{volume:g}мл")
    if weight is not None:
        norm_parts.append(f"{weight:g}г")
    if pack is not None:
        norm_parts.append(f"x{pack}")
    norm_parts += [f"{n:g}" for n in loose]
    return Parsed(
        raw=raw,
        norm=" ".join(norm_parts),
        tokens=tokens,
        percent=percent,
        volume_ml=volume,
        weight_g=weight,
        pack=pack,
        loose_numbers=loose,
    )
