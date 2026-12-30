"""Persistent Koyeb source replenishment, independent of external runners."""
import asyncio
from collections import deque
from datetime import datetime,timedelta,timezone
import logging
import httpx

from sqlalchemy import select,text,func
from app.config import EXTRA_ROOM_ROUTES, INVENTORY_SEARCH_URLS, INVENTORY_OWNER_DISTRICTS, OWNER_ROOM_ROUTES, OWNER_AREA_ROUTES
from app.listing_policy import TWO_ROOM_MAX_PRICE, RENT_MAX_PRICE, matches_owner_route
from app.models import Apartment,ApartmentInventoryQueue,RentalFeedState
from app.inventory import (InventoryRepository, MIN_HEALTHY_PERIOD_QUEUE, as_utc,
                           discovery_period_start, publication_window_open)
from app.lalafo.public_feed import PublicFeed,parsed_public_ad
from app.payments.repository import ApartmentRepository
from app.rental_market import daily_medians
from app.state import ListingIndex
from scripts.publish_inventory import _valid

logger=logging.getLogger(__name__)


# Refresh the cheapest offers from named central districts before deeper scans.
# Mixed routes allow realtor backfill under the scheduler's existing ranking.
CENTRAL_FRESH_ROUTES = tuple(
    f"https://lalafo.kg/bishkek/kvartiry/arenda-kvartir/dolgosrochnaya-arenda-kvartir/"
    f"{room}/{district}?price[from]=25000&price[to]={ceiling}"
    for district in (
        'filarmoniya', 'bishkek-park-trc', 'mossovet', 'tsum',
        'dordoi-plaza-shopping-center', 'zolotoj-kvadrat', 'manasabokonbaeva',
        'bulvar-erkindik', 'square-ala-too', 'vostok-5',
        'goin', 'victory-square', 'panfilov-park-spartak-stadium',
        '1000-melochey', 'bokonbaevaumetalieva',
    )
    for room, ceiling in (("studio/1-bedroom", RENT_MAX_PRICE), ("2-bedrooms", TWO_ROOM_MAX_PRICE))
)



def rotating_slice(routes, cycle, size):
    return tuple(routes[(cycle * size + i) % len(routes)] for i in range(min(size, len(routes))))


def refill_search_plan(queued, page_start, source_cycle=0):
    # A full reserve still needs fresh central listings to replace outgoing stock.
    yield from ((route, 1) for route in CENTRAL_FRESH_ROUTES)
    owner_end = 14 + len(INVENTORY_OWNER_DISTRICTS)
    owner_district_routes = INVENTORY_SEARCH_URLS[14:owner_end]
    mixed_district_routes = tuple(url for url in INVENTORY_SEARCH_URLS[owner_end:-5] if "/owner?" not in url and url not in EXTRA_ROOM_ROUTES)
    # Keep discovering outside the central pass even when the queue is full.
    # Rotate routes so every configured district eventually gets a fresh read.
    yield from ((route, 1) for route in rotating_slice(OWNER_ROOM_ROUTES, source_cycle, 2))
    yield from ((route, 1) for route in rotating_slice(OWNER_AREA_ROUTES, source_cycle, 3))
    yield from ((route, 1) for route in rotating_slice(owner_district_routes, source_cycle, 3))
    yield INVENTORY_SEARCH_URLS[5], 1
    if mixed_district_routes:
        yield mixed_district_routes[source_cycle % len(mixed_district_routes)], 1
    yield from ((route, 1) for route in rotating_slice(EXTRA_ROOM_ROUTES, source_cycle, 2))
    if queued < 20:
        yield from ((route, 2) for route in CENTRAL_FRESH_ROUTES)
        # Rotate one further page while stock is thin. Page one stays fresh.
        depth = 3 + (page_start - 1) % 4
        yield from ((route, depth) for route in CENTRAL_FRESH_ROUTES)
    if queued < 40:
        fresh_routes = INVENTORY_SEARCH_URLS[:10]
        room_routes = INVENTORY_SEARCH_URLS[10:14]
        agency_routes = INVENTORY_SEARCH_URLS[-5:]
        # Read a different room, owner district, and (if stock is thin)
        # agency route near the start of every cycle. Long detail reads must
        # not keep the collector on the same first routes forever.
        if room_routes:
            yield room_routes[source_cycle % len(room_routes)], 1
        if queued < 20 and agency_routes:
            yield agency_routes[source_cycle % len(agency_routes)], 1
        yield from ((route, 1) for route in fresh_routes)
        if queued < 20:
            depth = 2 + (page_start - 1) % 6
            yield from ((route, depth) for route in fresh_routes)
        yield from ((route, page_start) for route in INVENTORY_SEARCH_URLS[10:])



