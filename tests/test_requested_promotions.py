from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import RequestedCardPromotion, RequestedCardPublication
from app.promotions import promotion_work, publications_in_window
from tests.helpers import make_ad

START = datetime(2026, 10, 14, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy_marker', [False, True])
async def test_publication_summary_matches_receipts_in_one_query(repositories, legacy_marker):
    from sqlalchemy import event, update
    from app.models import Apartment, LalafoAutoReplyMeta
    from app.promotions import publication_counts_in_window, record_delivery, external_repeat_receipt_key
    apartments, _, sessions = repositories
    ads = [await apartments.upsert_discovered(make_ad(lalafo_id=990010 + i)) for i in range(3)]
    chat = -1004389602150
    async with sessions.begin() as session:
        for i, ad in enumerate(ads):
            await session.execute(update(Apartment).where(Apartment.id == ad.id).values(
                publication_status='published', published_at=START + timedelta(minutes=i+2)))
        await record_delivery(session, ads[0], chat_id=chat, message_id=9101, published_at=START)
        await record_delivery(session, ads[0], chat_id=chat, message_id=9102, published_at=START+timedelta(minutes=2))
        session.add(LalafoAutoReplyMeta(key=external_repeat_receipt_key(chat, 9102), value='2h'))
        await record_delivery(session, ads[2], chat_id=chat, message_id=9103, published_at=START+timedelta(minutes=4))
        key = 'owned_send:all18209276-2h-summary:990012' if legacy_marker else external_repeat_receipt_key(chat, 9103)
        session.add(LalafoAutoReplyMeta(key=key, value='published:9103' if legacy_marker else '2h'))
    engine = sessions.kw['bind'].sync_engine
    queries = []
    def capture(_conn, _cursor, statement, _params, _context, _many):
        queries.append(statement)
    async with sessions() as session:
        all_events = await publications_in_window(session, START, START+timedelta(days=1))
        ordinary = await publications_in_window(session, START, START+timedelta(days=1), include_external_repeats=False)
        event.listen(engine, 'before_cursor_execute', capture)
        try:
            counts = await publication_counts_in_window(session, START, START+timedelta(days=1))
        finally:
            event.remove(engine, 'before_cursor_execute', capture)
        assert len(queries) == 1
        assert counts.total == len(all_events) == 4
        assert counts.ordinary == len(ordinary) == 2
        assert counts.latest == max(a.published_at for a in all_events)
        empty = await publication_counts_in_window(session, START-timedelta(days=2), START-timedelta(days=1))
        assert tuple(empty) == (0, 0, None, None)

async def work(sessions, now):
    async with sessions() as session:
        return await promotion_work(session, now=now, day_start=START - timedelta(hours=1), day_end=START + timedelta(hours=20))

@pytest.mark.asyncio
async def test_no_implicit_repeat_during_one_day_without_three_hour_approval(repositories):
    apartments, _, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    await apartments.mark_published(apartment.id, chat_id=1, message_id=1, acknowledged_at=START, promote_requested=True)
    assert (await work(sessions, START))[0] == []
    assert (await work(sessions, START))[1] == 0
    assert (await work(sessions, START + timedelta(hours=5, minutes=59)))[0] == []
    assert await work(sessions, START + timedelta(hours=12)) == ([], 0)

    assert await work(sessions, START + timedelta(hours=18)) == ([], 0)
    # A new calendar/publication day does not restart the campaign.
    async with sessions() as session:
        assert await promotion_work(session, now=START + timedelta(hours=23), day_start=START + timedelta(hours=22), day_end=START + timedelta(days=2)) == ([], 0)
        rows = await publications_in_window(session, START, START + timedelta(days=1))
        assert len(rows) == 1

@pytest.mark.asyncio
async def test_expiry_blocks_unfinished_campaign(repositories):
    apartments, _, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    await apartments.mark_published(apartment.id, chat_id=1, message_id=1, acknowledged_at=START, promote_requested=True)
    async with sessions() as session:
        assert await promotion_work(session, now=START + timedelta(days=1),
            day_start=START + timedelta(hours=22), day_end=START + timedelta(hours=46)) == ([], 0)
        promotion = await session.get(RequestedCardPromotion, apartment.id)
        assert promotion.expires_at.replace(tzinfo=timezone.utc) == START + timedelta(days=1)

@pytest.mark.asyncio
async def test_ack_retry_is_idempotent_and_old_card_resolves(repositories):
    apartments, _, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    await apartments.mark_published(apartment.id, chat_id=1, message_id=1, acknowledged_at=START, promote_requested=True)
    await apartments.mark_published(apartment.id, chat_id=1, message_id=2, acknowledged_at=START + timedelta(hours=6))
    await apartments.mark_published(apartment.id, chat_id=1, message_id=2, acknowledged_at=START + timedelta(hours=7))
    old = await apartments.get_by_telegram_message(chat_id=1, message_id=1)
    assert old.id == apartment.id
    assert old.published_at.replace(tzinfo=timezone.utc) == START + timedelta(hours=6)
    async with sessions() as session:
        assert len((await session.scalars(select(RequestedCardPublication))).all()) == 2

@pytest.mark.asyncio
async def test_removed_card_and_ordinary_card_do_not_repeat(repositories):
    apartments, _, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    await apartments.mark_published(apartment.id, chat_id=1, message_id=1, acknowledged_at=START)
    assert await work(sessions, START + timedelta(hours=6)) == ([], 0)
    await apartments.mark_published(apartment.id, chat_id=1, message_id=2, acknowledged_at=START + timedelta(hours=6), promote_requested=True)
    await apartments.set_availability(apartment.id, status='unavailable', checked_at=START + timedelta(hours=7), reason='source_removed')
    assert await work(sessions, START + timedelta(hours=12)) == ([], 0)

@pytest.mark.asyncio
async def test_new_explicit_request_starts_one_new_day_keeps_history(repositories):
    apartments, _, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    await apartments.mark_published(apartment.id, chat_id=1, message_id=1, acknowledged_at=START, promote_requested=True)
    later = START + timedelta(days=2)
    await apartments.mark_published(apartment.id, chat_id=1, message_id=2, acknowledged_at=later, promote_requested=True)
    async with sessions() as session:
        due, reserved = await promotion_work(session, now=later + timedelta(hours=12), day_start=later, day_end=later + timedelta(days=1))
        assert due == [] and reserved == 0
        assert len(await publications_in_window(session, START, later + timedelta(days=1))) == 2

@pytest.mark.asyncio
async def test_daily_accounting_counts_each_receipt_and_normal_card_once(repositories):
    apartments, _, sessions = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=12345))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=12346, phone='+996555987654', photo_urls=['https://img5.lalafo.com/other.jpeg']))
    await apartments.mark_published(first.id, chat_id=1, message_id=1, acknowledged_at=START, promote_requested=True)
    await apartments.mark_published(first.id, chat_id=1, message_id=2, acknowledged_at=START + timedelta(hours=6))
    await apartments.mark_published(second.id, chat_id=1, message_id=3, acknowledged_at=START + timedelta(hours=7))
    async with sessions() as session:
        rows = await publications_in_window(session, START, START + timedelta(days=1))
        assert len(rows) == 3
        assert sum(row.apartment_id == first.id for row in rows) == 2

