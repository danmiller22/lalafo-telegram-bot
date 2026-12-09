"""Withdraw the explicitly excluded apartment from the repeating schedule."""
import asyncio
from sqlalchemy import delete, select
from app.config import get_settings
from app.database import create_engine_and_session
from app.models import Apartment, RentalFeedState
from app.requested_card_repeats import PREFIX

async def main():
    settings = get_settings()
    if settings.telegram_group_id != -1004389602150:
        raise ValueError("Unexpected destination")
    engine, sessions = create_engine_and_session(settings.database_url)
    try:
        async with sessions.begin() as session:
            apartment_id = await session.scalar(select(Apartment.id).where(Apartment.lalafo_id == 118693203))
            if apartment_id is None:
                print("KYIV_NOT_ENROLLED")
                return
            result = await session.execute(delete(RentalFeedState).where(
                RentalFeedState.key == PREFIX + str(apartment_id),
            ))
            print(f"KYIV_REPEAT_STOPPED={result.rowcount}")
    finally:
        await engine.dispose()

asyncio.run(main())
