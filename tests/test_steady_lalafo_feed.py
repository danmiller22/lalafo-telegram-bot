from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import json

import pytest
from sqlalchemy import select, update
from app.config import Settings
from app.inventory import REPOST_AFTER_HOURS, MAX_PUBLICATIONS_PER_DAY, publication_window_open
from app.models import Apartment, RentalFeedState
from app.rental_market import daily_medians, market_key, value_rank
from app.rental_feed import claim_cycle, finish_cycle
from app.profile_originals import same_apartment, reserve_original
from scripts.publish_inventory import _valid
from tests.helpers import make_ad


def test_strict_feed_policy():
    assert REPOST_AFTER_HOURS == 168
    assert MAX_PUBLICATIONS_PER_DAY == 65
    settings=Settings()
    assert _valid(make_ad(),settings)[0]
    for changes in [dict(lalafo_id=115809037),dict(source_title='тел 0 (700) 014-496'),
                    dict(source_description='Salut.kg'),dict(price=45001),dict(price=24999),
                    dict(rooms='2',price=50001),dict(rooms='3'),dict(city='Ош'),dict(no_subletting=False)]:
        assert not _valid(make_ad(**changes),settings)[0]


@pytest.mark.asyncio
async def test_daily_medians_snapshot_and_exclusions(repositories):
    apartments,_,sessions=repositories
    now=datetime.now(timezone.utc)
    for index,price in enumerate([25000,28000,30000,32000,35000]):
        await apartments.upsert_discovered(make_ad(lalafo_id=100+index,price=price,
            phone=f'+99655500010{index}',photo_urls=[f'https://example.com/photo{index}.jpg']))
    await apartments.upsert_discovered(make_ad(lalafo_id=999,price=45000,phone='0700 014 496'))
    async with sessions.begin() as session:
        medians=await daily_medians(session,now=now)
        assert medians[market_key('1','7 мкр')]==30000
        assert value_rank(33000,'1','7 мкр',medians)==0
        assert value_rank(33001,'1','7 мкр',medians)==2
        assert value_rank(44000,'1','Неизвестный район',medians)==1
    await apartments.upsert_discovered(make_ad(lalafo_id=110,price=40000,phone='+996555000110',photo_urls=['https://example.com/extra.jpg']))
    async with sessions.begin() as session:
        assert await daily_medians(session,now=now)==medians
    async with sessions.begin() as session:
        next_day=await daily_medians(session,now=now+timedelta(days=1))
        assert next_day[market_key('1','7 мкр')]==31000


@pytest.mark.asyncio
async def test_cycle_schedule_survives_restart(repositories):
    _,_,sessions=repositories
    assert await claim_cycle(sessions,'test_cycle',interval=timedelta(hours=2))
    assert not await claim_cycle(sessions,'test_cycle',interval=timedelta(hours=2))
    await finish_cycle(sessions,'test_cycle',{'originals_found':0})
    assert not await claim_cycle(sessions,'test_cycle',interval=timedelta(hours=2))


def test_original_match_needs_multiple_identical_photos_and_terms():
    own=make_ad(photo_urls=['https://img/a.jpg','https://img/b.jpg'])
    assert same_apartment(own,make_ad(photo_urls=['https://other/a.jpg','https://other/b.jpg']))
    assert not same_apartment(own,make_ad(photo_urls=['https://img/a.jpg']))
    assert not same_apartment(own,make_ad(photo_urls=own.photo_urls,price=45000))
    assert not same_apartment(own,make_ad(photo_urls=own.photo_urls,district='Джал'))


@pytest.mark.asyncio
async def test_original_send_is_reserved_before_network_and_not_retried_blindly(repositories):
    apartments,_,sessions=repositories
    apartment=await apartments.upsert_discovered(make_ad())
    queue_id=await reserve_original(sessions,apartment)
    assert queue_id is not None
    assert await reserve_original(sessions,apartment) is None
    from app.models import ApartmentInventoryQueue
    async with sessions() as session:
        row=await session.get(ApartmentInventoryQueue,queue_id)
        assert row.status=='uncertain'  # restart cannot turn it into a fresh send


