from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, time, timedelta, timezone
import logging
import math
import random
import re
from typing import Any
from collections.abc import Callable, Mapping
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.config import (
    ADDITIONAL_SEARCH_URLS,
    DEFAULT_SEARCH_URL,
    INVENTORY_SEARCH_URLS,
    get_settings,
)
from app.lalafo.client import LalafoClient, LalafoError, LalafoNotFound
from app.lalafo.exclusions import is_permanently_excluded, is_excluded_agency
from app.lalafo.models import LalafoAd, SearchAd
from app.lalafo.parser import LalafoParseError, is_allowed
from app.lalafo.phone import mask_phone
from app.models import Apartment
from app.state import PostedState, ad_fingerprint, normalized_district
from app.listing_quality import central_intersection, district_priority, mix_prices, rental_value_band
from app.listing_policy import OWNER_MAX_PRICE, TWO_ROOM_MAX_PRICE, PUBLIC_ROOMS, listing_policy_eligible, matches_owner_route
from app.telegram.formatting import format_apartment
from app.telegram.source_filter import is_lodging_listing
from app.telegram.sources import (
    fetch_lalafo_urls,
    fetch_telegram_apartments,
)

logger = logging.getLogger(__name__)

PREFERRED_DISTRICT_TERMS = (
    "центр",
    "золотой квадрат",
    "площадь ала-тоо",
    "эркиндик",
    "филармони",
    "цум",
    "гум",
    "восток-5",
    "восток 5",
    "дордой плаза",
    "dordoi plaza",
    "бишкек парк",
    "караван",
    "площадь",
    "ошский рынок",
    "ош базар",
    "молодая гвардия",
    "аламедин-1",
    "аламедин 1",
    "азия молл",
    "вефа",
    "бгу",
    "карпинка",
    "пишпек",
    "западный автовокзал",
    "политех",
)
CENTRAL_DISTRICT_TERMS = (
    "центр",
    "золотой квадрат",
    "площадь ала-тоо",
    "эркиндик",
    "филармони",
    "цум",
    "гум",
    "восток-5",
    "восток 5",
    "технопарк",
    "дордой плаза",
    "бишкек парк",
    "караван",
    "азия молл",
    "вефа",
    "бгу",
    "карпинка",
    "пишпек",
    "западный автовокзал",
    "политех",
)
# Every discovery route and every detail-level policy check requires an owner.
SOURCE_MIN_PRICE = 25_000
SOURCE_MAX_PRICE = TWO_ROOM_MAX_PRICE
SOURCE_ALLOWED_ROOMS = PUBLIC_ROOMS
SOURCE_MIN_PHOTOS = 0
SOURCE_MAX_POSTS_PER_RUN = 18
SOURCE_PUBLISH_SPACING_SECONDS = 150
SOURCE_MAX_SEARCH_PAGES = 30
# Published apartments are terminal: every cycle must use fresh inventory.
SOURCE_REPOST_AFTER_HOURS = 7 * 24
MAX_REPOSTS_PER_RUN = 18
CENTRAL_BATCH_SHARE = 0.50
OWNER_OTHER_BATCH_SHARE = 0.50
MAX_CANDIDATE_POOL = 300
# Discovery must retain enough unique stock for the 65-card daily schedule
# and its seven-day no-repeat window.
DISCOVERY_CANDIDATE_TARGET = MAX_CANDIDATE_POOL
DISCOVERY_COLLECTION_BUDGET_SECONDS = 300
# No time or stock is reserved for agents ahead of owner discovery.
REALTOR_CANDIDATE_RESERVE_SHARE = 0.0
OWNER_SHORTAGE_SEARCH_SECONDS = DISCOVERY_COLLECTION_BUDGET_SECONDS
# Two-bedroom value range; retained limits are used by reporting helpers.
TWO_BEDROOM_MIN_PRICE = 25_000
TWO_BEDROOM_MAX_PRICE = TWO_ROOM_MAX_PRICE
TWO_BEDROOM_DAILY_LIMIT = 20
TWO_BEDROOM_MAX_PER_RUN = 2
MANAGED_PROFILE_MAX_PER_RUN = 3
BISHKEK = ZoneInfo("Asia/Bishkek")
# Manually approved cards remain eligible once, using their original,
# phone-backed database records rather than phone-hidden public reposts.
CURATED_ROTATION_SPECS = (
    ("Моссовет", 20_000),
)
CURATED_ROTATION_LALAFO_IDS = (
    115333471,
    112925333,
    114091573,
    116107608,
    116136417,
    115936987,
    116040769,
    116159856,
    114533207,
    116120466,
)
PRIORITY_AD_SPECS = (
    (
        "https://lalafo.kg/bishkek/ads/"
        "1-komnata-vostok-5-mkr-bez-zivotnyh-s-mebelu-casticno-id-116440509",
        "Восток-5",
    ),
    (
        "https://lalafo.kg/bishkek/ads/1-komnatnaa-kvartira-id-116537057",
        "Восток-5",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "1-komnata-ul-kievskaa-umetalieva-rieltor-bez-zivotnyh-"
        "ot-6-mesacev-ot-1-goda-s-mebelu-polnostu-id-116523595",
        "Киевская / Уметалиева",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "sdau-1-komnatnuu-kvartiru-za-40-000-som-s-id-113203621",
        "ул. Манаса — центр",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "1-komnata-rieltor-bez-zivotnyh-ot-1-mesaca-"
        "s-mebelu-polnostu-id-116518638",
        "Восток-5",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "1-komnata-1000-melocej-rieltor-bez-zivotnyh-"
        "s-mebelu-casticno-id-113286525",
        "ЦУМ",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "sdau-kvartira-otdelno-id-81141886",
        "Гоин",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "1-komnata-filarmonia-bez-zivotnyh-id-116308607",
        "Филармония",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "1-komnata-tehnopark-bez-podselenia-ot-3-mesacev-"
        "s-mebelu-polnostu-id-114595809",
        "Восток-5",
    ),
    (
        "https://lalafo.kg/bishkek/ads/1-komnata-1000-melocej-"
        "agentstvo-nedvizimosti-bez-zivotnyh-ot-1-mesaca-ot-3-mesacev-"
        "ot-6-mesacev-s-mebelu-casticno-id-115806919",
        "1000 мелочей — Дордой Плаза ТЦ",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "sdaetsa-svetlaa-studia1-komnatnaa-id-115746322",
        "Карпинка — Восток-5",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "sdau-kvartiru-vostok5-po-cuj-s-mebelu-id-116273232",
        "Восток-5",
    ),
    (
        "https://lalafo.kg/bishkek/ads/"
        "sdau-kvartiru-kievskaa-kalyk-akieva-id-114324774",
        "Филармония",
    ),
)
IMMEDIATE_PRIORITY_AD_IDS = frozenset({116518638, 113286525})
PRIORITY_TERM_OVERRIDES = {
    # The live page states 40,000 som in its title/description while the API
    # price field is "negotiable". Preserve the explicit current source price.
    113203621: (40_000, "ул. Манаса — центр"),
}

# These one-off operator links have either already been published or no longer
# resolve reliably. Keeping them in the hot discovery path delayed every run
# before the verified search feed was reached.
PRIORITY_AD_SPECS = ()

# Cards currently visible in the operator's Lalafo account. Ads waiting for
# payment are not publicly fetchable, so keep their account-visible terms here
# while original photos and owner phones continue to come from the database.
MANAGED_PROFILE_TERM_OVERRIDES = {
    116308426: (26_000, "Восток-5"),
    116308347: (28_000, "Восток-5"),
    116325992: (32_000, "Филармония"),
    116325997: (32_000, "Восток-5"),
    114621485: (35_000, "ЦУМ"),
}


