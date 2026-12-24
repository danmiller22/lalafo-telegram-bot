from datetime import datetime,timedelta,timezone
import json
import pytest
from sqlalchemy import select
from app.inventory import InventoryRepository,publication_day_start,as_utc
from app.models import ApartmentInventoryQueue,Apartment,LalafoAutoReplyMeta
from app.promotions import register_requested,queue_due_promotions
from app.managed_cards import PREFIX
from tests.helpers import make_ad


async def future_row(apartments,sessions,now,**kwargs):
    ad=await apartments.upsert_discovered(make_ad(**kwargs))
    async with sessions.begin() as s:
        q=ApartmentInventoryQueue(apartment_id=ad.id,window_key='tomorrow',sequence=1,
            scheduled_at=as_utc(publication_day_start(now))+timedelta(days=1))
        s.add(q);await s.flush();qid=q.id
    return ad,qid


@pytest.mark.asyncio
async def test_empty_due_queue_borrows_one_future_row_and_keeps_shared_gap(repositories):
    apartments,_,sessions=repositories
    now=as_utc(publication_day_start(datetime.now(timezone.utc)))+timedelta(hours=19)
    first,qid=await future_row(apartments,sessions,now,lalafo_id=551001)
    second,qid2=await future_row(apartments,sessions,now,lalafo_id=551002,
        phone='+996555551002',photo_urls=['https://img/future-two'])
    inv=InventoryRepository(sessions)
    item=await inv.claim_due(now=now)
    assert item is not None and item.id==qid
    async with sessions() as s:
        assert (await s.get(ApartmentInventoryQueue,qid2)).window_key=='tomorrow'
    async with sessions.begin() as s:
        q=await s.get(ApartmentInventoryQueue,qid)
        q.status,q.published_at='published',now
    await apartments.mark_published(first.id,chat_id=-1001,message_id=551001,acknowledged_at=now)
    assert await inv.claim_due(now=now+timedelta(minutes=9)) is None
    assert await inv.claim_due(now=now+timedelta(minutes=13)) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('changes',[
    {'phone':'0703 108 500'}, {'source_description':'Контакт: 0700-014-496'},
    {'source_description':'Агентство Салют'}, {'lalafo_id':115809037},
    {'price':45001},{'photo_urls':[]},{'rooms':'3'}, {'rooms':'2', 'price':50001},
])
async def test_future_recovery_never_relaxes_filters(repositories,changes):
    apartments,_,sessions=repositories
    now=as_utc(publication_day_start(datetime.now(timezone.utc)))+timedelta(hours=19)
    _,qid=await future_row(apartments,sessions,now,**changes)
    assert await InventoryRepository(sessions).claim_due(now=now) is None
    async with sessions() as s:assert (await s.get(ApartmentInventoryQueue,qid)).window_key=='tomorrow'


@pytest.mark.asyncio
async def test_quiet_hours_and_cooldown_cannot_borrow_future_stock(repositories):
    apartments,_,sessions=repositories
    start=as_utc(publication_day_start(datetime.now(timezone.utc)))
    ad,qid=await future_row(apartments,sessions,start+timedelta(hours=19))
    await apartments.mark_published(ad.id,chat_id=-1001,message_id=1234,acknowledged_at=start-timedelta(hours=30))
    inv=InventoryRepository(sessions)
    assert await inv.claim_due(now=start+timedelta(hours=19)) is None
    assert await inv.claim_due(now=start+timedelta(hours=22)) is None



@pytest.mark.asyncio
async def test_failed_or_uncertain_future_reservations_are_never_borrowed(repositories):
    apartments,_,sessions=repositories
    now=as_utc(publication_day_start(datetime.now(timezone.utc)))+timedelta(hours=19)
    _,qid=await future_row(apartments,sessions,now)
    async with sessions.begin() as s:
        q=await s.get(ApartmentInventoryQueue,qid);q.last_error='photo_retry_backoff'
    assert await InventoryRepository(sessions).claim_due(now=now) is None
    async with sessions.begin() as s:
        q=await s.get(ApartmentInventoryQueue,qid);q.last_error=None;q.status='uncertain'
    assert await InventoryRepository(sessions).claim_due(now=now) is None


@pytest.mark.asyncio
async def test_central_batch_and_ordinary_stream_use_separate_clocks(repositories):
    apartments, _, sessions = repositories
    start = as_utc(publication_day_start(datetime.now(timezone.utc)))
    now = start + timedelta(hours=5)
    east, east_queue = await future_row(apartments, sessions, now, lalafo_id=661001,
        district="Восток-5 мкр", phone="+996555661001", photo_urls=["https://img/east"])
    _, another_central = await future_row(apartments, sessions, now, lalafo_id=661002,
        district="Филармония", phone="+996555661002", photo_urls=["https://img/central"])
    ordinary, ordinary_queue = await future_row(apartments, sessions, now, lalafo_id=661003,
        district="7 мкр", phone="+996555661003", photo_urls=["https://img/ordinary"])
    _, another_ordinary = await future_row(apartments, sessions, now, lalafo_id=661004,
        district="8 мкр", phone="+996555661004", photo_urls=["https://img/ordinary2"])
    inventory = InventoryRepository(sessions)

    # The separate batch may send central listings consecutively.
    for index in range(2):
        claimed = await inventory.claim_due(now=now, lane="central")
        assert claimed.id in (east_queue, another_central)
        async with sessions.begin() as session:
            queue = await session.get(ApartmentInventoryQueue, claimed.id)
            queue.status, queue.published_at = "published", now
        await apartments.mark_published(claimed.apartment_id, chat_id=-1001, message_id=66101 + index,
                                        acknowledged_at=now)
    claimed = await inventory.claim_due(now=now, lane="ordinary")
    assert claimed.id in (ordinary_queue, another_ordinary)
    async with sessions.begin() as session:
        queue = await session.get(ApartmentInventoryQueue, claimed.id)
        queue.status, queue.published_at = "published", now
    await apartments.mark_published(claimed.apartment_id, chat_id=-1001, message_id=66103,
                                    acknowledged_at=now)
    assert await inventory.claim_due(now=now + timedelta(minutes=9), lane="ordinary") is None
    assert await inventory.claim_due(now=now + timedelta(minutes=10), lane="ordinary") is not None