@pytest.mark.asyncio
async def test_empty_active_profile_is_reported_without_fabricating_originals(repositories,monkeypatch):
    from app.profile_originals import scan_profile
    apartments,_,sessions=repositories
    class Feed:
        routes=[None]
        route_index=0
        def __init__(self,**kwargs):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def get(self,*args):return {'items':[]}
    monkeypatch.setattr('app.profile_originals.PublicFeed',Feed)
    runtime=SimpleNamespace(workflow_data={'settings':Settings(),'apartments':apartments})
    await scan_profile(runtime)
    async with sessions() as session:
        row=await session.get(RentalFeedState,'profile_originals')
        assert row.value['active_ads']==0
        assert row.value['published']==0
        assert row.value['originals_found']==0
        assert row.value['last_success_at']


@pytest.mark.asyncio
async def test_ingest_rechecks_bans_without_storing(monkeypatch):
    import app.web as web
    stored=[]
    class Apartments:
        sessions=None
        async def upsert_discovered(self,ad): stored.append(ad)
    async def schedule(*args,**kwargs):return 0
    monkeypatch.setattr(web,'get_settings',lambda:Settings(lalafo_relay_secret='test-secret'))
    monkeypatch.setattr(web,'_bot_runtime',SimpleNamespace(workflow_data={'apartments':Apartments()}))
    monkeypatch.setattr('app.inventory.InventoryRepository.schedule_period',schedule)
    good=make_ad()
    bad=[make_ad(source_title='0703-108-500'),make_ad(lalafo_id=97832535),make_ad(source_description='Салют'),make_ad(price=45001),make_ad(source_url='https://t.me/example/1')]
    response=await web.relay_lalafo_ingest(web.LalafoIngestRequest(ads=[good]+bad),relay_secret='test-secret')
    data=json.loads(response.body)
    assert data['stored']==1 and sum(data['rejected'].values())==5
    assert stored==[good]

@pytest.mark.asyncio
async def test_access_block_is_not_retried_or_rotated():
    import httpx
    from app.lalafo.public_feed import PublicFeed
    requests=[]
    async def blocked(request):
        requests.append(request)
        return httpx.Response(403,json={'error':'access denied'})
    async with PublicFeed(proxy_urls='http://example.invalid:8080') as feed:
        await feed.client.aclose()
        feed.client=httpx.AsyncClient(transport=httpx.MockTransport(blocked))
        with pytest.raises(httpx.HTTPStatusError):
            await feed.get('/api/search/v3/feed/search')
        assert len(requests)==1
        assert feed.route_index==0


def test_sixty_five_slots_fit_the_window_and_regular_interval():
    from app.inventory import BISHKEK, PUBLICATION_SPACING_MINUTES,randomized_period_times,publication_window_open
    import random
    start=datetime(2026,11,28,5,tzinfo=BISHKEK)
    slots=randomized_period_times(start,count=65,rng=random.Random(1))
    assert 19<=PUBLICATION_SPACING_MINUTES<=20
    assert all(publication_window_open(at) for at in slots)
    assert all((b-a).total_seconds()==pytest.approx(21*3600/65) for a,b in zip(slots,slots[1:]))

@pytest.mark.asyncio
async def test_hosted_feed_fills_queue_without_external_ingest(repositories,monkeypatch):
    from app.rental_feed import refill
    apartments,_,sessions=repositories
    class Feed:
        routes=[None]
        route_index=0
        def __init__(self,**kwargs):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def search(self,*args):
            return {'items':[{'id':100000+i,'status_id':2,'price':30000} for i in range(60)]}
    monkeypatch.setattr('app.rental_feed.PublicFeed',Feed)
    monkeypatch.setattr('app.rental_feed.parsed_public_ad',lambda raw:make_ad(lalafo_id=raw['id'],
        price=30000,phone=f"+996555{raw['id']}",photo_urls=[f"https://example.com/{raw['id']}.jpg"]))
    runtime=SimpleNamespace(workflow_data={'settings':Settings(),'apartments':apartments})
    await refill(runtime)
    from app.models import ApartmentInventoryQueue
    from sqlalchemy import func
    async with sessions() as session:
        state=await session.get(RentalFeedState,'primary_feed')
        assert state.value['state']=='waiting',state.value
        assert state.value['stored']==60
        assert await session.scalar(select(func.count()).select_from(ApartmentInventoryQueue).where(ApartmentInventoryQueue.status=='queued'))>=20


