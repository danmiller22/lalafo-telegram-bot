"""Publish and enroll only the explicitly requested, freshly verified cards."""
import asyncio
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from aiogram import Bot
from sqlalchemy import select

from app.analytics import insert_once
from app.config import get_settings
from app.database import create_engine_and_session
from app.inventory import as_utc
from app.models import Apartment, RentalFeedState
from app.payments.repository import ApartmentRepository
from app.profile_originals import send_original
from app.requested_card_repeats import INTERVAL, PREFIX
from scripts.publish_inventory import _valid
from app.lalafo.models import LalafoAd
from tools.lalafo_campaign_session import load_session

EXPECTED = {118966904: 30000, 118677090: 33000, 117167070: 36000, 118693203: 40000, 117058994: 40000}


async def main():
    settings = get_settings()
    if settings.telegram_group_id != -1004389602150:
        raise ValueError("Unexpected destination")
    engine, sessions = create_engine_and_session(settings.database_url)
    repo = ApartmentRepository(sessions)
    try:
        envelope = json.loads(Path("tools/dec09_five_sealed.json").read_text())
        payload = await load_session(envelope["sealed_card"], key_name=envelope["key_name"])
        if datetime.fromisoformat(payload["verified_at"]) < datetime.now(timezone.utc) - timedelta(hours=1):
            raise RuntimeError("Verified package has expired")
        ads = {ad.lalafo_id: ad for ad in map(LalafoAd.model_validate, payload["ads"])}
        if {i: ad.price for i, ad in ads.items()} != EXPECTED:
            raise ValueError("Package differs from the approved list")
        from sqlalchemy import delete
        async with sessions.begin() as session:
            replaced_ids = list(await session.scalars(select(Apartment.id).where(
                Apartment.lalafo_id.in_([118955036, 111242885]))))
            await session.execute(delete(RentalFeedState).where(
                RentalFeedState.key.in_([PREFIX + str(i) for i in replaced_ids])))
        async with Bot(settings.require_bot_token()) as bot:
            runtime = SimpleNamespace(bot=bot, workflow_data={"settings": settings, "apartments": repo})
            for source_id, ad in ads.items():
                now = datetime.now(timezone.utc)
                if not _valid(ad, settings)[0]:
                    print(f"REQUESTED {source_id} FILTERED", flush=True)
                    continue
                row = await repo.upsert_discovered(ad)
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
