"""Read-only shortlist for central Lalafo advertising."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import httpx
from sqlalchemy import select

from app.config import get_settings
from app.database import create_engine_and_session
from app.lalafo.public_feed import PublicFeed, parsed_public_ad
from app.listing_quality import central_location_rank
from app.location import public_location
from app.models import Apartment
from app.state import ListingIndex
from scripts.publish_inventory import _valid
from scripts.scrape_publish import apartment_to_ad


def valid(ad, settings):
    return (_valid(ad, settings)[0] and bool(ad.photo_urls)
            and central_location_rank(public_location(ad)) == 0)


async def main():
    settings = get_settings()
    engine, sessions = create_engine_and_session(settings.database_url)
    try:
        async with sessions() as session:
            rows = (await session.scalars(select(Apartment).where(
                Apartment.lalafo_id > 0, Apartment.active.is_(True),
                Apartment.availability_status != "unavailable",
                Apartment.price.between(25000, 40000),
                Apartment.last_seen_at >= datetime.now(timezone.utc) - timedelta(hours=72),
            ).order_by(Apartment.last_seen_at.desc()))).all()
        pool = sorted(((row, apartment_to_ad(row)) for row in rows),
                      key=lambda pair: (pair[1].price > 35000, pair[1].seller_type != "owner", pair[1].price))
        pool = [(row, ad) for row, ad in pool if valid(ad, settings)]
        print("POOL=" + str(len(pool)), flush=True)
        cached_index = ListingIndex([])
        for row, ad in pool:
            if cached_index.contains(ad):
                continue
            cached_index.add(ad)
            print("RECENT=" + json.dumps(dict(url=ad.source_url, price=ad.price,
                district=public_location(ad), rooms=ad.rooms, seller=ad.seller_type,
                photos=len(ad.photo_urls), deposit=ad.deposit,
                checked=(row.availability_checked_at or row.last_seen_at).isoformat()), ensure_ascii=False), flush=True)

        verified = ListingIndex([])
        count = 0
        async with asyncio.timeout(180), PublicFeed() as source:
            for row, cached in pool[:40]:
                if verified.contains(cached):
                    continue
                try:
                    raw = await source.detail(row.lalafo_id)
                    ad = parsed_public_ad(raw)
                except ValueError:
                    continue
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in (404, 410):
                        continue
                    print("SOURCE_HTTP=" + str(exc.response.status_code), flush=True)
                    break
                except httpx.TransportError as exc:
                    print("SOURCE_ERROR=" + type(exc).__name__, flush=True)
                    continue
                if not valid(ad, settings) or verified.contains(ad):
                    continue
                verified.add(ad)
                print("VERIFIED=" + json.dumps(dict(url=ad.source_url, price=ad.price,
                    district=public_location(ad), rooms=ad.rooms, seller=ad.seller_type,
                    photos=len(ad.photo_urls), deposit=ad.deposit), ensure_ascii=False), flush=True)
                count += 1
                if count >= 8:
                    break
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
