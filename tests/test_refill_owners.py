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


@pytest.fixture
def fast_cloud(monkeypatch):
    from scripts import cloud_owner_refill as cloud
    monkeypatch.setattr(cloud, "READ_INTERVAL", 0)
    return cloud


@pytest.mark.asyncio
async def test_cloud_extra_search_checks_details_and_excludes_realtors(monkeypatch, fast_cloud):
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
async def test_extra_search_timeout_preserves_full_owner_pass(fast_cloud):
    import httpx
    import json
    from scripts import cloud_owner_refill as cloud

    failed_routes = []

    class Source:
        async def search(self, route, page):
            if route in cloud.EXTRA_ROOM_ROUTES:
                failed_routes.append(route)
                raise httpx.ReadTimeout("test")
            return {"items": [], "_meta": {"currentPage": page, "pageCount": 1}}

    assert json.loads(await cloud.gather(Source()))["pages"] == len(OWNER_ROOM_ROUTES)
    assert failed_routes == list(cloud.EXTRA_ROOM_ROUTES[:3])


def test_cloud_sweep_includes_low_budget_and_distinct_owner_districts():
    from scripts.cloud_owner_refill import EXTRA_ROOM_ROUTES
    from app.lalafo.client import LalafoClient

    routes = [dict(LalafoClient._search_params(url, 1)) for url in EXTRA_ROOM_ROUTES]
    assert {p["parameters[69][0]"] for p in routes if p["price[to]"] == "29999"
            and "parameters[2149][0]" not in p} == {"15496", "2773", "2774"}
    districts = {p["parameters[357][0]"] for p in routes if p.get("parameters[2149][0]") == "19057"}
    assert len(districts) >= 14


@pytest.mark.asyncio
@pytest.mark.parametrize("age, reason, changed, expected", [
    (8, "listing_age_limit", False, 1),
    (6, "listing_age_limit", False, 0),
    (8, "source_removed", False, 0),
    (8, "marked_unavailable", False, 0),
    (8, "listing_age_limit", True, 0),
])
async def test_cloud_revalidation_respects_history_and_contact(repositories, age, reason, changed, expected):
    import json
    from datetime import datetime, timezone, timedelta
    from app.owner_batch import store
    from app.inventory import as_utc
    apartments, _, _ = repositories
    ad = make_ad(rooms="2", price=49000)
    row = await apartments.upsert_discovered(ad)
    sent = datetime.now(timezone.utc) - timedelta(days=age)
    await apartments.mark_published(row.id, chat_id=-100, message_id=8, acknowledged_at=sent)
    await apartments.set_availability(row.id, status="unavailable", checked_at=sent, reason=reason)
    incoming = ad.model_copy(update={"phone": ad.phone[:-1]+"7"}) if changed else ad
    body = json.dumps({"source_ids": 1, "pages": 1, "ads": [incoming.model_dump(mode="json")]}).encode()
    result = await store(apartments, body)
    assert result["new_owner_listings"] == result["new_queued"] == 0
    assert result["known_revalidated"] == result["known_queued"] == expected
    saved = await apartments.get(row.id)
    assert saved.phone == ad.phone and as_utc(saved.published_at) == sent
    assert saved.active == bool(expected)
    assert (await store(apartments, body))["known_queued"] == 0


def test_owner_sweep_uses_all_districts_and_central_feed_covers_two_rooms():
    from app.config import OWNER_DISTRICT_ROUTES, TWO_ROOM_DISTRICTS
    from app.rental_feed import CENTRAL_FRESH_ROUTES
    from scripts.cloud_owner_refill import EXTRA_ROOM_ROUTES
    assert set(OWNER_DISTRICT_ROUTES + TWO_ROOM_DISTRICTS) <= set(EXTRA_ROOM_ROUTES)
    assert len(OWNER_DISTRICT_ROUTES) == len(TWO_ROOM_DISTRICTS)
    for route in CENTRAL_FRESH_ROUTES:
        if "/studio/1-bedroom/" in route:
            assert route.replace("/studio/1-bedroom/", "/2-bedrooms/").replace("45000", "50000") in CENTRAL_FRESH_ROUTES


@pytest.mark.asyncio
async def test_owner_reserve_excludes_agent_slots_and_inactive_rows(repositories):
    from datetime import datetime, timezone
    from app.models import ApartmentInventoryQueue, Apartment
    from app.rental_feed import queued_owner_count, owner_supply_snapshot
    apartments, _, sessions = repositories
    for i, owner in enumerate((True, False, True)):
        row = await apartments.upsert_discovered(make_ad(lalafo_id=2001+i, owner_listing=owner))
        async with sessions.begin() as session:
            if i == 2:
                (await session.get(Apartment, row.id)).active = False
            session.add(ApartmentInventoryQueue(apartment_id=row.id, scheduled_at=datetime.now(timezone.utc),
                                                window_key="test", sequence=i))
    async with sessions() as session:
        assert await queued_owner_count(session) == 1
    assert (await owner_supply_snapshot(sessions))["owners_queued"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status,continued", [(404, True), (503, True), (403, False), (429, False), (491, False)])
@pytest.mark.parametrize("stage", ["search", "detail"])
async def test_cloud_failure_scope(fast_cloud, monkeypatch, capsys, status, continued, stage):
    import httpx
    import json
    cloud = fast_cloud
    monkeypatch.setattr(cloud, "OWNER_ROOM_ROUTES", ("main",))
    monkeypatch.setattr(cloud, "EXTRA_ROOM_ROUTES", ("bad", "next"))
    monkeypatch.setattr(cloud, "parsed_public_ad", lambda ad: ad)
    calls = []

    def fail():
        request = httpx.Request("GET", "https://example.com/private")
        raise httpx.HTTPStatusError("private", request=request, response=httpx.Response(status))

    class Source:
        async def search(self, route, page):
            calls.append(route)
            if route == "bad" and stage == "search":
                fail()
            ids = {"main": [], "bad": [171, 172, 173, 174], "next": [175]}[route]
            return {"_meta": {"currentPage": page, "pageCount": 1},
                    "items": [{"id": i, "status_id": 2, "price": 32000} for i in ids]}

        async def detail(self, i):
            calls.append(i)
            if i == 171:
                fail()
            return make_ad(lalafo_id=i, seller_type="owner", owner_listing=True, price=32000)

    result = json.loads(await cloud.gather(Source()))
    assert ("next" in calls) == continued
    assert bool(result["ads"]) == continued
    assert calls.count("bad") == 1
    if not continued:
        assert 174 not in calls
    output = capsys.readouterr().out
    assert "private" not in output
    if stage != "detail" or status != 404:
        assert f"{stage} HTTP_{status}" in output


@pytest.mark.asyncio
async def test_cloud_main_denial_never_submits(fast_cloud, monkeypatch):
    import httpx
    class Source:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def search(self, route, page):
            request = httpx.Request("GET", "https://example.com/")
            raise httpx.HTTPStatusError("denied", request=request, response=httpx.Response(491))

    monkeypatch.setattr(fast_cloud, "PublicFeed", Source)
    monkeypatch.setattr(fast_cloud, "submit", lambda body: pytest.fail("unexpected submission"))
    monkeypatch.setattr(fast_cloud.logging, "disable", lambda level: None)
    with pytest.raises(httpx.HTTPStatusError):
        await fast_cloud.main()
