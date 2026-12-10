"""Enroll the four operator-selected original apartments for three-hour repeats."""

import asyncio
from datetime import datetime, timezone

from app.config import get_settings
from app.database import create_engine_and_session
from app.lalafo.exclusions import is_excluded_agency
from app.lalafo.models import PHONE_SOURCE_VERSION
from app.models import RentalFeedState
from app.payments.repository import ApartmentRepository
from app.requested_card_repeats import PREFIX


SOURCE_IDS = (117109657, 118839381, 62588793, 116992102)


async def main():
    settings = get_settings()
    if settings.telegram_group_id != -1004389602150:
        raise ValueError("Unexpected Telegram destination")
    engine, sessions = create_engine_and_session(settings.database_url)
    try:
        repo = ApartmentRepository(sessions)
        verified = []
        for source_id in SOURCE_IDS:
            apartment = await repo.get_by_lalafo(source_id)
            if (
                apartment is None
                or apartment.lalafo_id != source_id
                or apartment.price > 40_000
                or apartment.rooms != "1"
                or not apartment.phone
                or apartment.phone_source_version != PHONE_SOURCE_VERSION
                or len(apartment.photo_urls) < 2
                or is_excluded_agency(apartment)
                or not apartment.active
                or apartment.publication_status != "published"
                or apartment.telegram_chat_id != settings.telegram_group_id
                or not apartment.telegram_message_id
                or not apartment.published_at
            ):
                raise ValueError(f"Original {source_id} has no verified published card")
            verified.append(apartment)
        async with sessions.begin() as session:
            for apartment in verified:
                key = PREFIX + str(apartment.id)
                if await session.get(RentalFeedState, key) is None:
                    session.add(RentalFeedState(
                        key=key,
                        value={"interval_hours": 3, "enrolled_at": datetime.now(timezone.utc).isoformat()},
                    ))
        print("THREE_HOUR_REPEATS_ENROLLED=" + ",".join(map(str, SOURCE_IDS)))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
