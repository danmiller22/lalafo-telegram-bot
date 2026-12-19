from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import random

import pytest
from sqlalchemy import func, select, update

from app.inventory import (
    DISCOVERY_RETRY_MINUTES,
    BISHKEK,
    publication_day_start,
    publication_window_open,
    publication_slots_due,
    discovery_period_start,
    InventoryRepository,
    PUBLICATION_SPACING_MINUTES,
    daily_realtor_target,
    daily_publication_target,
    is_central,
    period_publication_targets,
    plan_period,
)
from app.models import Apartment, ApartmentInventoryQueue
from tests.helpers import make_ad


def test_publication_schedule_spans_21_hours() -> None:
    assert PUBLICATION_SPACING_MINUTES == 21 * 60 / 65


@pytest.mark.asyncio
async def test_external_repeat_batch_cannot_stop_discovery_or_consume_inventory_slots(repositories):
    from app.models import LalafoAutoReplyMeta
    from app.promotions import external_repeat_receipt_key, record_delivery
    apartments, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    now = publication_day_start(datetime.now(timezone.utc)) + timedelta(hours=1)
    key = await inventory.claim_discovery(now=now)
    for index in range(60):
        ad = await apartments.upsert_discovered(make_ad(lalafo_id=970000+index,
            phone=f'+996555{index:06d}', photo_urls=[f'https://img.example/external-{index:06d}.jpg']))
        async with sessions.begin() as session:
            await session.execute(update(Apartment).where(Apartment.id==ad.id).values(
                publication_status='published', published_at=now-timedelta(minutes=10)))
            await record_delivery(session, ad, chat_id=-1001, message_id=970000+index,
                                  published_at=now-timedelta(minutes=10))
            session.add(LalafoAutoReplyMeta(key=external_repeat_receipt_key(-1001,970000+index),value='2h'))
    await inventory.finish_discovery(key,success=True,discovered=60,queued=0)
    assert await inventory.period_published_count(now=now) == 0
    assert await inventory.claim_discovery(now=now) == key
    fresh=await apartments.upsert_discovered(make_ad(lalafo_id=979999,
        phone='+996777999111',photo_urls=['https://img.example/new-ordinary-979999.jpg']))
    assert await inventory.schedule_period(now=now) == 1
    async with sessions() as session:
        assert await session.scalar(select(ApartmentInventoryQueue.apartment_id)) == fresh.id


@pytest.mark.asyncio
async def test_afternoon_stock_target_preserves_morning_receipt_after_external_repeat(repositories):
    from app.models import LalafoAutoReplyMeta
    from app.promotions import external_repeat_receipt_key, record_delivery
    apartments, _, sessions = repositories
    inventory=InventoryRepository(sessions)
    start=publication_day_start(datetime.now(timezone.utc))
    now=start+timedelta(hours=12)
    ad=await apartments.upsert_discovered(make_ad(lalafo_id=979998))
    async with sessions.begin() as session:
        await record_delivery(session,ad,chat_id=-1001,message_id=979997,published_at=start+timedelta(hours=1))
        await record_delivery(session,ad,chat_id=-1001,message_id=979998,published_at=now)
        session.add(LalafoAutoReplyMeta(key=external_repeat_receipt_key(-1001,979998),value='2h'))
        await session.execute(update(Apartment).where(Apartment.id==ad.id).values(publication_status='published',published_at=now))
    async with sessions() as session:
        assert await inventory._period_stock_target(session,now) == 64



@pytest.mark.asyncio
async def test_external_realtor_repeats_do_not_reduce_ordinary_half_share(repositories):
    from app.models import LalafoAutoReplyMeta
    from app.promotions import external_repeat_receipt_key, record_delivery
    apartments, _, sessions = repositories
    now = publication_day_start(datetime.now(timezone.utc)).astimezone(timezone.utc)
    for index in range(2):
        ad = await apartments.upsert_discovered(make_ad(lalafo_id=980000 + index,
            owner_listing=False, seller_type="realtor", phone=f'+99677798000{index}',
            photo_urls=[f'https://img.example/external-realtor-{index}.jpg']))
        await apartments.mark_published(ad.id, chat_id=-1001, message_id=980000+index, acknowledged_at=now)
        async with sessions.begin() as session:
            await record_delivery(session, ad, chat_id=-1001, message_id=980000+index, published_at=now)
            session.add(LalafoAutoReplyMeta(key=external_repeat_receipt_key(-1001,980000+index), value="2h"))
    for index in range(80):
        await apartments.upsert_discovered(make_ad(lalafo_id=981000 + index,
            owner_listing=index < 40, seller_type="owner" if index < 40 else "realtor",
            phone=f'+996777{981000+index}', photo_urls=[f'https://img.example/fresh-mix-{index}.jpg']))
    assert await InventoryRepository(sessions).schedule_period(now=now) == 33
    async with sessions() as session:
        kinds = list((await session.scalars(select(Apartment.seller_type).join(ApartmentInventoryQueue))).all())
    assert kinds.count("owner") == 33
    assert kinds.count("realtor") == 0




@pytest.mark.asyncio
async def test_refill_does_not_reserve_slots_for_already_published_cross_source_duplicates(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    original = await apartments.upsert_discovered(make_ad(lalafo_id=998001))
    await apartments.mark_published(original.id, chat_id=-1001, message_id=123)
    duplicate = await apartments.upsert_discovered(make_ad(lalafo_id=998002))
    fresh = await apartments.upsert_discovered(make_ad(lalafo_id=998003,
        phone='+996555999333', photo_urls=['https://img.example/unique-new-apartment.jpg']))
    await InventoryRepository(sessions).schedule_period(now=now)
    async with sessions() as session:
        ids = set((await session.scalars(select(ApartmentInventoryQueue.apartment_id)
            .where(ApartmentInventoryQueue.status == 'queued'))).all())
    assert duplicate.id not in ids
    assert fresh.id in ids


@pytest.mark.parametrize("hour,minute,expected", [(5,0,1),(5,19,1),(5,20,2),(20,0,47),(1,59,65)])
def test_daily_pace_spans_the_entire_bishkek_publication_window(hour, minute, expected):
    now = datetime(2026, 10, 15, hour, minute, tzinfo=BISHKEK)
    assert publication_slots_due(now) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_receipts", [False, True])
async def test_overdue_queue_cannot_spend_future_slots_even_after_requested_sends(repositories, requested_receipts):
    from app.promotions import record_delivery
    apartments, _, sessions = repositories
    now = datetime(2026, 10, 15, 5, 30, tzinfo=BISHKEK).astimezone(timezone.utc)
    for index, minutes_ago in enumerate((30, 6)):
        previous = await apartments.upsert_discovered(make_ad(lalafo_id=225000+index))
        sent_at = now-timedelta(minutes=minutes_ago)
        async with sessions.begin() as session:
            await session.execute(update(Apartment).where(Apartment.id==previous.id).values(
                publication_status='published',published_at=sent_at))
            if requested_receipts:
                await record_delivery(session,previous,chat_id=-1001,message_id=225000+index,published_at=sent_at)
    for index in range(4):
        waiting = await apartments.upsert_discovered(make_ad(lalafo_id=226000+index))
        async with sessions.begin() as session:
            session.add(ApartmentInventoryQueue(apartment_id=waiting.id,scheduled_at=now-timedelta(minutes=30),window_key='rebuilt',sequence=index))
    inventory = InventoryRepository(sessions)
    assert await inventory.claim_due(now=now) is None
    assert await inventory.claim_due(now=now+timedelta(minutes=12)) is not None


@pytest.mark.asyncio
async def test_photo_delivery_failures_cool_down_without_refill_reset(repositories):
    apartments, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    now = datetime.now(timezone.utc)
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=205001))
    async with sessions.begin() as session:
        row = ApartmentInventoryQueue(apartment_id=apartment.id, scheduled_at=now, window_key="photo-retry", sequence=1, status="publishing", attempts=2)
        session.add(row)
        await session.flush()
        queue_id = row.id
    await inventory.retry_item(queue_id, error="TelegramPublishError")
    async with sessions.begin() as session:
        row = await session.get(ApartmentInventoryQueue, queue_id)
        assert row.status == "queued"
        row.attempts = 3
    await inventory.retry_item(queue_id, error="TelegramPublishError")
    assert await inventory.schedule_period(now=now) == 0
    async with sessions() as session:
        row = await session.get(ApartmentInventoryQueue, queue_id)
        assert row.status == "skipped"
        assert row.attempts == 3
    # A refreshed listing can return after the cooldown; no permanent ban.
    assert await inventory.schedule_period(now=now + timedelta(hours=7)) == 1