@pytest.mark.asyncio
async def test_profile_reuses_mapping_and_records_acknowledged_original(repositories,monkeypatch):
    from app.profile_originals import scan_profile
    apartments,_,sessions=repositories
    photos=['https://img.example/real-a.jpg','https://img.example/real-b.jpg']
    original=make_ad(lalafo_id=100,photo_urls=photos)
    own=make_ad(lalafo_id=200,phone='',photo_urls=photos)
    apartment=await apartments.upsert_discovered(original)
    await apartments.save_managed_lalafo_source(managed_lalafo_ad_id=200,
        managed_lalafo_ad_url='https://lalafo.kg/bishkek/ads/owned-id-200',apartment=apartment)
    class Feed:
        routes=[None]
        route_index=0
        def __init__(self,**kwargs):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def get(self,*args):return {'items':[{'id':200,'user_id':18041923,'status_id':2,'category_id':2044}]}
        async def detail(self,source_id):
            assert source_id in {100,200}
            return {'id':source_id,'user_id':18041923 if source_id==200 else 999}
    class Publisher:
        def __init__(self,*args,**kwargs):pass
        async def publish(self,apartment_id,ad):
            assert ad==original
            return SimpleNamespace(message_id=456,date=datetime.now(timezone.utc))
    monkeypatch.setattr('app.profile_originals.PublicFeed',Feed)
    monkeypatch.setattr('app.profile_originals.TelegramPublisher',Publisher)
    monkeypatch.setattr('app.profile_originals.parsed_public_ad',lambda raw,**kwargs:own if raw['id']==200 else original)
    runtime=SimpleNamespace(bot=object(),workflow_data={'settings':Settings(callback_secret='test-secret-at-least-16',telegram_group_id=-1001),'apartments':apartments})
    await scan_profile(runtime)
    async with sessions() as session:
        row=await session.get(RentalFeedState,'profile_originals')
        assert row.value['originals_found']==1
        assert row.value['published']==1
        receipt=await session.get(RentalFeedState,'original_send:'+str(apartment.id))
        assert receipt.value['state']=='published'
        assert receipt.value['message_id']==456
        published=await session.get(Apartment,apartment.id)
        assert published.publication_status=='published'
        assert published.telegram_message_id==456
    assert await reserve_original(sessions,await apartments.get(apartment.id)) is None

@pytest.mark.asyncio
async def test_network_preflight_is_shared_between_hosted_workers(monkeypatch):
    from unittest.mock import AsyncMock
    from app.lalafo.public_feed import PublicFeed
    probe=AsyncMock(return_value=['http://verified.example:8080'])
    monkeypatch.setattr('scripts.select_lalafo_proxy.find_working_proxies',probe)
    monkeypatch.setattr(PublicFeed,'_route_cache',{})
    for _ in range(2):
        async with PublicFeed(proxy_urls='http://configured.example:8080',verify_routes=True) as feed:
            assert feed.routes==['http://verified.example:8080']
    probe.assert_awaited_once_with('http://configured.example:8080')


def test_incremental_listing_index_keeps_duplicate_protection():
    from app.state import ListingIndex
    original=make_ad(lalafo_id=10)
    index=ListingIndex([])
    assert not index.contains(original)
    index.add(original)
    assert index.contains(original)
    assert index.contains(make_ad(lalafo_id=11))
    assert not index.contains(make_ad(lalafo_id=12,phone='+996555999123',photo_urls=['https://example.com/distinct.jpg']))


def test_hidden_phone_profile_terms_never_invent_a_contact():
    from app.lalafo.parser import parse_detail_data,LalafoParseError
    raw={'id':116823000,'hide_phone':True,'category_id':2044,'price':36000,
         'city':'Бишкек','currency':'KGS','params':[{'name':'Количество комнат','value':'1 комната'}]}
    with pytest.raises(LalafoParseError):
        parse_detail_data(raw,source_url='https://lalafo.kg/bishkek/ads/owned-id-116823000')
    own=parse_detail_data(raw,source_url='https://lalafo.kg/bishkek/ads/owned-id-116823000',include_contact=False)
    assert own.phone==''
    assert own.rooms=='1'
    assert not _valid(own,Settings())[0]

