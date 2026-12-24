"""Paid, user-submitted classifieds. XPAY and Telegram reservations are shared with wanted ads."""
import asyncio
import base64
from datetime import datetime, timezone
import io
import logging
import re
from typing import Literal
from types import SimpleNamespace
from uuid import UUID

from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from sqlalchemy import select, text, update

from app.config import get_settings
from app.lalafo.exclusions import is_excluded_agency
from app.lalafo.phone import display_phone, normalize_kg_phone
from app.models import AdPlacement, WantedAd
from app.payment_plans import WANTED_SEARCH_PRICE
from app.telegram.miniapp import verify_telegram_init_data
from app.telegram.ad_links import ad_mini_app_url

router = APIRouter(prefix="/advertise")
logger = logging.getLogger(__name__)
RENTAL_FEES = {"owner": 100, "realtor": 200}


class AdvertisingSession(BaseModel):
    init_data: str = Field(max_length=8192)
    draft_id: UUID


class AdvertisingDraft(AdvertisingSession):
    kind: Literal["search", "rental"]
    seller_type: Literal["owner", "realtor"] = "owner"
    rooms: Literal["studio", "1", "2", "3", "4+"]
    district: str = Field(min_length=2, max_length=80)
    budget: int = Field(ge=1000, le=300000)
    move_in: str = Field(default="", max_length=60)
    tenants: str = Field(default="", max_length=100)
    notes: str = Field(default="", max_length=400)
    contact: str = Field(min_length=9, max_length=30)
    photos: list[str] = Field(default_factory=list, max_length=5)


def _context(init_data):
    from app import web

    settings = get_settings()
    runtime = web._bot_runtime
    if runtime is None or not settings.run_bot:
        raise HTTPException(503, "Сервис временно недоступен.")
    user = verify_telegram_init_data(init_data, bot_token=settings.require_bot_token())
    if user is None:
        raise HTTPException(401, "Откройте мини‑апп из Telegram.")
    return settings, runtime, user


def prepare_photos(values):
    photos = []
    for value in values:
        if len(value) > 1_150_000:
            raise ValueError("Image too large")
        with Image.open(io.BytesIO(base64.b64decode(value, validate=True))) as image:
            if image.width * image.height > 16_000_000:
                raise ValueError("Image too large")
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((1280, 1280))
            data = io.BytesIO()
            image.save(data, "JPEG", quality=83)
            encoded = base64.b64encode(data.getvalue()).decode("ascii")
            if encoded not in photos:
                photos.append(encoded)
    return photos


async def find_placement(session, user_id, draft_id):
    return (await session.execute(
        select(AdPlacement, WantedAd).join(WantedAd, WantedAd.id == AdPlacement.wanted_ad_id).where(
            AdPlacement.draft_key == str(draft_id), WantedAd.telegram_user_id == user_id,
        )
    )).one_or_none()


@router.get("", response_class=HTMLResponse, include_in_schema=False)
async def screen():
    from app.advertising_ui import html
    return html()


@router.get("/{kind}", response_class=HTMLResponse, include_in_schema=False)
async def selected_screen(kind: Literal["rental", "search"]):
    from app.advertising_ui import html
    return html(kind)


@router.post("/api/status", include_in_schema=False)
async def placement_status(payload: AdvertisingSession):
    _, runtime, user = _context(payload.init_data)
    async with runtime.workflow_data["wanted_ads"].sessions() as session:
        row = await find_placement(session, user.id, payload.draft_id)
    if row is None:
        return {"status": "missing"}
    placement, ad = row
    return {"status": ad.status, "amount": placement.amount, "message_id": ad.telegram_message_id}


@router.post("/api/resume", include_in_schema=False)
async def resume_checkout(payload: AdvertisingSession):
    settings, runtime, user = _context(payload.init_data)
    sessions = runtime.workflow_data["wanted_ads"].sessions
    async with sessions() as session:
        row = await find_placement(session, user.id, payload.draft_id)
    if row is None:
        raise HTTPException(404, "Объявление не найдено.")
    placement, ad = row
    return await _payment_link(sessions, settings, ad.id, ad.status, placement.amount)


