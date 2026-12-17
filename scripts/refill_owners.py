"""Replenish only unseen owner listings. No Telegram credentials or sends."""
import asyncio
from datetime import datetime, timezone, timedelta
import json
import logging
import os

import httpx
from sqlalchemy import select

from app.config import OWNER_ROOM_ROUTES, get_settings
from app.database import create_engine_and_session
from app.inventory import InventoryRepository, REPOST_AFTER_HOURS
from app.lalafo.public_feed import PublicFeed, parsed_public_ad
from app.models import Apartment, ApartmentInventoryQueue
from app.payments.repository import ApartmentRepository
from app.rental_feed import owner_supply_snapshot
from app.state import ListingIndex
from scripts.publish_inventory import _valid


async def collect(source, sessions, settings, stats):
    inventory = InventoryRepository(sessions)
    apartments = ApartmentRepository(sessions)
    seen = set()
    accepted = ListingIndex([])
    workers = asyncio.Semaphore(3)
    added = []

    async def read(source_id):
        try:
            async with workers:
                ad = parsed_public_ad(await source.detail(source_id))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (404, 410):
                return None
            raise
        except ValueError:
            return None
        if ad.seller_type == "owner" and ad.owner_listing and ad.photo_urls and _valid(ad, settings)[0]:
            return ad

    for url in OWNER_ROOM_ROUTES:
        page = 1
        while True:
            data = await source.search(url, page)
            meta = data["_meta"]
            if int(meta["currentPage"]) != page:
                raise ValueError("UnexpectedPage")
            stats["pages"] += 1
            ids = {int(r["id"]) for r in data["items"] if r.get("id") and
                   r.get("status_id") == 2 and not r.get("hide_phone")} - seen
            seen.update(ids)
            async with sessions() as session:
                known = set(await session.scalars(select(Apartment.lalafo_id).where(Apartment.lalafo_id.in_(ids))))
            ads = [a for a in await asyncio.gather(*(read(i) for i in sorted(ids - known))) if a]
            blocked = await inventory.blocked_discovery_ids(ads)
            blocked |= await apartments.duplicate_candidate_ids(
                ads, repost_before=datetime.now(timezone.utc) - timedelta(hours=REPOST_AFTER_HOURS))
            for ad in ads:
                if ad.lalafo_id in blocked or accepted.contains(ad):
                    continue
                apartment = await apartments.upsert_discovered(ad)
                accepted.add(ad)
                added.append(apartment.id)
                stats["new_owner_listings"] += 1
            if page >= int(meta["pageCount"]):
                break
            page += 1
    stats["source_ids"] = len(seen)
    await inventory.schedule_period()
    async with sessions() as session:
        queued = await session.scalars(select(ApartmentInventoryQueue.apartment_id).where(
            ApartmentInventoryQueue.status == "queued", ApartmentInventoryQueue.apartment_id.in_(added)))
        stats["new_queued"] = len(queued.all())
    stats.update(await owner_supply_snapshot(sessions))


async def main():
    logging.disable(logging.CRITICAL)
    stats = {"pages": 0, "new_owner_listings": 0, "complete": False}
    try:
        if not os.getenv("DATABASE_URL"):
            raise RuntimeError("MissingDatabase")
        settings = get_settings()
        engine, sessions = create_engine_and_session(settings.database_url)
        try:
            if os.getenv("BATCH_DIGEST"):
                from app.owner_batch import authorize
                await authorize(sessions, os.environ["BATCH_DIGEST"])
                print("Owner batch authorized for one import; check cloud collector receipt.")
                return 0
            async with PublicFeed(proxy_urls=settings.lalafo_proxy_url, verify_routes=True) as source:
                await collect(source, sessions, settings, stats)
                stats["complete"] = True
        finally:
            await engine.dispose()
    except Exception as exc:
        stats["error"] = type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError):
            stats["http_status"] = exc.response.status_code
    print("OWNER_REFILL_RESULT " + json.dumps(stats), flush=True)
    return 0 if stats["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