@pytest.mark.asyncio
async def test_dispatch_uses_fresh_verified_json_snapshot_without_second_source_read(repositories,monkeypatch):
    from unittest.mock import AsyncMock
    from scripts import publish_inventory as worker
    apartments,_,sessions=repositories
    apartment=await apartments.upsert_discovered(make_ad())
    await apartments.set_availability(apartment.id,status='active',checked_at=datetime.now(timezone.utc),reason='public_feed_status_2')
    apartment=await apartments.get(apartment.id)
    item=SimpleNamespace(id=987,apartment=apartment,window_key='ordinary')
    queue=SimpleNamespace(finish_item=AsyncMock(),retry_item=AsyncMock())
    bot=SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    publisher=SimpleNamespace(publish=AsyncMock(return_value=SimpleNamespace(message_id=900,date=datetime.now(timezone.utc))))
    monkeypatch.setattr(worker,'Bot',lambda **kwargs:bot)
    monkeypatch.setattr(worker,'TelegramPublisher',lambda *args,**kwargs:publisher)
    monkeypatch.setattr('app.lalafo.public_feed.PublicFeed',lambda **kwargs:pytest.fail('Fresh JSON evidence must avoid another source request'))
    settings=Settings(telegram_bot_token='123456:'+('a'*35),callback_secret='test-callback-secret-16',telegram_group_id=-1001)
    assert await worker._publish_item(settings,sessions,queue,apartments,item)==0
    publisher.publish.assert_awaited_once()
    assert publisher.publish.await_args.kwargs=={}
    queue.finish_item.assert_awaited_once_with(987,status='published')


@pytest.mark.asyncio
async def test_profile_original_never_replays_legacy_uncertain_publication(repositories):
    apartments,_,sessions=repositories
    apartment=await apartments.upsert_discovered(make_ad())
    await apartments.mark_publication_uncertain(apartment.id)
    assert await reserve_original(sessions,await apartments.get(apartment.id)) is None


@pytest.mark.asyncio
async def test_hosted_refill_reads_detail_when_search_has_only_district(repositories, monkeypatch):
    from app.rental_feed import refill
    apartments, _, sessions = repositories
    calls = []
    class Feed:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def search(self, route, page):
            calls.append(('search', page))
            return {'items': [{'id': 991991, 'status_id': 2, 'price': 30000,
                'params': [{'name': 'Район Бишкека', 'value': 'ЦУМ'}]}]}
        async def detail(self, source_id):
            calls.append(('detail', source_id))
            return {'id': source_id, 'full': True}
    monkeypatch.setattr('app.rental_feed.PublicFeed', Feed)
    monkeypatch.setattr('app.rental_feed.parsed_public_ad', lambda raw: make_ad(
        lalafo_id=raw['id'], rooms='1' if raw.get('full') else '', district='ЦУМ', price=30000))
    runtime = SimpleNamespace(workflow_data={'settings': Settings(), 'apartments': apartments})
    await refill(runtime)
    assert ('detail', 991991) in calls
    assert calls[0] == ('search', 1)
    async with sessions() as session:
        state = await session.get(RentalFeedState, 'primary_feed')
        assert state.value['stored'] == 1
        assert state.value['last_error'] is None


