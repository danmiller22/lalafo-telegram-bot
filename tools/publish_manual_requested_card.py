"""Publish one authorized owner card with an encrypted private contact."""
import argparse
import asyncio
import base64
import hashlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot
from PIL import Image, ImageOps

from app.analytics import insert_once
from app.manual_card_photos import photo_key
from sqlalchemy import select, func

from app.config import get_settings
from app.database import create_engine_and_session
from app.lalafo.models import LalafoAd
from app.models import DailyFeaturedPublication, LalafoAutoReplyMeta, RentalFeedState
from app.requested_card_repeats import PREFIX
from app.payments.repository import ApartmentRepository
from app.security import TokenSigner
from app.telegram.publisher import TelegramPublisher
from tools.lalafo_campaign_session import load_session


async def register_photos(sessions, encoded_photos, base_url):
    if not isinstance(encoded_photos, list) or not 1 <= len(encoded_photos) <= 10:
        raise ValueError("Expected one to ten attached photos")
    photos = []
    for value in encoded_photos:
        if len(value) > 2_000_000:
            raise ValueError("Attached photo exceeds the size limit")
        with Image.open(io.BytesIO(base64.b64decode(value, validate=True))) as image:
            if image.format != "JPEG" or image.width * image.height > 16_000_000:
                raise ValueError("Expected a JPEG photo of the apartment")
            cleaned = ImageOps.exif_transpose(image).convert("RGB")
            cleaned.thumbnail((1280, 1280))
            output = io.BytesIO()
            cleaned.save(output, "JPEG", quality=86)
            photos.append(output.getvalue())
    async with sessions.begin() as session:
        urls = []
        for number, photo in enumerate(photos, 1):
            asset_id = hashlib.sha256(photo).hexdigest()[:32]
            await insert_once(session, LalafoAutoReplyMeta, {
                "key": photo_key(asset_id, number), "value": base64.b64encode(photo).decode(),
            }, "key")
            urls.append(f"{base_url}/card-photos/{asset_id}/{number}.jpg")
    return urls


async def publish_card(data, sessions, bot, settings):
    ad = LalafoAd.model_validate(data['ad'])
    if ad.lalafo_id >= 0 or ad.source_url != f'manual://telegram/{abs(ad.lalafo_id)}':
        raise ValueError('Expected a uniquely identified manual card')
    if ad.rooms not in {'1', 'studio'} or not ad.phone:
        raise ValueError('Incomplete manual card')
    standalone = data.get("standalone") is True
    if standalone:
        from app.lalafo.exclusions import is_excluded_agency
        from app.listing_policy import RENT_MIN_PRICE, RENT_MAX_PRICE
        if not RENT_MIN_PRICE <= ad.price <= RENT_MAX_PRICE or is_excluded_agency(ad):
            raise ValueError("Manual card did not pass publication limits")
        if data.get("photos") is not None:
            base = settings.require_public_base_url()
            ad = ad.model_copy(update={"photo_urls": await register_photos(sessions, data["photos"], base)})
    apartments = ApartmentRepository(sessions)
    apartment = await apartments.upsert_discovered(ad, discovery_priority=True)
    marker = f'manual_requested_send:{ad.lalafo_id}'
    message_id = apartment.telegram_message_id
    if not message_id:
        async with sessions.begin() as session:
            if await session.get(LalafoAutoReplyMeta, marker) is not None:
                raise RuntimeError('An earlier manual send needs receipt reconciliation before retry')
            session.add(LalafoAutoReplyMeta(key=marker,value='sending'))
        publisher = TelegramPublisher(bot,chat_id=settings.telegram_group_id,
            signer=TokenSigner(settings.require_callback_secret()),
            bot_username=settings.telegram_bot_username,support_url=settings.support_bot_url)
        sent = await publisher.publish(apartment.id,ad)
        message_id = sent.message_id
        await apartments.mark_published(apartment.id,chat_id=settings.telegram_group_id,
            message_id=message_id,promote_requested=not standalone,acknowledged_at=sent.date)
    if standalone:
        async with sessions.begin() as session:
            row = await session.get(LalafoAutoReplyMeta, marker)
            if row is not None:
                row.value = f"published:{message_id}"
            if data.get("repeat_every_hours") == 3:
                await insert_once(session, RentalFeedState, {
                    "key": PREFIX + str(apartment.id), "value": {"interval_hours": 3},
                }, "key")
                print(f"MANUAL_REPEAT_ENROLLED apartment_id={apartment.id} hours=3")
        print(f"MANUAL_PUBLISHED message_id={message_id} photos={len(ad.photo_urls)} price={ad.price}")
        return message_id
    day = datetime.now(ZoneInfo('Asia/Bishkek')).date()
    async with sessions.begin() as session:
        existing = await session.scalar(select(DailyFeaturedPublication).where(
            DailyFeaturedPublication.managed_lalafo_ad_id == data['managed_ad_id']))
        if existing is not None:
            if existing.source_apartment_id != apartment.id:
                raise RuntimeError('Managed advertisement belongs to another source')
        else:
            slot = int(await session.scalar(select(func.max(DailyFeaturedPublication.slot)).where(
                DailyFeaturedPublication.business_date == day)) or 0)+1
            session.add(DailyFeaturedPublication(business_date=day,slot=slot,
                source_apartment_id=apartment.id,source_lalafo_id=ad.lalafo_id,
                managed_lalafo_ad_id=data['managed_ad_id'],managed_lalafo_ad_url=data['managed_ad_url'],
                lalafo_publication_status=data['managed_publication_status'],
                managed_lalafo_uploaded_photos=len(ad.photo_urls),
                telegram_message_id=message_id,telegram_chat_id=settings.telegram_group_id))
        row = await session.get(LalafoAutoReplyMeta,marker)
        if row is None:
            session.add(LalafoAutoReplyMeta(key=marker,value=f'published:{message_id}'))
        else:
            row.value = f'published:{message_id}'
    print(f'MANUAL_PUBLISHED message_id={message_id} photos={len(ad.photo_urls)} price={ad.price}')
    return message_id


async def main(path):
    envelope=json.loads(Path(path).read_text())
    data=await load_session(envelope['sealed_card'],key_name=envelope['key_name'])
    settings=get_settings()
    if settings.telegram_group_id != -1004389602150:
        raise ValueError("Unexpected manual card destination")
    engine,sessions=create_engine_and_session(settings.database_url)
    bot=Bot(settings.require_bot_token())
    try:
        await publish_card(data,sessions,bot,settings)
    finally:
        await bot.session.close()
        await engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--envelope',required=True)
    asyncio.run(main(parser.parse_args().envelope))
