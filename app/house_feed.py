"""Bishkek monthly listings with a public contact in the author's description."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import re
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from app.lalafo.exclusions import is_excluded_agency
from app.lalafo.models import LalafoAd
from app.listing_policy import rent_ceiling, RENT_MIN_PRICE
from app.public_sources import HOUSE as PREFIX
from app.shared_housing import shared_offer
from app.telegram.source_filter import is_lodging_offer
from app.telegram.sources import _telegram_phone, _telegram_source_id

BASE = "https://www.house.kg"
SEARCH = BASE + "/snyat-kvartiru?town=2&rooms=1&page="
OWNER_SEARCH = SEARCH.replace("&page=", "&is_owner=1&page=")
TWO_SEARCH = SEARCH.replace("rooms=1", "rooms=2")
TWO_OWNER_SEARCH = OWNER_SEARCH.replace("rooms=1", "rooms=2")
DETAIL = re.compile(re.escape(PREFIX) + r"[a-zA-Z0-9-]+")
PRICE = re.compile(r"(?<!\d)(\d{2})\s?(\d{3})\s*⃀\s*/\s*мес")
PHOTOS = "https://cdn.house.kg/house/images/"


def candidates(html, *, owners_only=False, rooms="1"):
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("article")
    if not cards:
        raise ValueError("HouseSearchMissing")
    result = []
    for card in cards:
        link = card.select_one('a[href^="/details/"]')
        text = " ".join(card.stripped_strings)
        price = PRICE.search(text)
        if not link or not price or not RENT_MIN_PRICE <= int(''.join(price.groups())) <= rent_ceiling(rooms):
            continue
        url = BASE + link["href"]
        if owners_only and "Собственник" not in card.stripped_strings:
            continue
        # Preview text may truncate the contact. A full owner detail still
        # needs a public phone in its description, verified again before send.
        if DETAIL.fullmatch(url) and (owners_only or _telegram_phone(text)):
            result.append(url)
    return result


def parse_detail(html, url, now):
    soup = BeautifulSoup(html, "html.parser")
    data = {}
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            obj = json.loads(node.get_text())
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("@type") == "RealEstateListing" and obj.get("url") == url:
            data = obj
            break
    if not data or not DETAIL.fullmatch(url):
        return None
    about, offer = data.get("about") or {}, data.get("offers") or {}
    address = about.get("address") or {}
    description = data.get("description") or ""
    phone = _telegram_phone(description)
    heading = soup.select_one("h1")
    title = heading.get_text(" ", strip=True) if heading else ""
    rooms = str(about.get("numberOfRooms"))
    if (not phone or rooms not in {"1", "2"} or not re.search(rf"сда[её]тся\s+{rooms}\s+комн", title, re.I)
            or about.get("@type") != "Apartment"
            or address.get("addressLocality") != "Бишкек" or offer.get("priceCurrency") != "KGS"
            or offer.get("availability") != "https://schema.org/InStock"
            or shared_offer(description) or is_lodging_offer(description)
            or re.search(r"\b(?:сдан[аоы]?|неактуальн\w*|тр[её]хкомнат\w*|[3-9][-х ]*ком\w*)\b", description, re.I)):
        return None
    try:
        created = datetime.fromisoformat(data["datePosted"])
        price = int(offer["price"])
    except (KeyError, TypeError, ValueError):
        return None
    if not created.tzinfo:
        created = created.replace(tzinfo=ZoneInfo("Asia/Bishkek"))
    if not now - timedelta(hours=48) <= created <= now or not RENT_MIN_PRICE <= price <= rent_ceiling(rooms):
        return None
    shown = PRICE.search(" ".join(soup.stripped_strings))
    if not shown or price != int(''.join(shown.groups())):
        return None
    photos = list(dict.fromkeys(x for x in data.get("image", []) if isinstance(x, str) and x.startswith(PHOTOS)))
    agency = bool(soup.select_one('aside a[href^="/business/"]'))
    owner = not agency and any("Собственник" in a.stripped_strings for a in soup.select('aside a[href^="/user/"]'))
    if not photos or not (agency or owner):
        return None
    ad = LalafoAd(lalafo_id=_telegram_source_id("house:" + url), source_url=url, phone=phone,
                  price=price, currency="KGS", rooms=rooms, district=address.get("streetAddress"),
                  city="Бишкек", photo_urls=photos, category_id=2044, no_subletting=True,
                  owner_listing=owner, seller_type="owner" if owner else "realtor",
                  source_title=title, source_description=description, source_created_at=created,
                  source_updated_at=created)
    return None if is_excluded_agency(ad) else ad


async def fetch_topic(client, url):
    if not DETAIL.fullmatch(url):
        return None
    response = await client.get(url)
    if response.status_code in (404, 410):
        return None
    response.raise_for_status()
    return await asyncio.to_thread(parse_detail, response.text, url, datetime.now(timezone.utc))


async def discover(report):
    report.update(pages_checked=0, topics_checked=0, errors=0)
    # Revisit the front pages and rotate the remaining pages every half-hour.
    start = 3 + 4 * (int(datetime.now(timezone.utc).timestamp() // 1800) % 6)
    seen, ads = set(), []
    report.update(owner_pages=0, owner_candidates=0, owners_verified=0, incomplete=False)
    deadline = asyncio.get_running_loop().time() + 130
    stopped = False
    async with httpx.AsyncClient(timeout=12, follow_redirects=False) as client:
        async def read(operation, *args):
            nonlocal stopped
            try:
                return await operation(*args)
            except (httpx.HTTPError, ValueError) as exc:
                report["errors"] += 1
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (403, 429):
                    stopped = True
                return []

        async def search(route, page, owners_only):
            response = await client.get(route + str(page))
            response.raise_for_status()
            links = await asyncio.to_thread(candidates, response.text, owners_only=owners_only,
                                            rooms="2" if route in (TWO_OWNER_SEARCH, TWO_SEARCH) else "1")
            report["pages_checked"] += 1
            report["owner_pages"] += int(owners_only)
            return links

        async def verify(url, owners_only):
            ad = await fetch_topic(client, url)
            report["topics_checked"] += 1
            if ad and (not owners_only or (ad.owner_listing and ad.seller_type == "owner")):
                ads.append(ad)
                report["owners_verified"] += int(ad.owner_listing)

        # Finish both owner searches before spending time on mixed inventory.
        # A slow page cannot starve the second room type.
        for owners_only, routes, pages in (
            (True, (OWNER_SEARCH, TWO_OWNER_SEARCH), (1, 2, 3)),
            (False, (SEARCH, TWO_SEARCH), (1, 2, *range(start, start + 4))),
        ):
            for page in pages:
                if stopped or asyncio.get_running_loop().time() >= deadline:
                    report["incomplete"] = True
                    return ads
                results = await asyncio.gather(*(read(search, route, page, owners_only) for route in routes))
                urls = list(dict.fromkeys(url for links in results for url in links if url not in seen))
                seen.update(urls)
                if owners_only:
                    report["owner_candidates"] += len(urls)
                for offset in range(0, len(urls), 3):
                    if stopped or asyncio.get_running_loop().time() >= deadline:
                        report["incomplete"] = True
                        return ads
                    await asyncio.gather(*(read(verify, url, owners_only) for url in urls[offset:offset + 3]))
    return ads