@router.post("/api/checkout", include_in_schema=False)
async def checkout(payload: AdvertisingDraft):

    settings, runtime, user = _context(payload.init_data)
    if not settings.xpay_auto_enabled:
        raise HTTPException(503, "XPAY временно недоступен.")
    username = user.username if re.fullmatch(r"[A-Za-z0-9_]{5,32}", user.username or "") else None
    try:
        if not re.fullmatch(r"\+?[0-9\s().-]+", payload.contact.strip()):
            raise ValueError("Invalid phone characters")
        contact = normalize_kg_phone(payload.contact)
    except ValueError:
        raise HTTPException(400, "Введите номер телефона Кыргызстана для связи.") from None
    if not payload.district.strip() or is_excluded_agency(SimpleNamespace(
        phone=contact,
        source_description=" ".join((payload.district, payload.notes, payload.tenants, payload.move_in))
    )):
        raise HTTPException(400, "Проверьте район и описание объявления.")
    photos = []
    if payload.kind == "rental":
        from app.listing_policy import rent_ceiling
        ceiling = rent_ceiling(payload.rooms)
        if payload.budget > ceiling:
            raise HTTPException(400, f"Максимальная аренда для витрины — {ceiling:,} сом.".replace(",", " "))
        if not payload.photos:
            raise HTTPException(400, "Добавьте хотя бы одно фото квартиры.")
        try:
            photos = await asyncio.to_thread(prepare_photos, payload.photos)
        except (OSError, ValueError, Image.DecompressionBombError):
            raise HTTPException(400, "Не удалось прочитать фото. Выберите другие фотографии.") from None
    sessions = runtime.workflow_data["wanted_ads"].sessions
    async with sessions.begin() as session:
        if session.bind.dialect.name == "postgresql":
            await session.execute(text("SELECT pg_advisory_xact_lock(731290535, :uid)"),
                                  {"uid": user.id % 2147483647})
        row = await find_placement(session, user.id, payload.draft_id)
        if row is None:
            ad = WantedAd(telegram_user_id=user.id, username=username, first_name=user.first_name,
                         rooms=payload.rooms, district=payload.district.strip(), budget=payload.budget,
                         move_in=payload.move_in.strip(), tenants=payload.tenants.strip(),
                         notes=payload.notes.strip(), contact=contact, status="awaiting_payment")
            session.add(ad)
            await session.flush()
            amount = RENTAL_FEES[payload.seller_type] if payload.kind == "rental" else WANTED_SEARCH_PRICE
            session.add(AdPlacement(draft_key=str(payload.draft_id), wanted_ad_id=ad.id, kind=payload.kind,
                                     seller_type=payload.seller_type if payload.kind == "rental" else None,
                                     amount=amount, photos=photos))
        else:
            placement, ad = row
            expected_amount = RENTAL_FEES[payload.seller_type] if payload.kind == "rental" else WANTED_SEARCH_PRICE
            if (placement.kind, placement.amount, ad.budget, ad.rooms, ad.district, ad.contact) != (
                payload.kind, expected_amount, payload.budget, payload.rooms, payload.district.strip(), contact
            ):
                raise HTTPException(409, "Для другого объявления начните новое размещение.")
            amount = placement.amount
        ad_id, current = ad.id, ad.status
    return await _payment_link(sessions, settings, ad_id, current, amount)


async def _payment_link(sessions, settings, ad_id, current, amount):
    from app.xpay import create_checkout

    if current != "awaiting_payment":
        return {"status": current, "amount": amount}
    try:
        url, _ = await create_checkout(sessions, settings, wanted_ad_id=ad_id)
    except Exception as exc:
        logger.warning("Advertising checkout unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Не удалось открыть XPAY. Повторите попытку через несколько секунд.") from None
    return {"status": current, "payment_url": url, "amount": amount}


async def publish_rental(repository, settings, bot, ad_id, placement):
    async with repository.sessions.begin() as session:
        claim = await session.execute(update(WantedAd).where(
            WantedAd.id == ad_id, WantedAd.status == "paid",
        ).values(status="publishing"))
        if claim.rowcount != 1:
            return
    ad = await repository.get(ad_id)
    rooms = "Студия" if ad.rooms == "studio" else f"Квартира · {ad.rooms} комн."
    kind = "Собственник" if placement.seller_type == "owner" else "Риелтор"
    amount = f"{ad.budget:,}".replace(",", " ")
    caption = (
        f"🏠 {rooms}\n📍 {ad.district}\n🏙 Бишкек\n💰 {amount} сом/мес.\n"
        f"Автор указал: {kind.lower()}\n\n"
        + (ad.notes + "\n\n" if ad.notes else "")
        + "⚠️ Никому не переводите задаток до заселения."
    )
    if ad.contact.startswith("+"):
        caption += f"\n📞 Контакты: {display_phone(ad.contact)}"
    rows = [
        [InlineKeyboardButton(text="Разместить жильё",
                              url=ad_mini_app_url(settings.telegram_bot_username, "rental"))],
        [InlineKeyboardButton(text="🛟 Техподдержка", url=settings.support_bot_url)],
    ]
    if ad.username:
        rows.insert(0, [InlineKeyboardButton(text="Написать автору", url=f"https://t.me/{ad.username}")])
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        files = [BufferedInputFile(base64.b64decode(value), filename=f"photo-{i}.jpg")
                 for i, value in enumerate(placement.photos, start=1)]
        if len(files) == 1:
            await bot.send_photo(settings.telegram_group_id, files[0])
        else:
            await bot.send_media_group(settings.telegram_group_id, [InputMediaPhoto(media=file) for file in files])
        await asyncio.sleep(max(0, settings.showcase_card_interval_seconds))
        message = await bot.send_message(settings.telegram_group_id, caption, reply_markup=keyboard)
    except Exception as exc:
        logger.warning("Paid rental placement needs reconciliation: %s", type(exc).__name__)
        return
    await repository.mark_published(ad_id, message.message_id)
    # Photos have already been delivered to Telegram.
    async with repository.sessions.begin() as session:
        row = await session.get(AdPlacement, placement.draft_key)
        if row is not None:
            row.photos = []
