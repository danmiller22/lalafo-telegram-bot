import pytest
from app.config import Settings, OWNER_ROOM_ROUTES
from tests.helpers import make_ad
from scripts import refill_owners


@pytest.mark.asyncio
async def test_new_only_across_pages_and_runs(repositories, monkeypatch):
    apartments, _, sessions = repositories

    class Source:
        async def search(self, url, page):
            return {"_meta": {"currentPage": page, "pageCount": 2},
                    "items": [{"id": i, "status_id": 2} for i in ([1, 2] if page == 1 else [3, 4])]}

        async def detail(self, i):
            return make_ad(lalafo_id=i, owner_listing=i != 2, price=46000 if i == 3 else 32000,
                           rooms="3" if i == 1 else "1")

    monkeypatch.setattr(refill_owners, "parsed_public_ad", lambda ad: ad)
    for new in (1, 0):
        stats = {"pages": 0, "new_owner_listings": 0}
        await refill_owners.collect(Source(), sessions, Settings(), stats)
        assert stats["pages"] == 2 * len(OWNER_ROOM_ROUTES)
        assert stats["new_owner_listings"] == stats["new_queued"] == new
        assert stats["owners_queued"] == 1
    assert (await apartments.get_by_lalafo(4)).seller_type == "owner"


@pytest.mark.asyncio
async def test_single_use_owner_batch(repositories):
    import json
    from hashlib import sha256
    from app.owner_batch import authorize, consume, store
    apartments, _, sessions = repositories
    body = json.dumps({"source_ids": 2, "pages": 2, "ads": [
        make_ad(rooms="2", price=50000).model_dump(mode="json"),
        make_ad(lalafo_id=999, owner_listing=False).model_dump(mode="json")
    ]}).encode()
    assert not await consume(sessions, body)
    await authorize(sessions, sha256(body).hexdigest())
    assert not await consume(sessions, body+b" ")
    assert await consume(sessions, body)
    assert not await consume(sessions, body)
    result = await store(apartments, body)
    assert result["new_owner_listings"] == result["new_queued"] == result["eligible"] == 1
    assert result["eligible_two_room"] == result["new_two_room"] == result["new_two_room_queued"] == 1
    assert (await store(apartments, body))["new_owner_listings"] == 0


@pytest.mark.asyncio
async def test_cloud_pass_can_cover_unavailable_hosted_lalafo_but_not_telegram(repositories):
    from datetime import datetime, timezone, timedelta
    from app.inventory import owner_sources_ready
    from app.rental_feed import finish_cycle
    _, _, sessions = repositories
    now = datetime.now(timezone.utc)
    await finish_cycle(sessions, "primary_feed", {}, error="ConnectTimeout")
    await finish_cycle(sessions, "cloud_owner_feed", {"complete": True})
    async with sessions() as session:
        assert not await owner_sources_ready(session, now)
    await finish_cycle(sessions, "telegram_feed", {"owner_sweep_complete": True})
    async with sessions() as session:
        assert await owner_sources_ready(session, now)
        assert not await owner_sources_ready(session, now + timedelta(hours=6))


@pytest.mark.asyncio
async def test_cloud_extra_search_checks_details_and_excludes_realtors(monkeypatch):
    import json
    from scripts import cloud_owner_refill as cloud
    calls = []

    class Source:
        async def search(self, route, page):
            calls.append((route, page))
            items = []
            if route == cloud.EXTRA_ROOM_ROUTES[-1] and page == 2:
                items = [{"id": i, "status_id": 2, "price": 32000} for i in (171, 172)]
            return {"items": items, "_meta": {"currentPage": page, "pageCount": 2}}

        async def detail(self, i):
            return make_ad(lalafo_id=i, seller_type="owner" if i == 171 else "realtor",
                           owner_listing=i == 171, price=32000)

    monkeypatch.setattr(cloud, "parsed_public_ad", lambda ad: ad)
    result = json.loads(await cloud.gather(Source()))
    assert calls == [(r, p) for r in OWNER_ROOM_ROUTES + cloud.EXTRA_ROOM_ROUTES for p in (1, 2)]
    assert [a["lalafo_id"] for a in result["ads"]] == [171]


@pytest.mark.asyncio
async def test_extra_search_timeout_preserves_full_owner_pass():
    import httpx
    import json
    from scripts import cloud_owner_refill as cloud

    class Source:
        async def search(self, route, page):
            if route in cloud.EXTRA_ROOM_ROUTES:
                raise httpx.ReadTimeout("test")
            return {"items": [], "_meta": {"currentPage": page, "pageCount": 1}}

    assert json.loads(await cloud.gather(Source()))["pages"] == len(OWNER_ROOM_ROUTES)


def test_cloud_sweep_includes_low_budget_and_distinct_owner_districts():
    from scripts.cloud_owner_refill import EXTRA_ROOM_ROUTES
    from app.lalafo.client import LalafoClient

    routes = [dict(LalafoClient._search_params(url, 1)) for url in EXTRA_ROOM_ROUTES]
    assert {p["parameters[69][0]"] for p in routes if p["price[to]"] == "29999"
            and "parameters[2149][0]" not in p} == {"15496", "2773", "2774"}
    districts = {p["parameters[357][0]"] for p in routes if p.get("parameters[2149][0]") == "19057"}
    assert len(districts) >= 14
