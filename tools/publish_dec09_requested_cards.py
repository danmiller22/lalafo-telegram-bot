"""Publish and enroll only the explicitly requested, freshly verified cards."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from aiogram import Bot
from sqlalchemy import select

from app.analytics import insert_once
from app.config import get_settings
from app.database import create_engine_and_session
from app.inventory import as_utc
from app.listing_quality import central_location_rank
from app.location import public_location
from app.models import Apartment, RentalFeedState
from app.payments.repository import ApartmentRepository
from app.profile_originals import send_original
from app.requested_card_repeats import INTERVAL, PREFIX
from scripts.publish_inventory import _valid
from scripts.scrape_publish import apartment_to_ad

EXPECTED = {118966904: 30000, 118936577: 30000, 118955036: 32000, 111242885: 40000, 118747591: 40000}


async def main():
    settings = get_settings()
    if settings.telegram_group_id != -1004389602150:
        raise ValueError("Unexpected destination")
    engine, sessions = create_engine_and_session(settings.database_url)
    repo = ApartmentRepository(sessions)
    try:
        async with Bot(settings.require_bot_token()) as bot:
            runtime = SimpleNamespace(bot=bot, workflow_data={"settings": settings, "apartments": repo})
            for source_id, price in EXPECTED.items():
                now = datetime.now(timezone.utc)
                async with sessions() as session:
                    row = await session.scalar(select(Apartment).where(Apartment.lalafo_id == source_id))
                if (row is None or not row.active or row.availability_status != "active"
                        or not row.availability_checked_at or
                        as_utc(row.availability_checked_at) < now - timedelta(hours=6)):
                    print(f"REQUESTED {source_id} FRESH_VERIFICATION_MISSING", flush=True)
                    continue
                ad = apartment_to_ad(row)
                if (ad.price != price or central_location_rank(public_location(ad)) != 0
                        or not _valid(ad, settings)[0]):
                    print(f"REQUESTED {source_id} FILTERED", flush=True)
                    continue
                recent = (row.telegram_chat_id == settings.telegram_group_id and row.telegram_message_id
                          and row.published_at and as_utc(row.published_at) > now - INTERVAL)
                try:
                    if not recent and not await send_original(runtime, ad, repeat_after=INTERVAL):
                        print(f"REQUESTED {source_id} RESERVATION_OR_DUPLICATE", flush=True)
                        continue
                except Exception as exc:
                    print(f"REQUESTED {source_id} SEND_UNCONFIRMED {type(exc).__name__}", flush=True)
                    continue
                async with sessions.begin() as session:
                    current = await session.get(Apartment, row.id)
                    if current.telegram_chat_id != settings.telegram_group_id or not current.telegram_message_id:
                        continue
                    await insert_once(session, RentalFeedState, {
                        "key": PREFIX + str(row.id), "value": {"interval_hours": 3},
                    }, "key")
                print(f"REQUESTED {source_id} ENROLLED message_id={current.telegram_message_id}", flush=True)
    finally:
        await engine.dispose()


asyncio.run(main())
