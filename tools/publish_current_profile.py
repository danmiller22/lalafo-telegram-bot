"""Run the existing owned-original publisher once, sharing its production leases."""
import asyncio
import json
from types import SimpleNamespace

from aiogram import Bot

from app.config import get_settings
from app.database import create_engine_and_session
from app.payments.repository import ApartmentRepository
from app.profile_originals import scan_profile


async def main():
    settings = get_settings()
    if settings.rental_originals_profile_id != 18041923 or settings.telegram_group_id != -1004389602150:
        raise RuntimeError("Unexpected profile or destination")
    engine, sessions = create_engine_and_session(settings.database_url)
    try:
        async with Bot(settings.require_bot_token()) as bot:
            runtime = SimpleNamespace(bot=bot, workflow_data={
                "settings": settings, "apartments": ApartmentRepository(sessions),
            })
            result = await scan_profile(runtime, requested=True)
            if result is None:
                raise RuntimeError("The shared profile scan is already running")
            print("PROFILE_PUBLICATION=" + json.dumps(result))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