LALAFO_COLLECTORS = {"primary_feed", "central_feed", "profile_originals"}


def collection_retry(previous, result, error, now):
    if not error or error == "CentralDispatchFailed":
        return {"collection_failures": 0, "collection_retry_at": None}
    # A partial sweep with useful stock should resume at the normal cadence.
    streak = 1 if result.get("stored") else min(4, previous.get("collection_failures", 0) + 1)
    minutes = (10, 20, 40, 60)[streak - 1]
    if error.endswith((":HTTP403", ":HTTP429")):
        minutes = 60
    return {"collection_failures": streak,
            "collection_retry_at": (now + timedelta(minutes=minutes)).isoformat()}


async def claim_cycle(sessions,key,*,interval=timedelta(minutes=10),lease=timedelta(minutes=8),version=None):
    now=datetime.now(timezone.utc)
    async with sessions.begin() as session:
        if session.bind.dialect.name=='postgresql':
            await session.execute(text('SELECT pg_advisory_xact_lock(731290515)'))
        row=await session.get(RentalFeedState,key,with_for_update=True)
        value=row.value if row else {}
        if value.get('lease_until') and datetime.fromisoformat(value['lease_until'])>now:return False
        retry_at = value.get("collection_retry_at")
        if (key in LALAFO_COLLECTORS and interval > timedelta(0)
                and retry_at and datetime.fromisoformat(retry_at) > now):
            return False
        same_version=version is None or value.get('version')==version
        if same_version and value.get('last_success_at') and datetime.fromisoformat(value['last_success_at'])+interval>now:return False
        if not same_version:value={k:v for k,v in value.items() if k!='last_success_at'}
        value={**value,'last_started_at':now.isoformat(),'lease_until':(now+lease).isoformat(),'state':'running','version':version}
        if row:row.value=value
        else:session.add(RentalFeedState(key=key,value=value))
    return True


async def finish_cycle(sessions,key,result,*,error=None):
    now=datetime.now(timezone.utc)
    async with sessions.begin() as session:
        row=await session.get(RentalFeedState,key,with_for_update=True)
        value={**(row.value if row else {}),**result,'state':'error' if error else 'waiting',
               'last_error':error,'last_completed_at':now.isoformat(),'lease_until':None}
        if key in LALAFO_COLLECTORS:
            value.update(collection_retry(row.value if row else {}, result, error, now))
        if not error:value['last_success_at']=now.isoformat()
        if row:row.value=value
        else:session.add(RentalFeedState(key=key,value=value))


async def release_cancelled_scan(sessions, key, started, cursor):
    # A deployment can cancel a read midway. Only release our own lease.
    async with sessions.begin() as session:
        row = await session.get(RentalFeedState, key, with_for_update=True)
        if row and row.value.get("state") == "running" and row.value.get("last_started_at") == started:
            row.value = {**row.value, "state": "interrupted", "lease_until": None,
                         "owner_cursor": cursor, "owner_sweep_complete": False}