def test_full_reserve_still_searches_fresh_central_offers():
    from app.rental_feed import CENTRAL_FRESH_ROUTES, refill_search_plan

    full_plan = list(refill_search_plan(40, 12))
    assert full_plan[:len(CENTRAL_FRESH_ROUTES)] == [(route, 1) for route in CENTRAL_FRESH_ROUTES]
    assert len(full_plan) == len(CENTRAL_FRESH_ROUTES) + 12
    assert sum("/owner?" in url for url, _ in full_plan) == 9
    from app.config import OWNER_ROOM_ROUTES, OWNER_AREA_ROUTES
    covered = {url for cycle in range((len(OWNER_AREA_ROUTES) + 2) // 3) for url, _ in refill_search_plan(40, 1, cycle)}
    assert set(OWNER_ROOM_ROUTES + OWNER_AREA_ROUTES) <= covered
    assert "/owner?" not in full_plan[-1][0]
    assert any('/bulvar-erkindik?' in route for route, _ in full_plan)
    assert any('/square-ala-too?' in route for route, _ in full_plan)
    low_plan = list(refill_search_plan(19, 12))
    assert all((route, 2) in low_plan for route in CENTRAL_FRESH_ROUTES)
    assert all((route, 6) in low_plan for route in CENTRAL_FRESH_ROUTES)
    assert any(page == 12 for _, page in low_plan)
    from app.config import INVENTORY_SEARCH_URLS
    for route in INVENTORY_SEARCH_URLS[:10]:
        assert (route, 1) in low_plan
        assert (route, 7) in low_plan
    first_cycle = list(refill_search_plan(25, 1, source_cycle=0))
    second_cycle = list(refill_search_plan(25, 1, source_cycle=1))
    assert first_cycle[len(CENTRAL_FRESH_ROUTES)][0] != second_cycle[len(CENTRAL_FRESH_ROUTES)][0]
    assert first_cycle[len(CENTRAL_FRESH_ROUTES) + 1][0] != second_cycle[len(CENTRAL_FRESH_ROUTES) + 1][0]
    assert "/owner?" in first_cycle[len(CENTRAL_FRESH_ROUTES)][0]


@pytest.mark.asyncio
async def test_current_profile_public_contact_uses_standard_card_and_keeps_bans(repositories, monkeypatch):
    from unittest.mock import AsyncMock
    from app.profile_originals import scan_profile

    apartments, _, _ = repositories
    allowed = make_ad(lalafo_id=800001, price=32000)
    banned = make_ad(lalafo_id=800002, price=32000, phone='+996703108500')

    class Feed:
        def __init__(self, **kwargs): pass

        async def __aenter__(self): return self

        async def __aexit__(self, *args): pass

        async def get(self, *args):
            return {'items': [{'id': ad.lalafo_id, 'user_id': 18041923, 'status_id': 2,
                               'category_id': 2044} for ad in (allowed, banned)]}

        async def detail(self, source_id):
            return {'id': source_id, 'user_id': 18041923, 'mobile': 'public'}

    def parse(raw, *, include_contact=True):
        ad = allowed if raw['id'] == allowed.lalafo_id else banned
        return ad if include_contact else ad.model_copy(update={'phone': ''})

    monkeypatch.setattr('app.profile_originals.PublicFeed', Feed)
    monkeypatch.setattr('app.profile_originals.parsed_public_ad', parse)
    publish = AsyncMock(return_value=True)
    monkeypatch.setattr('app.profile_originals.send_original', publish)
    runtime = SimpleNamespace(workflow_data={'settings': Settings(), 'apartments': apartments})
    assert await scan_profile(runtime) == {'active': 2, 'matched': 0, 'profile_contacts': 1, 'published': 1}
    publish.assert_awaited_once_with(runtime, allowed)


def test_owner_search_rejects_promoted_agents_and_missing_owner_flag():
    from types import SimpleNamespace
    from app.config import OWNER_AREA_ROUTES, INVENTORY_SEARCH_URLS
    from app.listing_policy import matches_owner_route

    agent = SimpleNamespace(seller_type="realtor", owner_listing=False)
    assert matches_owner_route(INVENTORY_SEARCH_URLS[0], agent)
    for seller, flag, expected in (("realtor", False, False), ("unknown", True, False),
                                   ("owner", False, False), ("owner", True, True)):
        ad = SimpleNamespace(seller_type=seller, owner_listing=flag)
        assert matches_owner_route(OWNER_AREA_ROUTES[0], ad) is expected


@pytest.mark.asyncio
async def test_backfill_waits_for_both_sources_and_prefers_late_owner(repositories, publication_clock, monkeypatch):
    monkeypatch.setattr("app.rental_feed.datetime", datetime)
    from app.inventory import InventoryRepository
    apartments, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    await apartments.upsert_discovered(make_ad(owner_listing=False, district="ЦУМ"))
    assert await inventory.schedule_period() == 1
    assert await inventory.claim_due() is None
    await finish_cycle(sessions, "primary_feed", {"owner_sweep_complete": True})
    await finish_cycle(sessions, "telegram_feed", {"owner_sweep_complete": False})
    assert await inventory.claim_due() is None
    owner = await apartments.upsert_discovered(make_ad(
        lalafo_id=888888, price=28000, phone="+996555888888", photo_urls=["https://example.com/888.jpg"]))
    await inventory.schedule_period()
    assert (await inventory.claim_due()).apartment_id == owner.id
    await finish_cycle(sessions, "telegram_feed", {"owner_sweep_complete": True})
    from app.inventory import owner_sources_ready
    async with sessions() as session:
        assert await owner_sources_ready(session, datetime.now(timezone.utc))
        assert not await owner_sources_ready(session, datetime.now(timezone.utc) + timedelta(hours=1))


@pytest.mark.asyncio
async def test_owner_sweep_resumes_failed_page(repositories, monkeypatch):
    from app.rental_feed import refill
    from app.config import OWNER_ROOM_ROUTES
    import httpx
    apartments, _, sessions = repositories
    calls = []

    class Feed:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def search(self, route, page):
            calls.append((route, page))
            if len(calls) == 2:
                raise httpx.ReadTimeout("retry")
            return {"items": [], "_meta": {"pageCount": 2, "currentPage": page}}

    monkeypatch.setattr("app.rental_feed.PublicFeed", Feed)
    runtime = SimpleNamespace(workflow_data={"settings": Settings(), "apartments": apartments})
    await refill(runtime)
    async with sessions() as session:
        state = (await session.get(RentalFeedState, "primary_feed")).value
        assert not state["owner_sweep_complete"]
        assert state["owner_cursor"] == [0, 2]
    await refill(runtime)
    assert len(calls) == 2
    async with sessions.begin() as session:
        row = await session.get(RentalFeedState, "primary_feed")
        row.value = {**row.value, "collection_retry_at": datetime.now(timezone.utc).isoformat()}
    await refill(runtime)
    assert calls[2] == (OWNER_ROOM_ROUTES[0], 2)
    assert all((url, 2) in calls for url in OWNER_ROOM_ROUTES)
    async with sessions() as session:
        state = (await session.get(RentalFeedState, "primary_feed")).value
        assert state["owner_sweep_complete"]
        assert state["owner_cursor"] is None


@pytest.mark.asyncio
async def test_owner_supply_distinguishes_queue_and_receipts(repositories):
    from app.inventory import InventoryRepository
    from app.rental_feed import owner_supply_snapshot

    apartments, _, sessions = repositories
    owner = await apartments.upsert_discovered(make_ad())
    await InventoryRepository(sessions).schedule_period()
    counts = await owner_supply_snapshot(sessions)
    assert counts["owners_queued"] == counts["owner_contacts_queued"] == 1
    assert counts["owner_posts_24h"] == 0
    await apartments.mark_published(owner.id, chat_id=-1001, message_id=101)
    counts = await owner_supply_snapshot(sessions)
    assert counts["all_posts_24h"] == counts["owner_posts_24h"] == 1
    assert counts["realtor_posts_24h"] == 0


@pytest.mark.asyncio
async def test_single_detail_timeout_does_not_starve_later_sources(repositories, monkeypatch):
    import httpx
    from app.config import OWNER_ROOM_ROUTES
    from app.rental_feed import refill, EXTRA_ROOM_ROUTES
    apartments, _, sessions = repositories
    calls = []

    class Feed:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def search(self, route, page):
            calls.append(route)
            items = [{"id": 991991, "status_id": 2, "price": 30000}] if len(calls) == 1 else []
            return {"items": items}
        async def detail(self, source_id):
            raise httpx.ReadTimeout("test")

    monkeypatch.setattr("app.rental_feed.PublicFeed", Feed)
    await refill(SimpleNamespace(workflow_data={"settings": Settings(), "apartments": apartments}))
    assert set(OWNER_ROOM_ROUTES) <= set(calls)
    assert len(set(calls).intersection(EXTRA_ROOM_ROUTES)) == 2
    async with sessions() as session:
        state = (await session.get(RentalFeedState, "primary_feed")).value
        assert state["owner_cursor"] == [0, 1]
        assert not state["owner_sweep_complete"]
        assert state["last_error"] == "OwnerDetailIncomplete"


@pytest.mark.asyncio
async def test_dead_route_rechecked_after_transport_failure(monkeypatch):
    from unittest.mock import AsyncMock
    from app.lalafo.public_feed import PublicFeed
    import httpx
    probe = AsyncMock(return_value=["http://verified.example:8080"])
    monkeypatch.setattr("scripts.select_lalafo_proxy.find_working_proxies", probe)
    monkeypatch.setattr(PublicFeed, "_route_cache", {})
    monkeypatch.setattr("app.lalafo.public_feed.asyncio.sleep", AsyncMock())
    async with PublicFeed(verify_routes=True) as feed:
        monkeypatch.setattr(feed.client, "get", AsyncMock(side_effect=httpx.ConnectTimeout("test")))
        with pytest.raises(httpx.ConnectTimeout):
            await feed.detail(11)
    async with PublicFeed(verify_routes=True):
        pass
    assert probe.await_count == 2


@pytest.mark.asyncio
async def test_socks_failure_is_a_retryable_detail_error(monkeypatch):
    from unittest.mock import AsyncMock
    from app.lalafo.public_feed import PublicFeed, SocksProtocolError
    import httpx
    monkeypatch.setattr("app.lalafo.public_feed.asyncio.sleep", AsyncMock())
    async with PublicFeed() as feed:
        get = AsyncMock(side_effect=SocksProtocolError("test"))
        monkeypatch.setattr(feed.client, "get", get)
        with pytest.raises(httpx.ProxyError):
            await feed.detail(11)
        assert get.await_count == 3


def test_collection_retry_bounded_and_resets():
    from app.rental_feed import collection_retry
    now = datetime.now(timezone.utc)
    state = {}
    for minutes in (10, 20, 40, 60, 60):
        state = collection_retry(state, {}, "ConnectTimeout", now)
        assert datetime.fromisoformat(state["collection_retry_at"]) == now + timedelta(minutes=minutes)
    assert collection_retry(state, {"stored": 2}, "OwnerDetailIncomplete", now)["collection_failures"] == 1
    assert collection_retry(state, {}, None, now)["collection_retry_at"] is None
    assert collection_retry({}, {}, "HTTPStatusError:HTTP429", now)["collection_retry_at"] == (now + timedelta(hours=1)).isoformat()


@pytest.mark.asyncio
async def test_hosted_cooldown_does_not_block_other_sources(repositories):
    _, _, sessions = repositories
    await finish_cycle(sessions, "primary_feed", {}, error="ConnectTimeout")
    assert not await claim_cycle(sessions, "primary_feed", version=10)
    assert await claim_cycle(sessions, "telegram_feed")
    assert await claim_cycle(sessions, "cloud_owner_feed")


@pytest.mark.asyncio
async def test_hosted_connection_recovery_and_bounded_outage(monkeypatch):
    import httpx
    from unittest.mock import AsyncMock
    from app.lalafo.public_feed import PublicFeed
    monkeypatch.setattr(PublicFeed, "_route_cache", {})
    monkeypatch.setattr("scripts.select_lalafo_proxy.find_working_proxies", AsyncMock(return_value=[None]))
    monkeypatch.setattr("app.lalafo.public_feed.asyncio.sleep", AsyncMock())
    async with PublicFeed(verify_routes=True) as feed:
        assert feed.client.timeout.connect == 10
        reply = httpx.Response(200, json={"items": []}, request=httpx.Request("GET","https://lalafo.kg/"))
        get = AsyncMock(side_effect=[httpx.ConnectTimeout("test"), reply])
        monkeypatch.setattr(feed.client, "get", get)
        assert await feed.get("/test") == {"items": []}
        assert (feed.transport_retries, feed.recovered_reads) == (1, 1)
        get = AsyncMock(side_effect=httpx.ConnectTimeout("outage"))
        monkeypatch.setattr(feed.client, "get", get)
        for _ in range(2):
            with pytest.raises(httpx.ConnectTimeout):
                await feed.get("/test")
        with pytest.raises(httpx.ConnectError):
            await feed.get("/test")
        assert get.await_count == 6


@pytest.mark.asyncio
async def test_interrupted_scan_only_releases_own_lease(repositories):
    from app.rental_feed import release_cancelled_scan
    _, _, sessions = repositories
    assert await claim_cycle(sessions, "primary_feed")
    async with sessions() as session:
        started = (await session.get(RentalFeedState, "primary_feed")).value["last_started_at"]
    await release_cancelled_scan(sessions, "primary_feed", "older", [1, 2])
    assert not await claim_cycle(sessions, "primary_feed")
    await release_cancelled_scan(sessions, "primary_feed", started, [2, 3])
    assert await claim_cycle(sessions, "primary_feed")
    async with sessions() as session:
        state = (await session.get(RentalFeedState, "primary_feed")).value
        assert state["owner_cursor"] == [2, 3]
        assert not state["owner_sweep_complete"]