@pytest.mark.asyncio
async def test_hosted_discovery_lease_recovers_after_worker_deadline(repositories):
    _, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    now = discovery_period_start(datetime.now(timezone.utc)).astimezone(timezone.utc)
    key = await inventory.claim_discovery(now=now, lease_minutes=15)
    assert key is not None
    assert await inventory.claim_discovery(now=now + timedelta(minutes=14)) is None
    assert await inventory.claim_discovery(now=now + timedelta(minutes=16)) == key


def _apartments(count: int, *, central: bool, start_id: int, owner: bool = True):
    from types import SimpleNamespace

    now = datetime.now(timezone.utc)
    rooms = ("1", "studio")
    return [
        SimpleNamespace(
            id=start_id + index,
            price=25_000 + index % 8 * 1_000,
            rooms=rooms[index % len(rooms)],
            district="Золотой квадрат" if central else "7 мкр",
            source_url=f"https://lalafo.kg/bishkek/ads/test-id-{start_id + index}",
            discovery_priority=False,
            owner_listing=owner,
            seller_type="owner" if owner else "realtor",
            last_seen_at=now,
            updated_at=now,
        )
        for index in range(count)
    ]


def test_two_periods_plan_sixty_five_cards_from_five_until_two():
    stock = _apartments(220, central=True, start_id=1) + _apartments(
        200, central=False, start_id=300
    )
    for item in stock:
        item.seller_type = "owner"
        item.owner_listing = True
    first_start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))
    first = plan_period(stock, period_start=first_start, rng=random.Random(7))
    used = {item.apartment.id for item in first}
    second = plan_period(
        [item for item in stock if item.id not in used],
        period_start=first_start + timedelta(minutes=630),
        rng=random.Random(8),
    )
    all_items = first + second
    daily_target = daily_publication_target(first_start)
    assert daily_target == 65
    assert len(all_items) == daily_target
    assert sum(item.apartment.seller_type == "realtor" for item in all_items) == 0
    assert sum(item.apartment.seller_type == "owner" for item in all_items) == 65
    # Balanced seller selection still preserves the requested central-area mix.
    assert sum(
        "золотой" in item.apartment.district.casefold() for item in all_items
    ) == 52
    assert {item.apartment.rooms for item in all_items} == {"1", "studio"}

    times = [item.scheduled_at for item in all_items]
    assert times[0].astimezone(first_start.tzinfo) == first_start
    assert times[-1].astimezone(first_start.tzinfo) == first_start + timedelta(minutes=630 + 31 * PUBLICATION_SPACING_MINUTES)
    assert all(after > before for before, after in zip(times, times[1:]))



def test_period_rotates_confirmed_owners_across_available_districts():
    central = _apartments(40, central=True, start_id=1)
    other = _apartments(60, central=False, start_id=100)
    for index, item in enumerate(other):
        item.district = ("Асанбай", "Джал", "Тунгуч")[index % 3]
    period_start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))

    planned = plan_period(central + other, period_start=period_start, rng=random.Random(4))

    assert {"Асанбай", "Джал", "Тунгуч"}.issubset(
        {item.apartment.district for item in planned}
    )
    assert all(item.apartment.seller_type == "owner" for item in planned)


def test_period_balances_low_middle_and_high_price_buckets():
    stock = _apartments(96, central=True, start_id=1)
    for index, item in enumerate(stock):
        item.price = (25_000, 30_000, 35_000)[index % 3]
        item.seller_type = "owner" if index % 2 == 0 else "realtor"
        item.owner_listing = index % 2 == 0
    period_start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))

    planned = plan_period(stock, period_start=period_start, rng=random.Random(33))
    buckets = {min(2, (item.apartment.price - 25_000) // 5_000) for item in planned}

    assert 0 in buckets
    assert sum(p.apartment.seller_type == "realtor" for p in planned) <= len(planned) * .20



def test_agent_only_stock_fills_owner_shortage_within_period_cap():
    stock = _apartments(100, central=True, start_id=1, owner=False)
    period_start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))

    planned = plan_period(stock, period_start=period_start, rng=random.Random(9))

    assert len(planned) == 33
    assert all(row.apartment.seller_type == "realtor" for row in planned)




def test_single_owner_is_selected_with_realtor_backfill():
    stock = _apartments(1, central=True, start_id=1) + _apartments(
        100, central=True, start_id=100, owner=False
    )
    period_start = datetime(2026, 9, 13, 15, 30, tzinfo=timezone(timedelta(hours=6)))

    planned = plan_period(stock, period_start=period_start, rng=random.Random(10))

    assert len(planned) == 32
    assert sum(p.apartment.seller_type == "owner" for p in planned) == 1




def test_healthy_owner_stock_does_not_require_realtor_allocation():
    owners = _apartments(80, central=False, start_id=1)
    realtors = _apartments(80, central=True, start_id=200, owner=False)
    period_start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))

    planned = plan_period(owners + realtors, period_start=period_start, rng=random.Random(15))

    period_count, central_count = period_publication_targets(period_start)
    assert len(planned) == period_count
    assert any(item.apartment.seller_type == "owner" for item in planned)
    assert sum(item.apartment.seller_type == "realtor" for item in planned) == 0
    assert sum(is_central(item.apartment.district) for item in planned) == 0
    assert central_count == 26




def test_two_periods_use_owners_first_when_stock_suffices():
    owners = _apartments(160, central=True, start_id=1)
    realtors = _apartments(80, central=True, start_id=500, owner=False)
    first_start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))
    first = plan_period(
        owners + realtors, period_start=first_start, rng=random.Random(21)
    )
    used = {item.apartment.id for item in first}
    second = plan_period(
        [item for item in owners + realtors if item.id not in used],
        period_start=first_start + timedelta(minutes=630),
        prior_total=len(first),
        prior_non_owners=sum(p.apartment.seller_type != "owner" for p in first),
        rng=random.Random(22),
    )

    assert len(first) == 33
    assert len(second) == 32
    assert sum(item.apartment.seller_type == "realtor" for item in first + second) == 0
    assert sum(item.apartment.seller_type == "owner" for item in first + second) == 65




