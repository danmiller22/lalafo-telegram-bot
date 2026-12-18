"""Provide live source checks to the native scheduler without sending any cards."""
import asyncio
from datetime import datetime, timezone
import json
import secrets
import sys

import httpx
from app.config import get_settings
from app.lalafo.public_feed import PublicFeed, parsed_public_ad
from app.promotions import PUBLIC_REPEAT_PRICES
from scripts.publish_inventory import _valid
from scripts.cloud_owner_refill import submit


async def main(ids):
    ads = []
    checked = datetime.now(timezone.utc)
    async with PublicFeed() as feed:
        for i in dict.fromkeys(ids):
            if i not in PUBLIC_REPEAT_PRICES:
                raise ValueError("Unknown requested source")
            try:
                ad = parsed_public_ad(await feed.detail(i))
            except (ValueError, httpx.HTTPError):
                continue
            if ad.price == PUBLIC_REPEAT_PRICES[i] and ad.rooms == "1" and _valid(ad, get_settings())[0]:
                ads.append(ad.model_dump(mode="json"))
    if not ads:
        print("No active matching sources")
        return
    body = json.dumps({"nonce": secrets.token_hex(32), "kind": "requested_detail_check",
                       "checked_at": checked.isoformat(), "ads": ads}).encode()
    print(await submit(body))


if __name__ == "__main__":
    asyncio.run(main(map(int, sys.argv[1:])))
