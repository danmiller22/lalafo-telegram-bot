from __future__ import annotations

import re
from app.listing_policy import RENT_MIN_PRICE, RENT_MAX_PRICE

PRICE_RE = re.compile(r"(?<!\d)(\d{2,3}(?:[ .]\d{3})|\d{4,6})(?:\s*(?:сом|сомов|с|kgs|кгс))?", re.I)
THOUSANDS_PRICE_RE = re.compile(
    r"(?<!\d)(\d{1,3}(?:[.,]\d+)?)\s*тыс(?:яч[аи]?)?\.?\b",
    re.I,
)
SEARCH_TERMS = (
    "ищу квартиру", "сниму квартиру", "нужна квартира", "квартира нужна",
    "ищем квартиру", "снимем квартиру", "ищу жилье", "квартира керек",
    "батир керек", "үй керек", "уй керек", "арендага квартира", "арендага батир",
    "квартира издейм", "батир издейм",
)
OFFER_TERMS = ("сдам", "сдается", "сдаётся", "сдаю", "квартира в аренду", "квартиру в аренду", "продам квартиру")
OWNER_TERMS = (
    "собственник", "хозяин", "хозяйка", "без посредников", "от хозяина",
    "агентствам не беспокоить", "риелторам не беспокоить", "без риелторов",
)
LODGING_RE = re.compile(
    r"\b(?:гостини[цч]\w*|отел\w*|мотел\w*|хостел\w*|hotel\w*|motel\w*|hostel\w*|aparthotel\w*)\b"
    r"|\bапарт[\s-]*отел\w*\b|\bгостев\w*\s+дом\w*\b"
    r"|\b(?:посуточ\w*|почасов\w*|ночлег\w*)\b"
    r"|\b(?:на\s+сутки|на\s+ночь|квартирн\w*\s+бюро)\b"
    r"|\bсда[её]тся\s+(?:уютн\w*\s+)?номер\b"
    r"|\bномер\s+со\s+всеми\s+удобствами\b",
    re.I,
)


def is_lodging_offer(text: str) -> bool:
    normalized = (text or "").casefold().replace("ё", "е")
    return bool(LODGING_RE.search(normalized))


def is_lodging_listing(ad: object) -> bool:
    """Check the ad text and structured accommodation fields."""
    if is_lodging_offer(" ".join((
        str(getattr(ad, "source_title", "") or ""),
        str(getattr(ad, "source_description", "") or ""),
    ))):
        return True
    for item in getattr(ad, "source_params", None) or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").casefold()
        if any(term in name for term in ("тип жилья", "тип недвижимости", "тип здания", "тип объекта", "вид жилья", "объект")):
            if is_lodging_offer(str(item.get("value") or "")):
                return True
    return False


def extract_kgs_price(text: str) -> int | None:
    values: list[int] = []
    for match in PRICE_RE.finditer(text or ""):
        value = int(re.sub(r"\D", "", match.group(1)))
        if 5_000 <= value <= 500_000:
            values.append(value)
    for match in THOUSANDS_PRICE_RE.finditer(text or ""):
        value = round(float(match.group(1).replace(",", ".")) * 1_000)
        if 5_000 <= value <= 500_000:
            values.append(value)
    return min(values) if values else None


def is_apartment_offer(
    text: str, *, min_price: int = RENT_MIN_PRICE, max_price: int = RENT_MAX_PRICE
) -> bool:
    normalized = " ".join((text or "").casefold().replace("ё", "е").split())
    if (
        not normalized
        or any(term in normalized for term in SEARCH_TERMS)
        or is_lodging_offer(normalized)
    ):
        return False
    if not any(term in normalized for term in OFFER_TERMS):
        return False
    price = extract_kgs_price(normalized)
    return price is not None and min_price <= price <= max_price


def is_owner_offer(text: str) -> bool:
    normalized = (text or "").casefold().replace("ё", "е")
    if re.search(r"\bне\s+(?:собственник|хозяин|хозяйка)|\b(?:ээси|ээс[иы]мин|хозяин)\s+эмес", normalized):
        return False
    return any(term in normalized for term in OWNER_TERMS) or bool(
        re.search(r"\b(?:үй|батирдин|квартиранын)\s+ээсимин\b", normalized)
    )