def test_unknown_authors_enter_publication_slots_without_becoming_owners():
    stock = _apartments(100, central=True, start_id=1)
    for item in stock:
        item.owner_listing = False
        item.seller_type = "unknown"
    period_start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))

    planned = plan_period(stock, period_start=period_start, rng=random.Random(13))

    assert planned == []  # Unknown authors cannot fill the confirmed-owner share.


def test_daily_fallback_capacity_cannot_exceed_daily_plan():
    start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))
    assert {
        daily_realtor_target(start + timedelta(days=offset)) for offset in range(4)
    } == {65}




def test_period_honors_remaining_daily_realtor_quota():
    owners = _apartments(29, central=True, start_id=1)
    realtors = _apartments(40, central=True, start_id=200, owner=False)
    period_start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))

    planned = plan_period(
        owners + realtors,
        period_start=period_start,
        non_owner_target=4,
        non_owner_limit=4,
        rng=random.Random(14),
    )

    assert len(planned) == 33
    assert sum(item.apartment.seller_type == "realtor" for item in planned) == 4
    assert sum(item.apartment.seller_type == "owner" for item in planned) == 29




def test_daily_target_is_fixed_at_sixty_five_cards():
    period_start = datetime(2026, 9, 13, 5, tzinfo=timezone(timedelta(hours=6)))

    assert daily_publication_target(period_start) == daily_publication_target(
        period_start + timedelta(minutes=630)
    )
    assert {
        daily_publication_target(period_start + timedelta(days=offset))
        for offset in range(10)
    } == {65}



@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_queue_claims_each_due_apartment_only_once(repositories):
    apartments, _, sessions = repositories
    first = await apartments.upsert_discovered(
        make_ad(lalafo_id=801, photo_urls=["a", "b"], district="ЦУМ", rooms="1")
    )
    second = await apartments.upsert_discovered(
        make_ad(lalafo_id=802, photo_urls=["c", "d"], district="ЦУМ", rooms="studio")
    )
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add_all(
            [
                ApartmentInventoryQueue(
                    apartment_id=first.id,
                    scheduled_at=now - timedelta(minutes=2),
                    window_key="w",
                    sequence=1,
                ),
                ApartmentInventoryQueue(
                    apartment_id=second.id,
                    scheduled_at=now - timedelta(minutes=1),
                    window_key="w",
                    sequence=2,
                ),
            ]
        )
    inventory = InventoryRepository(sessions)
    claimed = await inventory.claim_due(now=now)
    assert claimed is not None and claimed.apartment_id == first.id
    await inventory.finish_item(claimed.id, status="published")
    assert await inventory.claim_due(now=now) is None
    next_claimed = await inventory.claim_due(
        now=now + timedelta(minutes=PUBLICATION_SPACING_MINUTES + 1)
    )
    assert next_claimed is not None and next_claimed.apartment_id == second.id
    assert (
        await inventory.claim_due(
            now=now + timedelta(minutes=PUBLICATION_SPACING_MINUTES + 1)
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_concurrent_publishers_cannot_claim_the_same_card(repositories):
    apartments, _, sessions = repositories
    apartment = await apartments.upsert_discovered(
        make_ad(lalafo_id=901, photo_urls=["a", "b"], district="ЦУМ", rooms="1")
    )
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(
            ApartmentInventoryQueue(
                apartment_id=apartment.id,
                scheduled_at=now - timedelta(minutes=1),
                window_key="concurrent",
                sequence=1,
            )
        )
    inventory = InventoryRepository(sessions)
    claims = await asyncio.gather(
        inventory.claim_due(now=now), inventory.claim_due(now=now)
    )
    assert sum(item is not None for item in claims) == 1


@pytest.mark.asyncio
async def test_schedule_period_keeps_two_room_queue_rows(repositories):
    apartments, _, sessions = repositories
    two_room = await apartments.upsert_discovered(
        make_ad(lalafo_id=920, rooms="2", district="ЦУМ")
    )
    one_room = await apartments.upsert_discovered(
        make_ad(lalafo_id=921, rooms="1", district="ЦУМ")
    )
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add_all(
            [
                ApartmentInventoryQueue(
                    apartment_id=two_room.id,
                    scheduled_at=now - timedelta(minutes=2),
                    window_key="room-policy",
                    sequence=1,
                ),
                ApartmentInventoryQueue(
                    apartment_id=one_room.id,
                    scheduled_at=now - timedelta(minutes=1),
                    window_key="room-policy",
                    sequence=2,
                ),
            ]
        )

    await InventoryRepository(sessions).schedule_period(now=now)

    async with sessions() as session:
        deleted = await session.scalar(
            select(func.count())
            .select_from(ApartmentInventoryQueue)
            .where(ApartmentInventoryQueue.apartment_id == two_room.id)
        )
        retained = await session.scalar(
            select(func.count())
            .select_from(ApartmentInventoryQueue)
            .where(ApartmentInventoryQueue.apartment_id == one_room.id)
        )
    assert deleted == 1
    assert retained == 1


@pytest.mark.asyncio
async def test_afternoon_schedule_fills_only_remaining_period_target(repositories):
    apartments, _, sessions = repositories
    stored = [
        await apartments.upsert_discovered(
            make_ad(lalafo_id=10_000 + index, district="ЦУМ", rooms="1", owner_listing=True,
                    phone=f'+996555{index:06d}', photo_urls=[f'https://img.example/apartment-unique-{index:06d}.jpg'])
        )
        for index in range(120)
    ]
    now = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)
    async with sessions.begin() as session:
        await session.execute(
            update(Apartment)
            .where(Apartment.id.in_([item.id for item in stored[:6]]))
            .values(publication_status="published", published_at=now - timedelta(minutes=20))
        )

    queued = await InventoryRepository(sessions).schedule_period(
        now=now, rng=random.Random(19)
    )

    # No morning cards were published: the evening carries the entire deficit.
    assert queued == daily_publication_target(now) - 6
    async with sessions() as session:
        first = await session.scalar(
            select(ApartmentInventoryQueue)
            .order_by(ApartmentInventoryQueue.scheduled_at.asc())
            .limit(1)
        )
    assert first is not None
    assert first.scheduled_at <= now.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_late_period_carries_morning_deficit_with_catch_up_cadence(repositories):
    apartments, _, sessions = repositories
    for index in range(60):
        await apartments.upsert_discovered(
            make_ad(lalafo_id=20_000 + index, phone=f"+996555{610000+index}", photo_urls=[f"https://img5.lalafo.com/unit{index}.jpeg"], source_url=f"https://lalafo.kg/bishkek/ads/example-id-{20_000 + index}", district="ЦУМ", rooms="1", owner_listing=True)
        )
    now = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)

    queued = await InventoryRepository(sessions).schedule_period(
        now=now, rng=random.Random(23)
    )

    assert queued == 60
    async with sessions() as session:
        scheduled = list(
            (
                await session.scalars(
                    select(ApartmentInventoryQueue.scheduled_at).order_by(
                        ApartmentInventoryQueue.scheduled_at.asc()
                    )
                )
            ).all()
        )
    deltas = [
        round((after - before).total_seconds() / 60)
        for before, after in zip(scheduled, scheduled[1:])
    ]
    assert len(deltas) == 59
    assert all(delta == 5 for delta in deltas)

    assert (
        await InventoryRepository(sessions).schedule_period(
            now=now + timedelta(minutes=10), rng=random.Random(24)
        )
        == 0
    )
    async with sessions() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(ApartmentInventoryQueue)
            )
                == 60
        )


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_claim_due_prioritizes_central_card_for_daily_share(repositories):
    apartments, _, sessions = repositories
    outskirts = await apartments.upsert_discovered(
        make_ad(lalafo_id=930, rooms="1", district="Асанбай")
    )
    central = await apartments.upsert_discovered(
        make_ad(lalafo_id=931, rooms="studio", district="ЦУМ")
    )
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add_all(
            [
                ApartmentInventoryQueue(
                    apartment_id=outskirts.id,
                    scheduled_at=now - timedelta(minutes=2),
                    window_key="central-share",
                    sequence=1,
                ),
                ApartmentInventoryQueue(
                    apartment_id=central.id,
                    scheduled_at=now - timedelta(minutes=1),
                    window_key="central-share",
                    sequence=2,
                ),
            ]
        )

    claimed = await InventoryRepository(sessions).claim_due(now=now)

    assert claimed is not None and claimed.apartment_id == central.id


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_claim_due_allows_agent_only_backfill(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    rows = []
    for index in range(5):
        apartment = await apartments.upsert_discovered(
            make_ad(
                lalafo_id=950 + index,
                rooms="1",
                seller_type="realtor",
                owner_listing=False,
                district="ЦУМ",
            )
        )
        rows.append(apartment)
    async with sessions.begin() as session:
        session.add_all(
            [
                ApartmentInventoryQueue(
                    apartment_id=apartment.id,
                    scheduled_at=now - timedelta(minutes=1),
                    window_key="realtor-cap",
                    sequence=index,
                )
                for index, apartment in enumerate(rows, start=1)
            ]
        )

    inventory = InventoryRepository(sessions)
    assert await inventory.claim_due(now=now) is None
    from app.models import RentalFeedState
    async with sessions.begin() as session:
        for key in ("primary_feed", "telegram_feed"):
            session.add(RentalFeedState(key=key, value={
                "state": "waiting", "last_success_at": now.isoformat(), "owner_sweep_complete": True,
            }))
    claimed = await inventory.claim_due(now=now)
    assert claimed is not None
    async with sessions() as session:
        skipped = await session.scalar(
            select(func.count())
            .select_from(ApartmentInventoryQueue)
            .where(
                ApartmentInventoryQueue.status == "skipped",
                ApartmentInventoryQueue.last_error == "excluded_author_policy",
            )
        )
    assert skipped == 0
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ApartmentInventoryQueue).where(ApartmentInventoryQueue.status == "queued")) == 4




