"""Read public monthly offers, confirming both seller and listing on every refresh."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import re
from uuid import UUID

import httpx
from bs4 import BeautifulSoup

from app.lalafo.exclusions import is_excluded_agency, is_excluded_contact
from app.lalafo.models import LalafoAd
from app.listing_policy import RENT_MIN_PRICE, rent_ceiling
from app.public_sources import STROKA
from app.shared_housing import shared_offer
from app.telegram.source_filter import is_lodging_offer
from app.telegram.sources import _telegram_phone, _telegram_source_id

SEARCH = "https://stroka.kg/arenda"
PHOTO = "https://api.stroka.kg/UploadsImages/"
WRONG = re.compile(r"\b(?:сдан[аоы]?|неактуальн\w*|посуточно|агентство|ри[еэ]лтор|комиссия|"
                   r"тр[её]хком\w*|тр[её]ш\w*|[3-9]\s*[-х ]*ком\w*|не\s+собственник)\b", re.I)


def parse_page(html, page):
    # The public listing includes the author type and last availability confirmation.
    for node in BeautifulSoup(html, "html.parser").select("script"):
        if '"initialData"' not in node.text.replace('\\"', '"') or 'self.__next_f.push(' not in node.text:
            continue
        chunk = json.JSONDecoder().raw_decode(node.text.split("push(", 1)[1])[0][1]
        data = json.JSONDecoder().raw_decode(chunk.partition('"initialData":')[2])[0]
        if data["page"] != page or not isinstance(data["items"], list):
            raise ValueError("StrokaPageMismatch")
        return data
    raise ValueError("StrokaSearchMissing")


def candidate(item, now):
    if (item.get("category") != "Rent" or item.get("rentType") != "PerMonth"
            or item.get("buildingType") != "Квартира" or item.get("region") != "Бишкек"
            or item.get("ownerType") != "Owner" or item.get("userType") != "Owner"
            or item.get("agencyId") or item.get("rooms") not in (1, 2)
            or not isinstance(item.get("cost"), int)
            or not RENT_MIN_PRICE <= item["cost"] <= rent_ceiling(str(item["rooms"]))):
        return None
    try:
        confirmed = datetime.fromisoformat(str(item.get("availabilityConfirmedAt")))
        uid = UUID(str(item.get("id")))
    except ValueError:
        return None
    if confirmed.tzinfo and now - timedelta(hours=48) <= confirmed <= now:
        return STROKA + str(uid), confirmed


def parse_detail(html, url, item, confirmed):
    for node in BeautifulSoup(html, "html.parser").select('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.get_text())
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("url") == url:
            break
    else:
        return None
    offer = data.get("offers") or {}
    rooms = [p.get("value") for p in data.get("additionalProperty", []) if p.get("name") == "Комнат"]
    if (rooms != [item["rooms"]] or offer.get("priceCurrency") != "KGS" or offer.get("price") != item["cost"]
            or offer.get("url") != url or offer.get("availability") != "https://schema.org/InStock"
            or offer.get("businessFunction") != "https://schema.org/LeaseOut"):
        return None
    title = data.get("name") or ""
    description = data.get("description") or ""
    text = title + " " + description
    phone = _telegram_phone(description)
    photos = list(dict.fromkeys(x for x in data.get("image", []) if isinstance(x, str) and x.startswith(PHOTO)))
    if not phone or not photos or WRONG.search(text) or shared_offer(text) or is_lodging_offer(text):
        return None
    ad = LalafoAd(lalafo_id=_telegram_source_id("stroka:" + url), source_url=url, phone=phone,
                  price=item["cost"], currency="KGS", rooms=str(item["rooms"]), district=item.get("district"),
                  city="Бишкек", photo_urls=photos, category_id=2044, no_subletting=True,
                  owner_listing=True, seller_type="owner", source_title=title,
                  source_description=description, source_updated_at=confirmed,
                  source_created_at=datetime.fromisoformat(item["createdAt"]))
    return None if is_excluded_contact(ad) or is_excluded_agency(ad) else ad


async def listings(client, report):
    seen = set()
    now = datetime.now(timezone.utc)
    for page in range(1, 9):
        response = await client.get(SEARCH if page == 1 else f"{SEARCH}?page={page}")
        response.raise_for_status()
        try:
            data = await asyncio.to_thread(parse_page, response.text, page)
            report["pages_checked"] += 1
            for item in [*data["pinnedAds"], *data["items"]]:
                match = candidate(item, now)
                if match and match[0] not in seen:
                    seen.add(match[0])
                    yield match[0], item, match[1]
            if page * data["pageSize"] >= data["totalCount"]:
                break
        except (KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
            raise httpx.DecodingError("StrokaSearchInvalid") from exc


async def detail(client, url, item, confirmed):
    response = await client.get(url)
    if response.status_code in (404, 410):
        return None
    response.raise_for_status()
    try:
        return await asyncio.to_thread(parse_detail, response.text, url, item, confirmed)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise httpx.DecodingError("StrokaDetailInvalid") from exc


async def fetch_topic(client, url):
    async for link, item, confirmed in listings(client, {"pages_checked": 0}):
        if link == url:
            return await detail(client, link, item, confirmed)
    return None


async def discover(report):
    report.update(pages_checked=0, topics_checked=0, errors=0)
    ads = []
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        try:
            async for url, item, confirmed in listings(client, report):
                report["topics_checked"] += 1
                ad = await detail(client, url, item, confirmed)
                if ad:
                    ads.append(ad)
        except httpx.HTTPError:
            report["errors"] += 1
    return ads
