"""Accept recent detail checks for existing requested cards, without sending."""
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit
from sqlalchemy import select
from app.config import get_settings
from app.lalafo.models import LalafoAd
from app.models import Apartment, LalafoAutoReplyMeta
from app.promotions import THREE_HOUR_REPEAT_PREFIX, PUBLIC_REPEAT_PRICES

VERIFIED = "selected_public_detail"


async def apply_checks(sessions, payload):
    from scripts.publish_inventory import _valid
    now = datetime.now(timezone.utc)
    checked = datetime.fromisoformat(payload["checked_at"])
    if not now - timedelta(minutes=5) <= checked <= now:
        raise ValueError("Expired source check")
    confirmed = []
    async with sessions.begin() as session:
        for item in payload["ads"]:
            ad = LalafoAd.model_validate(item)
            if (PUBLIC_REPEAT_PRICES.get(ad.lalafo_id) != ad.price or ad.rooms != "1"
                    or urlsplit(ad.source_url).hostname != "lalafo.kg"
                    or not ad.source_url.endswith("-id-" + str(ad.lalafo_id))
                    or not ad.phone or not _valid(ad, get_settings())[0]):
                continue
            a = await session.scalar(select(Apartment).where(Apartment.lalafo_id == ad.lalafo_id).with_for_update())
            if (not a or not a.active or a.publication_status == "uncertain"
                    or a.phone != ad.phone or a.price != ad.price or a.rooms != ad.rooms
                    or not set(a.photo_urls).intersection(ad.photo_urls)):
                continue
            marker = await session.get(LalafoAutoReplyMeta, THREE_HOUR_REPEAT_PREFIX + str(a.id))
            if not marker or marker.value != str(ad.lalafo_id):
                continue
            if a.availability_checked_at and a.availability_checked_at.replace(tzinfo=timezone.utc) > checked:
                continue
            a.availability_checked_at = checked
            a.availability_status = "active"
            a.availability_reason = VERIFIED
            confirmed.append(ad.lalafo_id)
    return {"source_checks": confirmed}
