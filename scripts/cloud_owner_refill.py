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
READ_INTERVAL = 0.45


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
    failures = 0
    last_start = None
    stopped = False
    gate = asyncio.Lock()

    async def fetch(method, *args):
        nonlocal last_start, stopped
        # Space request starts, including the transition between pages.
        async with gate:
            loop = asyncio.get_running_loop()
            if last_start is not None:
                await asyncio.sleep(max(0, last_start + READ_INTERVAL - loop.time()))
            if stopped:
                return None
            last_start = loop.time()
        try:
            return await method(*args)
        except httpx.HTTPStatusError as exc:
            if terminal(exc):
                stopped = True
            raise

    def terminal(exc):
        # A missing resource is local. Never retry an access restriction.
        return (isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code < 500
                and exc.response.status_code not in (404, 410))

    def report(exc, stage):
        nonlocal failures
        failures += 1
        reason = (f"HTTP_{exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError)
                  else type(exc).__name__)
        print("EXTRA_OWNER_SEARCH_INCOMPLETE", stage, reason, flush=True)

    async def read(i):
        try:
            raw = await fetch(source.detail, i)
            if raw is None:
                return None
            ad = parsed_public_ad(raw)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (404, 410):
                return None
            raise
        except ValueError:
            return None
        if ad.seller_type == "owner" and ad.owner_listing and ad.photo_urls and _valid(ad, get_settings())[0]:
            return ad

    async def scan(routes, *, extra=False):
        nonlocal pages
        consecutive_failures = 0
        for route in routes:
            page = 1
            while True:
                try:
                    data = await fetch(source.search, route, page)
                    meta = data["_meta"]
                    if int(meta["currentPage"]) != page:
                        raise ValueError("UnexpectedPage")
                    count = int(meta["pageCount"])
                    ids = sorted({int(r["id"]) for r in data["items"] if r.get("id")
                                  and r.get("status_id") == 2 and not r.get("hide_phone")
                                  and 25000 <= int(r.get("price") or 0) <= TWO_ROOM_MAX_PRICE} - seen)
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    if not extra:
                        raise
                    report(exc, "search")
                    consecutive_failures += 1
                    if terminal(exc) or consecutive_failures >= 3:
                        return
                    break  # Skip only the broken route.
                consecutive_failures = 0
                pages += 1
                seen.update(ids)
                for start in range(0, len(ids), 3):
                    # Drain in-flight reads before leaving the source context.
                    results = await asyncio.gather(*(read(i) for i in ids[start:start+3]),
                                                   return_exceptions=True)
                    for ad in results:
                        if isinstance(ad, BaseException):
                            if not extra or not isinstance(ad, (httpx.HTTPError, KeyError)):
                                raise ad
                            report(ad, "detail")
                        elif ad and not index.contains(ad):
                            ads.append(ad.model_dump(mode="json"))
                            index.add(ad)
                    if stopped or failures >= 10:
                        return
                if page >= count:
                    break
                page += 1

    await scan(OWNER_ROOM_ROUTES)
    await scan(EXTRA_ROOM_ROUTES, extra=True)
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
