from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import random
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from app.public_sources import PREFIXES as PUBLIC_SITE_PREFIXES
from app.models import (
    Apartment,
    ApartmentDiscoveryRun,
    ApartmentInventoryQueue,
    LalafoAutoReplyMeta,
    RentalFeedState,
)
from app.lalafo.exclusions import is_excluded_contact, is_excluded_agency, is_permanently_excluded, EXCLUDED_CONTACT_SUFFIXES
from app.state import normalized_district, ListingIndex, ad_fingerprint
from app.listing_quality import central_location_rank, district_priority, price_bucket, mix_prices, rental_value_band, price_mix_rank
from app.listing_policy import rent_filter, PUBLIC_ROOMS, seller_policy_eligible
from app.telegram.formatting import is_supported_source
from app.shared_housing import SHARED_ROOMS, SHARED_MIN_PRICE, SHARED_MAX_PRICE
from app.promotions import publications_in_window, queue_due_promotions, REQUESTED_WINDOW_PREFIX, PUBLIC_REPEAT_PRICES
from app.seller_mix import REALTOR_BASE_PERCENT


BISHKEK = ZoneInfo("Asia/Bishkek")
ALLOWED_ROOMS = frozenset(PUBLIC_ROOMS)
CENTRAL_DAILY_SHARE = 0.8


ROOM_TARGET_PERCENT = {"1": 45, "2": 45, "studio": 10}


def _room_mix_score(room: str, counts: dict[str, int]) -> float:
    """Weighted round robin: pick the earliest midpoint of the next share."""
    return (counts.get(room, 0) + 0.5) / ROOM_TARGET_PERCENT[room]


REALTOR_STOCK_RESERVE_SHARE = 0.0
MIN_PUBLICATIONS_PER_DAY = 60
MAX_PUBLICATIONS_PER_DAY = 65
# The daily target is chosen once per Bishkek date, then split across the two
# discovery periods so retries cannot increase the day's publication volume.
# Realtors may fill missing whole-apartment supply after ordinary authors.
MIN_NON_OWNERS_PER_DAY = 0
MAX_NON_OWNERS_PER_DAY = MAX_PUBLICATIONS_PER_DAY
TARGET_NON_OWNERS_PER_PERIOD = 0
# Ordinary daily slots are fresh-only. Managed promotions have their own
# explicitly requested repeat schedule and do not turn an old card into new.
REPOST_AFTER_HOURS = 7 * 24
MAX_REPOSTS_PER_PERIOD = 0
MAX_FRESH_STOCK_LOAD = 600
HISTORICAL_STOCK_DAYS = 30
# A blocked source must not leave the channel empty for half an hour.  The
# workflow itself is concurrency-limited, so a short retry is safe and lets
# Telegram reserve sources recover the queue on the next cloud tick.
DISCOVERY_RETRY_MINUTES = 3
MIN_HEALTHY_PERIOD_QUEUE = 20
# Scheduling a small stock densely is separate from filling the daily plan.
DISCOVERY_PERIOD_TARGET = (MAX_PUBLICATIONS_PER_DAY + 1) // 2
# Spread publications over the 21-hour daily window.
PUBLICATION_SPACING_MINUTES = 21 * 60 / MAX_PUBLICATIONS_PER_DAY
MIN_PUBLICATION_GAP_MINUTES = 10
INVENTORY_CLAIM_LOCK_ID = 731_290_512
PUBLICATION_POLICY_VERSION = "publication-65-weekly-v36"
# Two equal 10.5-hour periods cover 05:00 through 02:00 the next day.
PUBLICATION_PERIOD_MINUTES = 630


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def publication_day_start(now: datetime) -> datetime:
    local = now.astimezone(BISHKEK)
    start = local.replace(hour=5, minute=0, second=0, microsecond=0)
    if local < start:
        start -= timedelta(days=1)
    return start


def publication_window_open(now: datetime) -> bool:
    local = now.astimezone(BISHKEK)
    return local.hour < 2 or local.hour >= 5


