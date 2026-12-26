"""Exercise production row locks on an isolated PostgreSQL schema."""
import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import init_db, normalize_database_url
from app.matching.repository import MatchingRepository
from app.models import Apartment, PaymentHistory
from app.payments.repository import ApartmentRepository, PaymentRepository
from app.payment_plans import WEEK_PLAN
from tests.helpers import make_ad


pytestmark = [pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("POSTGRES_TEST_URL"), reason="POSTGRES_TEST_URL is not configured")]


@pytest_asyncio.fixture
async def postgres_repositories():
    url = normalize_database_url(os.environ["POSTGRES_TEST_URL"])
    schema = "audit_" + uuid4().hex
    control = create_async_engine(url)
    engine = None
    try:
        async with control.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        await init_db(engine)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        yield ApartmentRepository(sessions), PaymentRepository(sessions), sessions
    finally:
        if engine is not None:
            await engine.dispose()
        async with control.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await control.dispose()


async def test_postgres_collectors_concurrently_insert_same_source(postgres_repositories):
    apartments, _, sessions = postgres_repositories
    rows = await asyncio.gather(*(apartments.upsert_discovered(make_ad(), discovery_priority=(i == 0)) for i in range(12)))
    assert len({row.id for row in rows}) == 1
    async with sessions() as session:
        assert await session.scalar(select(func.count(Apartment.id))) == 1
    assert (await apartments.get(rows[0].id)).discovery_priority


async def test_postgres_checkout_reservation_is_stable_under_concurrent_clicks(postgres_repositories):
    apartments, payments, _ = postgres_repositories
    apartment = await apartments.upsert_discovered(make_ad())
    requests = await asyncio.gather(*(payments.submit(user_id=1, apartment_id=apartment.id,
        username=None, first_name=None, plan=WEEK_PLAN) for _ in range(10)))
    assert len({r.request.id for r in requests}) == 1
    reserved = await asyncio.gather(*(payments.prepare_provider_payment(requests[0].request.id,
        f"provider-{i}", configuration_id="merchant") for i in range(10)))
    assert len({r.provider_payment_id for r in reserved}) == 1


async def test_postgres_manual_approval_and_notification_are_claimed_once(postgres_repositories):
    apartments, payments, sessions = postgres_repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=1, apartment_id=apartment.id,
        username=None, first_name=None, plan=WEEK_PLAN)).request
    await payments.mark_payment_claimed(user_id=1, apartment_id=apartment.id)
    claims = await asyncio.gather(*(payments.claim_admin_notification(request.id, token=f"worker-{i}") for i in range(10)))
    assert claims.count(True) == 1
    results = await asyncio.gather(*(payments.decide(request.id, approve=True, admin_id=999) for _ in range(10)))
    assert results.count("approved") == 1
    assert results.count("already_approved") == 9
    async with sessions() as session:
        assert await session.scalar(select(func.count(PaymentHistory.id))) == 1


async def test_postgres_matching_delivery_is_claimed_once(postgres_repositories):
    apartments, _, sessions = postgres_repositories
    from tests.helpers import grant_personal_for_test
    await grant_personal_for_test(sessions, 1)
    matching = MatchingRepository(sessions)
    await matching.save_profile(user_id=1, rooms=["1"], districts=[], all_districts=True,
        max_budget=40_000, source="test")
    apartment = await apartments.upsert_discovered(make_ad())
    await apartments.mark_published(apartment.id, chat_id=-100, message_id=1)
    assert await matching.seed_notifications() == 1
    claims = await asyncio.gather(*(matching.claim_delivery() for _ in range(10)))
    assert len([r for r in claims if r is not None]) == 1

async def test_postgres_forced_collectors_share_one_live_lease(postgres_repositories):
    from datetime import datetime,timezone
    from app.inventory import InventoryRepository
    _,_,sessions=postgres_repositories
    inventory=InventoryRepository(sessions)
    now=datetime.now(timezone.utc)
    claimed=await asyncio.gather(*(inventory.claim_discovery(now=now,force=True,lease_minutes=15) for _ in range(10)))
    assert sum(key is not None for key in claimed)==1


async def test_postgres_personal_reservations_deduplicate_concurrent_seeders(postgres_repositories):
    from app.payment_plans import PERSONAL_PLAN
    from app.models import PersonalMatchReservation
    apartments, payments, sessions = postgres_repositories
    matching = MatchingRepository(sessions)
    await matching.save_profile(user_id=1, rooms=["1"], districts=[], all_districts=True,
                                max_budget=40000, source="personal")
    apartment = await apartments.upsert_discovered(make_ad(lalafo_id=80000))
    request = (await payments.submit(user_id=1, apartment_id=apartment.id,
        username=None, first_name=None, plan=PERSONAL_PLAN)).request
    await payments.mark_payment_claimed(user_id=1, apartment_id=apartment.id)
    await payments.decide(request.id, approve=True, admin_id=999)
    for i in range(25):
        row = await apartments.upsert_discovered(make_ad(lalafo_id=80001 + i))
        await apartments.mark_published(row.id, chat_id=-100, message_id=i + 1)
    counts = await asyncio.gather(*(matching.seed_notifications() for _ in range(4)))
    assert sum(counts) == 25
    async with sessions() as session:
        assert await session.scalar(select(func.count(PersonalMatchReservation.id))) == 25


async def test_postgres_first_touch_and_paid_delivery_are_reserved_once(postgres_repositories):
    from app.analytics import record_event
    from app.access_delivery import claim
    from app.models import CustomerAcquisition, RevenueEvent
    _,_,sessions=postgres_repositories
    await asyncio.gather(*(record_event(sessions,42,'card_opened',source='lalafo',dedupe_key='open:one') for _ in range(10)))
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CustomerAcquisition))==1
        assert await session.scalar(select(func.count()).select_from(RevenueEvent))==1
    claims=await asyncio.gather(*(claim(sessions,123) for _ in range(10)))
    assert claims.count(True)==1


async def test_postgres_future_rescue_is_one_shared_reservation(postgres_repositories):
    from datetime import datetime,timedelta,timezone
    from app.inventory import InventoryRepository,publication_day_start,as_utc
    from tests.test_future_queue_recovery import future_row
    apartments,_,sessions=postgres_repositories
    now=as_utc(publication_day_start(datetime.now(timezone.utc)))+timedelta(hours=19)
    await future_row(apartments,sessions,now,lalafo_id=671001)
    await future_row(apartments,sessions,now,lalafo_id=671002,phone='+996555671002',photo_urls=['https://img/671002'])
    inv=InventoryRepository(sessions)
    rows=await asyncio.gather(inv.claim_due(now=now),inv.claim_due(now=now))
    assert sum(row is not None for row in rows)==1


async def test_hourly_profile_lock_released_by_rollback(postgres_repositories):
    from scripts.lalafo_hourly_18225388 import acquire_profile_lock
    _, _, sessions = postgres_repositories
    async with sessions() as first, sessions() as other:
        assert await acquire_profile_lock(first)
        assert not await acquire_profile_lock(other)
        await first.rollback()
        assert await acquire_profile_lock(other)
