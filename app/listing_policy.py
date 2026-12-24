"""Product rules for choosing apartments for the public Telegram feed."""
from __future__ import annotations

import re
from typing import Any


PUBLIC_ROOMS = ("studio", "1", "2")

RENT_MIN_PRICE = 25_000
RENT_MAX_PRICE = 45_000
TWO_ROOM_MAX_PRICE = 50_000


def rent_ceiling(rooms):
    return TWO_ROOM_MAX_PRICE if rooms == "2" else RENT_MAX_PRICE


def rent_filter(model):
    """SQL equivalent of the public room and price policy."""
    return ((model.rooms.in_(("studio", "1")) & model.price.between(RENT_MIN_PRICE, RENT_MAX_PRICE))
            | ((model.rooms == "2") & model.price.between(RENT_MIN_PRICE, TWO_ROOM_MAX_PRICE)))


OWNER_MIN_PRICE = REALTOR_MIN_PRICE = RENT_MIN_PRICE
OWNER_MAX_PRICE = REALTOR_MAX_PRICE = RENT_MAX_PRICE

CENTRAL_REALTOR_TERMS = (
    "центр",
    "золотой квадрат",
    "площадь ала тоо",
    "эркиндик",
    "филармони",
    "цум",
    "гум",
    "восток 5",
    "бишкек парк",
    "дордой плаза",
    "вефа",
    "моссовет",
    "манаса боконбаева",
    "киевская уметалиева",
    "азия молл",
    "политех",
    "аламедин 1",
    "юг 2",
    "7 мкр",
)


def normalized_area(value: str | None) -> str:
    return re.sub(
        r"[^\w]+", " ", (value or "").casefold().replace("ё", "е")
    ).strip()


def is_central_realtor_area(district: str | None) -> bool:
    area = normalized_area(district)
    return any(term in area for term in CENTRAL_REALTOR_TERMS)


def matches_owner_route(route: str, ad: Any) -> bool:
    """Promoted agents can appear even in a filtered owner search."""
    return "/owner?" not in route or (ad.seller_type == "owner" and ad.owner_listing)


def author_policy_eligible(*, seller_type: str | None, owner_listing: bool) -> bool:
    """Accept ordinary authors and realtor fallback without falsifying ownership."""
    return seller_type in {None, "unknown", "realtor"} or (seller_type == "owner" and owner_listing)


def seller_policy_eligible(
    *, seller_type: str | None, owner_listing: bool, price: int, district: str | None, rooms: str = "1"
) -> bool:
    return author_policy_eligible(seller_type=seller_type, owner_listing=owner_listing) and OWNER_MIN_PRICE <= price <= rent_ceiling(rooms)


def listing_policy_eligible(ad: Any) -> bool:
    if getattr(ad, "rooms", None) not in PUBLIC_ROOMS:
        return False
    from app.lalafo.exclusions import is_excluded_contact
    from app.telegram.source_filter import is_lodging_listing
    return not is_excluded_contact(ad) and not is_lodging_listing(ad) and seller_policy_eligible(
        seller_type=getattr(ad, "seller_type", "unknown"),
        owner_listing=bool(getattr(ad, "owner_listing", False)),
        price=int(getattr(ad, "price", 0) or 0),
        district=getattr(ad, "district", None), rooms=ad.rooms,
    )
