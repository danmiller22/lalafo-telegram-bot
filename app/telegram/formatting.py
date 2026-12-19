from __future__ import annotations

from html import escape

from aiogram.types import LinkPreviewOptions

from app.public_sources import PREFIXES as PUBLIC_SITE_PREFIXES
from app.lalafo.models import LalafoAd
from app.models import Apartment
from app.location import public_location
from app.telegram.ad_links import ad_mini_app_url


NO_LINK_PREVIEW = LinkPreviewOptions(is_disabled=True)


def format_money(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def room_title(rooms: str) -> str:
    return {
        "studio": "Студия",
        "1": "1-комнатная квартира",
        "2": "2-комнатная квартира",
        "3": "3-комнатная квартира",
        "4": "4-комнатная квартира",
        "4+": "4+-комнатная квартира",
        "shared": "Подселение",
    }.get(rooms, "Квартира")


def format_showcase_apartment(ad: LalafoAd | Apartment) -> str:
    lines = [f"🏠 {room_title(ad.rooms)}"]
    lines.append(f"📍 {public_location(ad)}")
    lines.append("🏙 Бишкек")
    lines.append(f"💰 {format_money(ad.price)} сом")
    deposit = (
        f"{format_money(ad.deposit)} сом" if ad.deposit is not None else "не указан"
    )
    lines.append(f"🔐 Депозит: {deposit}")
    return "\n".join(lines)


def unknown_author_label(*, phone: str, price: int, district: str | None, rooms: str) -> str:
    """Use the requested public fallback when the source does not name the author."""
    del phone, price, district, rooms
    return "возможно собственник"


def is_confirmed_owner(ad: LalafoAd | Apartment) -> bool:
    return (
        getattr(ad, "seller_type", None) == "owner"
        and bool(getattr(ad, "owner_listing", False))
    )


def is_supported_source(ad: LalafoAd | Apartment) -> bool:
    url = str(getattr(ad, "source_url", "") or "").casefold()
    return url.startswith((
        "https://lalafo.kg/",
        "https://www.lalafo.kg/",
        *PUBLIC_SITE_PREFIXES,
        "https://t.me/",
        "manual://telegram/",
    ))


def author_label(ad: LalafoAd | Apartment) -> str | None:
    """Internal author label; public cards do not display authorship."""
    if is_confirmed_owner(ad):
        return "👤 Собственник"
    return None


def seller_status(ad: LalafoAd | Apartment) -> str:
    """Backward-compatible value for internal callers and older tests."""
    return author_label(ad) or "неизвестно"


def format_apartment(ad: LalafoAd | Apartment) -> str:
    lines = [f"🏠 {room_title(ad.rooms)}"]
    lines.append(f"📍 {public_location(ad)}")
    lines.append(f"🏙 {ad.city}")
    lines.append(f"💰 {format_money(ad.price)} сом")
    if ad.rooms == "shared":
        lines.append("👥 Совместное проживание")
    if ad.deposit is not None:
        lines.append(f"🔐 Депозит: {format_money(ad.deposit)} сом")
    return "\n".join(lines)


def format_public_apartment(
    ad: LalafoAd | Apartment,
    *,
    bot_username: str,
    wanted_deep_link: bool = False,
    archived: bool = False,
) -> str:
    if archived:
        text = format_apartment(ad)
        if wanted_deep_link:
            text = escape(text)
        return text.rstrip()
    username = bot_username.lstrip("@")
    url = ad_mini_app_url(username, "search")
    action = "Подай заявку на поиск"
    apartment = format_apartment(ad)
    if wanted_deep_link:
        apartment = escape(apartment)
        action = f'<a href="{escape(url, quote=True)}">{action}</a>'
    else:
        action = f"{action} → {url}"
    return (
        f"{apartment}\n\n⚠️ Никому не переводите задаток до заселения."
        f"\n\n🔎 Ищешь квартиру? {action}"
    )