def apartment_to_ad(apartment) -> LalafoAd:
    """Build the immutable publication payload stored for an apartment."""
    return LalafoAd(
        lalafo_id=apartment.lalafo_id,
        source_url=apartment.source_url,
        phone=apartment.phone,
        phone_source_version=getattr(apartment, "phone_source_version", 0),
        price=apartment.price,
        currency="KGS",
        rooms=apartment.rooms,
        district=apartment.district or ("Центр" if apartment.price >= 25_000 else None),
        city=apartment.city,
        deposit=apartment.deposit,
        photo_urls=list(apartment.photo_urls),
        category_id=2044,
        no_subletting=apartment.no_subletting,
        owner_listing=apartment.owner_listing,
        seller_type=apartment.seller_type,
        source_description=apartment.source_description or "",
        source_updated_at=apartment.source_updated_at,
    )


async def fetch_detail_batch(
    search_ads: list[SearchAd],
    clients: list[LalafoClient],
    *,
    cache: dict[int, LalafoAd | None] | None = None,
    detail_timeout_seconds: float = 30.0,
    batch_timeout_seconds: float = 45.0,
) -> list[tuple[SearchAd, LalafoAd | None]]:
    """Fetch each unique detail once without sharing a rotating HTTP client."""
    unique_search_ads = list(
        {search_ad.lalafo_id: search_ad for search_ad in search_ads}.values()
    )
    cache = {} if cache is None else cache
    pending = [ad for ad in unique_search_ads if ad.lalafo_id not in cache]
    chunks = [pending[index :: len(clients)] for index in range(len(clients))]

    async def worker(client: LalafoClient, items):
        results = []
        for search_ad in items:
            try:
                async with asyncio.timeout(detail_timeout_seconds):
                    ad = await client.detail(search_ad.detail_url)
            except LalafoNotFound:
                logger.info("Skipping unavailable ad id=%s", search_ad.lalafo_id)
                ad = None
            except (LalafoError, LalafoParseError, ValueError, TimeoutError) as exc:
                logger.warning(
                    "Skipping broken ad id=%s error=%s",
                    search_ad.lalafo_id,
                    type(exc).__name__,
                )
                ad = None
            results.append((search_ad, ad))
            cache[search_ad.lalafo_id] = ad
        return results

    try:
        async with asyncio.timeout(batch_timeout_seconds):
            await asyncio.gather(
                *(worker(client, chunk) for client, chunk in zip(clients, chunks) if chunk)
            )
    except TimeoutError:
        logger.warning("Detail batch budget exhausted; keeping completed replies")
    return [(ad, cache.get(ad.lalafo_id)) for ad in unique_search_ads]



def crawl_source_budget(*, started_at, now, seconds, source_index, owner_count, source_count,
                        owner_candidates=None, search_started_at=None):
    """Reserve the requested agency share when owner sources run slowly."""
    if seconds is None:
        return source_index, 3600.0
    remaining = max(0.0, started_at + seconds - now)
    if 0 < owner_count < source_count and source_index < owner_count:
        search_started_at = started_at if search_started_at is None else search_started_at
        search_seconds = max(0.0, started_at + seconds - search_started_at)
        owner_seconds = search_seconds * (1 - REALTOR_CANDIDATE_RESERVE_SHARE)
        if owner_candidates is not None and owner_candidates < SOURCE_MAX_POSTS_PER_RUN:
            # Thin owner supply must not consume the whole run while the
            # fallback catalogue and its detail requests wait untouched.
            owner_seconds = min(owner_seconds, OWNER_SHORTAGE_SEARCH_SECONDS)
        owner_remaining = search_started_at + owner_seconds - now
        if owner_remaining <= 0:
            return owner_count, remaining
        remaining = min(remaining, owner_remaining)
    return source_index, remaining


def is_preferred_district(district: str | None) -> bool:
    normalized = (district or "").casefold().replace("ё", "е")
    return any(term in normalized for term in PREFERRED_DISTRICT_TERMS) or bool(
        re.search(r"(?<!\d)[567]\s*мкр", normalized)
    )


def is_central_district(district: str | None) -> bool:
    normalized = (district or "").casefold().replace("ё", "е")
    return central_intersection(district) or any(term in normalized for term in CENTRAL_DISTRICT_TERMS)


def candidate_quality(ad: LalafoAd) -> tuple:
    """Prefer requested areas, affordable rents and useful photos."""
    from app.listing_quality import central_location_rank
    updated_at = ad.source_updated_at.timestamp() if ad.source_updated_at else 0
    return (
        minimum_price_for_rooms(ad.rooms) <= ad.price <= (
            TWO_BEDROOM_MAX_PRICE if ad.rooms == '2' else SOURCE_MAX_PRICE),
        -central_location_rank(ad.district),
        district_priority(ad.district) > 0,
        -rental_value_band(ad.price, ad.rooms, ad.source_description),
        district_priority(ad.district),
        is_central_district(ad.district),
        is_preferred_district(ad.district),
        ad.price <= 35_000,
        -ad.price,
        min(5, len(ad.photo_urls)),
        len(ad.photo_urls),
        bool(ad.district),
        updated_at,
    )


def deduplicate_candidates(candidates: list[LalafoAd]) -> list[LalafoAd]:
    """Keep exactly one best representation of every Lalafo advertisement.

    Lalafo can repeat an item across neighbouring search pages.  Reposts are
    allowed across separate hourly cycles, but the same Lalafo ID must
    never occupy two slots in one Telegram batch.
    """
    unique: dict[int, LalafoAd] = {}
    for ad in candidates:
        if is_permanently_excluded(ad.lalafo_id):
            logger.info("Skipping permanently excluded ad id=%s", ad.lalafo_id)
            continue
        current = unique.get(ad.lalafo_id)
        if current is None or candidate_quality(ad) > candidate_quality(current):
            unique[ad.lalafo_id] = ad
    return list(unique.values())


def minimum_price_for_rooms(rooms: str) -> int:
    return TWO_BEDROOM_MIN_PRICE if rooms == "2" else SOURCE_MIN_PRICE


def is_substandard_structure(ad: LalafoAd) -> bool:
    """Reject excluded agencies, containers and temporary housing."""
    if is_excluded_agency(ad):
        return True
    text = re.sub(
        r"[^\w]+",
        " ",
        f"{ad.source_title} {ad.source_description} {ad.source_url}".casefold().replace("ё", "е"),
    )
    blocked_terms = (
        "ищу квартиру",
        "ищем квартиру",
        "сниму квартиру",
        "снимем квартиру",
        "нужна квартира",
        "квартира нужна",
        "квартира керек",
        "батир керек",
        "үй керек",
        "уй керек",
        "квартира издейм",
        "батир издейм",
        "ищу девушку",
        "ищем девушку",
        "ищу парня",
        "ищем парня",
        "для совместного проживания",
        "совместное проживание",
        "isem odnu devusku",
        "isem devusku",
        "sovmestnogo",
        "контейнер",
        "времянка",
        "вагончик",
        "барак",
        "барачного типа",
        "модульный дом",
        "общежитие",
        "частный сектор",
        "в частном доме",
        "пристройка",
        "цокольный этаж",
        "полуподвал",
        "коридорного типа",
    )
    if re.search(r"(?:арендага|ижарага).{0,30}\bкерек\b", text) or any(term in text for term in blocked_terms) or is_lodging_listing(ad):
        return True

    params = {
        str(item.get("name") or "").casefold(): str(item.get("value") or "").strip()
        for item in ad.source_params
    }
    # Lalafo listings marked as both floor 1 and a one-floor building are
    # overwhelmingly temporary/private-yard units rather than apartments.
    building_floor_value = next(
        (
            value
            for name, value in params.items()
            if "количество этажей" in name or "этажность" in name
        ),
        "",
    )
    building_floor_match = re.search(r"\d+", building_floor_value)
    return bool(building_floor_match and int(building_floor_match.group()) <= 1)


