from datetime import datetime, timedelta, timezone

import pytest

from app.inventory import InventoryRepository
from app.listing_quality import central_location_rank
from app.models import ApartmentInventoryQueue
from app.lalafo.exclusions import is_excluded_contact
from scripts.scrape_publish import apartment_to_ad, candidate_quality
from tests.helpers import make_ad


@pytest.mark.parametrize('center', ['Моссовет', 'Золотой квадрат', 'Филармония', 'ЦУМ', 'ГУМ', 'Дордой Плаза', 'Бишкек Парк', 'Эркиндик', 'Ак-Эмир', 'Манаса / Токтогула'])
def test_named_center_outranks_generic_center_and_outer_areas(center):
    assert central_location_rank(center) == 0
    for outer in ['Центр', 'Восток-5', 'Аламедин-1', 'Западный автовокзал', 'Арча-Бешик']:
        assert central_location_rank(center) < central_location_rank(outer)
        assert candidate_quality(make_ad(district=center, price=40000)) > candidate_quality(make_ad(district=outer, price=25000))


@pytest.mark.asyncio
@pytest.mark.usefixtures('publication_clock')
async def test_dispatch_prefers_center_over_cheaper_outer_owner(repositories):
    apartments, _, sessions = repositories
    now = datetime.now(timezone.utc)
    rows = []
    for index, (district, price) in enumerate([('Аламедин-1', 25000), ('Филармония', 30000), ('ЦУМ', 35000)]):
        row = await apartments.upsert_discovered(make_ad(lalafo_id=987001+index, district=district, price=price))
        rows.append(row)
        async with sessions.begin() as session:
            session.add(ApartmentInventoryQueue(apartment_id=row.id, scheduled_at=now-timedelta(minutes=1), window_key='center-value', sequence=index))
    claimed = await InventoryRepository(sessions).claim_due(now=now)
    assert claimed is not None and claimed.apartment_id == rows[1].id


@pytest.mark.asyncio
@pytest.mark.usefixtures('publication_clock')
@pytest.mark.parametrize('phone', ['0703 108 500', '+996 (703) 223-711', '702.133.014', '0 (700) 014‑220', '0500 066 355', '+996708516601', '700014496'])
async def test_title_only_ban_survives_storage_and_cannot_publish(repositories, phone):
    apartments, _, sessions = repositories
    row = await apartments.upsert_discovered(make_ad(source_title='Квартира ' + phone, source_description='С мебелью', district='ЦУМ'))
    assert is_excluded_contact(apartment_to_ad(row))
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(ApartmentInventoryQueue(apartment_id=row.id, scheduled_at=now-timedelta(minutes=1), window_key='banned-title', sequence=1))
    assert await InventoryRepository(sessions).claim_due(now=now) is None


@pytest.mark.asyncio
async def test_planner_selects_center_and_median_value_before_absolute_price(repositories):
    from app.inventory import plan_period, publication_day_start
    from app.rental_market import market_key
    apartments, _, _ = repositories
    stock = []
    for index, (district, price) in enumerate([('Аламедин-1', 25000), ('Филармония', 30000), ('ЦУМ', 35000)]):
        stock.append(await apartments.upsert_discovered(make_ad(lalafo_id=988001+index, district=district, price=price)))
    medians = {market_key('1', 'Филармония'): 25000, market_key('1', 'ЦУМ'): 35000}
    planned = plan_period(stock, period_start=publication_day_start(datetime.now(timezone.utc)), target_count_override=1, medians=medians)
    assert len(planned) == 1
    assert planned[0].apartment.id == stock[2].id
