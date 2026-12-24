"""Fresh owner listings from the public MyHouse.kg apartment board."""
import asyncio
from datetime import datetime, timedelta
import json
import re
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from app.lalafo.exclusions import is_excluded_agency, is_excluded_contact
from app.lalafo.models import LalafoAd
from app.listing_policy import RENT_MIN_PRICE, rent_ceiling
from app.public_sources import MYHOUSE
from app.shared_housing import shared_offer
from app.telegram.source_filter import is_lodging_offer
from app.telegram.sources import _telegram_phone, _telegram_rooms, _telegram_source_id

BOARD = "https://myhouse.kg/rent/apartment/"
DETAIL = re.compile(re.escape(MYHOUSE) + r"[a-z0-9-]+-\d+\.html")
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
TZ = ZoneInfo("Asia/Bishkek")


def recent(stamp, now):
    for offset, label in enumerate(("сегодня", "вчера")):
        day = now.astimezone(TZ) - timedelta(days=offset)
        if stamp.casefold().split(",")[0].strip() in (label, f"{day.day} {MONTHS[day.month-1]}"):
            return day.replace(hour=0, minute=0, second=0, microsecond=0)
    return None


def candidates(html, now):
    cards = BeautifulSoup(html, "html.parser").select(".j-item")
    if not cards:
        raise httpx.DecodingError("MyHouseBoardMissing")
    result = {}
    for card in cards:
        link = card.select_one("a[href]")
        date = card.select_one(".it-date")
        price = card.select_one(".it-price")
        if not link or not date or not price or not DETAIL.fullmatch(link["href"]):
            continue
        text = " ".join(card.stripped_strings)
        if "Собственник" not in text or "Частное лицо" not in text:
            continue
        stamp = recent(date.get_text(strip=True), now)
        amount = re.fullmatch(r"(\d{2})\s?(\d{3})\s*сом", price.get_text(strip=True), re.I)
        rooms = _telegram_rooms(text)
        if stamp and amount and rooms in {"1", "2", "studio"}:
            rent = int("".join(amount.groups()))
            if RENT_MIN_PRICE <= rent <= rent_ceiling(rooms):
                result[link["href"]] = (stamp, rooms, rent)
    return result


def parse_detail(html, url, stamp, rooms, rent):
    soup = BeautifulSoup(html, "html.parser")
    title = soup.select_one("h1")
    body = soup.select_one(".vw-descr")
    location = soup.select_one(".rp-vw-head-info")
    if not title or not body or not location or "Бишкек" not in location.get_text():
        return None
    heading = title.get_text(" ", strip=True)
    text = " ".join(body.get_text(" ", strip=True).split())
    if (_telegram_rooms(heading) != rooms or "Тип предложения: Собственник" not in text
            or "Подселение: Без подселения" not in text or "На срок: от" not in text
            or shared_offer(text.replace("Подселение: Без подселения", "")) or is_lodging_offer(text)
            or re.search(r"\b(?:сдан[аоы]?|неактуальн\w*|агентство|комиссия|не собственник)\b", text, re.I)):
        return None
    # Read only the author's public description, never a masked vendor number.
    phone = _telegram_phone(text)
    if not phone:
        return None
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.get_text())
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "Product" or data.get("url") != url:
            continue
        offer = data.get("offers") or {}
        if not isinstance(offer, dict) or offer.get("priceCurrency") != "KGS" or str(offer.get("price")) != str(rent):
            continue
        photos = [p for p in data.get("image") or [] if isinstance(p, str)
                  and p.startswith("https://myhouse.kg/files/images/items/")]
        if not photos:
            return None
        district = next((line.partition(":")[2].strip() for line in body.stripped_strings
                         if line.startswith("Район:")), None)
        ad = LalafoAd(lalafo_id=_telegram_source_id("myhouse:" + url), source_url=url,
                       rooms=rooms, city="Бишкек", district=district, phone=phone, price=rent,
                       currency="KGS", photo_urls=photos, category_id=2044, no_subletting=True,
                       owner_listing=True, seller_type="owner", source_title=heading,
                       source_description=text, source_updated_at=stamp)
        return None if is_excluded_contact(ad) or is_excluded_agency(ad) else ad
    return None


async def scan(client, report, target=None):
    found = {}
    now = datetime.now(TZ)
    for page in range(1, 4):
        url = BOARD if page == 1 else BOARD + f"?c=3025&lt=gallery&page={page}"
        response = await client.get(url)
        response.raise_for_status()
        found.update(await asyncio.to_thread(candidates, response.text, now))
        report["pages_checked"] += 1
        if target in found:
            break
    for url, evidence in found.items():
        if target and url != target:
            continue
        response = await client.get(url)
        if response.status_code in (404, 410):
            continue
        response.raise_for_status()
        report["topics_checked"] += 1
        ad = await asyncio.to_thread(parse_detail, response.text, url, *evidence)
        if ad:
            yield ad


async def fetch_topic(client, url):
    if DETAIL.fullmatch(url):
        async for ad in scan(client, dict(pages_checked=0, topics_checked=0), url):
            return ad
    return None


async def discover(report):
    report.update(pages_checked=0, topics_checked=0, errors=0)
    ads = []
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        try:
            async for ad in scan(client, report):
                ads.append(ad)
        except httpx.HTTPError:
            report["errors"] += 1
    return ads