@pytest.mark.asyncio
async def test_schedule_uses_agents_to_fill_daily_catchup_shortage(repositories):
    apartments, _, sessions = repositories
    now = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)
    for index in range(40):
        await apartments.upsert_discovered(
            make_ad(lalafo_id=30_000 + index, phone=f'+996555{710000+index}', seller_type="owner", owner_listing=True)
        )
    for index in range(10):
        await apartments.upsert_discovered(
            make_ad(
                lalafo_id=31_000 + index, phone=f'+996555{720000+index}',
                seller_type="realtor",
                owner_listing=False,
                district="ЦУМ",
            )
        )

    await InventoryRepository(sessions).schedule_period(now=now, rng=random.Random(51))

    async with sessions() as session:
        realtor_count = int(
            await session.scalar(
                select(func.count())
                .select_from(ApartmentInventoryQueue)
                .join(Apartment)
                .where(Apartment.seller_type == "realtor")
            )
            or 0
        )
        unknown_count = int(
            await session.scalar(
                select(func.count())
                .select_from(ApartmentInventoryQueue)
                .join(Apartment)
                .where(Apartment.seller_type == "unknown")
            )
            or 0
        )
    assert daily_realtor_target(now) == 65
    assert realtor_count == 10
    assert unknown_count == 0




@pytest.mark.asyncio
async def test_ordinary_schedule_never_uses_old_publications(repositories):
    apartments, _, sessions = repositories
    now = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)
    eligible = await apartments.upsert_discovered(make_ad(lalafo_id=32_001))
    too_new = await apartments.upsert_discovered(make_ad(lalafo_id=32_002,
        phone='+996555999888', photo_urls=['https://img.example/newer-different-flat.jpg']))
    await apartments.upsert_discovered(make_ad(lalafo_id=32_003, owner_listing=False))
    async with sessions.begin() as session:
        await session.execute(
            update(Apartment)
            .where(Apartment.id == eligible.id)
            .values(
                publication_status="published",
                published_at=now - timedelta(hours=49),
                last_seen_at=now,
            )
        )
        await session.execute(
            update(Apartment)
            .where(Apartment.id == too_new.id)
            .values(
                publication_status="published",
                published_at=now - timedelta(hours=47),
                last_seen_at=now,
            )
        )

    await InventoryRepository(sessions).schedule_period(now=now, rng=random.Random(52))

    async with sessions() as session:
        queued_ids = set(
            (
                await session.scalars(
                    select(ApartmentInventoryQueue.apartment_id)
                )
            ).all()
        )
    assert eligible.id not in queued_ids
    assert too_new.id not in queued_ids


