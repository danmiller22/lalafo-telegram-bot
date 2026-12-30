"""Run in the operator's cloud workspace. Only a salted digest goes to Actions."""
import asyncio
import hashlib
import json
import logging
import secrets
import subprocess
import httpx

from app.config import (
    EXTRA_ROOM_ROUTES as MIXED_ROUTES, OWNER_ROOM_ROUTES,
    OWNER_DISTRICT_ROUTES, TWO_ROOM_DISTRICTS, get_settings,
)
from app.listing_policy import TWO_ROOM_MAX_PRICE
from app.lalafo.public_feed import PublicFeed, parsed_public_ad
from app.state import ListingIndex
from scripts.publish_inventory import _valid

DESTINATION = "https://statutory-mallissa-2danmiller-f1c1b08d.koyeb.app/internal/lalafo/owner-batch"
REPO = "danmiller22/lalafo-telegram-bot"


# The hosted mixed search already covers the cheapest band, but the
# independent cloud sweep must also cover it when the hosted API is down.
EXTRA_ROOM_ROUTES = (
    *(url.replace("/owner?", "?") for url in OWNER_ROOM_ROUTES[:2]),
    *MIXED_ROUTES,
    *OWNER_DISTRICT_ROUTES,
    *TWO_ROOM_DISTRICTS,
)


async def gather(source):
    ads = []
    seen = set()
    pages = 0
    index = ListingIndex([])
    workers = asyncio.Semaphore(3)

    async def read(i):
        try:
            async with workers:
                ad = parsed_public_ad(await source.detail(i))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (404, 410):
                return None
            raise
        except ValueError:
            return None
        if ad.seller_type == "owner" and ad.owner_listing and ad.photo_urls and _valid(ad, get_settings())[0]:
            return ad

    # Supplement the complete owner sweep with mixed searches. read()
    # accepts only owners explicitly confirmed on the detail page.
    async def scan(routes):
        nonlocal pages
        for route in routes:
            page = 1
            while True:
                data = await source.search(route, page)
                meta = data["_meta"]
                if int(meta["currentPage"]) != page:
                    raise ValueError("UnexpectedPage")
                pages += 1
                ids = {int(r["id"]) for r in data["items"] if r.get("id") and r.get("status_id") == 2
                       and not r.get("hide_phone") and 25000 <= int(r.get("price") or 0) <= TWO_ROOM_MAX_PRICE} - seen
                seen.update(ids)
                for ad in await asyncio.gather(*(read(i) for i in sorted(ids))):
                    if ad and not index.contains(ad):
                        ads.append(ad.model_dump(mode="json"))
                        index.add(ad)
                if page >= int(meta["pageCount"]):
                    break
                page += 1

    await scan(OWNER_ROOM_ROUTES)
    try:
        await scan(EXTRA_ROOM_ROUTES)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        # Keep the completed citywide owner batch even if the optional
        # enrichment is interrupted. Never retry access denials.
        print("EXTRA_OWNER_SEARCH_INCOMPLETE", type(exc).__name__, flush=True)
    return json.dumps({"nonce": secrets.token_hex(32), "pages": pages, "source_ids": len(seen),
                       "ads": ads}, ensure_ascii=False, separators=(",", ":")).encode()


async def submit(body):
    digest = hashlib.sha256(body).hexdigest()
    subprocess.run(["gh", "workflow", "run", "refill-owners.yml", "--repo", REPO, "--ref", "main",
                    "-f", "batch_digest=" + digest], check=True, stdout=subprocess.DEVNULL)
    async with httpx.AsyncClient(timeout=180) as client:
        await asyncio.sleep(25)
        for _ in range(36):
            await asyncio.sleep(6)
            response = await client.post(DESTINATION, content=body, headers={"Content-Type":"application/json"})
            if response.status_code == 425:
                continue
            response.raise_for_status()
            return response.json()
    raise TimeoutError("Batch authorization timed out")


async def main():
    logging.disable(logging.CRITICAL)
    async with PublicFeed() as source:
        body = await gather(source)
    print("OWNER_REFILL_RESULT", json.dumps(await submit(body)), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