@pytest.mark.asyncio
async def test_day_limit_counts_repeat_receipts_before_claim(repositories):
    from app.inventory import InventoryRepository
    from app.models import ApartmentInventoryQueue
    from app.promotions import record_delivery
    apartments, _, sessions = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=20001))
    other = await apartments.upsert_discovered(make_ad(lalafo_id=20002, phone='+996555987654', photo_urls=['https://img5.lalafo.com/unique.jpeg']))
    async with sessions.begin() as session:
        for index in range(120):
            await record_delivery(session, first, chat_id=1, message_id=100+index, published_at=START)
        session.add(ApartmentInventoryQueue(apartment_id=other.id, scheduled_at=START, window_key='ordinary', sequence=1, status='queued'))
    assert await InventoryRepository(sessions).claim_due(now=START+timedelta(hours=4)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy_marker', [False, True])
async def test_two_hour_repeats_do_not_exhaust_fresh_queue_quota(repositories, legacy_marker):
    from app.inventory import InventoryRepository
    from app.models import ApartmentInventoryQueue, LalafoAutoReplyMeta
    from app.promotions import external_repeat_receipt_key, record_delivery
    apartments, _, sessions = repositories
    repeated = await apartments.upsert_discovered(make_ad(lalafo_id=29001))
    fresh = await apartments.upsert_discovered(make_ad(lalafo_id=29002))
    chat_id = -1004389602150
    # An ordinary initial post of this same apartment still counts. Only the
    # exact two-hour repeat receipts are outside the ordinary daily plan.
    await apartments.mark_published(repeated.id, chat_id=chat_id, message_id=1,
                                    acknowledged_at=START, promote_requested=True)
    async with sessions.begin() as session:
        promotion = await session.get(RequestedCardPromotion, repeated.id)
        promotion.enabled = False
        for i in range(120):
            mid = 100 + i
            await record_delivery(session, repeated, chat_id=chat_id, message_id=mid,
                                  published_at=START + timedelta(minutes=10))
            key = (f'owned_send:all18209276-2h-{i}:29001' if legacy_marker
                   else external_repeat_receipt_key(chat_id, mid))
            session.add(LalafoAutoReplyMeta(key=key, value=f'published:{mid}' if legacy_marker else '2h'))
        session.add(ApartmentInventoryQueue(apartment_id=fresh.id, scheduled_at=START,
                                            window_key='ordinary', sequence=1, status='queued'))
    async with sessions() as session:
        assert len(await publications_in_window(session, START, START+timedelta(days=1))) == 121
        counted = await publications_in_window(session, START, START+timedelta(days=1),
                                               include_external_repeats=False)
        assert len(counted) == 1
        assert counted[0].apartment_id == repeated.id
    claim = await InventoryRepository(sessions).claim_due(now=START+timedelta(hours=4))
    assert claim is not None and claim.apartment_id == fresh.id

@pytest.mark.asyncio
async def test_future_repeats_do_not_reserve_ordinary_slots(repositories):
    from app.inventory import InventoryRepository
    from app.models import ApartmentInventoryQueue, LalafoAutoReplyMeta
    from app.promotions import record_delivery, THREE_HOUR_REPEAT_PREFIX
    apartments, _, sessions = repositories
    history = await apartments.upsert_discovered(make_ad(lalafo_id=20001))
    featured = await apartments.upsert_discovered(make_ad(lalafo_id=119103349, price=37000, phone='+996555987654', photo_urls=['https://img5.lalafo.com/featured.jpeg']))
    fresh = await apartments.upsert_discovered(make_ad(lalafo_id=20003, phone='+996555887654', photo_urls=['https://img5.lalafo.com/fresh.jpeg']))
    await apartments.mark_published(featured.id, chat_id=1, message_id=1, acknowledged_at=START, promote_requested=True)
    async with sessions.begin() as session:
        session.add(LalafoAutoReplyMeta(key=THREE_HOUR_REPEAT_PREFIX + str(featured.id), value=str(featured.lalafo_id)))
        for index in range(4):
            await record_delivery(session, history, chat_id=1, message_id=100+index, published_at=START)
        session.add(ApartmentInventoryQueue(apartment_id=fresh.id, scheduled_at=START, window_key='ordinary', sequence=1, status='queued'))
    assert (await work(sessions, START+timedelta(hours=2)))[1] > 0
    item = await InventoryRepository(sessions).claim_due(now=START+timedelta(hours=2))
    assert item and item.apartment_id == fresh.id


@pytest.mark.asyncio
async def test_explicit_three_hour_schedule_survives_the_first_day(repositories):
    from app.models import LalafoAutoReplyMeta
    from app.promotions import THREE_HOUR_REPEAT_PREFIX, register_requested

    apartments, _, sessions = repositories
    selected = await apartments.upsert_discovered(make_ad(lalafo_id=116860070, price=40000))
    regular = await apartments.upsert_discovered(make_ad(lalafo_id=990011))
    for ad in (selected, regular):
        await apartments.mark_published(ad.id, chat_id=1, message_id=ad.id, acknowledged_at=START)
    async with sessions.begin() as session:
        for ad in (selected, regular):
            await register_requested(session, ad, now=START)
        session.add(LalafoAutoReplyMeta(
            key=THREE_HOUR_REPEAT_PREFIX + str(selected.id), value=str(selected.lalafo_id)
        ))
    assert (await work(sessions, START + timedelta(hours=2, minutes=59)))[0] == []
    assert [ad.id for _, ad in (await work(sessions, START + timedelta(hours=3)))[0]] == [selected.id]
    tomorrow = START + timedelta(days=1)
    async with sessions() as session:
        due, _ = await promotion_work(session, now=tomorrow, day_start=tomorrow,
                                      day_end=tomorrow + timedelta(hours=21))
    assert [ad.id for _, ad in due] == [selected.id]


@pytest.mark.asyncio
async def test_selected_center_repeat_on_native_scheduler_tick(repositories):
    from app.inventory import InventoryRepository
    from app.models import LalafoAutoReplyMeta
    from app.promotions import THREE_HOUR_REPEAT_PREFIX, register_requested
    apartments, _, sessions = repositories
    a = await apartments.upsert_discovered(make_ad(lalafo_id=119103349, district="Восток-5 мкр", price=37000))
    await apartments.mark_published(a.id, chat_id=1, message_id=7, acknowledged_at=START)
    async with sessions.begin() as session:
        await register_requested(session, a, now=START)
        session.add(LalafoAutoReplyMeta(key=THREE_HOUR_REPEAT_PREFIX + str(a.id), value=str(a.lalafo_id)))
    inv = InventoryRepository(sessions)
    assert not await inv.claim_due(now=START+timedelta(minutes=179), lane='ordinary')
    item = await inv.claim_due(now=START+timedelta(hours=3), lane='ordinary')
    assert item and item.apartment_id == a.id
    assert not await inv.claim_due(now=START+timedelta(hours=3), lane='central')


@pytest.mark.asyncio
async def test_cloud_check_is_scoped_to_exact_recent_selected_contacts(repositories):
    from app.models import LalafoAutoReplyMeta
    from app.promotions import THREE_HOUR_REPEAT_PREFIX
    from app.requested_verification import apply_checks
    apartments, _, sessions = repositories
    ad = make_ad(lalafo_id=119103349, source_url="https://lalafo.kg/bishkek/ads/test-id-119103349", price=37000)
    a = await apartments.upsert_discovered(ad)
    payload = {"checked_at": datetime.now(timezone.utc).isoformat(), "ads": [ad.model_dump(mode="json")]}
    assert (await apply_checks(sessions, payload))["source_checks"] == []
    async with sessions.begin() as session:
        session.add(LalafoAutoReplyMeta(key=THREE_HOUR_REPEAT_PREFIX + str(a.id), value=str(ad.lalafo_id)))
    assert (await apply_checks(sessions, payload))["source_checks"] == [ad.lalafo_id]
    payload["ads"][0]["phone"] = "+996555111111"
    assert (await apply_checks(sessions, payload))["source_checks"] == []
    payload["checked_at"] = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat()
    with pytest.raises(ValueError):
        await apply_checks(sessions, payload)
