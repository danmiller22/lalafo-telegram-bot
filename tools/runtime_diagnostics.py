import asyncio
from sqlalchemy import select
from app.config import get_settings
from app.database import create_engine_and_session
from app.models import Apartment


async def main():
    engine, sessions = create_engine_and_session(get_settings().database_url)
    try:
        async with sessions() as session:
            rows = (await session.execute(select(
                Apartment.lalafo_id, Apartment.telegram_message_id,
                Apartment.published_at, Apartment.publication_status
            ).where(Apartment.lalafo_id.in_([116876840, 118669838])))).all()
            for row in rows:
                print("BISHKEK_PARK_RECEIPT", *row)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