async def refill(runtime, *, central_only=False):
    settings=runtime.workflow_data['settings']
    apartments=runtime.workflow_data['apartments']
    sessions=apartments.sessions
    async with sessions() as session:
        before=int(await session.scalar(select(func.count()).select_from(ApartmentInventoryQueue).where(ApartmentInventoryQueue.status=='queued')) or 0)
        owners_before = await queued_owner_count(session)
    key = "central_feed" if central_only else "primary_feed"
    interval = timedelta(hours=2) if central_only else timedelta(
        minutes=2 if owners_before < MIN_HEALTHY_PERIOD_QUEUE else 10)
    lease = timedelta(minutes=45) if central_only else timedelta(minutes=8)
    if not await claim_cycle(sessions, key, interval=interval, lease=lease, version=5 if central_only else 11):
        return
    async with sessions() as session:
        previous = await session.get(RentalFeedState, key)
        started = previous.value['last_started_at']
        page_start = int(previous.value.get('next_page', 1))
        source_cycle = int(previous.value.get('source_cycle', 0))
    # The disjoint citywide queries cover all room types at every price.
    # Resume a failed page rather than treating a timeout as the end of supply.
    cursor = None if central_only else previous.value.get("owner_cursor")
    retry_cursor = None
    sweep_done = False
    stored=owners_stored=pages=details=page_errors=detail_errors=0
    queued = before
    source = None

    def network_stats():
        return {"transport_retries": getattr(source, "transport_retries", 0),
                "recovered_reads": getattr(source, "recovered_reads", 0)}
    try:
        async with sessions.begin() as session:
            await daily_medians(session)
        async with sessions() as session:
            queued=int(await session.scalar(select(func.count()).select_from(ApartmentInventoryQueue).where(ApartmentInventoryQueue.status=='queued')) or 0)
            known=set((await session.scalars(select(Apartment.lalafo_id).where(Apartment.last_seen_at>=datetime.now(timezone.utc)-timedelta(hours=2)))).all())
        if central_only:
            # Keep the 90-page budget and check every front page each cycle.
            depths = (1, 2, 3 + source_cycle % 16)
            owner_routes = tuple(route.replace("?", "/owner?") for route in CENTRAL_FRESH_ROUTES)
            search_plan = tuple((route, 1) for route in rotating_slice(owner_routes, source_cycle, 5))
            search_plan += tuple((route, depth) for depth in depths for route in CENTRAL_FRESH_ROUTES)
        else:
            search_plan = tuple((route, depth) for route, depth in refill_search_plan(queued, page_start, source_cycle)
                                if route not in CENTRAL_FRESH_ROUTES)
        if search_plan:
            search_plan = deque(dict.fromkeys((url, page) for url, page in search_plan
                                              if central_only or url not in OWNER_ROOM_ROUTES))
            if not central_only:
                cursor = cursor or [0, 1]
                search_plan.appendleft((OWNER_ROOM_ROUTES[cursor[0]], cursor[1]))
            seen=set(known)
            accepted=ListingIndex([])
            semaphore=asyncio.Semaphore(3)
            async with PublicFeed(proxy_urls=settings.lalafo_proxy_url, verify_routes=True) as source:
                async def read(raw):
                    nonlocal details, detail_errors
                    if raw.get('status_id')!=2 or raw.get('hide_phone'):return None
                    try:
                        ad=parsed_public_ad(raw)
                        allowed,reason=_valid(ad,settings)
                        if allowed:
                            if ad.photo_urls and ad.seller_type in {'owner', 'realtor'}:
                                return ad
                            raise ValueError('SearchNeedsDetail')
                        if reason not in {'phone','rooms','wrong_category','wrong_city','too_few_photos'}:return None
                        # Search params often contain only the district, not rooms.
                        if reason=='rooms' and ad.rooms:return None
                        raise ValueError('SearchNeedsDetail')
                    except ValueError:
                        async with semaphore:
                            try:full=await source.detail(int(raw['id']))
                            except ValueError:return None
                            except httpx.TransportError:
                                detail_errors += 1
                                return None
                            except httpx.HTTPStatusError as exc:
                                if exc.response.status_code in (404,410):return None
                                if exc.response.status_code >= 500:
                                    detail_errors += 1
                                    return None
                                raise
                            details+=1
                        try:ad=parsed_public_ad(full)
                        except ValueError:return None
                        return ad if ad.photo_urls and _valid(ad,settings)[0] and ad.seller_type in {'owner','realtor'} else None
                async with asyncio.timeout(360):
                    # Alternate page depths durably; repeated IDs are cached in DB.
                    last_page_error = None
                    consecutive_errors = 0
                    supplemental_pages = 0
                    while search_plan:
                        route, page = search_plan.popleft()
                        sweeping = not central_only and route in OWNER_ROOM_ROUTES
                        if not sweeping and not central_only:
                            supplemental_pages += 1
                            if supplemental_pages > 12:
                                break
                        errors_before = detail_errors
                        try:
                            raw_page = await source.search(route, page)
                        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                                raise
                            page_errors += 1
                            consecutive_errors += 1
                            if sweeping or consecutive_errors >= 2:
                                raise
                            last_page_error = exc
                            continue
                        consecutive_errors = 0
                        if not isinstance(raw_page.get('items'),list):raise ValueError('InvalidSearchFeed')
                        pages+=1
                        raw_items=[]
                        for raw in raw_page['items']:
                            source_id=int(raw.get('id') or 0)
                            if source_id<=0 or source_id in seen:continue
                            seen.add(source_id)
                            price=int(raw.get('price') or 0)
                            if not 25000<=price<=TWO_ROOM_MAX_PRICE:continue
                            raw_items.append(raw)
                        stored_before_page = stored
                        for ad in await asyncio.gather(*(read(raw) for raw in raw_items)):
                            if ad is None or not matches_owner_route(route, ad) or accepted.contains(ad):continue
                            accepted.add(ad)
                            apartment = await apartments.upsert_discovered(ad)
                            await apartments.set_availability(apartment.id, status="active",
                                checked_at=datetime.now(timezone.utc), reason="public_feed_status_2")
                            stored+=1
                            owners_stored += int(ad.seller_type == "owner" and ad.owner_listing)
                        if stored > stored_before_page and (not sweeping or pages % 4 == 0):
                            await InventoryRepository(sessions).schedule_period()
                        if sweeping:
                            if detail_errors > errors_before:
                                # Finish other searches even if one detail times out.
                                # Retry from the earliest incomplete page next cycle.
                                retry_cursor = retry_cursor or cursor
                            meta = raw_page.get("_meta", {})
                            if int(meta.get("currentPage", page)) != page:
                                raise ValueError("UnexpectedOwnerPage")
                            index = cursor[0]
                            if page < int(meta.get("pageCount", 1)):
                                cursor = [index, page + 1]
                            elif index + 1 < len(OWNER_ROOM_ROUTES):
                                cursor = [index + 1, 1]
                            else:
                                sweep_done = retry_cursor is None
                                cursor = None
                            if cursor:
                                search_plan.appendleft((OWNER_ROOM_ROUTES[cursor[0]], cursor[1]))
                                continue
                        if not sweeping and stored>=60:break
                    if pages == 0 and last_page_error is not None:
                        raise last_page_error
        inventory=InventoryRepository(sessions)
        await inventory.schedule_period()
        now=datetime.now(timezone.utc)
        boundary=as_utc(discovery_period_start(now))+timedelta(minutes=630)
        if not publication_window_open(boundary):boundary+=timedelta(hours=3)
        async with sessions() as session:
            reserve = await queued_owner_count(session)
        if boundary <= now + timedelta(hours=6) or reserve < MIN_HEALTHY_PERIOD_QUEUE:
            await inventory.schedule_period(now=boundary)
        dispatch_result = None
        dispatch_stats = {"published": 0} if central_only else {}
        if central_only:
            from scripts.publish_inventory import run
            async with asyncio.timeout(1800):
                dispatch_result = await run(sessions=sessions, lane="central", batch_limit=100, stats=dispatch_stats)
        await finish_cycle(sessions, key, {
            'owner_cursor': retry_cursor or cursor, 'owner_sweep_complete': sweep_done,
            'stored': stored, 'owners_stored': owners_stored, 'search_pages': pages, 'detail_requests': details, 'page_errors': page_errors, 'detail_errors': detail_errors,
            'dispatch_exit_code': dispatch_result, **dispatch_stats, **network_stats(),
            'next_page': page_start if queued >= 40 and not central_only else (1 if page_start >= 30 else page_start + 1),
            'source_cycle': source_cycle + 1,
        }, error="CentralDispatchFailed" if dispatch_result else "OwnerDetailIncomplete" if retry_cursor else None)
    except asyncio.CancelledError:
        await release_cancelled_scan(sessions, key, started, retry_cursor or cursor)
        raise
    except Exception as exc:
        await finish_cycle(sessions,key,{**network_stats(),'owner_cursor':retry_cursor or cursor,'owner_sweep_complete':sweep_done,'stored':stored,'owners_stored':owners_stored,'search_pages':pages,'detail_requests':details,'page_errors':page_errors,'detail_errors':detail_errors,'next_page':page_start if queued >= 40 else (1 if page_start >= 30 else page_start+1),'source_cycle': source_cycle + 1},error=(type(exc).__name__ + (':HTTP'+str(exc.response.status_code) if isinstance(exc, httpx.HTTPStatusError) else '')))
        logger.error('Hosted Lalafo refill failed: %s',type(exc).__name__)


