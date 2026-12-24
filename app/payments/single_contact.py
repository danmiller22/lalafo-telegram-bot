"""Keep one approved purchase bound to one apartment and one canonical phone."""
from hashlib import sha256

from app.lalafo.phone import normalize_kg_phone
from app.models import Apartment
from app.payment_plans import SINGLE_PLAN, SINGLE_PRICE


def phone_digest(phone: str | None) -> str | None:
    try:
        return sha256(normalize_kg_phone(phone).encode()).hexdigest()
    except ValueError:
        return None


def valid_contact_amount(plan: str | None, amount: int) -> bool:
    # Historical account-wide prices remain valid. Never interpret a 199
    # contact invoice with a missing plan as a legacy lifetime purchase.
    return (amount == SINGLE_PRICE) == (plan == SINGLE_PLAN)


def contact_view(request, apartment: Apartment | None) -> Apartment | None:
    if getattr(request, "plan", None) != SINGLE_PLAN:
        return apartment
    if (apartment is None or request.status != "approved" or request.apartment_id != apartment.id
            or not request.single_phone_digest or request.single_phone_digest != phone_digest(apartment.phone)):
        return None
    # Never pass the source text or link (which can contain other contacts)
    # to either client. Return a separate view, leaving the listing intact.
    return Apartment(id=apartment.id, lalafo_id=apartment.lalafo_id, phone=apartment.phone,
                     rooms=apartment.rooms, district=apartment.district, city=apartment.city,
                     deposit=apartment.deposit, price=apartment.price, photo_urls=apartment.photo_urls,
                     owner_listing=apartment.owner_listing, seller_type=apartment.seller_type,
                     source_description="", source_url="")
