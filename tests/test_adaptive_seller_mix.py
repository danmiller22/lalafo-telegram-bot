from datetime import datetime, timedelta, timezone
import random

import pytest

from app.inventory import BISHKEK, InventoryRepository, plan_period, publication_day_start
from app.models import ApartmentInventoryQueue
from app.seller_mix import realtor_allowance
from tests.helpers import make_ad
from tests.test_inventory import _apartments


@pytest.mark.parametrize('ordinary,expected', [(120,6),(54,6),(53,12),(51,12),(50,12),(49,12),(48,12),(47,11),(10,2),(0,0)])
def test_daily_agent_allowance_never_exceeds_twenty_percent(ordinary, expected):
    assert realtor_allowance(ordinary,60) == expected


@pytest.mark.parametrize('ordinary', [120,68,67,51,50,49,48,47,10,0])
def test_two_periods_publish_sixty_five_with_owner_first_backfill(ordinary):
    stock = _apartments(ordinary,central=True,start_id=1) + _apartments(100,central=True,start_id=200,owner=False)
    start = datetime(2026,11,13,5,tzinfo=BISHKEK)
    first = plan_period(stock,period_start=start,rng=random.Random(1))
    used = {p.apartment.id for p in first}
    second = plan_period([a for a in stock if a.id not in used],period_start=start+timedelta(minutes=630),prior_total=len(first), prior_non_owners=sum(p.apartment.seller_type != "owner" for p in first), rng=random.Random(2))
    rows = first+second
    assert len(rows) == 65 and len({p.apartment.id for p in rows}) == 65
    assert sum(p.apartment.seller_type=='realtor' for p in rows) == max(0,65-ordinary)
    assert sum(p.apartment.seller_type=='owner' for p in rows) == min(65,ordinary)


@pytest.mark.asyncio
@pytest.mark.parametrize('remaining_normal,allowed',[(11,True),(8,True)])
async def test_dispatch_allows_tenth_agent_when_owners_are_short(repositories,remaining_normal,allowed):
    apartments,_,sessions = repositories
    now = publication_day_start(datetime.now(timezone.utc)).astimezone(timezone.utc)+timedelta(hours=19)
    for i in range(49):
        agent=i>=40
        a=await apartments.upsert_discovered(make_ad(lalafo_id=9100000+i,
            seller_type='realtor' if agent else 'owner',owner_listing=not agent))
        await apartments.mark_published(a.id,chat_id=-1001,message_id=9100000+i,
            acknowledged_at=now-timedelta(minutes=40+i))
    for i in range(remaining_normal):
        await apartments.upsert_discovered(make_ad(lalafo_id=9200000+i))
    agent=await apartments.upsert_discovered(make_ad(lalafo_id=9300000,seller_type='realtor',owner_listing=False))
    async with sessions.begin() as session:
        from app.models import RentalFeedState
        for key in ("telegram_feed", "primary_feed"):
            session.add(RentalFeedState(key=key, value={"state":"waiting", "owner_sweep_complete":True, "last_success_at":now.isoformat()}))
        session.add(ApartmentInventoryQueue(apartment_id=agent.id,window_key='test-adaptive',sequence=1,scheduled_at=now-timedelta(minutes=1)))
    claimed=await InventoryRepository(sessions).claim_due(now=now)
    assert (claimed is not None)==allowed
