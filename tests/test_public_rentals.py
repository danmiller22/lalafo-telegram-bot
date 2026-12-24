from datetime import datetime, timedelta, timezone
import json

import pytest

from app import diesel, house_feed
from app.config import Settings
from app.inventory import InventoryRepository
from app.models import ApartmentInventoryQueue
from app.promotions import publication_counts_in_window, record_delivery
from scripts.collect_telegram_inventory import store_offers
from tests.helpers import make_ad

NOW = datetime(2026, 12, 20, 6, tzinfo=timezone.utc)
URL = house_feed.PREFIX + "abcd987-123"
PHONE = "0705 123 456"


def house(rooms=1, age=2, seller="Собственник", phone=PHONE):
    obj = {"@type": "RealEstateListing", "url": URL, "description": "Контакт " + phone,
           "datePosted": (NOW - timedelta(hours=age)).isoformat(),
           "image": [house_feed.PHOTOS + "abc1234567890.jpg"],
           "about": {"@type": "Apartment", "numberOfRooms": rooms, "address": {"addressLocality": "Бишкек"}},
           "offers": {"priceCurrency": "KGS", "price": 32000, "availability": "https://schema.org/InStock"}}
    html = (f'<script type="application/ld+json">{json.dumps(obj)}</script><h1>Сдаётся {rooms} комн. квартира</h1>'
            f'<aside><a href="/user/1"><span>{seller}</span></a></aside>32 000 ⃀ / мес')
    return house_feed.parse_detail(html, URL, NOW)


def forum(section=305, text="Собственник", rooms="1-комнатная"):
    html = f'''<a href="?showforum={section}"></a><h1 class="ipsType_pagetitle">Сдаётся {rooms} квартира в Бишкеке</h1>
        <div class="post_block"><abbr class="published" title="{NOW.isoformat()}"></abbr>
        <div class="post entry-content">{text}. 35 000 сом. {PHONE}</div>
        <img class="attach" src="https://diesel.elcat.kg/uploads/monthly_12_2026/post-123456789012.jpg"></div>'''
    return diesel.parse_topic(html, diesel.TOPIC + '765432', NOW)


def test_public_sources_require_owner_contact_and_current_offer():
    assert house().owner_listing and forum().owner_listing
    assert house(rooms=2).rooms == "2"
    assert not house(rooms=3) and not house(age=49) and not house(phone="") and not house(seller="Пользователь")
    assert not forum(text="Сдана") and not forum(text="Без животных")
    assert forum(rooms="2-комнатная").rooms == "2"
    assert not forum(rooms="3-комнатная") and not forum(text="Собственник, посуточно")
    assert forum(section=365).seller_type == "realtor" and not forum(section=365).owner_listing


@pytest.mark.asyncio
async def test_both_public_sources_reach_queue(repositories, publication_clock):
    repo, _, sessions = repositories
    stats = await store_offers([house(), forum()], Settings(), repo, InventoryRepository(sessions))
    assert stats["stored"] == stats["queued"] == 2


@pytest.mark.asyncio
async def test_ordinary_receipts_and_requested_repeats_count_separately(repositories):
    repo, _, sessions = repositories
    ad = await repo.upsert_discovered(make_ad())
    for i in (1, 2, 2):
        await repo.mark_published(ad.id, chat_id=1, message_id=i, requested_repeat=True,
                                  acknowledged_at=NOW + timedelta(hours=i * 3))
    async with sessions() as session:
        counts = await publication_counts_in_window(session, NOW, NOW + timedelta(days=1))
        assert (counts.ordinary, counts.total) == (1, 2)


@pytest.mark.asyncio
async def test_ordinary_quota_does_not_block_enrolled_lalafo_repeat(repositories):
    from app.models import LalafoAutoReplyMeta
    from app.promotions import THREE_HOUR_REPEAT_PREFIX, register_requested
    repo, _, sessions = repositories
    selected = await repo.upsert_discovered(make_ad(lalafo_id=119103349, district="Восток-5 мкр", price=37000))
    fresh = await repo.upsert_discovered(make_ad(lalafo_id=234567))
    await repo.mark_published(selected.id, chat_id=1, message_id=7, acknowledged_at=NOW)
    async with sessions.begin() as session:
        await register_requested(session, selected, now=NOW)
        session.add(LalafoAutoReplyMeta(key=THREE_HOUR_REPEAT_PREFIX + str(selected.id), value=str(selected.lalafo_id)))
        for i in range(64):
            await record_delivery(session, fresh, chat_id=1, message_id=100+i, published_at=NOW)
        session.add(ApartmentInventoryQueue(apartment_id=fresh.id, scheduled_at=NOW, window_key='ordinary', sequence=1, status='queued'))
    inv = InventoryRepository(sessions)
    assert not await inv.claim_due(now=NOW + timedelta(hours=2), lane='ordinary')
    item = await inv.claim_due(now=NOW + timedelta(hours=3), lane='ordinary')
    assert item and item.apartment_id == selected.id


def test_two_identical_photos_detect_relisted_flat_with_different_district():
    from app.state import same_listing, ListingIndex
    first = make_ad(photo_urls=['https://img.example/abcdef123456789.jpg',
                                'https://img.example/123456789abcdef.jpg'])
    copy = first.model_copy(update={"district": "другой ориентир", "lalafo_id": 8123456})
    assert same_listing(copy, first) and ListingIndex([first]).contains(copy)
    cover = copy.model_copy(update={"photo_urls": first.photo_urls[:1]})
    assert not same_listing(cover, first) and not ListingIndex([first]).contains(cover)