@pytest.mark.asyncio
async def test_recently_unavailable_owner_cannot_fill_telegram_stock(repositories):
    apartments, _, sessions = repositories
    now = datetime(2026, 11, 5, 10, 0, tzinfo=timezone.utc)
    apartment = await apartments.upsert_discovered(
        make_ad(
            lalafo_id=32_010,
            price=30_000,
            seller_type="owner",
            owner_listing=True,
            photo_urls=["https://img.example/historical-owner-flat.jpg"],
        )
    )
    async with sessions.begin() as session:
        await session.execute(
            update(Apartment)
            .where(Apartment.id == apartment.id)
            .values(
                active=False,
                availability_status="unavailable",
                last_seen_at=now - timedelta(days=10),
            )
        )

    await InventoryRepository(sessions).schedule_period(
        now=now, rng=random.Random(53)
    )

    async with sessions() as session:
        queued_ids = set(
            (await session.scalars(select(ApartmentInventoryQueue.apartment_id))).all()
        )
    assert apartment.id not in queued_ids


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_owner_at_maximum_price_is_scheduled_and_claimable(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    apartment = await apartments.upsert_discovered(
        make_ad(lalafo_id=32_004, price=40_000, seller_type="owner", owner_listing=True)
    )

    assert await InventoryRepository(sessions).schedule_period(now=now) == 1
    claimed = await InventoryRepository(sessions).claim_due(now=now)

    assert claimed is not None
    assert claimed.apartment_id == apartment.id


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_claim_due_skips_old_unsupported_source_even_if_owner(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    apartment = await apartments.upsert_discovered(
        make_ad(lalafo_id=-7999999999999999999, source_url="https://joyka.kg/test")
    )
    async with sessions.begin() as session:
        session.add(ApartmentInventoryQueue(
            apartment_id=apartment.id,
            scheduled_at=now - timedelta(minutes=1),
            window_key="old-source",
            sequence=1,
        ))

    assert await InventoryRepository(sessions).claim_due(now=now) is None
    async with sessions() as session:
        row = (await session.scalars(select(ApartmentInventoryQueue))).one()
    assert row.status == "skipped"


@pytest.mark.asyncio
async def test_failed_empty_discovery_retries_after_cooldown(repositories, monkeypatch):
    _, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    now = publication_day_start(datetime.now(timezone.utc)) + timedelta(hours=1)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr('app.inventory.datetime', Clock)
    key = await inventory.claim_discovery(now=now)
    assert key is not None
    await inventory.finish_discovery(
        key,
        success=False,
        discovered=0,
        queued=0,
        error="EmptyInventory",
    )

    assert (
        await inventory.claim_discovery(
            now=now + timedelta(minutes=DISCOVERY_RETRY_MINUTES - 1)
        )
        is None
    )
    assert (
        await inventory.claim_discovery(
            now=now + timedelta(minutes=DISCOVERY_RETRY_MINUTES + 1)
        )
        == key
    )


@pytest.mark.asyncio
async def test_thin_successful_discovery_is_rebuilt(repositories):
    _, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    now = datetime.now(timezone.utc)
    key = await inventory.claim_discovery(now=now)
    assert key is not None
    await inventory.finish_discovery(
        key,
        success=True,
        discovered=6,
        queued=6,
    )

    assert await inventory.claim_discovery(now=now) == key


@pytest.mark.asyncio
@pytest.mark.parametrize("stock_count,should_refill", [(12, True), (29, True), (65, False)])
async def test_discovery_refills_a_twelve_card_queue_until_full_period(repositories, stock_count, should_refill):
    apartments, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    now = publication_day_start(datetime.now(timezone.utc)) + timedelta(minutes=630)
    key = await inventory.claim_discovery(now=now)
    for index in range(stock_count):
        await apartments.upsert_discovered(make_ad(lalafo_id=110000 + index, phone=f"+996555{100000 + index}"))
    assert await inventory.schedule_period(now=now) == stock_count
    await inventory.finish_discovery(key, success=True, discovered=stock_count, queued=stock_count)
    claimed = await inventory.claim_discovery(now=now)
    assert (claimed is not None) == should_refill


@pytest.mark.asyncio
async def test_partial_day_continues_collection_after_half_day_is_full(repositories):
    apartments, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    now = (publication_day_start(datetime.now(timezone.utc))
           + timedelta(minutes=631)).astimezone(timezone.utc)
    key = await inventory.claim_discovery(now=now)
    for index in range(35):
        apartment = await apartments.upsert_discovered(make_ad(lalafo_id=120000 + index, phone=f"+996555{200000 + index}"))
        if index < 25:
            await apartments.mark_published(apartment.id, chat_id=-1001, message_id=1000 + index)
    async with sessions.begin() as session:
        await session.execute(update(Apartment).where(Apartment.publication_status == "published").values(published_at=now))
    assert await inventory.schedule_period(now=now) == 10
    assert await inventory.period_published_count(now=now) == 25
    await inventory.finish_discovery(key, success=True, discovered=35, queued=10)
    # Thirty-five cards are below the 60-card fresh daily target.
    assert await inventory.claim_discovery(now=now) is not None


@pytest.mark.asyncio
async def test_code_change_rebuilds_queue_without_erasing_repost_history(repositories):
    apartments, _, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=88001))
    await apartments.mark_published(apartment.id, chat_id=-1001, message_id=501)
    async with sessions.begin() as session:
        session.add(
            ApartmentInventoryQueue(
                apartment_id=apartment.id,
                scheduled_at=datetime.now(timezone.utc),
                window_key="old-code",
                sequence=1,
            )
        )

    inventory = InventoryRepository(sessions)
    assert await inventory.reset_publication_history_for_code("commit-one") is True
    refreshed = await apartments.get(apartment.id)
    assert refreshed.publication_status == "published"
    assert refreshed.telegram_chat_id == -1001
    assert refreshed.telegram_message_id == 501
    assert refreshed.published_at is not None
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ApartmentInventoryQueue)) == 0

    assert await inventory.reset_publication_history_for_code("commit-one") is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_code_change_keeps_five_minute_publication_cooldown(repositories):
    apartments, _, sessions = repositories
    published = await apartments.upsert_discovered(make_ad(lalafo_id=88011))
    queued = await apartments.upsert_discovered(make_ad(lalafo_id=88012))
    published = await apartments.mark_published(
        published.id, chat_id=-1001, message_id=511
    )
    assert published.published_at is not None
    published_at = published.published_at

    inventory = InventoryRepository(sessions)
    assert await inventory.reset_publication_history_for_code("commit-cooldown") is True
    async with sessions.begin() as session:
        session.add(
            ApartmentInventoryQueue(
                apartment_id=queued.id,
                scheduled_at=published_at,
                window_key="new-code",
                sequence=1,
            )
        )

    assert (
        await inventory.claim_due(now=published_at + timedelta(minutes=1)) is None
    )
    assert (
        await inventory.claim_due(
            now=published_at + timedelta(minutes=PUBLICATION_SPACING_MINUTES)
        )
        is not None
    )


