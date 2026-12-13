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


async def repeat_dec13(runtime):
    from app.profile_originals import DEC13_ORIGINALS
    from app.rental_feed import claim_cycle, finish_cycle
    from app.inventory import as_utc
    from app.lalafo.public_feed import PublicFeed, parsed_public_ad
    from scripts.publish_inventory import _valid

    settings = runtime.workflow_data["settings"]
    if settings.telegram_group_id != -1004389602150:
        return
    repo = runtime.workflow_data["apartments"]
    key = "dec13_repeats"
    if not await claim_cycle(repo.sessions, key, interval=timedelta(minutes=2)):
        return
    pending = []
    for source_id in DEC13_ORIGINALS.values():
        row = await repo.get_by_lalafo(source_id)
        if not row or not row.published_at or as_utc(row.published_at) <= datetime.now(timezone.utc) - INTERVAL:
            pending.append(source_id)
    sent = 0
    if pending:
        async with PublicFeed(proxy_urls=settings.lalafo_proxy_url, verify_routes=True) as feed:
            for source_id in pending:
                try:
                    ad = parsed_public_ad(await feed.detail(source_id))
                    if ad.rooms == "1" and ad.photo_urls and _valid(ad, settings)[0]:
                        sent += int(await send_original(runtime, ad, repeat_after=INTERVAL))
                except Exception as exc:
                    logger.warning("Repeat %s failed: %s", source_id, type(exc).__name__)
    await finish_cycle(repo.sessions, key, {"scheduled": len(DEC13_ORIGINALS),
        "due_at_start": len(pending), "sent": sent})


async def run_requested_card_repeats(runtime):
    while True:
        try:
            await repeat_requested_cards(runtime)
        except Exception as exc:
            logger.warning("Requested card repeat cycle failed: %s", type(exc).__name__)
        try:
            await repeat_dec13(runtime)
        except Exception as exc:
            logger.warning("December repeat cycle failed: %s", type(exc).__name__)
        await asyncio.sleep(30)