@pytest.mark.asyncio
@pytest.mark.parametrize("status, retries, checked", [(503, 1, 1), (429, 0, 0), (403, 0, 0)])
async def test_diesel_transient_retry_and_access_stop(monkeypatch, status, retries, checked):
    import httpx
    from app import diesel

    requests = []
    async def fake_get(client, url):
        requests.append(url)
        request = httpx.Request("GET", url)
        if "showforum" in url:
            return httpx.Response(200, request=request, text='<a class="topic_title" href="?showtopic=42">Сдаю квартиру</a>')
        code = status if requests.count(url) == 1 else 404
        return httpx.Response(code, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    report = {}
    assert await diesel.discover(report) == []
    assert report["topics_checked"] == checked
    assert report["retries"] == retries
    assert requests.count(diesel.TOPIC + "42") == 1 + retries
    assert report["errors"] == 1 - checked


def test_house_owner_route_drops_agents():
    card = '<article><a href="/details/abc-123">32 000 ⃀ / мес</a><span>{}</span>' + PHONE + '</article>'
    assert house_feed.candidates(card.format("Собственник"), owners_only=True)
    assert not house_feed.candidates(card.format("Агент"), owners_only=True)
    truncated = card.format("Собственник").replace(PHONE, "")
    assert house_feed.candidates(truncated, owners_only=True)
    assert not house_feed.candidates(truncated)
    assert house(phone="") is None


@pytest.mark.asyncio
async def test_stroka_owner_live_refresh_and_queue(repositories):
    import httpx
    from app import stroka, public_sources

    item = dict(id="10000000-0000-4000-8000-000000000001", buildingType="Квартира",
                category="Rent", rentType="PerMonth", region="Бишкек", district="Восток-5",
                ownerType="Owner", userType="Owner", rooms=1, cost=32000,
                createdAt=datetime.now(timezone.utc).isoformat(),
                availabilityConfirmedAt=datetime.now(timezone.utc).isoformat())
    url = stroka.STROKA + item["id"]
    data = {"url": url, "name": "Сдаётся квартира", "description": PHONE,
            "image": [stroka.PHOTO + "sample-image-123.jpg"],
            "additionalProperty": [{"name": "Комнат", "value": 1}],
            "offers": {"url": url, "priceCurrency": "KGS", "price": 32000,
                       "availability": "https://schema.org/InStock",
                       "businessFunction": "https://schema.org/LeaseOut"}}

    def respond(request):
        if str(request.url) == stroka.SEARCH:
            page = dict(page=1, pageSize=12, totalCount=1, items=[item], pinnedAds=[item])
            chunk = json.dumps([1, json.dumps({"initialData": page}, separators=(",", ":"))])
            return httpx.Response(200, text=f'<script>self.__next_f.push({chunk})</script>')
        assert str(request.url) == url
        return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(data)}</script>')

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ad = await public_sources.refresh(client, url)
        assert ad.owner_listing and ad.seller_type == "owner"
        repo, _, sessions = repositories
        stats = await store_offers([ad], Settings(), repo, InventoryRepository(sessions))
        assert stats["queued"] == 1
        for key, value in dict(ownerType="Agency", userType="Rieltor", rooms=3, cost=46000,
                               availabilityConfirmedAt="2020-01-01T10:00:00Z", region="Ош",
                               rentType="PerDay", buildingType="Дом").items():
            assert not stroka.candidate({**item, key: value}, datetime.now(timezone.utc))
        data["description"] = ""
        assert await public_sources.refresh(client, url) is None
        data["description"] = PHONE
        item["ownerType"] = "Agency"
        assert await public_sources.refresh(client, url) is None


@pytest.mark.asyncio
async def test_myhouse_only_fresh_owner_with_public_phone_and_matching_budget():
    import httpx
    from app import myhouse, public_sources

    url = myhouse.MYHOUSE + "2-komnaty-sobstvennik-123.html"
    card = f'''<div class="j-item"><a href="{url}">2 комнаты, Собственник</a>
        Частное лицо <span class="it-price">50 000 сом</span><div class="it-date">Сегодня</div></div>'''
    obj = {"@type": "Product", "url": url, "image": ["https://myhouse.kg/files/images/items/test.jpg"],
           "offers": {"priceCurrency": "KGS", "price": 50000}}
    detail = f'''<h1>2 комнаты, Собственник</h1><div class="rp-vw-head-info">Бишкек</div>
        <div class="vw-descr">Тип предложения: Собственник<br>Подселение: Без подселения<br>
        На срок: от 1 года<br>Район: ЦУМ<br>{PHONE}</div>
        <script type="application/ld+json">{json.dumps(obj)}</script>'''

    def respond(request):
        return httpx.Response(200, text=detail if str(request.url) == url else card)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ad = await public_sources.refresh(client, url)
        assert ad.owner_listing and ad.rooms == "2" and ad.price == 50000
        detail = detail.replace(PHONE, "99x xxx xxxx")
        assert await public_sources.refresh(client, url) is None
    for invalid in (card.replace("2 комнаты", "1 комната"), card.replace("50 000", "50 001"),
                    card.replace("Сегодня", "2 января"), card.replace("Собственник", "Агент")):
        assert not myhouse.candidates(invalid, NOW)


@pytest.mark.asyncio
async def test_two_room_price_ceiling_from_collection_to_dispatch(repositories, publication_clock):
    repo, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    ads = [make_ad(lalafo_id=62000+i, rooms=room, price=price) for i, (room, price) in
           enumerate([("1", 46000), ("studio", 50000), ("2", 50001), ("2", 50000)])]
    stats = await store_offers(ads, Settings(), repo, inventory)
    assert stats["stored"] == stats["queued"] == 1
    claimed = await inventory.claim_due(now=datetime.now(timezone.utc) + timedelta(hours=1))
    assert claimed and claimed.apartment.rooms == "2" and claimed.apartment.price == 50000