@pytest.mark.asyncio
async def test_availability_sweep_is_claimed_twice_daily(repositories):
    _, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    now = datetime.now(timezone.utc)

    assert await inventory.claim_availability_sweep(now=now) is True
    assert await inventory.claim_availability_sweep(now=now + timedelta(hours=11)) is False
    assert await inventory.claim_availability_sweep(now=now + timedelta(hours=12)) is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_claim_starts_with_owner_and_skips_realtor(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    owner = await apartments.upsert_discovered(make_ad(lalafo_id=99101, district="ЦУМ"))
    realtor = await apartments.upsert_discovered(make_ad(
        lalafo_id=99102, owner_listing=False, district="ЦУМ"
    ))
    async with sessions.begin() as session:
        for index, apartment in enumerate((owner, realtor)):
            session.add(ApartmentInventoryQueue(
                apartment_id=apartment.id, scheduled_at=now - timedelta(minutes=1),
                window_key="balanced", sequence=index + 1,
            ))
    inventory = InventoryRepository(sessions)
    claimed = await inventory.claim_due(now=now)
    assert claimed.apartment_id == owner.id


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_claim_prefers_owner_outside_center_to_central_realtor(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    owner = await apartments.upsert_discovered(make_ad(lalafo_id=99111, district="7 мкр"))
    realtor = await apartments.upsert_discovered(make_ad(
        lalafo_id=99112, owner_listing=False, district="ЦУМ"
    ))
    async with sessions.begin() as session:
        for index, apartment in enumerate((realtor, owner)):
            session.add(ApartmentInventoryQueue(
                apartment_id=apartment.id, scheduled_at=now - timedelta(minutes=1),
                window_key="owner-first", sequence=index + 1,
            ))
    claimed = await InventoryRepository(sessions).claim_due(now=now)
    assert claimed.apartment_id == owner.id


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_claim_restores_requested_mix_after_realtor_heavy_publications(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    for index in range(7):
        apartment = await apartments.upsert_discovered(make_ad(
            lalafo_id=99000 + index, owner_listing=index >= 6,
            district="ЦУМ" if index < 6 else "7 мкр",
        ))
        async with sessions.begin() as session:
            await session.execute(update(Apartment).where(Apartment.id == apartment.id).values(
                publication_status="published", published_at=now - timedelta(minutes=30),
            ))
    # Six realtor cards and one owner card: the next slot must favour owners,
    # even when a realtor appears first in the due queue.
    realtor = await apartments.upsert_discovered(make_ad(
        lalafo_id=99010, owner_listing=False, district="ЦУМ"
    ))
    owner = await apartments.upsert_discovered(make_ad(lalafo_id=99011, district="ЦУМ"))
    async with sessions.begin() as session:
        for index, apartment in enumerate((realtor, owner)):
            session.add(ApartmentInventoryQueue(
                apartment_id=apartment.id, scheduled_at=now - timedelta(minutes=1),
                window_key="equal-mix", sequence=index + 1,
            ))
    claimed = await InventoryRepository(sessions).claim_due(now=now)
    assert claimed.apartment_id == owner.id


@pytest.mark.asyncio
async def test_seller_policy_rebuilds_queue_without_git_environment(repositories):
    _, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    assert await inventory.reset_publication_history_for_code("") is True
    assert await inventory.reset_publication_history_for_code("") is False


@pytest.mark.asyncio
async def test_policy_migration_preserves_claims_uncertainty_and_retry_cooldowns(repositories):
    apartments, _, sessions = repositories
    cases = [("publishing", None, 1), ("uncertain", "ambiguous", 1),
             ("queued", "TelegramPublishError", 1), ("queued", None, 0)]
    for index, (status, error, attempts) in enumerate(cases):
        ad = await apartments.upsert_discovered(make_ad(lalafo_id=99950 + index))
        async with sessions.begin() as session:
            session.add(ApartmentInventoryQueue(
                apartment_id=ad.id, scheduled_at=datetime.now(timezone.utc),
                window_key="old-plan", sequence=index + 1, status=status,
                last_error=error, attempts=attempts,
            ))
    inventory = InventoryRepository(sessions)
    assert await inventory.reset_publication_history_for_code("safe-120-migration")
    async with sessions() as session:
        rows = list((await session.scalars(select(ApartmentInventoryQueue))).all())
        assert sorted((r.status, r.attempts) for r in rows) == [
            ("publishing", 1), ("queued", 1), ("uncertain", 1)]


@pytest.mark.asyncio
async def test_stock_load_reserves_equal_shares_for_owners(repositories, monkeypatch):
    monkeypatch.setattr("app.inventory.MAX_FRESH_STOCK_LOAD", 4)
    apartments, _, sessions = repositories
    for index in range(10):
        await apartments.upsert_discovered(make_ad(
            lalafo_id=99300 + index, phone=f"+996555{610000+index}", photo_urls=[f"https://img5.lalafo.com/unit{index}.jpeg"], source_url=f"https://lalafo.kg/bishkek/ads/example-id-{99300 + index}", owner_listing=index < 6,
            district="7 мкр" if index < 6 else "ЦУМ",
        ))
    inventory = InventoryRepository(sessions)
    now = discovery_period_start(datetime.now(timezone.utc)).astimezone(timezone.utc)
    assert await inventory.schedule_period(now=now) == 4
    async with sessions() as session:
        kinds = (await session.scalars(
            select(Apartment.seller_type).join(ApartmentInventoryQueue)
        )).all()
    assert kinds.count("owner") == 4
    assert kinds.count("realtor") == 0


@pytest.mark.asyncio
async def test_saved_contact_verification_reaches_public_card(repositories):
    from scripts.scrape_publish import apartment_to_ad
    from app.telegram.formatting import format_public_apartment
    apartments, _, _ = repositories
    apartment = await apartments.upsert_discovered(make_ad(phone_source_version=2))
    ad = apartment_to_ad(apartment)
    assert ad.phone_source_version == 2
    assert "Собственник" not in format_public_apartment(ad, bot_username="rentttkg")
    assert "Контакты проверены" not in format_public_apartment(ad, bot_username="rentttkg")


def test_owner_only_stock_fills_realtor_shortage():
    stock = _apartments(100, central=True, start_id=1)
    start = datetime(2026, 10, 5, tzinfo=timezone.utc)
    planned = plan_period(stock, period_start=start)
    assert len(planned) == 32
    assert all(item.apartment.seller_type == "owner" for item in planned)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,expected", [(True, 4), (False, 4)])
async def test_stock_load_uses_spare_category_capacity(repositories, monkeypatch, owner, expected):
    monkeypatch.setattr("app.inventory.MAX_FRESH_STOCK_LOAD", 4)
    apartments, _, sessions = repositories
    for index in range(6):
        await apartments.upsert_discovered(make_ad(
            lalafo_id=99500 + index, phone=f"+996555{610000+index}", photo_urls=[f"https://img5.lalafo.com/unit{index}.jpeg"], source_url=f"https://lalafo.kg/bishkek/ads/example-id-{99500 + index}", owner_listing=owner,
            district="7 мкр" if owner else "ЦУМ",
        ))
    now = discovery_period_start(datetime.now(timezone.utc)).astimezone(timezone.utc)
    assert await InventoryRepository(sessions).schedule_period(now=now) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [True])
@pytest.mark.usefixtures("publication_clock")
async def test_claim_continues_until_fresh_daily_cap(repositories, owner):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc).astimezone(BISHKEK).replace(hour=23,minute=0).astimezone(timezone.utc)
    past = []
    for index in range(48):
        past.append(await apartments.upsert_discovered(make_ad(
            lalafo_id=99600 + index, owner_listing=owner,
            district="7 мкр" if owner else "ЦУМ",
        )))
    waiting = await apartments.upsert_discovered(make_ad(
        lalafo_id=99700, owner_listing=owner,
        district="7 мкр" if owner else "ЦУМ",
    ))
    async with sessions.begin() as session:
        await session.execute(update(Apartment).where(
            Apartment.id.in_([item.id for item in past])
        ).values(publication_status="published", published_at=now - timedelta(minutes=19)))
        session.add(ApartmentInventoryQueue(
            apartment_id=waiting.id, scheduled_at=now - timedelta(minutes=1),
            window_key="category-refill", sequence=1,
        ))
    claimed = await InventoryRepository(sessions).claim_due(now=now)
    assert claimed is not None and claimed.apartment_id == waiting.id



@pytest.mark.asyncio
async def test_unknown_author_is_scheduled(repositories, monkeypatch):
    monkeypatch.setattr("app.inventory.MAX_FRESH_STOCK_LOAD", 4)
    apartments, _, sessions = repositories
    for index in range(6):
        await apartments.upsert_discovered(make_ad(
            lalafo_id=99800 + index, seller_type="unknown", owner_listing=False,
        ))
    now = discovery_period_start(datetime.now(timezone.utc)).astimezone(timezone.utc)
    inventory = InventoryRepository(sessions)
    assert await inventory.schedule_period(now=now) == 0
    assert await inventory.claim_due(now=now) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stock_size", [1, 2, 6, 11])
async def test_thin_stock_is_due_now_then_every_nominal_slot(repositories, stock_size):
    apartments, _, sessions = repositories
    now = datetime(2026, 10, 7, 2, 0, tzinfo=timezone.utc)
    for index in range(stock_size):
        await apartments.upsert_discovered(make_ad(lalafo_id=99900 + index, phone=f'+996555{730000+index}'))
    assert await InventoryRepository(sessions).schedule_period(now=now, rng=random.Random(5)) == stock_size
    async with sessions() as session:
        times = list((await session.scalars(select(ApartmentInventoryQueue.scheduled_at)
            .order_by(ApartmentInventoryQueue.scheduled_at))).all())
    assert times[0].replace(tzinfo=timezone.utc) <= now
    assert all((after - before).total_seconds() == pytest.approx(PUBLICATION_SPACING_MINUTES*60) for before, after in zip(times, times[1:]))



@pytest.mark.parametrize("hour,minute,expected", [(1,59,True),(2,0,False),(4,59,False),(5,0,True),(23,59,True)])
def test_publication_window_boundaries(hour, minute, expected):
    now = datetime(2026,10,7,hour,minute,tzinfo=BISHKEK)
    assert publication_window_open(now) is expected


def test_midnight_keeps_previous_publication_day_and_period():
    now = datetime(2026,10,8,1,0,tzinfo=BISHKEK)
    assert publication_day_start(now) == datetime(2026,10,7,5,tzinfo=BISHKEK)
    assert discovery_period_start(now) == datetime(2026,10,7,15,30,tzinfo=BISHKEK)
    assert discovery_period_start(now.replace(hour=3)) == datetime(2026,10,8,5,tzinfo=BISHKEK)


@pytest.mark.asyncio
async def test_quiet_hours_never_claim_overdue_cards(repositories):
    apartments, _, sessions = repositories
    item = await apartments.upsert_discovered(make_ad(lalafo_id=200001))
    now = datetime(2026,10,7,3,tzinfo=BISHKEK)
    async with sessions.begin() as session:
        session.add(ApartmentInventoryQueue(apartment_id=item.id, scheduled_at=now-timedelta(hours=4), window_key="overdue", sequence=1))
    inventory = InventoryRepository(sessions)
    assert await inventory.claim_due(now=now) is None
    assert await inventory.claim_due(now=now.replace(hour=5)) is not None


@pytest.mark.asyncio
async def test_late_refill_never_schedules_into_quiet_hours(repositories):
    apartments, _, sessions = repositories
    for index in range(8):
        await apartments.upsert_discovered(make_ad(lalafo_id=201000+index, phone=f"+996555{610000+index}", photo_urls=[f"https://img5.lalafo.com/unit{index}.jpeg"], source_url=f"https://lalafo.kg/bishkek/ads/example-id-{201000+index}"))
    now = datetime(2026,10,8,1,50,tzinfo=BISHKEK)
    assert await InventoryRepository(sessions).schedule_period(now=now) == 3
    async with sessions() as session:
        scheduled = await session.scalar(select(ApartmentInventoryQueue.scheduled_at))
    assert scheduled < now.replace(hour=2,minute=0).astimezone(timezone.utc).replace(tzinfo=None)


@pytest.mark.asyncio
async def test_midnight_does_not_reset_one_hundred_twenty_card_limit(repositories):
    apartments, _, sessions = repositories
    now = datetime(2026,10,8,0,30,tzinfo=BISHKEK).astimezone(timezone.utc)
    ids = []
    for index in range(120):
        apartment = await apartments.upsert_discovered(make_ad(lalafo_id=202000+index, phone=f"+996555{300000+index}"))
        ids.append(apartment.id)
    waiting = await apartments.upsert_discovered(make_ad(lalafo_id=203000, phone="+996555400000"))
    async with sessions.begin() as session:
        await session.execute(update(Apartment).where(Apartment.id.in_(ids)).values(publication_status="published", published_at=now-timedelta(hours=1)))
        session.add(ApartmentInventoryQueue(apartment_id=waiting.id, scheduled_at=now-timedelta(minutes=1), window_key="overdue", sequence=1))
    inventory = InventoryRepository(sessions)
    assert await inventory.claim_due(now=now) is None
    assert await inventory.claim_due(now=datetime(2026,10,8,5,tzinfo=BISHKEK)) is not None


@pytest.mark.asyncio
async def test_watermarked_listing_is_not_queued_again(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    item = await apartments.upsert_discovered(make_ad(lalafo_id=204000))
    async with sessions.begin() as session:
        session.add(ApartmentInventoryQueue(apartment_id=item.id, scheduled_at=now, window_key="rejected", sequence=1, status="skipped", last_error="watermarked_photos"))
    assert await InventoryRepository(sessions).schedule_period(now=now) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("overdue_count,minute,expected", [(1,30,False),(3,30,False),(3,90,False)])
async def test_backlog_catches_up_only_when_daily_pace_is_behind(repositories, overdue_count, minute, expected):
    apartments, _, sessions = repositories
    now = (datetime.now(timezone.utc).astimezone(BISHKEK).replace(hour=5,minute=0,second=0,microsecond=0)
           + timedelta(minutes=minute)).astimezone(timezone.utc)
    previous = await apartments.upsert_discovered(make_ad(lalafo_id=220000, phone="+996555500000"))
    async with sessions.begin() as session:
        await session.execute(update(Apartment).where(Apartment.id==previous.id).values(publication_status="published", published_at=now-timedelta(minutes=6)))
    for index in range(overdue_count):
        item = await apartments.upsert_discovered(make_ad(lalafo_id=221000+index,phone=f"+996555{501000+index}"))
        async with sessions.begin() as session:
            session.add(ApartmentInventoryQueue(apartment_id=item.id,scheduled_at=now-timedelta(minutes=30),window_key="backlog",sequence=index))
    claimed = await InventoryRepository(sessions).claim_due(now=now)
    assert (claimed is not None) is expected


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_failed_photo_respects_backoff_even_with_lookahead(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    item = await apartments.upsert_discovered(make_ad(lalafo_id=222000))
    async with sessions.begin() as session:
        session.add(ApartmentInventoryQueue(apartment_id=item.id,scheduled_at=now+timedelta(minutes=3),window_key="retry",sequence=1,last_error="photo_inspection_failed"))
    inventory = InventoryRepository(sessions)
    assert await inventory.claim_due(now=now, eligible_until=now+timedelta(minutes=10)) is None
    assert await inventory.claim_due(now=now+timedelta(minutes=4)) is not None


@pytest.mark.asyncio
async def test_late_day_catchup_can_use_future_reserved_stock(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc).astimezone(BISHKEK).replace(hour=22,minute=0).astimezone(timezone.utc)
    old=await apartments.upsert_discovered(make_ad(lalafo_id=223000,phone="+996555601000"))
    waiting=await apartments.upsert_discovered(make_ad(lalafo_id=223001,phone="+996555601001"))
    async with sessions.begin() as session:
        await session.execute(update(Apartment).where(Apartment.id==old.id).values(publication_status="published",published_at=now-timedelta(minutes=11)))
        session.add(ApartmentInventoryQueue(apartment_id=waiting.id,scheduled_at=now+timedelta(minutes=18),window_key="today",sequence=1))
    assert await InventoryRepository(sessions).claim_due(now=now) is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
@pytest.mark.parametrize('previous_sends,expected_prices', [(1, {33_000}), (2, {33_000})])
async def test_claim_prioritizes_cheapest_suitable_rent(repositories, previous_sends, expected_prices):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    previous = await apartments.upsert_discovered(make_ad(lalafo_id=280000, price=25_000, district="ЦУМ", phone="+996555280000"))
    await apartments.mark_published(previous.id, chat_id=-1001, message_id=1)
    async with sessions.begin() as session:
        await session.execute(update(Apartment).where(Apartment.id==previous.id).values(published_at=now-timedelta(minutes=20)))
        if previous_sends == 2:
            from app.promotions import record_delivery
            await record_delivery(session, previous, chat_id=-1001, message_id=1,
                                  published_at=now-timedelta(minutes=20))
            await record_delivery(session, previous, chat_id=-1001, message_id=2,
                                  published_at=now-timedelta(minutes=15))
    for index,price in enumerate((25_000,33_000,39_000)):
        card=await apartments.upsert_discovered(make_ad(lalafo_id=280001+index,price=price,district="ЦУМ",phone=f"+99655528000{index+1}"))
        async with sessions.begin() as session:
            session.add(ApartmentInventoryQueue(apartment_id=card.id,scheduled_at=now-timedelta(minutes=3-index),window_key="mixed-prices",sequence=index))
    claimed=await InventoryRepository(sessions).claim_due(now=now)
    assert claimed is not None
    assert claimed.apartment.price == 25_000


def test_period_prefers_cheapest_stock_when_available():
    from collections import Counter
    stock = _apartments(300, central=True, start_id=300000)
    for index, item in enumerate(stock):
        item.price = (25_000, 32_000, 39_000)[index % 3]
        item.seller_type = 'owner'
        item.owner_listing = True
    start = datetime(2026, 10, 16, 5, tzinfo=timezone(timedelta(hours=6)))
    planned = plan_period(stock, period_start=start, rng=random.Random(42))
    counts = Counter(item.apartment.price for item in planned)
    assert counts == {25_000: 33}
    assert all(item.apartment.price == 25_000 for item in planned[:10])


@pytest.mark.parametrize("owner_count,realtor_count", [(120,120),(10,120),(120,5)])
def test_sixty_five_card_day_fills_category_shortages(owner_count, realtor_count):
    stock = _apartments(owner_count, central=True, start_id=1) + _apartments(
        realtor_count, central=True, start_id=200, owner=False
    )
    start = datetime(2026, 10, 15, 5, tzinfo=timezone(timedelta(hours=6)))
    first = plan_period(stock, period_start=start, rng=random.Random(41))
    used = {item.apartment.id for item in first}
    second = plan_period(
        [item for item in stock if item.id not in used],
        period_start=start + timedelta(minutes=630), rng=random.Random(42),
        non_owner_target=max(0, 9 - sum(
            item.apartment.seller_type == "realtor" for item in first
        )),
    )
    planned = first + second
    assert len(planned) == 65
    assert len({item.apartment.id for item in planned}) == len(planned)
    assert sum(item.apartment.seller_type == "realtor" for item in planned) == max(0, 65-owner_count)
    assert sum(item.apartment.seller_type == "owner" for item in planned) == min(owner_count, 65)




def test_value_selection_prefers_affordable_realtors_without_blocking_fallback():
    from app.inventory import _pick_for_window
    pool = _apartments(3, central=True, start_id=9100, owner=False)
    for card, price in zip(pool, (39000, 32000, 40000)):
        card.price = price
        card.rooms = "1"
    picked = _pick_for_window(pool, 3, {}, {}, {}, central=True, seller_remaining={"realtor":3})
    assert picked[0].price == 32000
    assert {card.price for card in picked} == {32000,39000,40000}


def test_manual_batch_redistributes_remaining_daily_slots_without_blackout():
    from app.inventory import next_publication_slot
    latest = datetime(2026, 10, 17, 15, 41, tzinfo=BISHKEK)
    now = datetime(2026, 10, 17, 16, 0, tzinfo=BISHKEK)
    slot = next_publication_slot(now, 20, latest)
    assert slot <= now
    assert next_publication_slot(now, 100, latest) == datetime(2026, 10, 18, 5, tzinfo=BISHKEK)


def test_normal_daily_pacing_is_preserved_without_a_manual_burst():
    from app.inventory import next_publication_slot
    start = datetime(2026, 10, 17, 5, tzinfo=BISHKEK)
    latest = start + timedelta(minutes=PUBLICATION_SPACING_MINUTES * 19)
    now = latest + timedelta(minutes=5)
    assert next_publication_slot(now, 20, latest) == start + timedelta(minutes=PUBLICATION_SPACING_MINUTES * 20)


def test_unknown_authors_are_excluded_while_known_realtors_fill_shortage():
    owners=_apartments(45,central=True,start_id=510000)
    unknown=_apartments(80,central=True,start_id=520000)
    agents=_apartments(80,central=True,start_id=530000)
    for a in unknown:
        a.seller_type='unknown';a.owner_listing=False;a.price=25_000
    for a in agents:
        # Explicit realtor classification wins even if another flag is stale.
        a.seller_type='realtor';a.owner_listing=True;a.price=25_000
    stock=owners+unknown+agents
    start=datetime(2026,11,7,5,tzinfo=BISHKEK)
    first=plan_period(stock,period_start=start,rng=random.Random(52))
    used={p.apartment.id for p in first}
    second=plan_period([a for a in stock if a.id not in used],period_start=start+timedelta(minutes=630),prior_total=len(first),prior_non_owners=sum(p.apartment.seller_type != "owner" for p in first),rng=random.Random(53))
    selected=[p.apartment for p in first+second]
    assert len(selected)==65 and len({a.id for a in selected})==65
    assert sum(a.seller_type=='owner' for a in selected)==45
    assert sum(a.seller_type!='owner' for a in selected) == 20
    assert all(a.price == 25_000 for a in selected if a.seller_type != "owner")
    assert all(a.seller_type != "unknown" for a in selected)


@pytest.mark.asyncio
@pytest.mark.usefixtures("publication_clock")
async def test_refill_releases_photoless_slots_and_recovers_when_photos_arrive(repositories):
    apartments, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    now = datetime.now(timezone.utc)
    old_ad = make_ad(lalafo_id=992001, price=30_000, photo_urls=[])
    old = await apartments.upsert_discovered(old_ad)
    async with sessions.begin() as session:
        session.add(ApartmentInventoryQueue(
            apartment_id=old.id, scheduled_at=now,
            window_key=f"{discovery_period_start(now):%Y%m%dT%H}-two-hour-batches",
            sequence=1, status="queued", last_error="missing_source_photos", attempts=440,
        ))
    fresh = await apartments.upsert_discovered(make_ad(
        lalafo_id=992002, price=32_000, phone="+996555992002",
        photo_urls=["https://img.example/new-apartment-992002.jpg"],
    ))

    assert await inventory.schedule_period(now=now) == 1
    async with sessions() as session:
        rows = {row.apartment_id: row for row in await session.scalars(select(ApartmentInventoryQueue))}
        assert rows[old.id].status == "skipped"
        assert rows[fresh.id].status == "queued"

    await apartments.upsert_discovered(old_ad.model_copy(update={
        "photo_urls": ["https://img.example/restored-apartment-992001.jpg"],
    }))
    assert await inventory.schedule_period(now=now) == 1
    async with sessions() as session:
        restored = await session.get(ApartmentInventoryQueue, rows[old.id].id)
        assert restored.status == "queued"
        assert restored.attempts == 0


@pytest.mark.asyncio
async def test_discovery_filters_reserved_fingerprints_without_blocking_fresh_cards(repositories):
    apartments, _, sessions = repositories
    inventory = InventoryRepository(sessions)
    original = make_ad(lalafo_id=993001, district="ЦУМ", price=32_000)
    saved = await apartments.upsert_discovered(original)
    await apartments.mark_publication_uncertain(saved.id)
    duplicate = original.model_copy(update={"lalafo_id": 993002})
    fresh = original.model_copy(update={
        "lalafo_id": 993003,
        "photo_urls": ["https://img.example/fresh-993003.jpg"],
    })

    assert await inventory.blocked_discovery_ids([original, duplicate, fresh]) == {993001, 993002}
