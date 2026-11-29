"""Generate public links for the user's Lalafo profile; never edits listings."""
import asyncio,json
from app.analytics import tracked_link
from app.config import get_settings
from app.database import create_engine_and_session
from app.security import TokenSigner
from app.models import Apartment
from app.inventory import as_utc
from scripts.scrape_publish import apartment_to_ad
from scripts.publish_inventory import _valid
from sqlalchemy import select
from datetime import datetime,timedelta,timezone

async def main():
    settings=get_settings()
    engine,sessions=create_engine_and_session(settings.database_url)
    try:
        async with sessions() as session:
            rows=list((await session.scalars(select(Apartment).where(
                Apartment.active.is_(True),Apartment.availability_status=='active',
                Apartment.last_seen_at>=datetime.now(timezone.utc)-timedelta(hours=24),
                Apartment.phone!='').order_by(Apartment.last_seen_at.desc()).limit(200))).all())
        cards=[]
        for row in rows:
            if not _valid(apartment_to_ad(row),settings)[0]:continue
            cards.append(dict(price=row.price,district=row.district,rooms=row.rooms,
                link=tracked_link(TokenSigner(settings.require_callback_secret()),row.id,
                    source='lalafo',bot_username=settings.telegram_bot_username)))
            if len(cards)==10:break
        print(json.dumps(dict(profile_link="https://t.me/"+settings.telegram_bot_username.lstrip("@")+"?start=src_lalafo",
                              profile_text='Отобранные ИИ квартиры и доступ к контактам — в Rentify. Мы не риелторы; ИИ может ошибаться.',
                              cards=cards),ensure_ascii=False))
    finally:await engine.dispose()

if __name__=='__main__':asyncio.run(main())
