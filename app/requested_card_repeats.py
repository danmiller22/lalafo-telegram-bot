"""Repeat only the explicitly enrolled Telegram cards."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import Apartment, RentalFeedState
from app.profile_originals import send_original
from scripts.scrape_publish import apartment_to_ad

PREFIX = "requested_repeat_3h:"
INTERVAL = timedelta(hours=3)
logger = logging.getLogger(__name__)


async def repeat_requested_cards(runtime):
    sessions = runtime.workflow_data["apartments"].sessions
    cutoff = datetime.now(timezone.utc) - INTERVAL
    async with sessions() as session:
        keys = list(await session.scalars(select(RentalFeedState.key).where(
            RentalFeedState.key.startswith(PREFIX),
        )))
        ids = [int(key.removeprefix(PREFIX)) for key in keys]
        if not ids:
            return
        apartments = list(await session.scalars(select(Apartment).where(
            Apartment.id.in_(ids), Apartment.active.is_(True),
            Apartment.availability_status != "unavailable",
            Apartment.publication_status == "published", Apartment.published_at <= cutoff,
            Apartment.telegram_chat_id == runtime.workflow_data["settings"].telegram_group_id,
        ).order_by(Apartment.published_at, Apartment.id)))
    for apartment in apartments:
        try:
            await send_original(runtime, apartment_to_ad(apartment), repeat_after=INTERVAL)
        except Exception as exc:
            logger.warning("Requested card repeat needs attention: %s", type(exc).__name__)


async def run_requested_card_repeats(runtime):
    while True:
        try:
            await repeat_requested_cards(runtime)
        except Exception as exc:
            logger.warning("Requested card repeat cycle failed: %s", type(exc).__name__)
        await asyncio.sleep(30)