def publication_slots_due(now: datetime) -> int:
    """Count elapsed ordinary slots in the Bishkek publication window."""
    start = publication_day_start(now).astimezone(timezone.utc)
    elapsed = (as_utc(now) - start).total_seconds()
    return min(MAX_PUBLICATIONS_PER_DAY, max(0, int(elapsed // (PUBLICATION_SPACING_MINUTES * 60)) + 1))


def next_publication_slot(now: datetime, published_count: int, last_sent: datetime | None) -> datetime:
    """Spread remaining slots after a manual burst without a long blackout."""
    start = publication_day_start(now).astimezone(timezone.utc)
    if published_count >= MAX_PUBLICATIONS_PER_DAY:
        return start + timedelta(days=1)
    nominal = start + timedelta(minutes=PUBLICATION_SPACING_MINUTES * published_count)
    if last_sent is None:
        return nominal
    last_sent = as_utc(last_sent)
    if nominal <= last_sent + timedelta(minutes=30):
        return nominal
    remaining = MAX_PUBLICATIONS_PER_DAY - published_count
    final_slot = start + timedelta(hours=21, minutes=-MIN_PUBLICATION_GAP_MINUTES)
    gap = min(timedelta(minutes=13), max(timedelta(minutes=MIN_PUBLICATION_GAP_MINUTES),
              (final_slot - last_sent) / remaining))
    return min(nominal, last_sent + gap)



def is_central_batch_location(district: str | None) -> bool:
    return central_location_rank(district) == 0 or "восток5" in normalized_district(district or "")


def discovery_period_start(now: datetime | None = None) -> datetime:
    local = (now or datetime.now(timezone.utc)).astimezone(BISHKEK)
    if 2 <= local.hour < 5:
        # Collect tomorrow's morning stock during the quiet hours.
        return local.replace(hour=5, minute=0, second=0, microsecond=0)
    start = publication_day_start(local)
    second = start + timedelta(minutes=PUBLICATION_PERIOD_MINUTES)
    return start if local < second else second


def discovery_period_key(now: datetime | None = None) -> str:
    return discovery_period_start(now).strftime("%Y-%m-%dT%H:%M+06")


def daily_publication_target(period_start: datetime) -> int:
    """Return the fixed daily publication target for one Bishkek date."""
    del period_start
    return MAX_PUBLICATIONS_PER_DAY


def daily_realtor_target(period_start: datetime) -> int:
    """Fallback capacity; no agent slot is mandatory."""
    del period_start
    return MAX_NON_OWNERS_PER_DAY


def period_publication_targets(period_start: datetime) -> tuple[int, int]:
    daily_total = daily_publication_target(period_start)
    first_count = (daily_total + 1) // 2
    first_central = round(first_count * CENTRAL_DAILY_SHARE)
    daily_central = round(daily_total * CENTRAL_DAILY_SHARE)
    if period_start.astimezone(BISHKEK).hour == 5:
        return first_count, first_central
    return daily_total - first_count, daily_central - first_central


def period_realtor_target(period_start: datetime) -> int:
    """Split the daily realtor target across the two periods."""
    daily_target = MIN_NON_OWNERS_PER_DAY
    first_target = (daily_target + 1) // 2
    if period_start.astimezone(BISHKEK).hour == 5:
        return first_target
    return daily_target - first_target


def randomized_period_times(
    period_start: datetime,
    *,
    count: int,
    rng: random.Random,
) -> list[datetime]:
    """Schedule steadily through one half of the publication window."""
    del rng
    return [
        (period_start + timedelta(minutes=PUBLICATION_SPACING_MINUTES * index)).astimezone(timezone.utc)
        for index in range(max(0, count))
    ]


def is_central(district: str | None) -> bool:
    return central_location_rank(district) == 0


@dataclass(frozen=True)
class PlannedApartment:
    apartment: Apartment
    scheduled_at: datetime
    window_key: str
    sequence: int


def _candidate_key(item: Apartment, *, central: bool) -> tuple[object, ...]:
    del central
    last_seen = as_utc(item.last_seen_at or item.updated_at)
    hot = last_seen >= datetime.now(timezone.utc) - timedelta(hours=24)
    return (
        central_location_rank(item.district),
        rental_value_band(item.price, item.rooms, getattr(item, "source_description", None)),
        -district_priority(item.district),
        not item.discovery_priority,
        not hot,
        item.price,
        -min(5, len(getattr(item, "photo_urls", []) or [])),
        -last_seen.timestamp(),
        item.id,
    )


def _seller_type(item: Apartment) -> str:
    value = getattr(item, "seller_type", "unknown")
    if value == "owner" and bool(getattr(item, "owner_listing", False)):
        return "owner"
    return "realtor" if value == "realtor" else "unknown"


def _allowed_seller_filter():
    phone = func.coalesce(Apartment.phone, "")
    for char in (" ", "+", "-", "(", ")", "."):
        phone = func.replace(phone, char, "")
    blocked = [prefix + number for prefix in ("", "0", "996") for number in EXCLUDED_CONTACT_SUFFIXES]
    return and_(or_(
        Apartment.seller_type == "realtor",
        and_(Apartment.seller_type == "owner", Apartment.owner_listing.is_(True)),
    ), phone.not_in(blocked))


def _queue_blocks_discovery(now: datetime):
    return or_(
        ApartmentInventoryQueue.status.in_(("queued", "publishing", "uncertain")),
        ApartmentInventoryQueue.last_error == "watermarked_photos",
        and_(
            ApartmentInventoryQueue.last_error == "TelegramPublishError",
            ApartmentInventoryQueue.attempts >= 3,
            ApartmentInventoryQueue.scheduled_at > now,
        ),
    )


def _telegram_source_prefixes():
    from app.config import get_settings

    return tuple(sorted({
        f"https://t.me/{url.rstrip('/').rsplit('/', 1)[-1].casefold()}/"
        for url in get_settings().telegram_source_channels if url.rstrip('/')
    }))


def _supported_source_filter():
    telegram_url = func.lower(Apartment.source_url)
    return or_(
        Apartment.source_url.like("https://lalafo.kg/%"),
        Apartment.source_url.like("https://www.lalafo.kg/%"),
        and_(Apartment.lalafo_id < 0, or_(*(Apartment.source_url.startswith(prefix) for prefix in PUBLIC_SITE_PREFIXES))),
        and_(Apartment.lalafo_id < 0, or_(False, *(
            telegram_url.startswith(prefix, autoescape=True)
            for prefix in _telegram_source_prefixes()
        ))),
    )


def _pick_for_window(
    pool: list[Apartment],
    count: int,
    room_counts: dict[str, int],
    district_counts: dict[str, int],
    price_counts: dict[int, int],
    *,
    central: bool,
    seller_remaining: dict[str, int],
    medians: dict | None = None,
) -> list[Apartment]:
    from app.rental_market import value_rank
    picked: list[Apartment] = []
    while len(picked) < count:
        eligible = [item for item in pool if seller_remaining.get(_seller_type(item), 0) > 0
                    and (_seller_type(item) == "realtor" or seller_remaining.get("_ordinary", 1) > 0)]
        if not eligible:
            break
        def selection_key(item: Apartment) -> tuple[object, ...]:
            base = _candidate_key(item, central=central)
            district = normalized_district(item.district) or "unknown"
            bucket = price_bucket(item.price)
            return (
                getattr(item, "publication_status", "discovered") == "published",
                _seller_type(item) == "realtor",
                _room_mix_score(item.rooms, room_counts),
                district_counts.get(district, 0) // 2,
                central_location_rank(item.district),
                value_rank(item.price, item.rooms, item.district, medians or {}),
                rental_value_band(item.price, item.rooms, getattr(item, "source_description", None)),
                item.price,
                district_priority(item.district) == 0,
                not getattr(item, "active", True) or getattr(item, "availability_status", None) == "unavailable",
                price_mix_rank(bucket, price_counts),
                -district_priority(item.district),
                item.price > 35_000,
                price_counts.get(bucket, 0),
                room_counts.get(item.rooms, 0),
                *base,
            )

        eligible.sort(key=selection_key)
        item = eligible[0]
        pool.remove(item)
        picked.append(item)
        seller_remaining[_seller_type(item)] -= 1
        if _seller_type(item) != "realtor" and "_ordinary" in seller_remaining:
            seller_remaining["_ordinary"] -= 1
        room_counts[item.rooms] = room_counts.get(item.rooms, 0) + 1
        district = normalized_district(item.district) or "unknown"
        district_counts[district] = district_counts.get(district, 0) + 1
        bucket = price_bucket(item.price)
        price_counts[bucket] = price_counts.get(bucket, 0) + 1
    return picked


def plan_period(
    apartments: list[Apartment],
    *,
    period_start: datetime,
    non_owner_target: int | None = None,
    non_owner_limit: int = MAX_NON_OWNERS_PER_DAY,
    owner_limit: int | None = None,
    target_count_override: int | None = None,
    central_target_override: int | None = None,
    repeat_apartment_ids: set[int] | None = None,
    prior_room_counts: dict[str, int] | None = None,
    prior_total: int = 0,
    prior_non_owners: int = 0,
    rng: random.Random | None = None,
    medians: dict | None = None,
) -> list[PlannedApartment]:
    """Create one half of the daily target in evenly spaced slots."""
    rng = rng or random.SystemRandom()
    telegram_prefixes = _telegram_source_prefixes()
    apartments = [
        item
        for item in apartments
        if item.rooms in ALLOWED_ROOMS
        and not is_excluded_contact(item)
        and not is_permanently_excluded(getattr(item, "lalafo_id", item.id))
        and not is_excluded_agency(item)
        and (
            (getattr(item, "lalafo_id", item.id) > 0 and item.source_url.startswith(("https://lalafo.kg/", "https://www.lalafo.kg/")))
            or (getattr(item, "lalafo_id", item.id) < 0 and item.source_url.casefold().startswith((*telegram_prefixes, *PUBLIC_SITE_PREFIXES)))
        )
        and is_supported_source(item)
        and seller_policy_eligible(
            seller_type=item.seller_type,
            owner_listing=item.owner_listing,
            price=item.price,
            district=item.district, rooms=item.rooms,
        )
    ]
    repeat_ids = set(repeat_apartment_ids or ()) if MAX_REPOSTS_PER_PERIOD else set()
    central_pool = sorted(
        [
            item
            for item in apartments
            if is_central(item.district)
            and item.id not in repeat_ids
        ],
        key=lambda item: _candidate_key(item, central=True),
    )
    other_pool = sorted(
        [
            item
            for item in apartments
            if not is_central(item.district)
            and item.id not in repeat_ids
        ],
        key=lambda item: _candidate_key(item, central=False),
    )
    repeat_pool = [item for item in apartments if item.id in repeat_ids]
    target_count, central_target = period_publication_targets(period_start)
    if target_count_override is not None:
        target_count = max(0, target_count_override)
    if central_target_override is not None:
        central_target = max(0, min(target_count, central_target_override))
    available = {
        kind: sum(_seller_type(item) == kind for item in apartments)
        for kind in ("owner", "realtor", "unknown")
    }
    if owner_limit is None:
        owner_limit = target_count
    ordinary_budget = min(available["owner"], max(0, owner_limit), target_count)
    # Never let a previously published card take a fresh slot for the same seller type.
    agents = min(available["realtor"], max(0, non_owner_limit), target_count - ordinary_budget)
    for seller, budget in (("owner", ordinary_budget), ("realtor", agents)):
        fresh_count = sum(_seller_type(ad) == seller and getattr(ad, "published_at", None) is None
                          for ad in apartments)
        if fresh_count >= budget:
            for pool in (central_pool, other_pool):
                pool[:] = [ad for ad in pool if _seller_type(ad) != seller or getattr(ad, "published_at", None) is None]
    # Use all available owners first; agents fill only the remaining slots.
    ordinary_budget = min(available["owner"], target_count - agents)
    seller_remaining = {"owner": available["owner"], "unknown": 0,
                        "realtor": agents, "_ordinary": ordinary_budget}
    target_count = ordinary_budget + agents
    central_target = min(central_target, round(target_count * CENTRAL_DAILY_SHARE))
    room_counts = dict(prior_room_counts or {})
    district_counts: dict[str, int] = {}
    price_counts: dict[int, int] = {}
    selected = _pick_for_window(
        central_pool,
        min(central_target, len(central_pool)),
        room_counts,
        district_counts,
        price_counts,
        central=True,
        seller_remaining=seller_remaining, medians=medians,
    )
    # Fill from recognized residential areas before falling back to locations
    # outside the priority list. Keep all remaining areas eligible as reserve.
    preferred_other = [item for item in other_pool if district_priority(item.district) > 0]
    selected.extend(_pick_for_window(
        preferred_other, target_count - len(selected), room_counts, district_counts,
        price_counts, central=False, seller_remaining=seller_remaining, medians=medians,
    ))
    used_ids = {item.id for item in selected}
    reserve_pool = [item for item in central_pool + other_pool if item.id not in used_ids]
    selected.extend(_pick_for_window(
        reserve_pool, target_count - len(selected), room_counts, district_counts,
        price_counts, central=False, seller_remaining=seller_remaining, medians=medians,
    ))
    if len(selected) < target_count and repeat_pool:
        rng.shuffle(repeat_pool)
        selected.extend(_pick_for_window(
            repeat_pool, target_count - len(selected), room_counts,
            district_counts, price_counts, central=False,
            seller_remaining=seller_remaining, medians=medians,
        ))
    selected = mix_sellers(mix_prices(selected, rng=rng))
    schedule = randomized_period_times(
        period_start,
        count=len(selected),
        rng=rng,
    )
    window_key = f"{period_start.strftime('%Y%m%dT%H')}-two-hour-batches"
    planned = [
        PlannedApartment(
            apartment=item,
            scheduled_at=scheduled,
            window_key=window_key,
            sequence=sequence,
        )
        for sequence, (item, scheduled) in enumerate(
            zip(selected, schedule), start=1
        )
    ]
    return planned


def mix_sellers(items: list[Apartment]) -> list[Apartment]:
    """Keep quality ordering within ordinary authors, then realtor fallback."""
    return sorted([
        item
        for item in items
        if not is_excluded_contact(item) and _seller_type(item) in ("owner", "realtor")
    ], key=lambda item: _seller_type(item) == "realtor")


async def _balanced_stock(session: AsyncSession, statement) -> list[Apartment]:
    """Keep a busy room type from crowding the other types out of the stock."""
    base = statement.where(_allowed_seller_filter(), Apartment.rooms.in_(ALLOWED_ROOMS))
    rows = []
    shares = {"studio": MAX_FRESH_STOCK_LOAD // 3, "2": MAX_FRESH_STOCK_LOAD // 3}
    shares["1"] = MAX_FRESH_STOCK_LOAD - sum(shares.values())
    for rooms in PUBLIC_ROOMS:
        share = shares[rooms]
        agent_share = math.floor(share * REALTOR_STOCK_RESERVE_SHARE)
        rows.extend((await session.scalars(base.where(Apartment.rooms == rooms,
            func.coalesce(Apartment.seller_type, "unknown") == "owner").limit(share - agent_share))).all())
        rows.extend((await session.scalars(base.where(Apartment.rooms == rooms,
            func.coalesce(Apartment.seller_type, "unknown") != "owner").limit(agent_share))).all())
    if len(rows) < MAX_FRESH_STOCK_LOAD:
        rows.extend((await session.scalars(base.where(Apartment.id.not_in([row.id for row in rows]), func.coalesce(Apartment.seller_type, "unknown") == "owner")
            .limit(MAX_FRESH_STOCK_LOAD - len(rows)))).all())
    if len(rows) < MAX_FRESH_STOCK_LOAD:
        rows.extend((await session.scalars(base.where(Apartment.id.not_in([row.id for row in rows]), func.coalesce(Apartment.seller_type, "unknown") != "owner")
            .limit(MAX_FRESH_STOCK_LOAD - len(rows)))).all())
    return rows



async def owner_sources_ready(session, now):
    """Only a recent, complete collection from both feeds permits backfill."""
    async def ready(key, max_age):
        state = await session.get(RentalFeedState, key)
        value = state.value if state else {}
        completed = value.get("last_success_at")
        complete = value.get("complete" if key == "cloud_owner_feed" else "owner_sweep_complete")
        return bool(value.get("state") == "waiting" and complete
                    and completed and as_utc(datetime.fromisoformat(completed)) >= now - max_age)

    if not await ready("telegram_feed", timedelta(minutes=30)):
        return False
    # Either complete citywide scan covers the same eight Lalafo partitions.
    return (await ready("primary_feed", timedelta(minutes=30))
            or await ready("cloud_owner_feed", timedelta(hours=5)))



class InventoryRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def blocked_discovery_ids(self, ads) -> set[int]:
        if not ads:
            return set()
        fingerprints = {ad.lalafo_id: ad_fingerprint(ad) for ad in ads}
        blocked = (
            select(Apartment.lalafo_id, Apartment.fingerprint)
            .outerjoin(ApartmentInventoryQueue)
            .where(
                or_(Apartment.lalafo_id.in_(fingerprints),
                    Apartment.fingerprint.in_(set(fingerprints.values()))),
                or_(Apartment.publication_status.in_(("published", "uncertain")),
                    _queue_blocks_discovery(datetime.now(timezone.utc))),
            )
        )
        async with self.sessions() as session:
            rows = (await session.execute(blocked)).all()
        blocked_ids = {row.lalafo_id for row in rows}
        blocked_fingerprints = {row.fingerprint for row in rows}
        return {ad_id for ad_id, fingerprint in fingerprints.items()
                if ad_id in blocked_ids or fingerprint in blocked_fingerprints}

    async def _period_stock_target(self, session: AsyncSession, now: datetime) -> int:
        period = discovery_period_start(now).astimezone(timezone.utc)
        if period.astimezone(BISHKEK).hour == 5:
            return DISCOVERY_PERIOD_TARGET
        start = publication_day_start(now).astimezone(timezone.utc)
        published_before = len(await publications_in_window(
            session, start, period, include_external_repeats=False))
        reserved_before = int(await session.scalar(
            select(func.count()).select_from(ApartmentInventoryQueue).where(
                ApartmentInventoryQueue.status.in_(("queued", "publishing")),
                ApartmentInventoryQueue.scheduled_at >= start,
                ~ApartmentInventoryQueue.window_key.startswith(REQUESTED_WINDOW_PREFIX),
                ApartmentInventoryQueue.scheduled_at < period,
            )
        ) or 0)
        return max(0, MAX_PUBLICATIONS_PER_DAY - published_before - reserved_before)

    async def reset_publication_history_for_code(self, code_version: str) -> bool:
        """Rebuild unattempted ordinary slots once per policy migration."""
        version = code_version.strip() or PUBLICATION_POLICY_VERSION
        key = "apartment_publication_code_version"
        async with self.sessions.begin() as session:
            marker = await session.get(LalafoAutoReplyMeta, key)
            if marker is not None and marker.value == version:
                return False
            await session.execute(delete(ApartmentInventoryQueue).where(
                ApartmentInventoryQueue.status == "queued",
                ApartmentInventoryQueue.last_error.is_(None),
                ApartmentInventoryQueue.attempts == 0,
                ~ApartmentInventoryQueue.window_key.startswith(REQUESTED_WINDOW_PREFIX),
            ))
            await session.execute(delete(ApartmentDiscoveryRun).where(
                ApartmentDiscoveryRun.status != "running",
            ))
            if marker is None:
                session.add(LalafoAutoReplyMeta(key=key, value=version))
            else:
                marker.value = version
        return True

    async def claim_availability_sweep(
        self, *, now: datetime, interval_hours: int = 12
    ) -> bool:
        key = "apartment_availability_last_sweep"
        current = as_utc(now)
        async with self.sessions.begin() as session:
            marker = await session.get(LalafoAutoReplyMeta, key)
            if marker is not None:
                try:
                    last_run = as_utc(datetime.fromisoformat(marker.value))
                except ValueError:
                    last_run = current - timedelta(days=1)
                if current - last_run < timedelta(hours=max(1, interval_hours)):
                    return False
                marker.value = current.isoformat()
            else:
                session.add(LalafoAutoReplyMeta(key=key, value=current.isoformat()))
        return True

    async def claim_discovery(self, *, now: datetime, force: bool = False, lease_minutes: int = 120) -> str | None:
        key = discovery_period_key(now)
        period_start = discovery_period_start(now).astimezone(timezone.utc)
        period_end = period_start + timedelta(minutes=PUBLICATION_PERIOD_MINUTES)
        window_prefix = discovery_period_start(now).strftime("%Y%m%dT%H") + "-%"
        lease_until = as_utc(now) + timedelta(minutes=lease_minutes)
        try:
            async with self.sessions.begin() as session:
                # Koyeb and GitHub share this lease; serialize existing-run
                # claims so two collectors cannot both revive a failed run.
                row = await session.get(ApartmentDiscoveryRun, key, with_for_update=True)
                if row is None:
                    # A failed slot must be retried even when the wall clock
                    # has crossed into the next discovery period.
                    retry_cutoff = as_utc(now) - timedelta(minutes=DISCOVERY_RETRY_MINUTES)
                    failed = await session.scalar(
                        select(ApartmentDiscoveryRun)
                        .where(
                            ApartmentDiscoveryRun.status == "failed",
                            ApartmentDiscoveryRun.completed_at <= retry_cutoff,
                        )
                        .order_by(ApartmentDiscoveryRun.completed_at.asc())
                        .limit(1)
                        .with_for_update(skip_locked=True)
                    )
                    if failed is not None:
                        failed.status = "running"
                        failed.lease_until = lease_until
                        failed.started_at = as_utc(now)
                        failed.completed_at = None
                        failed.last_error = None
                        return failed.period_key
                    session.add(
                        ApartmentDiscoveryRun(
                            period_key=key,
                            status="running",
                            lease_until=lease_until,
                            started_at=as_utc(now),
                        )
                    )
                    return key
                lease = as_utc(row.lease_until) if row.lease_until else None
                # Operator retries bypass backoff, never another live collector.
                if row.status == "running" and lease and lease > as_utc(now):
                    return None
                live_queue_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(ApartmentInventoryQueue)
                        .where(
                            ApartmentInventoryQueue.status.in_(
                                ("queued", "publishing")
                            ),
                            ApartmentInventoryQueue.window_key.like(window_prefix),
                        )
                    )
                    or 0
                )
                published_count = len(await publications_in_window(
                    session, period_start, period_end, include_external_repeats=False))
                stock_target = await self._period_stock_target(session, now)
                if (not force and live_queue_count + published_count >= stock_target):
                    return None
                completed = as_utc(row.completed_at) if row.completed_at else None
                if (
                    not force
                    and row.status == "failed"
                    and completed
                    and completed > as_utc(now) - timedelta(minutes=DISCOVERY_RETRY_MINUTES)
                ):
                    return None
                row.status = "running"
                row.lease_until = lease_until
                row.started_at = as_utc(now)
                row.completed_at = None
                row.last_error = None
                return key
        except IntegrityError:
            return None

    async def finish_discovery(
        self, key: str, *, success: bool, discovered: int, queued: int, error: str | None = None
    ) -> None:
        async with self.sessions.begin() as session:
            row = await session.get(ApartmentDiscoveryRun, key)
            if row is None:
                return
            row.status = "succeeded" if success else "failed"
            row.lease_until = None
            row.discovered_count = discovered
            row.queued_count = queued
            row.last_error = error
            row.completed_at = datetime.now(timezone.utc)

    async def period_counts(self, *, now: datetime | None = None) -> tuple[int, int]:
        now = as_utc(now or datetime.now(timezone.utc))
        prefix = discovery_period_start(now).strftime("%Y%m%dT%H") + "-%"
        async with self.sessions() as session:
            discovered = int(
                await session.scalar(
                    select(func.count())
                    .select_from(Apartment)
                    .where(Apartment.last_seen_at >= now - timedelta(hours=2))
                )
                or 0
            )
            queued = int(
                await session.scalar(
                    select(func.count())
                    .select_from(ApartmentInventoryQueue)
                    .where(
                        ApartmentInventoryQueue.window_key.like(prefix),
                        ApartmentInventoryQueue.status == "queued",
                    )
                )
                or 0
            )
            return discovered, queued

    async def period_published_count(self, *, now: datetime | None = None) -> int:
        start = discovery_period_start(now).astimezone(timezone.utc)
        async with self.sessions() as session:
            return len(await publications_in_window(session, start,
                start + timedelta(minutes=PUBLICATION_PERIOD_MINUTES), include_external_repeats=False))

    async def schedule_period(self, *, now: datetime | None = None, rng: random.Random | None = None) -> int:
        now = as_utc(now or datetime.now(timezone.utc))
        period = discovery_period_start(now)
        period_start = period.astimezone(timezone.utc)
        period_end = period_start + timedelta(minutes=PUBLICATION_PERIOD_MINUTES)
        period_window_key = f"{period.strftime('%Y%m%dT%H')}-two-hour-batches"
        day_start_local = publication_day_start(period)
        day_start = day_start_local.astimezone(timezone.utc)
        day_end = (day_start_local + timedelta(days=1)).astimezone(timezone.utc)
        async with self.sessions.begin() as session:
            # Web refills and source collectors share the same database.
            # Lock before reading reservations so simultaneous refills cannot
            # insert two queue rows for the same apartment.
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)"),
                    {"lock_id": INVENTORY_CLAIM_LOCK_ID},
                )
            missing_photo_ids = select(Apartment.id).where(func.json_array_length(Apartment.photo_urls) == 0)
            await session.execute(
                update(ApartmentInventoryQueue)
                .where(
                    ApartmentInventoryQueue.status == "queued",
                    ~ApartmentInventoryQueue.window_key.startswith(REQUESTED_WINDOW_PREFIX),
                    ApartmentInventoryQueue.apartment_id.in_(missing_photo_ids),
                )
                .values(status="skipped", last_error="missing_source_photos", claimed_at=None)
            )
            await session.execute(update(ApartmentInventoryQueue).where(
                ApartmentInventoryQueue.status == "queued",
                ApartmentInventoryQueue.apartment_id.in_(select(Apartment.id).where(Apartment.rooms == SHARED_ROOMS)),
            ).values(status="skipped", last_error="shared_disabled"))
            invalid_room_ids = select(Apartment.id).where(
                Apartment.rooms.not_in((*ALLOWED_ROOMS, SHARED_ROOMS))
            )
            await session.execute(
                delete(ApartmentInventoryQueue).where(
                    ApartmentInventoryQueue.apartment_id.in_(invalid_room_ids),
                    ApartmentInventoryQueue.status == "queued",
                )
            )
            non_owner_ids = select(Apartment.id).where(~_allowed_seller_filter())
            await session.execute(
                update(ApartmentInventoryQueue)
                .where(
                    ApartmentInventoryQueue.apartment_id.in_(non_owner_ids),
                    ApartmentInventoryQueue.status == "queued",
                )
                .values(status="skipped", last_error="excluded_author_policy")
            )
            # Release only unattempted ordinary agent slots. A newly arrived
            # owner must be able to displace fallback even in a full window.
            await session.execute(delete(ApartmentInventoryQueue).where(
                ApartmentInventoryQueue.window_key == period_window_key,
                ApartmentInventoryQueue.status == "queued",
                ApartmentInventoryQueue.attempts == 0,
                ApartmentInventoryQueue.last_error.is_(None),
                ApartmentInventoryQueue.apartment_id.in_(
                    select(Apartment.id).where(Apartment.seller_type == "realtor")),
            ))
            day_events = await publications_in_window(
                session, day_start, day_end, include_external_repeats=False)
            published_non_owners = sum(event.seller_type != "owner" for event in day_events)
            reserved_non_owners = int(
                await session.scalar(
                    select(func.count())
                    .select_from(ApartmentInventoryQueue)
                    .join(Apartment)
                    .where(
                        ApartmentInventoryQueue.scheduled_at >= day_start,
                        ApartmentInventoryQueue.scheduled_at < day_end,
                        ApartmentInventoryQueue.status.in_(("queued", "publishing")),
                        func.coalesce(Apartment.seller_type, "unknown") != "owner",
                    )
                )
                or 0
            )
            already_non_owners = published_non_owners + reserved_non_owners
            reserved_in_period = int(
                await session.scalar(
                    select(func.count())
                    .select_from(ApartmentInventoryQueue)
                    .where(
                        ApartmentInventoryQueue.window_key == period_window_key,
                        ApartmentInventoryQueue.status.in_(
                            ("queued", "publishing", "published")
                        ),
                    )
                )
                or 0
            )
            period_queue_apartment_ids = select(
                ApartmentInventoryQueue.apartment_id
            ).where(
                ApartmentInventoryQueue.window_key == period_window_key,
                ApartmentInventoryQueue.status.in_(
                    ("queued", "publishing", "published")
                ),
            )
            queued_ids = set((await session.scalars(period_queue_apartment_ids)).all())
            ordinary_events = await publications_in_window(session, period_start, period_end,
                include_external_repeats=False)
            outside_events = [event for event in ordinary_events if event.apartment_id not in queued_ids]
            published_outside_queue = len(outside_events)
            published_outside_queue_central = sum(is_central(event.district) for event in outside_events)
            reserved_central = sum(
                is_central(district)
                for district in (
                    await session.scalars(
                        select(Apartment.district)
                        .join(ApartmentInventoryQueue)
                        .where(
                            ApartmentInventoryQueue.window_key == period_window_key,
                            ApartmentInventoryQueue.status.in_(
                                ("queued", "publishing", "published")
                            ),
                        )
                    )
                ).all()
            )
            realtor_daily_target = daily_realtor_target(period)
            remaining_non_owners = max(
                0, realtor_daily_target - already_non_owners
            )
            excluded_queue = _queue_blocks_discovery(now)
            active_queue_ids = select(ApartmentInventoryQueue.apartment_id).where(excluded_queue)
            queued_fingerprints = select(Apartment.fingerprint).join(
                ApartmentInventoryQueue,
                ApartmentInventoryQueue.apartment_id == Apartment.id,
            ).where(excluded_queue)
            fresh_stock = await _balanced_stock(
                session,
                select(Apartment).where(
                    Apartment.active.is_(True),
                    Apartment.publication_status == "discovered",
                    Apartment.fingerprint.not_in(select(Apartment.fingerprint).where(
                        Apartment.publication_status == "published",
                        or_(Apartment.published_at.is_(None),
                            Apartment.published_at > now - timedelta(hours=REPOST_AFTER_HOURS)))),
                    _supported_source_filter(),
                    func.json_array_length(Apartment.photo_urls) > 0,
                    Apartment.id.not_in(active_queue_ids),
                    Apartment.fingerprint.not_in(queued_fingerprints),
                    rent_filter(Apartment),
                    Apartment.rooms.in_(ALLOWED_ROOMS),
                    Apartment.last_seen_at >= now - timedelta(days=2),
                )
                .order_by(
                    Apartment.discovery_priority.desc(),
                    Apartment.last_seen_at.desc(),
                    Apartment.price.asc(),
                )
            )
            historical_stock = await _balanced_stock(
                session,
                select(Apartment).where(
                    Apartment.active.is_(True),
                    func.coalesce(Apartment.availability_status, "unknown") != "unavailable",
                    Apartment.publication_status == "published",
                    Apartment.published_at <= now - timedelta(hours=REPOST_AFTER_HOURS),
                    Apartment.source_url.like("https://lalafo.kg/%"),
                    _supported_source_filter(),
                    func.json_array_length(Apartment.photo_urls) > 0,
                    Apartment.id.not_in(active_queue_ids),
                    Apartment.fingerprint.not_in(queued_fingerprints),
                    rent_filter(Apartment),
                    Apartment.rooms.in_(ALLOWED_ROOMS),
                    Apartment.last_seen_at >= now - timedelta(days=HISTORICAL_STOCK_DAYS),
                )
                .order_by(
                    Apartment.last_seen_at.desc(),
                    Apartment.price.asc(),
                )
            )
            # A newly discovered source ID may be the same apartment already
            # sent from another source. Filter before reserving its time slot;
            # send-time checks remain necessary for concurrent publications.
            published = list((await session.scalars(select(Apartment).where(
                Apartment.publication_status == "published",
                Apartment.rooms.in_(ALLOWED_ROOMS),
            ).options(load_only(
                Apartment.lalafo_id, Apartment.rooms, Apartment.district,
                Apartment.price, Apartment.phone, Apartment.photo_urls,
                Apartment.published_at,
            )))).all())
            reserve_seen = [ad for ad in published if ad.published_at is None
                            or as_utc(ad.published_at) > now - timedelta(hours=REPOST_AFTER_HOURS)]
            # Dedupe within this batch and across sites, including queued ads.
            reserved_ads = (await session.scalars(select(Apartment).where(
                Apartment.id.in_(active_queue_ids)))).all()
            index = ListingIndex([*reserve_seen, *reserved_ads])
            unique_stock = []
            for item in sorted(fresh_stock + historical_stock,
                               key=lambda ad: (ad.seller_type != "owner", ad.published_at is not None)):
                if not index.contains(item):
                    unique_stock.append(item)
                    index.add(item)
            chooser = rng or random.SystemRandom()
            period_target, period_central_target = period_publication_targets(period)
            period_target = await self._period_stock_target(session, now)
            period_central_target = round(period_target * CENTRAL_DAILY_SHARE)
            target_override = max(
                0,
                period_target - reserved_in_period - published_outside_queue,
            )
            central_override = max(
                0,
                period_central_target
                - reserved_central
                - published_outside_queue_central,
            )
            period_realtors = int(await session.scalar(
                select(func.count()).select_from(Apartment)
                .where(Apartment.id.in_(queued_ids), Apartment.seller_type != "owner")
            ) or 0) + sum(event.seller_type != "owner" for event in outside_events)
            used_in_period = reserved_in_period + published_outside_queue
            realtor_goal = (period_target + int(period.hour == 5)) // 2
            from app.rental_market import daily_medians
            medians = await daily_medians(session, now=now)
            # Carry the mix across partial refills, counting only ordinary slots.
            published_rooms = dict((await session.execute(
                select(Apartment.id, Apartment.rooms).where(
                    Apartment.id.in_([event.apartment_id for event in day_events]))
            )).all())
            prior_rooms = Counter(published_rooms[event.apartment_id] for event in day_events
                                  if event.apartment_id in published_rooms)
            prior_rooms.update((await session.scalars(
                select(Apartment.rooms).join(ApartmentInventoryQueue).where(
                    ApartmentInventoryQueue.status.in_(("queued", "publishing")),
                    ApartmentInventoryQueue.scheduled_at >= day_start,
                    ApartmentInventoryQueue.scheduled_at < day_end,
                    ~ApartmentInventoryQueue.window_key.startswith(REQUESTED_WINDOW_PREFIX),
                    ~ApartmentInventoryQueue.window_key.startswith("profile-original:"),
                )
            )).all())
            planned = plan_period(
                unique_stock,
                medians=medians,
                period_start=period,
                non_owner_limit=remaining_non_owners,
                non_owner_target=max(0, realtor_goal - period_realtors),
                owner_limit=target_override,
                prior_room_counts=prior_rooms,
                target_count_override=target_override,
                central_target_override=central_override,
                repeat_apartment_ids=set(),
                rng=chooser,
            )
            # A late refill uses only the remaining slots, never shifts cards
            # into the quiet hours or the following discovery period.
            first_slot = max(period_start, now - timedelta(seconds=1))
            # Late refills must carry the morning deficit into the remaining
            # evening window. The dispatcher already uses five-minute catch-up.
            slot_minutes = PUBLICATION_SPACING_MINUTES
            if first_slot + timedelta(minutes=slot_minutes * max(0, len(planned) - 1)) >= period_end:
                slot_minutes = 5
            planned = [
                PlannedApartment(
                    apartment=item.apartment,
                    scheduled_at=first_slot + timedelta(minutes=slot_minutes * index),
                    window_key=item.window_key,
                    sequence=item.sequence,
                )
                for index, item in enumerate(planned)
                if first_slot + timedelta(minutes=slot_minutes * index) < period_end
            ]
            planned_ids = [item.apartment.id for item in planned]
            existing_rows = {
                row.apartment_id: row
                for row in (
                    await session.scalars(
                        select(ApartmentInventoryQueue).where(
                            ApartmentInventoryQueue.apartment_id.in_(planned_ids)
                        )
                    )
                ).all()
            }
            for item in planned:
                existing = existing_rows.get(item.apartment.id)
                if existing is None:
                    session.add(
                        ApartmentInventoryQueue(
                            apartment_id=item.apartment.id,
                            scheduled_at=item.scheduled_at,
                            window_key=item.window_key,
                            sequence=item.sequence,
                            status="queued",
                        )
                    )
                    continue
                existing.scheduled_at = item.scheduled_at
                existing.window_key = item.window_key
                existing.sequence = item.sequence
                existing.status = "queued"
                existing.claimed_at = None
                existing.published_at = None
                existing.attempts = 0
                existing.last_error = None
            return len(planned)

    async def _borrow_future_stock(self, session, *, now, day_end, lane=None, owners_only=False):
        """Move one eligible ordinary reservation into an otherwise empty due slot.

        Called under the same production claim lock, after the shared clock
        and daily cap. Never touch a failed retry, promotion or uncertain send.
        """
        from app.config import get_settings
        from scripts.publish_inventory import _valid
        from scripts.scrape_publish import apartment_to_ad
        rows = (await session.execute(select(ApartmentInventoryQueue, Apartment).join(Apartment).where(
            ApartmentInventoryQueue.status == "queued",
            ApartmentInventoryQueue.last_error.is_(None),
            ApartmentInventoryQueue.scheduled_at > now,
            Apartment.seller_type == "owner" if owners_only else True,
            ApartmentInventoryQueue.scheduled_at < day_end + timedelta(days=1),
            ~ApartmentInventoryQueue.window_key.startswith(REQUESTED_WINDOW_PREFIX),
            ~ApartmentInventoryQueue.window_key.startswith("profile-original:"),
            Apartment.active.is_(True), func.coalesce(Apartment.availability_status, "unknown") != "unavailable",
            Apartment.publication_status != "uncertain",
            or_(
                Apartment.last_seen_at >= now - timedelta(hours=48),
                and_(Apartment.lalafo_id > 0, Apartment.last_seen_at >= now - timedelta(days=HISTORICAL_STOCK_DAYS)),
            ),
            or_(Apartment.published_at.is_(None), Apartment.published_at <= now - timedelta(hours=REPOST_AFTER_HOURS)),
            Apartment.rooms.in_(ALLOWED_ROOMS), _allowed_seller_filter(), _supported_source_filter(),
            func.json_array_length(Apartment.photo_urls) > 0,
        ).order_by(ApartmentInventoryQueue.scheduled_at, ApartmentInventoryQueue.id).limit(200))).all()
        published = list((await session.scalars(select(Apartment).where(
            Apartment.publication_status == "published",
            or_(Apartment.published_at.is_(None), Apartment.published_at > now-timedelta(hours=REPOST_AFTER_HOURS)),
        ))).all())
        index = ListingIndex(published)
        if lane:
            rows = [(q, a) for q, a in rows
                    if is_central_batch_location(a.district) == (lane == "central")]
        valid = [(q, a) for q, a in rows if _valid(apartment_to_ad(a),get_settings())[0]
                 and not index.contains(apartment_to_ad(a))]
        if not valid:
            return None
        from app.rental_market import daily_medians, value_rank
        medians = await daily_medians(session,now=now)
        q, a = min(valid, key=lambda row:(row[1].seller_type != "owner", row[1].published_at is not None,
            central_location_rank(row[1].district),value_rank(row[1].price,row[1].rooms,row[1].district,medians),row[1].price))
        q.scheduled_at = now
        q.window_key = f"{discovery_period_start(now).strftime('%Y%m%dT%H')}-two-hour-batches"
        await session.flush()
        return (q.id,a.district,a.seller_type,a.price,q.window_key,a.rooms,a.source_description,
                a.active,a.availability_status,a.phone,a.lalafo_id,a.published_at)

    async def claim_due(
        self,
        *,
        now: datetime | None = None,
        eligible_until: datetime | None = None,
        only_apartment_ids: set[int] | None = None,
        requested_only: bool = False,
        reservation_clock: datetime | None = None,
        lane: str | None = None,
    ) -> ApartmentInventoryQueue | None:
        now = as_utc(now or datetime.now(timezone.utc))
        eligible_until = as_utc(eligible_until or now)
        claim_clock = as_utc(reservation_clock or now)
        stale = claim_clock - timedelta(minutes=20)
        local = now.astimezone(BISHKEK)
        if not publication_window_open(now):
            return None
        day_start_local = publication_day_start(now)
        day_start = day_start_local.astimezone(timezone.utc)
        day_end = (day_start_local + timedelta(days=1)).astimezone(timezone.utc)
        async with self.sessions.begin() as session:
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)"),
                    {"lock_id": INVENTORY_CLAIM_LOCK_ID},
                )
            await session.execute(
                update(ApartmentInventoryQueue)
                .where(
                    ApartmentInventoryQueue.status == "publishing",
                    ApartmentInventoryQueue.claimed_at < stale,
                )
                .values(status="queued", claimed_at=None, last_error="stale_claim")
            )
            over_budget_ids = select(Apartment.id).where(Apartment.rooms.in_(ALLOWED_ROOMS), ~rent_filter(Apartment))
            await session.execute(
                update(ApartmentInventoryQueue)
                .where(
                    ApartmentInventoryQueue.status == "queued",
                    ApartmentInventoryQueue.apartment_id.in_(over_budget_ids),
                )
                .values(status="skipped", last_error="over_price_ceiling")
            )
            non_owner_ids = select(Apartment.id).where(~_allowed_seller_filter())
            await session.execute(
                update(ApartmentInventoryQueue)
                .where(
                    ApartmentInventoryQueue.status == "queued",
                    ApartmentInventoryQueue.apartment_id.in_(non_owner_ids),
                )
                .values(status="skipped", last_error="excluded_author_policy")
            )
            unconfirmed_apartment_ids = select(Apartment.id).where(~_supported_source_filter())
            await session.execute(
                update(ApartmentInventoryQueue)
                .where(
                    ApartmentInventoryQueue.status == "queued",
                    ApartmentInventoryQueue.apartment_id.in_(unconfirmed_apartment_ids),
                )
                .values(status="skipped", last_error="unsupported_source")
            )
            await session.execute(update(ApartmentInventoryQueue).where(
                ApartmentInventoryQueue.status == "queued",
                ApartmentInventoryQueue.apartment_id.in_(select(Apartment.id).where(Apartment.rooms == SHARED_ROOMS)),
            ).values(status="skipped", last_error="shared_disabled"))
            ineligible_apartment_ids = select(Apartment.id).where(
                ~or_(
                    (Apartment.rooms.in_(ALLOWED_ROOMS)) & rent_filter(Apartment),
                    (Apartment.rooms == SHARED_ROOMS) & Apartment.price.between(SHARED_MIN_PRICE, SHARED_MAX_PRICE),
                )
            )
            await session.execute(
                update(ApartmentInventoryQueue)
                .where(
                    ApartmentInventoryQueue.status == "queued",
                    ApartmentInventoryQueue.apartment_id.in_(ineligible_apartment_ids),
                    ~ApartmentInventoryQueue.window_key.startswith(REQUESTED_WINDOW_PREFIX),
                )
                .values(status="skipped", last_error="publication_filter")
            )
            active_publication = int(
                await session.scalar(
                    select(func.count())
                    .select_from(ApartmentInventoryQueue)
                    .where(or_(ApartmentInventoryQueue.status == "publishing",
                        and_(ApartmentInventoryQueue.status == "uncertain",
                             ApartmentInventoryQueue.window_key.startswith("profile-original:"),
                             ApartmentInventoryQueue.scheduled_at > now - timedelta(minutes=3))))
                )
                or 0
            )
            if active_publication:
                return None
            # The same transactional claim serializes normal and promoted
            # cards across the live service and GitHub workers.
            latest_queue_publication = await session.scalar(
                select(func.max(ApartmentInventoryQueue.published_at)).where(
                    ApartmentInventoryQueue.status == "published",
                    ApartmentInventoryQueue.published_at.is_not(None),
                    ~ApartmentInventoryQueue.window_key.startswith("profile-original:"),
                )
            )
            day_publications = await publications_in_window(
                session, day_start, day_end, include_external_repeats=False)
            publication_times = [as_utc(row.published_at) for row in day_publications]
            if latest_queue_publication is not None:
                publication_times.append(as_utc(latest_queue_publication))
            published_today = len(day_publications)
            published_owners = sum(row.seller_type == "owner" for row in day_publications)
            published_realtors = sum(row.seller_type == "realtor" for row in day_publications)
            expected_by_now = publication_slots_due(now)
            last_sent = max(publication_times, default=None)
            ordinary_full = published_today >= MAX_PUBLICATIONS_PER_DAY
            ordinary_wait = ordinary_full or published_today >= expected_by_now
            if lane is None:
                if publication_times and last_sent > now - timedelta(minutes=MIN_PUBLICATION_GAP_MINUTES):
                    return None
            elif lane == "ordinary":
                ordinary_times = [as_utc(row.published_at) for row in day_publications
                                  if not is_central_batch_location(row.district)]
                if ordinary_times and max(ordinary_times) > now - timedelta(minutes=10):
                    return None
            if lane is not None or expected_by_now - published_today >= 3:
                eligible_until = max(eligible_until, (day_start_local + timedelta(hours=21)).astimezone(timezone.utc))
            await queue_due_promotions(
                session, now=now, day_start=day_start,
                day_end=(day_start_local + timedelta(hours=21)).astimezone(timezone.utc),
                managed_ids=only_apartment_ids if requested_only and only_apartment_ids else (),
            )
            published_districts = [row.district for row in day_publications]
            published_central = sum(is_central(value) for value in published_districts)
            due_rows = (
                await session.execute(
                    select(
                        ApartmentInventoryQueue.id,
                        Apartment.district,
                        Apartment.seller_type,
                        Apartment.price,
                        ApartmentInventoryQueue.window_key,
                        Apartment.rooms,
                        Apartment.source_description,
                        Apartment.active,
                        Apartment.availability_status,
                        Apartment.phone, Apartment.lalafo_id, Apartment.published_at,
                    )
                    .join(Apartment)
                    .where(
                        ApartmentInventoryQueue.status == "queued",
                        Apartment.id.in_(only_apartment_ids) if only_apartment_ids is not None else True,
                        ApartmentInventoryQueue.window_key.startswith(REQUESTED_WINDOW_PREFIX) if requested_only else True,
                        or_(
                            (ApartmentInventoryQueue.last_error.is_(None)) & (ApartmentInventoryQueue.scheduled_at <= eligible_until),
                            (ApartmentInventoryQueue.last_error.is_not(None)) & (ApartmentInventoryQueue.scheduled_at <= now),
                        ),
                        or_(
                            ApartmentInventoryQueue.window_key.startswith(REQUESTED_WINDOW_PREFIX),
                            Apartment.rooms.in_(ALLOWED_ROOMS) & rent_filter(Apartment),
                            (Apartment.rooms == SHARED_ROOMS) & Apartment.price.between(SHARED_MIN_PRICE, SHARED_MAX_PRICE),
                        ),
                        _supported_source_filter(),
                    )
                    .order_by(
                        ApartmentInventoryQueue.scheduled_at,
                        ApartmentInventoryQueue.id,
                    )
                    .limit(200)
                )
            ).all()
            from types import SimpleNamespace
            rejected = [row[0] for row in due_rows if is_excluded_contact(SimpleNamespace(phone=row[9],source_description=row[6]))]
            if rejected:
                await session.execute(update(ApartmentInventoryQueue).where(ApartmentInventoryQueue.id.in_(rejected)).values(status="skipped",last_error="excluded_contact"))
                due_rows = [row for row in due_rows if row[0] not in rejected]
            due_rows = [row for row in due_rows if row[5] in ALLOWED_ROOMS]
            due_rows = [row for row in due_rows if row[2] in ("owner", "realtor")]
            due_rows = [
                row for row in due_rows
                if seller_policy_eligible(
                    seller_type=row[2],
                    owner_listing=row[2] == "owner",
                    price=row[3],
                    district=row[1], rooms=row[5],
                )
            ]
            # A first send always consumes an ordinary slot. Only previously
            # published, explicitly scheduled Lalafo cards have a separate clock.
            if ordinary_wait:
                due_rows = [r for r in due_rows if r[4].startswith(REQUESTED_WINDOW_PREFIX)
                            and r[10] > 0 and r[11] is not None]
            all_due_owners = [row for row in due_rows if row[2] == "owner"
                              and not row[4].startswith(REQUESTED_WINDOW_PREFIX)]
            if lane:
                due_rows = [row for row in due_rows if
                            is_central_batch_location(row[1]) == (lane == "central")
                            or (lane == "ordinary" and row[4].startswith(REQUESTED_WINDOW_PREFIX)
                                and row[10] in PUBLIC_REPEAT_PRICES)]
            if not requested_only and only_apartment_ids is None and all_due_owners and not any(
                    row[2] == "owner" or row[4].startswith(REQUESTED_WINDOW_PREFIX) for row in due_rows):
                if lane == "central":
                    return None
                due_rows = all_due_owners
            if not due_rows and not requested_only and only_apartment_ids is None:
                borrowed = None
                if ordinary_wait:
                    reason = "daily_limit_reached" if ordinary_full else "waiting_for_daily_slot"
                elif lane is None and now < next_publication_slot(now, published_today, last_sent):
                    reason = "waiting_for_daily_slot"
                else:
                    borrowed = await self._borrow_future_stock(session, now=now, day_end=day_end, lane=lane)
                    reason = "future_stock_claimed" if borrowed else "no_eligible_future_stock"
                state = await session.get(RentalFeedState, "queue_reserve")
                value = {"reason": reason, "checked_at": now.isoformat()}
                if state is None:
                    session.add(RentalFeedState(key="queue_reserve", value=value))
                else:
                    state.value = value
                if borrowed:
                    due_rows = [borrowed]
            if not due_rows:
                return None
            requested_rows = [row for row in due_rows if row[4].startswith(REQUESTED_WINDOW_PREFIX)]
            due_rows = requested_rows or due_rows
            # Use an available owner before any realtor fallback, then choose
            # the best location within that seller group.
            preferred_seller_rows = [row for row in due_rows if row[2] == "owner"]
            if not preferred_seller_rows and not requested_rows and only_apartment_ids is None:
                if not await owner_sources_ready(session, claim_clock):
                    return None
                if lane is None:
                    owner = await self._borrow_future_stock(session, now=now, day_end=day_end,
                                                            owners_only=True)
                    if owner:
                        preferred_seller_rows = [owner]
            due_rows = preferred_seller_rows or due_rows
            if not requested_rows:
                fresh = [row for row in due_rows if row[11] is None]
                due_rows = fresh or due_rows
            recent_prices = [row.price for row in day_publications if as_utc(row.published_at) <= now][:6]
            recent_buckets = [price_bucket(price) for price in recent_prices]
            day_price_counts = {}
            for event in day_publications:
                if as_utc(event.published_at) <= now:
                    bucket = price_bucket(event.price)
                    day_price_counts[bucket] = day_price_counts.get(bucket, 0) + 1
            published_ids = [event.apartment_id for event in day_publications if as_utc(event.published_at) <= now]
            room_by_id = dict((await session.execute(select(Apartment.id, Apartment.rooms).where(
                Apartment.id.in_(published_ids)))).all())
            recent_rooms = [room_by_id.get(apartment_id) for apartment_id in published_ids[:2]]
            day_room_counts = {}
            for apartment_id in published_ids:
                room = room_by_id.get(apartment_id)
                day_room_counts[room] = day_room_counts.get(room, 0) + 1
            from app.rental_market import daily_medians, value_rank
            medians = await daily_medians(session, now=now)
            needs_center = published_central < round((published_today + 1) * CENTRAL_DAILY_SHARE)
            selected_id = min(due_rows, key=lambda row: (
                not row[4].startswith(REQUESTED_WINDOW_PREFIX),
                needs_center and not is_central(row[1]),
                0 if requested_rows else _room_mix_score(row[5], day_room_counts),
                central_location_rank(row[1]),
                value_rank(row[3], row[5], row[1], medians),
                rental_value_band(row[3], row[5], row[6]),
                row[3],
                row[5] in recent_rooms,
                bool(recent_rooms) and row[5] == recent_rooms[0],
                not row[7] or row[8] == "unavailable",
                price_mix_rank(price_bucket(row[3]), day_price_counts),
                bool(recent_buckets) and price_bucket(row[3]) == recent_buckets[0],
                -district_priority(row[1]),
                row[3] > 35_000,
                recent_buckets.count(price_bucket(row[3])),
                due_rows.index(row),
            ))[0]
            row = (
                await session.scalars(
                    update(ApartmentInventoryQueue)
                    .where(
                        ApartmentInventoryQueue.id == selected_id,
                        ApartmentInventoryQueue.status == "queued",
                    )
                    .values(status="publishing", claimed_at=claim_clock, attempts=ApartmentInventoryQueue.attempts + 1)
                    .returning(ApartmentInventoryQueue)
                )
            ).first()
            if row is not None:
                await session.refresh(row, attribute_names=["apartment"])
            return row

    async def finish_item(self, queue_id: int, *, status: str, error: str | None = None) -> None:
        values: dict[str, object] = {
            "status": status,
            "last_error": error,
            "updated_at": datetime.now(timezone.utc),
        }
        if status == "published":
            values["published_at"] = datetime.now(timezone.utc)
        async with self.sessions.begin() as session:
            await session.execute(
                update(ApartmentInventoryQueue)
                .where(ApartmentInventoryQueue.id == queue_id)
                .values(**values)
            )

    async def retry_item(self, queue_id: int, *, error: str, delay_minutes: int = 10) -> None:
        async with self.sessions.begin() as session:
            row = await session.get(ApartmentInventoryQueue, queue_id, with_for_update=True)
            if row is None or row.status in {"published", "skipped", "uncertain"}:
                return
            quarantined = error == "TelegramPublishError" and row.attempts >= 3
            await session.execute(
                update(ApartmentInventoryQueue)
                .where(ApartmentInventoryQueue.id == queue_id)
                .values(
                    status="skipped" if quarantined else "queued",
                    claimed_at=None,
                    scheduled_at=datetime.now(timezone.utc) + timedelta(minutes=360 if quarantined else delay_minutes),
                    last_error=error,
                )
            )
