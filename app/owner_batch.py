"""One-use, content-bound permission for owner inventory from the cloud collector."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from urllib.parse import urlsplit

from sqlalchemy import select
from app.config import get_settings
from app.inventory import InventoryRepository, REPOST_AFTER_HOURS
from app.lalafo.models import LalafoAd
from app.models import Apartment, ApartmentInventoryQueue, RentalFeedState
from app.rental_feed import owner_supply_snapshot, finish_cycle
from app.state import ListingIndex

KEY = "pending_owner_batch"


async def authorize(sessions, digest):
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("Invalid digest")
    value = {"digest": digest, "expires": (datetime.now(timezone.utc) + timedelta(minutes=8)).isoformat()}
    async with sessions.begin() as session:
        await session.merge(RentalFeedState(key=KEY, value=value))


async def consume(sessions, body):
    async with sessions.begin() as session:
        row = await session.get(RentalFeedState, KEY, with_for_update=True)
        if not row or row.value["digest"] != hashlib.sha256(body).hexdigest():
            return False
        if datetime.fromisoformat(row.value["expires"]) <= datetime.now(timezone.utc):
            return False
        await session.delete(row)
        return True


async def store(apartments, body):
    from scripts.publish_inventory import _valid
    sessions = apartments.sessions
    inventory = InventoryRepository(sessions)
    payload = json.loads(body)
    if payload.get("kind") == "requested_detail_check":
        from app.requested_verification import apply_checks
        return await apply_checks(sessions, payload)
    ads = []
    index = ListingIndex([])
    for item in payload["ads"]:
        ad = LalafoAd.model_validate(item)
        if (ad.seller_type != "owner" or not ad.owner_listing or not ad.photo_urls or ad.lalafo_id <= 0
                or urlsplit(ad.source_url).hostname not in ("lalafo.kg", "www.lalafo.kg")
                or not _valid(ad, get_settings())[0] or index.contains(ad)):
            continue
        index.add(ad)
        ads.append(ad)
    async with sessions() as session:
        known = set(await session.scalars(select(Apartment.lalafo_id).where(
            Apartment.lalafo_id.in_([ad.lalafo_id for ad in ads]))))
    candidates = [ad for ad in ads if ad.lalafo_id not in known]
    blocked = await inventory.blocked_discovery_ids(candidates)
    blocked |= await apartments.duplicate_candidate_ids(
        candidates, repost_before=datetime.now(timezone.utc) - timedelta(hours=REPOST_AFTER_HOURS))
    added = []
    two_room_ids = set()
    for ad in candidates:
        if ad.lalafo_id not in blocked:
            apartment = await apartments.upsert_discovered(ad)
            added.append(apartment.id)
            if ad.rooms == "2":
                two_room_ids.add(apartment.id)
    await inventory.schedule_period()
    async with sessions() as session:
        queued = await session.scalars(select(ApartmentInventoryQueue.apartment_id).where(
            ApartmentInventoryQueue.status == "queued", ApartmentInventoryQueue.apartment_id.in_(added)))
        queued_ids = set(queued.all())
    result = {"complete": True, "pages": int(payload["pages"]), "source_ids": int(payload["source_ids"]),
              "eligible": len(ads), "new_owner_listings": len(added), "new_queued": len(queued_ids),
              "eligible_two_room": sum(ad.rooms == "2" for ad in ads),
              "new_two_room": len(two_room_ids), "new_two_room_queued": len(two_room_ids & queued_ids),
              **await owner_supply_snapshot(sessions)}
    await finish_cycle(sessions, "cloud_owner_feed", result)
    return result