def managed_source_to_ad(apartment, managed_ad: LalafoAd) -> LalafoAd:
    """Keep the original photos/contact while mirroring our profile price/area."""
    return apartment_to_ad(apartment).model_copy(
        update={
            "price": managed_ad.price,
            "district": managed_ad.district,
        }
    )


def choose_managed_profile_cards(
    candidates: list[LalafoAd],
    *,
    limit: int = MANAGED_PROFILE_MAX_PER_RUN,
    rng: random.Random | random.SystemRandom | None = None,
) -> list[LalafoAd]:
    """Choose a small random slice so managed-profile originals never arrive in a burst."""
    unique = deduplicate_candidates(candidates)
    if limit <= 0 or not unique:
        return []
    chooser = rng or random.SystemRandom()
    return chooser.sample(unique, k=min(limit, len(unique)))


def insert_randomly(
    cards: list[LalafoAd],
    additions: list[LalafoAd],
    *,
    rng: random.Random | random.SystemRandom | None = None,
) -> list[LalafoAd]:
    """Place isolated profile cards at unpredictable positions in a mixed batch."""
    result = list(cards)
    chooser = rng or random.SystemRandom()
    for card in additions:
        result.insert(chooser.randrange(len(result) + 1), card)
    return result


def rotate_inventory_sources(urls, *, now=None):
    """Read an explicit owner feed first and rotate the remaining routes."""
    current = now or datetime.now(timezone.utc)
    cycle = int(current.timestamp() // (3 * 60))
    agencies = [url for url in urls if "real-estate-agency" in url]
    owners = [url for url in urls if url not in agencies]
    primary_owners = [
        url for url in owners
        if "/studio/1-bedroom/owner?" in url
        and "price[from]=25000" in url
        and f"price[to]={OWNER_MAX_PRICE}" in url
    ]
    explicit = [url for url in owners if "/owner?" in url and url not in primary_owners]
    if explicit:
        primary_owners.extend(explicit[(cycle * 3 + i) % len(explicit)] for i in range(min(3, len(explicit))))
    mixed = [url for url in owners if "/owner?" not in url]
    if mixed:
        primary_owners.append(mixed[cycle % len(mixed)])
    rotating_owners = [url for url in owners if url not in primary_owners]
    ordered = list(primary_owners)
    if rotating_owners:
        offset = cycle % len(rotating_owners)
        ordered.extend(rotating_owners[offset:] + rotating_owners[:offset])
    if agencies:
        offset = cycle % len(agencies)
        ordered.extend(agencies[offset:] + agencies[:offset])
    return tuple(ordered)


def source_candidate_targets(
    pool_limit: int,
    source_count: int,
    batch_limit: int,
    owner_source_count: int | None = None,
) -> list[int]:
    """Reserve discovery capacity according to the requested seller shares."""
    if source_count <= 1:
        return [pool_limit]
    owner_source_count = min(
        source_count,
        max(1, owner_source_count if owner_source_count is not None else source_count - 1),
    )
    realtor_start = max(
        batch_limit,
        math.floor(pool_limit * (1 - REALTOR_CANDIDATE_RESERVE_SHARE)),
    )
    owner_targets = [
        max(batch_limit, math.floor(realtor_start * (index + 1) / owner_source_count))
        for index in range(owner_source_count)
    ]
    realtor_source_count = source_count - owner_source_count
    realtor_targets = [
        realtor_start
        + math.ceil((pool_limit - realtor_start) * (index + 1) / realtor_source_count)
        for index in range(realtor_source_count)
    ] if realtor_source_count else []
    return [min(pool_limit, target) for target in owner_targets + realtor_targets]


def mix_room_types(candidates: list[LalafoAd]) -> list[LalafoAd]:
    """Interleave studios, two-bedroom and one-bedroom cards without bursts."""
    queues = {
        room: [ad for ad in candidates if ad.rooms == room]
        for room in ("studio", "2", "1")
    }
    mixed: list[LalafoAd] = []
    while any(queues.values()):
        for room in ("studio", "2", "1"):
            if queues[room]:
                mixed.append(queues[room].pop(0))
    mixed.extend(ad for ad in candidates if ad.rooms not in queues)
    return mixed


async def published_two_bedrooms_today(
    sessions, *, now: datetime | None = None
) -> int:
    current = (now or datetime.now(timezone.utc)).astimezone(BISHKEK)
    start = datetime.combine(current.date(), time.min, tzinfo=BISHKEK).astimezone(
        timezone.utc
    )
    end = datetime.combine(current.date(), time.max, tzinfo=BISHKEK).astimezone(
        timezone.utc
    )
    async with sessions() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(Apartment)
                .where(
                    Apartment.publication_status == "published",
                    Apartment.rooms == "2",
                    Apartment.price >= TWO_BEDROOM_MIN_PRICE,
                    Apartment.price <= TWO_BEDROOM_MAX_PRICE,
                    Apartment.published_at.is_not(None),
                    Apartment.published_at >= start,
                    Apartment.published_at <= end,
                )
            )
            or 0
        )


def eligible_curated_apartments(
    apartments,
    published_ids: set[int],
    repostable_ids: set[int],
):
    """Exclude curated cards that were published less than six hours ago."""
    return [
        apartment
        for apartment in apartments
        if apartment.lalafo_id not in published_ids
        or apartment.lalafo_id in repostable_ids
    ]


def select_publish_batch(
    candidates: list[LalafoAd],
    limit: int,
    *,
    rank_key: Callable[[LalafoAd], tuple] = candidate_quality,
) -> list[LalafoAd]:
    """Choose from central and other districts, rotating areas within each half."""
    if limit <= 0 or not candidates:
        return []
    candidates = deduplicate_candidates(candidates)
    if not candidates:
        return []
    def diverse(items: list[LalafoAd]) -> list[LalafoAd]:
        by_district: dict[str, list[LalafoAd]] = {}
        for ad in sorted(items, key=rank_key, reverse=True):
            by_district.setdefault(normalized_district(ad.district) or "unknown", []).append(ad)
        result: list[LalafoAd] = []
        while by_district:
            for district in list(by_district):
                result.append(by_district[district].pop(0))
                if not by_district[district]:
                    del by_district[district]
        return result

    central = diverse([ad for ad in candidates if is_central_district(ad.district)])
    owner_other = diverse([ad for ad in candidates if not is_central_district(ad.district)])
    total = min(limit, len(candidates))
    central_target = min(len(central), math.ceil(total * CENTRAL_BATCH_SHARE))
    owner_target = min(len(owner_other), total - central_target)
    selected = central[:central_target]
    selected.extend(owner_other[:owner_target])

    # If either half is temporarily short, keep the run full from the other.
    if len(selected) < total:
        selected_ids = {ad.lalafo_id for ad in selected}
        owner_remainder = [
            ad for ad in owner_other if ad.lalafo_id not in selected_ids
        ]
        selected.extend(owner_remainder[: total - len(selected)])
    if len(selected) < total:
        selected_ids = {ad.lalafo_id for ad in selected}
        central_remainder = [
            ad for ad in central if ad.lalafo_id not in selected_ids
        ]
        selected.extend(central_remainder[: total - len(selected)])
    if len(selected) < total:
        selected_ids = {ad.lalafo_id for ad in selected}
        remaining = sorted(
            (ad for ad in candidates if ad.lalafo_id not in selected_ids),
            key=rank_key,
            reverse=True,
        )
        selected.extend(remaining[: total - len(selected)])
    return selected


