"""Enroll the three explicitly selected public Lalafo originals."""
import asyncio
from datetime import datetime, timezone

from app.config import get_settings
from app.database import create_engine_and_session
from app.lalafo.public_feed import PublicFeed, parsed_public_ad
from app.models import LalafoAutoReplyMeta
from app.payments.repository import ApartmentRepository
from app.promotions import THREE_HOUR_REPEAT_PREFIX, register_requested
from scripts.publish_inventory import _valid

SOURCE_IDS = (116860070, 48783779, 114595023, 118859955)


async def main():
    settings = get_settings()
    verified = []
    async with PublicFeed(proxy_urls=settings.lalafo_proxy_url, verify_routes=True) as feed:
        for source_id in SOURCE_IDS:
            ad = parsed_public_ad(await feed.detail(source_id))
            valid, reason = _valid(ad, settings)
            if ad.lalafo_id != source_id or not valid or ad.rooms != '1' or not ad.photo_urls:
                raise ValueError(f'Listing {source_id} failed validation: {reason}')
            verified.append(ad)
    engine, sessions = create_engine_and_session(settings.database_url)
    try:
        repo = ApartmentRepository(sessions)
        apartments = [await repo.upsert_discovered(ad) for ad in verified]
        now = datetime.now(timezone.utc)
        async with sessions.begin() as session:
            for apartment in apartments:
                key = THREE_HOUR_REPEAT_PREFIX + str(apartment.id)
                if await session.get(LalafoAutoReplyMeta, key) is None:
                    await register_requested(session, apartment, now=now)
                    session.add(LalafoAutoReplyMeta(key=key, value=str(apartment.lalafo_id)))
        print('ENROLLED_PUBLIC_3H=' + ','.join(map(str, SOURCE_IDS)))
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
