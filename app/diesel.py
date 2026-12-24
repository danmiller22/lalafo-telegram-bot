"""Public Bishkek rental offers from Diesel Forum. Read only the original post."""
import asyncio
from datetime import datetime, timedelta, timezone
import re

import httpx
from bs4 import BeautifulSoup

from app.lalafo.exclusions import is_excluded_agency
from app.lalafo.models import LalafoAd
from app.listing_policy import PUBLIC_ROOMS, rent_ceiling, RENT_MIN_PRICE
from app.location import source_location
from app.public_sources import DIESEL as TOPIC
from app.shared_housing import shared_offer
from app.telegram.source_filter import is_lodging_offer, is_owner_offer
from app.telegram.sources import _telegram_phone, _telegram_price, _telegram_rooms, _telegram_source_id

BASE = "https://diesel.elcat.kg/index.php?"
SECTIONS = (305, 365)
PHOTO = re.compile(r"https://diesel\.elcat\.kg/uploads/monthly_\d{2}_\d{4}/[\w.-]+\.(?:jpg|jpeg|png|webp)", re.I)
OFFER = re.compile(r"\b(?:сдам|сдаю|сда[её]тся|сда[её]м|в аренду)\b", re.I)
WRONG = re.compile(r"\b(?:сдан[аоы]?|снят[аоы]?|закрыт[аоы]?|неактуальн\w*|сниму|ищу|прода\w*|"
                   r"общежит\w*|времян\w*|временк\w*|тр[её]ш\w*|евро[- ]?тр\w*|тр[её]хком\w*|"
                   r"ош[ае]?|балыкчы|иссык[- ]кул\w*|токмок\w*|каракол\w*|кант[еа]?)\b"
                   r"|\b[3-9]\s*[-хx ]*\s*к(?:ом\w*|в)?\b|\bне\s+актуальн|\bсда\w*\s+комнату?\b", re.I)
CITY = re.compile(r"\b(?:бишкек\w*|восток[- ]?5|бишкек[- ]?парк|дордой плаза|верхний джал|асанбай|"
                  r"тунгуч|аламе[дт]ин[- ]?1|юг[- ]?2|политех|моссовет)\b", re.I)


def topic_ids(html):
    soup = BeautifulSoup(html, "html.parser")
    ids = []
    for link in soup.select("a.topic_title[href]"):
        title = link.get_text(" ", strip=True)
        match = re.search(r"[?&]showtopic=(\d+)", link["href"])
        if (match and not WRONG.search(title) and
                re.search(r"квартир|студи|однуш|двуш|одноком|двухком|\b[12]\s*[- ]?\s*к", title, re.I)):
            ids.append(match[1])
    return list(dict.fromkeys(ids))[:18]


def parse_topic(html, url, now):
    if not re.fullmatch(re.escape(TOPIC) + r"\d+", url):
        return None
    soup = BeautifulSoup(html, "html.parser")
    post = soup.select_one(".post_block")
    heading = soup.select_one("h1.ipsType_pagetitle")
    if not post or not heading or soup.select_one(".topic_closed, .ipsButton_closed"):
        return None
    stamp = post.select_one("abbr.published[title]")
    body = post.select_one(".post.entry-content")
    if not stamp or not body:
        return None
    try:
        created = datetime.fromisoformat(stamp["title"])
    except ValueError:
        return None
    if not created.tzinfo or not now - timedelta(hours=48) <= created <= now:
        return None
    for quote in body.select("blockquote, .ipsBlockquote, .edit"):
        quote.decompose()
    title = heading.get_text(" ", strip=True)
    text = title + "\n" + body.get_text("\n", strip=True)
    if (not OFFER.search(text) or not re.search(r"квартир|\bкв\.|студи|однуш|двуш", text, re.I)
            or WRONG.search(text) or shared_offer(text) or is_lodging_offer(text)
            or re.search(r"\$|\b(?:usd|доллар\w*)\b", text, re.I)):
        return None
    city = CITY.search(text)
    if not city:
        return None
    rooms, phone, price = _telegram_rooms(text), _telegram_phone(text), _telegram_price(text)
    photos = list(dict.fromkeys(img["src"] for img in post.select("img.attach[src]")
                                if PHOTO.fullmatch(img["src"])))
    if not (rooms in PUBLIC_ROOMS and phone and photos and price and RENT_MIN_PRICE <= price <= rent_ceiling(rooms)):
        return None
    sections = {int(m[1]) for a in soup.select("a[href*=showforum]")
                if (m := re.search(r"[?&]showforum=(305|365)\b", a["href"]))}
    if not sections:
        return None
    agent = 365 in sections or bool(re.search(r"\b(?:ри[еэ]лтор|агентство|комиссия)\b", text, re.I))
    if not agent and not is_owner_offer(text):
        return None
    district = source_location(None, text) or city[0]
    ad = LalafoAd(lalafo_id=_telegram_source_id("diesel:" + url), source_url=url, phone=phone,
                  price=price, currency="KGS", rooms=rooms, district=district, city="Бишкек",
                  photo_urls=photos, category_id=2044, no_subletting=True, owner_listing=not agent,
                  seller_type="realtor" if agent else "owner", source_title=title, source_description=text,
                  source_created_at=created, source_updated_at=created)
    return None if is_excluded_agency(ad) else ad


async def fetch_topic(client, url):
    if not re.fullmatch(re.escape(TOPIC) + r"\d+", url):
        return None
    response = await client.get(url)
    if response.status_code in (404, 410):
        return None
    response.raise_for_status()
    return parse_topic(response.text, url, datetime.now(timezone.utc))


async def discover(report):
    report.update(sections_checked=0, topics_checked=0, errors=0, retries=0, error_types={})
    ads, seen = [], set()
    stopped = False
    deadline = asyncio.get_running_loop().time() + 135

    async def read(operation, arg):
        nonlocal stopped
        for attempt in range(2):
            if stopped:
                return None
            remaining = deadline - asyncio.get_running_loop().time()
            try:
                async with asyncio.timeout(min(remaining, 18)):
                    return await operation(client, arg)
            except (httpx.HTTPError, TimeoutError) as exc:
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                if status in (403, 429):
                    stopped = True
                if (not attempt and remaining > 22 and not stopped
                        and (status in (502, 503, 504) or isinstance(exc, (httpx.TransportError, TimeoutError)))):
                    report["retries"] += 1
                    await asyncio.sleep(0.5)
                    continue
                reason = f"HTTP{status}" if status else type(exc).__name__
                counts = report["error_types"]
                counts[reason] = counts.get(reason, 0) + 1
                report["errors"] += 1
                return None

    async def section_ids(client, section):
        response = await client.get(BASE + "showforum=" + str(section))
        response.raise_for_status()
        return topic_ids(response.text)

    async def topic(client, topic_id):
        ad = await fetch_topic(client, TOPIC + topic_id)
        report["topics_checked"] += 1
        if ad:
            ads.append(ad)

    async with httpx.AsyncClient(timeout=httpx.Timeout(15, connect=6), follow_redirects=False) as client:
        pending = []
        for section in SECTIONS:
            ids = await read(section_ids, section)
            if ids is not None:
                report["sections_checked"] += 1
                pending.extend(i for i in ids if i not in seen)
                seen.update(ids)
        # A slow topic should not block two other workers from starting new reads.
        queue = iter(pending)

        async def worker():
            while not stopped and asyncio.get_running_loop().time() < deadline:
                topic_id = next(queue, None)
                if topic_id is None:
                    return
                await read(topic, topic_id)

        await asyncio.gather(*(worker() for _ in range(3)))
        report["unread_topics"] = len(list(queue))
    return ads