def select_publish_batch_with_reposts(
    candidates: list[LalafoAd],
    repost_last_published_at: Mapping[int, datetime],
    limit: int,
) -> list[LalafoAd]:
    """Use fresh cards first, then fill gaps with the oldest eligible reposts."""
    if limit <= 0 or not candidates:
        return []
    candidates = deduplicate_candidates(candidates)
    repost_candidate_ids = set(repost_last_published_at)
    fresh = [ad for ad in candidates if ad.lalafo_id not in repost_candidate_ids]
    repeats = [ad for ad in candidates if ad.lalafo_id in repost_candidate_ids]
    selected = select_publish_batch(fresh, min(len(fresh), limit))
    repeat_limit = min(
        MAX_REPOSTS_PER_RUN,
        len(repeats),
        max(0, limit - len(selected)),
    )
    if repeat_limit:
        far_future = datetime.max.replace(tzinfo=timezone.utc)

        def oldest_first(ad: LalafoAd) -> tuple:
            published_at = repost_last_published_at.get(ad.lalafo_id, far_future)
            if published_at.tzinfo is None:
                published_at = published_at.replace(tzinfo=timezone.utc)
            return (-published_at.timestamp(), *candidate_quality(ad))

        selected.extend(
            select_publish_batch(repeats, repeat_limit, rank_key=oldest_first)
        )
    return mix_prices(selected)


def select_owners_then_realtors(
    candidates: list[LalafoAd],
    limit: int,
) -> list[LalafoAd]:
    """Use ordinary authors first and fill remaining slots with agents."""
    if limit <= 0:
        return []
    eligible = deduplicate_candidates(
        [ad for ad in candidates if listing_policy_eligible(ad) and not is_excluded_agency(ad)]
    )
    normal = [ad for ad in eligible if ad.seller_type == "owner" and ad.owner_listing]
    agents = [ad for ad in eligible if ad.seller_type == "realtor"]
    selected = select_publish_batch_with_reposts(normal, {}, limit)
    selected += select_publish_batch_with_reposts(agents, {}, limit - len(selected))
    return selected