async def run_rental_feed(runtime):
    while True:
        try:await refill(runtime)
        except asyncio.CancelledError:raise
        except Exception as exc:logger.error('Hosted refill recovered: %s',type(exc).__name__)
        await asyncio.sleep(60)


async def run_central_feed(runtime):
    while True:
        try:
            if publication_window_open(datetime.now(timezone.utc)):
                await refill(runtime, central_only=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Central rental pass failed: %s", type(exc).__name__)
        await asyncio.sleep(60)


def queued_owners():
    return (select(Apartment.id, Apartment.phone).join(ApartmentInventoryQueue)
            .where(ApartmentInventoryQueue.status == "queued",
                   Apartment.seller_type == "owner", Apartment.owner_listing.is_(True),
                   Apartment.active.is_(True), Apartment.phone != ""))


async def queued_owner_count(session):
    """Realtor fallback must not hide a low owner reserve."""
    return int(await session.scalar(select(func.count()).select_from(queued_owners().subquery())) or 0)


async def owner_supply_snapshot(sessions):
    """Count contact-backed reservations and recorded sends, not scraped hits."""
    from app.promotions import publication_window
    now = datetime.now(timezone.utc)
    events = publication_window(now - timedelta(hours=24), now)
    async with sessions() as session:
        owners = queued_owners().subquery()
        queued, contacts = (await session.execute(
            select(func.count(), func.count(func.distinct(owners.c.phone))).select_from(owners)
        )).one()
        sent = dict((await session.execute(
            select(events.c.seller_type, func.count()).group_by(events.c.seller_type)
        )).all())
    return {"owners_queued": queued, "owner_contacts_queued": contacts,
            "owner_posts_24h": sent.get("owner", 0), "realtor_posts_24h": sent.get("realtor", 0),
            "all_posts_24h": sum(sent.values()), "measured_at": now.isoformat()}


async def run_telegram_feed(runtime):
    from scripts.collect_telegram_inventory import collect

    settings = runtime.workflow_data["settings"]
    apartments = runtime.workflow_data["apartments"]
    sessions = apartments.sessions
    while True:
        try:
            if await claim_cycle(sessions, "telegram_feed", interval=timedelta(minutes=10), version=3):
                try:
                    report = {}
                    async with asyncio.timeout(180):
                        result = await collect(settings, apartments, InventoryRepository(sessions), report=report)
                    result.update(report)
                    result["channel_supply"] = await owner_supply_snapshot(sessions)
                    await finish_cycle(sessions, "telegram_feed", result)
                except Exception as exc:
                    await finish_cycle(sessions, "telegram_feed", {}, error=type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Hosted Telegram refill recovered: %s", type(exc).__name__)
        await asyncio.sleep(60)


async def run_public_feed(runtime, *, key):
    """Keep public site delays independent from the Lalafo and Telegram workers."""
    from app.public_sources import sources
    from scripts.collect_telegram_inventory import store_offers

    repo = runtime.workflow_data["apartments"]
    discover = sources()[key].discover
    while True:
        try:
            if await claim_cycle(repo.sessions, key, interval=timedelta(minutes=30),
                                 version=2 if key in {"diesel_feed", "house_feed"} else None):
                report = {}
                try:
                    async with asyncio.timeout(150):
                        ads = await discover(report)
                        result = await store_offers(ads, runtime.workflow_data["settings"], repo,
                                                    InventoryRepository(repo.sessions), report=report)
                        report.update(result)
                    await finish_cycle(repo.sessions, key, report, error=(
                        "SourceUnavailable" if not report.get("sections_checked", report.get("pages_checked")) else None))
                except Exception as exc:
                    await finish_cycle(repo.sessions, key, report, error=type(exc).__name__)
        except Exception as exc:
            logger.warning("%s failed: %s", key, type(exc).__name__)
        await asyncio.sleep(600)