async def run(
    *,
    discovery_only: bool = False,
    candidate_pool_limit_override: int | None = None,
    include_telegram_sources: bool = True,
    discovery_stats: dict[str, Any] | None = None,
    collection_budget_seconds: float | None = None,
) -> int:
    collection_started = asyncio.get_running_loop().time()
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    state = PostedState.load(settings.posted_state_path)
    # Product-level source limits deliberately ignore stale cloud overrides.
    # Test mode remains one-card-only, while production always has room for
    # the requested expanded mixed batch.
    limit = 1 if settings.test_mode else SOURCE_MAX_POSTS_PER_RUN
    # The unfiltered source is large. Inspect several pages so central bargains
    # can outrank nearer but weaker results from the first page.
    candidate_pool_limit = (
        max(1, candidate_pool_limit_override)
        if candidate_pool_limit_override is not None
        else (
            120
            if discovery_only
            else max(limit, min(limit * 15, MAX_CANDIDATE_POOL))
        )
    )
    candidates = []
    candidate_ids: set[int] = set()
    curated_ids: set[int] = set()
    managed_profile_ids: set[int] = set()
    managed_sources = []
    repost_candidate_ids: set[int] = set()
    repost_last_published_at: dict[int, datetime] = {}
    direct_priority_count = 0
    detail_cache: dict[int, LalafoAd | None] = {}
    persisted_catalog_ids: set[int] = set()

    engine = None
    apartments = None
    token = ""
    callback_secret = ""
    if not settings.dry_run:
        from app.database import create_engine_and_session, init_db
        from app.payments.repository import ApartmentRepository

        if not discovery_only:
            try:
                token = settings.require_bot_token()
                callback_secret = settings.require_callback_secret()
            except RuntimeError as exc:
                logger.error("Production configuration is incomplete: %s", exc)
                return 2
        database_url = settings.database_url
        if discovery_only and database_url.startswith("sqlite"):
            # The always-on link bot and the inventory collector start together.
            # Give discovery its own SQLite file so concurrent schema setup and
            # writes cannot lock the bot database.
            database_url = "sqlite:///data/collector.db"
        engine, sessions = create_engine_and_session(database_url)
        try:
            await init_db(engine)
        except Exception as exc:
            logger.error("Database initialization failed safely: %s", type(exc).__name__)
            await engine.dispose()
            return 2
        apartments = ApartmentRepository(sessions)
        curated_apartments = await apartments.curated_rotation_apartments(
            CURATED_ROTATION_SPECS
        )
        curated_apartments.extend(
            await apartments.curated_rotation_apartments_by_ids(
                CURATED_ROTATION_LALAFO_IDS
            )
        )
        managed_sources = await apartments.managed_lalafo_sources()
        curated_apartments = list(
            {item.lalafo_id: item for item in curated_apartments}.values()
        )
        curated_apartments = [
            item
            for item in curated_apartments
            if not is_permanently_excluded(item.lalafo_id)
        ]
        available_curated_count = len(curated_apartments)
        all_curated_ids = [item.lalafo_id for item in curated_apartments]
        published_curated_ids = await apartments.published_lalafo_ids(
            all_curated_ids
        )
        curated_apartments = eligible_curated_apartments(
            curated_apartments,
            published_curated_ids,
            set(),
        )
        candidates.extend(apartment_to_ad(item) for item in curated_apartments)
        curated_ids = {item.lalafo_id for item in curated_apartments}
        candidate_ids.update(curated_ids)
        missing_curated = len(CURATED_ROTATION_SPECS) - available_curated_count
        if missing_curated:
            logger.warning(
                "Curated rotation is missing %d/%d source apartments; "
                "the regular batch will continue safely",
                missing_curated,
                len(CURATED_ROTATION_SPECS),
            )
        else:
            logger.info(
                "Curated hourly rotation loaded: %s",
                ", ".join(str(item.lalafo_id) for item in curated_apartments),
            )

    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            LalafoClient(
                timeout=min(8.0, settings.http_timeout_seconds) if collection_budget_seconds else settings.http_timeout_seconds,
                max_retries=min(1, settings.http_max_retries) if collection_budget_seconds else settings.http_max_retries,
                proxy_url=settings.lalafo_proxy_url,
            )
        )
        detail_clients = [
            await stack.enter_async_context(
                LalafoClient(
                    timeout=min(8.0, settings.http_timeout_seconds) if collection_budget_seconds else settings.http_timeout_seconds,
                    max_retries=min(1, settings.http_max_retries) if collection_budget_seconds else settings.http_max_retries,
                    proxy_url=settings.lalafo_proxy_url,
                )
            )
            for _ in range(max(1, min(12, settings.apartment_detail_concurrency)))
        ]
        # Ads on our own Lalafo profile intentionally hide/replace the source
        # contact. Restore the original card, but mirror the live profile price
        # and district exactly. Payment-waiting account ads use the terms
        # explicitly observed in the authenticated account page.
        for managed_source in managed_sources:
            source = managed_source.apartment
            if is_permanently_excluded(source.lalafo_id):
                continue
            if state.contains(source.lalafo_id):
                continue
            if apartments is not None:
                published_source_ids = await apartments.published_lalafo_ids(
                    [source.lalafo_id]
                )
                if source.lalafo_id in published_source_ids:
                    continue
            managed_url = managed_source.managed_lalafo_ad_url
            if not managed_url and managed_source.managed_lalafo_ad_id:
                managed_url = (
                    "https://lalafo.kg/bishkek/ads/"
                    f"managed-id-{managed_source.managed_lalafo_ad_id}"
                )
            if not managed_url:
                continue
            term_override = MANAGED_PROFILE_TERM_OVERRIDES.get(
                managed_source.managed_lalafo_ad_id or 0
            )
            try:
                managed_ad = await client.detail(managed_url)
            except (LalafoError, LalafoParseError, ValueError) as exc:
                if term_override is None:
                    logger.info(
                        "Skipping inactive managed profile ad source_id=%s error=%s",
                        source.lalafo_id,
                        type(exc).__name__,
                    )
                    continue
                logger.info(
                    "Using account-visible terms for managed ad id=%s",
                    managed_source.managed_lalafo_ad_id,
                )
                merged_ad = apartment_to_ad(source).model_copy(
                    update={
                        "price": term_override[0],
                        "district": term_override[1],
                    }
                )
            else:
                merged_ad = managed_source_to_ad(source, managed_ad)
                if term_override is not None:
                    merged_ad = merged_ad.model_copy(
                        update={
                            "price": term_override[0],
                            "district": term_override[1],
                        }
                    )
            allowed, reason = is_allowed(
                merged_ad,
                city=settings.city,
                max_price=SOURCE_MAX_PRICE,
                rooms=SOURCE_ALLOWED_ROOMS,
            )
            if not allowed or merged_ad.price < max(
                settings.min_price,
                minimum_price_for_rooms(merged_ad.rooms),
            ):
                logger.info(
                    "Skipping managed profile source id=%s reason=%s",
                    source.lalafo_id,
                    reason if not allowed else "min_price",
                )
                continue
            if len(merged_ad.photo_urls) < SOURCE_MIN_PHOTOS:
                continue
            if not merged_ad.no_subletting or is_substandard_structure(merged_ad):
                continue
            duplicate_ids = (
                await apartments.duplicate_candidate_ids([merged_ad])
                if apartments is not None
                else set()
            )
            if source.lalafo_id in duplicate_ids:
                continue
            candidates.append(merged_ad)
            candidate_ids.add(source.lalafo_id)
            curated_ids.add(source.lalafo_id)
            managed_profile_ids.add(source.lalafo_id)
        logger.info(
            "Active managed-profile originals eligible for random rotation: %d",
            len(managed_profile_ids),
        )

        # Operator-supplied cards are fetched directly so they do not depend on
        # their position in Lalafo search results. Normal published-ID and
        # fingerprint/phone checks still make every card strictly one-time.
        for priority_url, district_label in PRIORITY_AD_SPECS:
            match = re.search(r"-id-(\d+)(?:[/?#]|$)", priority_url)
            if match is None:
                logger.warning("Skipping malformed priority URL: %s", priority_url)
                continue
            priority_id = int(match.group(1))
            if is_permanently_excluded(priority_id) or state.contains(priority_id):
                continue
            if apartments is not None and priority_id in await apartments.published_lalafo_ids(
                [priority_id]
            ):
                continue
            try:
                priority_ad = await client.detail(priority_url)
            except (LalafoError, LalafoParseError, ValueError) as exc:
                logger.warning(
                    "Skipping unavailable priority ad id=%s error=%s",
                    priority_id,
                    type(exc).__name__,
                )
                continue
            term_override = PRIORITY_TERM_OVERRIDES.get(priority_id)
            if term_override is not None:
                priority_ad = priority_ad.model_copy(
                    update={"price": term_override[0], "district": term_override[1]}
                )
            allowed, reason = is_allowed(
                priority_ad,
                city=settings.city,
                max_price=SOURCE_MAX_PRICE,
                rooms=SOURCE_ALLOWED_ROOMS,
            )
            if not allowed:
                logger.info("Skipping priority ad id=%s reason=%s", priority_id, reason)
                continue
            if priority_ad.price < max(
                settings.min_price,
                minimum_price_for_rooms(priority_ad.rooms),
            ):
                logger.info("Skipping priority ad id=%s reason=min_price", priority_id)
                continue
            if not priority_ad.no_subletting:
                logger.info("Skipping priority ad id=%s reason=shared_housing", priority_id)
                continue
            if is_substandard_structure(priority_ad):
                logger.info("Skipping priority ad id=%s reason=substandard_structure", priority_id)
                continue
            priority_ad = priority_ad.model_copy(update={"district": district_label})
            duplicate_ids = (
                await apartments.duplicate_candidate_ids([priority_ad])
                if apartments is not None
                else set()
            )
            if priority_id in duplicate_ids:
                continue
            candidates.append(priority_ad)
            candidate_ids.add(priority_id)
            curated_ids.add(priority_id)
            direct_priority_count += 1
            # Persist each fresh direct card immediately instead of waiting
            # for every priority URL and the complete catalogue crawl.
            if discovery_only:
                assert apartments is not None
                from app.inventory import InventoryRepository

                await apartments.upsert_discovered(
                    priority_ad, discovery_priority=True
                )
                if discovery_stats is not None:
                    discovery_stats["stored"] = discovery_stats.get("stored", 0) + 1
                early_queued = await InventoryRepository(sessions).schedule_period()
                logger.info(
                    "Priority inventory scheduled immediately: id=%s queued=%d",
                    priority_id,
                    early_queued,
                )

        telegram_ads = await fetch_telegram_apartments(
            settings.telegram_source_channels if include_telegram_sources else (),
            timeout=settings.http_timeout_seconds,
        )
        if telegram_ads:
            telegram_duplicate_ids = (
                await apartments.duplicate_candidate_ids(telegram_ads)
                if apartments is not None
                else set()
            )
            published_telegram_ids = (
                await apartments.published_lalafo_ids(
                    [ad.lalafo_id for ad in telegram_ads]
                )
                if apartments is not None
                else set()
            )
            for telegram_ad in telegram_ads:
                if (
                    telegram_ad.lalafo_id in candidate_ids
                    or telegram_ad.lalafo_id in telegram_duplicate_ids
                    or telegram_ad.lalafo_id in published_telegram_ids
                    or state.contains(telegram_ad.lalafo_id, ad_fingerprint(telegram_ad))
                ):
                    continue
                if telegram_ad.rooms == "shared":
                    continue
                allowed, _ = is_allowed(
                    telegram_ad,
                    city=settings.city,
                    max_price=SOURCE_MAX_PRICE,
                    rooms=SOURCE_ALLOWED_ROOMS,
                )
                if not allowed or telegram_ad.price < max(
                    settings.min_price,
                    minimum_price_for_rooms(telegram_ad.rooms),
                ):
                    continue
                if (
                    len(telegram_ad.photo_urls) < SOURCE_MIN_PHOTOS
                    or not telegram_ad.no_subletting
                    or is_substandard_structure(telegram_ad)
                    or not listing_policy_eligible(telegram_ad)
                ):
                    continue
                candidates.append(telegram_ad)
                candidate_ids.add(telegram_ad.lalafo_id)
            logger.info(
                "Telegram channel discovery eligible=%d fetched=%d",
                sum(ad.lalafo_id in candidate_ids for ad in telegram_ads),
                len(telegram_ads),
            )

        telegram_urls = await fetch_lalafo_urls(
            settings.telegram_source_channels if include_telegram_sources else (), timeout=settings.http_timeout_seconds
        )
        for telegram_url in telegram_urls:
            match = re.search(r"-id-(\d+)", telegram_url)
            if match is None:
                continue
            telegram_id = int(match.group(1))
            if telegram_id in candidate_ids or is_permanently_excluded(telegram_id) or state.contains(telegram_id):
                continue
            if apartments is not None and telegram_id in await apartments.published_lalafo_ids([telegram_id]):
                continue
            try:
                telegram_ad = await client.detail(telegram_url)
            except (LalafoError, LalafoParseError, ValueError):
                continue
            allowed, _ = is_allowed(telegram_ad, city=settings.city, max_price=SOURCE_MAX_PRICE, rooms=SOURCE_ALLOWED_ROOMS)
            if not allowed or telegram_ad.price < max(settings.min_price, minimum_price_for_rooms(telegram_ad.rooms)):
                continue
            if (len(telegram_ad.photo_urls) < SOURCE_MIN_PHOTOS
                    or not telegram_ad.no_subletting
                    or is_substandard_structure(telegram_ad)
                    or not listing_policy_eligible(telegram_ad)):
                continue
            if apartments is not None and telegram_id in await apartments.duplicate_candidate_ids([telegram_ad]):
                continue
            candidates.append(telegram_ad)
            candidate_ids.add(telegram_id)

        # Publish newly supplied cards and active originals from our own Lalafo
        # profile immediately. Once their source IDs are durable, later cycles
        # skip them and resume the full automatic catalogue search.
        if discovery_only:
            search_urls = rotate_inventory_sources(INVENTORY_SEARCH_URLS)
        elif direct_priority_count or managed_profile_ids:
            candidate_pool_limit = len(candidates)
            search_urls = (DEFAULT_SEARCH_URL,)
        else:
            search_urls = (DEFAULT_SEARCH_URL, *ADDITIONAL_SEARCH_URLS)
        search_index = 0
        search_url = search_urls[search_index]
        source_targets = source_candidate_targets(
            candidate_pool_limit,
            len(search_urls),
            limit,
            owner_source_count=(
                sum("real-estate-agency" not in url for url in search_urls)
                if discovery_only else min(2, len(search_urls))
            ),
        )
        source_candidate_limit = source_targets[search_index]
        page_number = 1
        # Always inspect at least one page from each operator-approved source.
        # Once the shared pool is full, move to the next source for one page
        # instead of spending the whole cycle on the first, larger query.
        # Split the remaining crawl time after preparation between seller feeds.
        search_started = asyncio.get_running_loop().time()
        owner_count = sum("real-estate-agency" not in url for url in search_urls) if discovery_only else 0
        while len(candidates) < candidate_pool_limit or search_index < len(search_urls) - 1:
            next_index, remaining = crawl_source_budget(
                started_at=collection_started, search_started_at=search_started,
                now=asyncio.get_running_loop().time(),
                seconds=collection_budget_seconds, source_index=search_index,
                owner_count=owner_count, source_count=len(search_urls),
                owner_candidates=sum(ad.seller_type == 'owner' for ad in candidates))
            if next_index != search_index:
                search_index = next_index
                search_url = search_urls[search_index]
                source_candidate_limit = source_targets[search_index]
                page_number = 1
                if discovery_stats is not None:
                    discovery_stats["owner_budget_exhausted"] = True
                    discovery_stats["realtor_fallback_started"] = True
            if remaining <= 0:
                if discovery_stats is not None:
                    discovery_stats["budget_exhausted"] = True
                logger.info("Source crawl budget reached; finishing durable partial inventory")
                break
            try:
                async with asyncio.timeout(min(20.0, remaining)):
                    page = await client.search(search_url, page=page_number)
            except (LalafoError, LalafoParseError, TimeoutError) as exc:
                if discovery_stats is not None:
                    discovery_stats["last_source_error"] = {
                        "type": type(exc).__name__,
                        "http_status": getattr(exc, "status_code", None),
                    }
                search_index += 1
                if search_index < len(search_urls):
                    logger.warning(
                        "Lalafo source %d failed on page %d; trying fallback "
                        "source %d: %s",
                        search_index,
                        page_number,
                        search_index + 1,
                        exc,
                    )
                    search_url = search_urls[search_index]
                    source_candidate_limit = source_targets[search_index]
                    page_number = 1
                    continue
                if candidates:
                    logger.warning(
                        "Final realtor source failed after %d durable candidates; "
                        "publishing the partial batch",
                        len(candidates),
                    )
                    break
                logger.error(
                    "All owner and realtor sources are temporarily unavailable; "
                    "deferring publication without an operator alert: %s",
                    exc,
                )
                if engine is not None:
                    await engine.dispose()
                # A blocked/temporarily unavailable catalogue is not a broken
                # publisher. In discovery mode signal the retryable shortage;
                # the orchestrator records it without sending an admin alert.
                return 2 if discovery_only else 0
            if page_number == 1:
                logger.info("Lalafo source search found %d advertisements", page.total)
            if discovery_stats is not None:
                discovery_stats["search_pages"] = discovery_stats.get("search_pages", 0) + 1
                discovery_stats["search_results"] = discovery_stats.get("search_results", 0) + len(page.items)
                if '/owner?' in search_url:
                    discovery_stats["owner_search_pages"] = discovery_stats.get("owner_search_pages", 0) + 1
                if 'real-estate-agency' in search_url:
                    discovery_stats["realtor_search_pages"] = discovery_stats.get("realtor_search_pages", 0) + 1
            if not page.items:
                search_index += 1
                if search_index >= len(search_urls):
                    break
                search_url = search_urls[search_index]
                source_candidate_limit = source_targets[search_index]
                page_number = 1
                logger.info(
                    "Current source has no more matches; trying fallback source %d",
                    search_index + 1,
                )
                continue
            page.items.sort(
                key=lambda item: item.updated_at.timestamp() if item.updated_at else 0,
                reverse=True,
            )
            published_ids = (
                await apartments.published_lalafo_ids(
                    [item.lalafo_id for item in page.items]
                )
                if apartments is not None
                else set()
            )
            repostable_publications = (
                await apartments.repostable_lalafo_publications(
                    [item.lalafo_id for item in page.items], after_hours=SOURCE_REPOST_AFTER_HOURS
                ) if apartments is not None and not discovery_only else {}
            )
            repostable_ids = set(repostable_publications)
            repost_last_published_at.update(repostable_publications)
            detail_search_ads = []
            for search_ad in page.items:
                if is_permanently_excluded(search_ad.lalafo_id):
                    logger.info(
                        "Skipping permanently excluded source ad id=%s",
                        search_ad.lalafo_id,
                    )
                    continue
                is_repost = search_ad.lalafo_id in repostable_ids
                if state.contains(search_ad.lalafo_id) and not is_repost:
                    continue
                if search_ad.lalafo_id in published_ids and not is_repost:
                    continue
                if search_ad.currency and search_ad.currency.upper() != "KGS":
                    continue
                if search_ad.price and not (
                    max(settings.min_price, SOURCE_MIN_PRICE)
                    <= search_ad.price
                    <= SOURCE_MAX_PRICE
                ):
                    continue
                detail_search_ads.append(search_ad)

            detail_index, remaining = crawl_source_budget(
                started_at=collection_started, search_started_at=search_started,
                now=asyncio.get_running_loop().time(),
                seconds=collection_budget_seconds, source_index=search_index,
                owner_count=owner_count, source_count=len(search_urls),
                owner_candidates=sum(ad.seller_type == 'owner' for ad in candidates))
            if detail_index != search_index:
                continue
            details = await fetch_detail_batch(detail_search_ads, detail_clients, cache=detail_cache,
                                               batch_timeout_seconds=max(0.001, min(45.0, remaining)))
            if discovery_only:
                details = [
                    (search_ad, ad.model_copy(update={"photo_urls": search_ad.photo_urls}))
                    if ad is not None and ad.lalafo_id == search_ad.lalafo_id
                    and not ad.photo_urls and search_ad.photo_urls
                    else (search_ad, ad)
                    for search_ad, ad in details
                ]
            parsed_ads = [ad for _, ad in details if ad is not None]
            if discovery_stats is not None:
                discovery_stats['detail_candidates'] = discovery_stats.get('detail_candidates', 0) + len(details)
                discovery_stats['details_parsed'] = discovery_stats.get('details_parsed', 0) + len(parsed_ads)
            duplicate_ids = (
                await apartments.duplicate_candidate_ids(parsed_ads,
                    repost_before=(datetime.now(timezone.utc) - timedelta(hours=SOURCE_REPOST_AFTER_HOURS))
                    if not discovery_only else None)
                if apartments is not None
                else set()
            )
            blocked_ids = set()
            if discovery_only:
                from app.inventory import InventoryRepository

                inventory = InventoryRepository(sessions)
                blocked_ids = await inventory.blocked_discovery_ids(parsed_ads)
                if discovery_stats is not None:
                    discovery_stats["blocked_stock"] = discovery_stats.get("blocked_stock", 0) + len(blocked_ids)
            stored_this_page = 0
            for search_ad, ad in details:
                if len(candidates) >= source_candidate_limit:
                    break
                if ad is None:
                    continue
                if is_permanently_excluded(ad.lalafo_id):
                    logger.info("Skipping permanently excluded ad id=%s", ad.lalafo_id)
                    continue
                if ad.lalafo_id in curated_ids:
                    continue
                if ad.lalafo_id in candidate_ids:
                    logger.info("Skipping same-cycle duplicate id=%s", ad.lalafo_id)
                    continue
                is_repost = search_ad.lalafo_id in repostable_ids
                allowed, reason = is_allowed(
                    ad,
                    city=settings.city,
                    max_price=SOURCE_MAX_PRICE,
                    rooms=SOURCE_ALLOWED_ROOMS,
                )
                if not allowed:
                    if discovery_stats is not None:
                        rejected = discovery_stats.setdefault('rejected', {})
                        rejected[reason] = rejected.get(reason, 0) + 1
                    logger.info("Skipping ad id=%s reason=%s", ad.lalafo_id, reason)
                    continue
                if ad.price < max(settings.min_price, minimum_price_for_rooms(ad.rooms)):
                    logger.info("Skipping ad id=%s reason=min_price", ad.lalafo_id)
                    continue
                if len(ad.photo_urls) < max(SOURCE_MIN_PHOTOS, int(discovery_only)):
                    if discovery_stats is not None:
                        rejected = discovery_stats.setdefault("rejected", {})
                        rejected["too_few_photos"] = rejected.get("too_few_photos", 0) + 1
                    logger.info(
                        "Skipping ad id=%s reason=too_few_photos count=%d",
                        ad.lalafo_id,
                        len(ad.photo_urls),
                    )
                    continue
                if not ad.no_subletting:
                    logger.info(
                        "Skipping ad id=%s reason=shared_housing",
                        ad.lalafo_id,
                    )
                    continue
                if is_substandard_structure(ad):
                    logger.info(
                        "Skipping ad id=%s reason=substandard_structure",
                        ad.lalafo_id,
                    )
                    continue
                if discovery_only and not matches_owner_route(search_url, ad):
                    continue
                if discovery_only and ad.seller_type not in {"owner", "realtor"}:
                    if discovery_stats is not None:
                        rejected = discovery_stats.setdefault("rejected", {})
                        rejected["unknown_seller"] = rejected.get("unknown_seller", 0) + 1
                    continue
                if not listing_policy_eligible(ad):
                    if discovery_stats is not None:
                        rejected = discovery_stats.setdefault('rejected', {})
                        rejected['seller_policy'] = rejected.get('seller_policy', 0) + 1
                    logger.info(
                        "Skipping ad id=%s reason=seller_policy", ad.lalafo_id
                    )
                    continue
                if state.contains(ad.lalafo_id, ad_fingerprint(ad)) and not is_repost:
                    continue
                if ad.lalafo_id in blocked_ids or ad.lalafo_id in duplicate_ids:
                    logger.info("Skipping DB duplicate id=%s", ad.lalafo_id)
                    continue
                candidates.append(ad)
                candidate_ids.add(ad.lalafo_id)
                if discovery_only:
                    # Make every fresh eligible search result available to the
                    # minute dispatcher immediately. The rest of the source
                    # crawl may continue without delaying Telegram delivery.
                    assert apartments is not None
                    from app.inventory import InventoryRepository

                    await apartments.upsert_discovered(ad)
                    persisted_catalog_ids.add(ad.lalafo_id)
                    stored_this_page += 1
                    if discovery_stats is not None:
                        discovery_stats["stored"] = discovery_stats.get("stored", 0) + 1
                        discovery_stats["owner_candidates"] = discovery_stats.get("owner_candidates", 0) + int(
                            ad.owner_listing and ad.seller_type == 'owner'
                        )
                        discovery_stats['realtor_candidates'] = discovery_stats.get('realtor_candidates', 0) + int(ad.seller_type == 'realtor')
                if is_repost:
                    repost_candidate_ids.add(ad.lalafo_id)
            if discovery_only and stored_this_page:
                # One queue rebuild per detail batch, not per listing.
                await inventory.schedule_period()
            if len(candidates) >= source_candidate_limit:
                search_index += 1
                if search_index >= len(search_urls):
                    break
                search_url = search_urls[search_index]
                source_candidate_limit = source_targets[search_index]
                page_number = 1
                logger.info("Switching to supplementary Lalafo source %d", search_index + 1)
                continue
            if page_number >= min(
                page.page_count,
                SOURCE_MAX_SEARCH_PAGES,
            ):
                search_index += 1
                if search_index >= len(search_urls):
                    break
                search_url = search_urls[search_index]
                source_candidate_limit = source_targets[search_index]
                page_number = 1
                logger.info("Switching to supplementary Lalafo source %d", search_index + 1)
                continue
            page_number += 1

    if discovery_only:
        assert apartments is not None
        from app.inventory import InventoryRepository

        inventory_candidates = [
            ad for ad in deduplicate_candidates(candidates)
            if ad.lalafo_id in managed_profile_ids
            or ad.lalafo_id in curated_ids
            or listing_policy_eligible(ad)
        ][:240]
        if discovery_stats is not None:
            discovery_stats["stored"] = len(inventory_candidates)
        if (
            settings.lalafo_relay_url.strip()
            and settings.lalafo_relay_secret.strip()
        ):
            async with httpx.AsyncClient(timeout=90.0) as relay_client:
                response = await relay_client.post(
                    settings.lalafo_relay_url.rstrip("/") + "/internal/lalafo/ingest",
                    headers={"X-Lalafo-Relay-Secret": settings.lalafo_relay_secret},
                    json={
                        "ads": [ad.model_dump(mode="json") for ad in inventory_candidates]
                    },
                )
                response.raise_for_status()
            logger.info(
                "Relayed remote Lalafo inventory stored=%d",
                len(inventory_candidates),
            )
            if engine is not None:
                await engine.dispose()
            return 0
        priority_ids = managed_profile_ids | curated_ids
        for ad in inventory_candidates:
            if ad.lalafo_id in persisted_catalog_ids:
                continue
            await apartments.upsert_discovered(
                ad, discovery_priority=ad.lalafo_id in priority_ids
            )
        queued = await InventoryRepository(sessions).schedule_period()
        logger.info(
            "Inventory discovery stored=%d queued=%d",
            len(inventory_candidates),
            queued,
        )
        if engine is not None:
            await engine.dispose()
        return 0

    managed_profile_candidates = [
        ad
        for ad in candidates
        if ad.lalafo_id in managed_profile_ids and ad.rooms in SOURCE_ALLOWED_ROOMS
    ]
    curated_candidates = [
        ad
        for ad in candidates
        if ad.lalafo_id in curated_ids
        and ad.lalafo_id not in managed_profile_ids
        and ad.rooms in SOURCE_ALLOWED_ROOMS
    ]
    regular_candidates = [
        ad for ad in candidates if ad.lalafo_id not in curated_ids
    ]
    managed_profile_cards = choose_managed_profile_cards(
        managed_profile_candidates,
        limit=min(MANAGED_PROFILE_MAX_PER_RUN, limit),
    )
    profile_cards = deduplicate_candidates(curated_candidates)[
        : max(0, limit - len(managed_profile_cards))
    ]
    owner_middle = select_owners_then_realtors(
        [ad for ad in regular_candidates if ad.rooms in SOURCE_ALLOWED_ROOMS],
        max(
            0,
            limit
            - len(profile_cards)
            - len(managed_profile_cards),
        ),
    )
    candidates = insert_randomly(
        mix_room_types(owner_middle + profile_cards),
        managed_profile_cards,
    )
    repost_candidate_ids.intersection_update(ad.lalafo_id for ad in candidates)
    central_count = sum(is_central_district(ad.district) for ad in candidates)
    central_percent = round(central_count * 100 / len(candidates)) if candidates else 0
    owner_other_count = sum(
        not is_central_district(ad.district) for ad in candidates
    )
    owner_other_percent = (
        round(owner_other_count * 100 / len(candidates)) if candidates else 0
    )
    logger.info(
        "Central-district share: %d/%d (%d%%), target=%d%%",
        central_count,
        len(candidates),
        central_percent,
        round(CENTRAL_BATCH_SHARE * 100),
    )
    logger.info(
        "Other-district share: %d/%d (%d%%), target=%d%%",
        owner_other_count,
        len(candidates),
        owner_other_percent,
        round(OWNER_OTHER_BATCH_SHARE * 100),
    )
    logger.info("Eligible photo-prioritized apartments selected: %d", len(candidates))
    for ad in candidates:
        logger.info(
            "Candidate id=%s rooms=%s city=%s district=%s price=%s deposit=%s photos=%s phone=%s",
            ad.lalafo_id,
            ad.rooms,
            ad.city,
            ad.district or "-",
            ad.price,
            ad.deposit if ad.deposit is not None else "-",
            len(ad.photo_urls),
            mask_phone(ad.phone),
        )
        logger.info("Telegram preview:\n%s", format_apartment(ad))

    if settings.dry_run:
        logger.info("DRY_RUN enabled: Telegram, database and state were not changed")
        return 0
    if not candidates:
        if engine is not None:
            await engine.dispose()
        return 0

    # Keep DRY_RUN lightweight enough for free 512 MB services. These modules
    # are needed only when a real Telegram/database publication is requested.
    from aiogram import Bot

    from app.security import TokenSigner
    from app.telegram.publisher import TelegramPublishAmbiguousError, TelegramPublishError, TelegramPublisher

    assert engine is not None
    assert apartments is not None
    signer = TokenSigner(callback_secret)
    bot = Bot(token=token)
    publisher = TelegramPublisher(
        bot,
        chat_id=settings.telegram_group_id,
        signer=signer,
        bot_username=settings.telegram_bot_username,
        support_url=settings.support_bot_url,
        max_photos=settings.max_photos_per_apartment,
    )
    published = 0
    publish_failures = 0
    publish_semaphore = asyncio.Semaphore(
        max(1, min(5, settings.apartment_publish_concurrency))
    )

    async def publish_one(ad: LalafoAd) -> tuple[LalafoAd, int | None, bool]:
        async with publish_semaphore:
            if (
                await apartments.is_duplicate(ad)
                and ad.lalafo_id not in repost_candidate_ids
            ):
                logger.info("Skipping DB duplicate id=%s", ad.lalafo_id)
                return ad, None, False
            apartment = await apartments.upsert_discovered(ad)
            if apartment.publication_status == 'uncertain':
                logger.warning('Skipping unacknowledged Telegram send pending reconciliation')
                return ad, None, True
            try:
                message = await publisher.publish(apartment.id, ad)
            except (TelegramPublishAmbiguousError, asyncio.CancelledError) as exc:
                await apartments.mark_publication_uncertain(apartment.id)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                logger.warning('Telegram send requires reconciliation for id=%s', ad.lalafo_id)
                return ad, None, True
            except TelegramPublishError as exc:
                logger.error("Publish failed for id=%s: %s", ad.lalafo_id, exc)
                return ad, None, True
            for attempt in range(5):
                try:
                    await apartments.mark_published(
                        apartment.id,
                        chat_id=settings.telegram_group_id,
                        message_id=message.message_id,
                    )
                    return ad, message.message_id, False
                except Exception:
                    if attempt == 4:
                        logger.exception(
                            "Database acknowledgement permanently failed for id=%s",
                            ad.lalafo_id,
                        )
                        return ad, None, True
                    wait_seconds = 2**attempt
                    logger.warning(
                        "Database acknowledgement failed for id=%s; retrying in %ds",
                        ad.lalafo_id,
                        wait_seconds,
                    )
                    await asyncio.sleep(wait_seconds)
        return ad, None, True

    try:
        results = []
        for index, ad in enumerate(candidates):
            result = await publish_one(ad)
            results.append(result)
            if result[1] is not None and index < len(candidates) - 1:
                logger.info(
                    "Waiting %d seconds before the next Telegram card",
                    SOURCE_PUBLISH_SPACING_SECONDS,
                )
                await asyncio.sleep(SOURCE_PUBLISH_SPACING_SECONDS)
        for ad, message_id, failed in results:
            if failed:
                publish_failures += 1
            elif message_id is not None:
                state.add(ad, telegram_message_id=message_id)
                published += 1
    finally:
        await bot.session.close()
        await engine.dispose()
    if published:
        state.prune(settings.state_retention_days)
        state.save()
    logger.info("Published apartments: %d", published)
    if candidates and published == 0 and publish_failures:
        logger.error(
            "All %d Telegram publications failed; requesting a full-cycle retry",
            publish_failures,
        )
        return 2
    if publish_failures:
        logger.warning(
            "Partial Telegram delivery: published=%d failed=%d; failed cards remain retryable",
            published,
            publish_failures,
        )
    return 0


def main() -> None:
    # Direct/legacy invocations are discovery-only. Telegram delivery belongs
    # exclusively to the durable one-card queue publisher.
    raise SystemExit(asyncio.run(run(discovery_only=True)))


if __name__ == "__main__":
    main()
