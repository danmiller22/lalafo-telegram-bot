from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import httpx

from aiogram import Bot

from app.public_sources import PREFIXES as PUBLIC_SITE_PREFIXES
from app.config import get_settings
from app.database import create_engine_and_session, init_db
from app.inventory import InventoryRepository, REPOST_AFTER_HOURS, as_utc, publication_day_start
from app.promotions import PUBLIC_REPEAT_PRICES, REQUESTED_WINDOW_PREFIX, requested_repeat_gap, requested_send_allowed
from app.lalafo.client import LalafoClient, LalafoError, LalafoNotFound
from app.lalafo.parser import LalafoParseError, is_allowed, parse_detail_data
from app.payments.repository import ApartmentRepository
from app.security import TokenSigner
from app.lalafo.exclusions import is_excluded_agency, is_permanently_excluded
from app.telegram.publisher import TelegramPublishAmbiguousError, TelegramPublishError, TelegramPublisher
from app.telegram.formatting import is_supported_source
from app.listing_policy import listing_policy_eligible
from app.shared_housing import SHARED_ROOMS
from scripts.scrape_publish import (
    SOURCE_ALLOWED_ROOMS,
    SOURCE_MAX_PRICE,
    SOURCE_MIN_PHOTOS,
    apartment_to_ad,
    is_substandard_structure,
    minimum_price_for_rooms,
)


logger = logging.getLogger(__name__)
PUBLIC_DETAIL_REFRESH_SECONDS = 50.0
ITEM_PUBLISH_TIMEOUT_SECONDS = 60.0
# Bound one hosted tick so a run cannot spend many minutes walking stale
# Lalafo rows. The next minute resumes from the durable queue.
MAX_TERMINAL_SKIPS_PER_RUN = 12
STORED_FALLBACK_MAX_AGE_HOURS = 30 * 24


def _valid(ad, settings, *, allow_chat_contact=False) -> tuple[bool, str]:
    if is_permanently_excluded(ad.lalafo_id):
        return False, "permanently_excluded"
    if not is_supported_source(ad):
        return False, "unsupported_source"
    if is_excluded_agency(ad):
        return False, "excluded_agency"
    if ad.rooms == SHARED_ROOMS:
        return False, "shared_disabled"
    allowed, reason = is_allowed(
        ad,
        city=settings.city,
        max_price=SOURCE_MAX_PRICE,
        rooms=SOURCE_ALLOWED_ROOMS,
    )
    if not allowed and not (allow_chat_contact and reason == 'phone'):
        return False, reason
    if ad.price < max(25_000, settings.min_price, minimum_price_for_rooms(ad.rooms)):
        return False, "min_price"
    if not ad.district and ad.price < 25_000:
        return False, "missing_district_below_25000"
    if len(ad.photo_urls) < SOURCE_MIN_PHOTOS:
        return False, "too_few_photos"
    if not ad.no_subletting:
        return False, "shared_housing"
    if is_substandard_structure(ad):
        return False, "substandard_structure"
    if not listing_policy_eligible(ad):
        return False, "seller_policy"
    return True, "ok"


async def _skip(inventory: InventoryRepository, item_id: int, error: str) -> None:
    await inventory.finish_item(item_id, status="skipped", error=error)
    logger.info("Skipped queued apartment reason=%s; checking the next due card", error)


async def run(
    *,
    eligible_until: datetime | None = None,
    _remaining_skips: int = MAX_TERMINAL_SKIPS_PER_RUN,
    sessions=None,
    lane: str | None = None,
    batch_limit: int = 1,
    stats: dict | None = None,
) -> int:
    """Claim due cards until one is published, retryable, or none remain."""
    settings = get_settings()
    engine = None
    if sessions is None:
        engine, sessions = create_engine_and_session(settings.database_url)
    try:
        if engine is not None:
            await init_db(engine)
        inventory = InventoryRepository(sessions)
        apartments = ApartmentRepository(sessions)
        sent = 0
        for _ in range(max(0, _remaining_skips) + batch_limit):
            claim_options = {"lane": lane} if lane else {}
            item = await inventory.claim_due(eligible_until=eligible_until, **claim_options)
            if item is None:
                return 0
            try:
                # One apartment must never consume the whole hosted dispatch
                # window. Quarantine it briefly and try the next due row in
                # this same tick.
                async with asyncio.timeout(ITEM_PUBLISH_TIMEOUT_SECONDS):
                    result = await _publish_item(
                        settings, sessions, inventory, apartments, item
                    )
            except TimeoutError:
                await inventory.retry_item(item.id, error="ItemPublishTimeout")
                logger.warning(
                    "Queued apartment exceeded %.0f seconds; checking the next due card",
                    ITEM_PUBLISH_TIMEOUT_SECONDS,
                )
                continue
            except asyncio.CancelledError:
                # The hosted dispatch deadline cancels this task. Release its
                # global publication claim before the next scheduler tick.
                # retry_item preserves terminal acknowledgements.
                await inventory.retry_item(item.id, error="DispatchCancelled")
                raise
            if result == 1:
                return 1
            if result == 0:
                sent += 1
                if stats is not None:
                    stats["published"] = sent
                if sent >= batch_limit:
                    return 0
        return 0
    finally:
        if engine is not None:
            await engine.dispose()


async def _publish_item(settings, sessions, inventory, apartments, item) -> int | None:
    apartment = item.apartment
    is_requested = item.window_key.startswith(REQUESTED_WINDOW_PREFIX)
    if is_requested:
        now = datetime.now(timezone.utc)
        start = publication_day_start(now).astimezone(timezone.utc)
        if not await requested_send_allowed(
            sessions, apartment_id=apartment.id, now=now, day_start=start,
            day_end=start + timedelta(hours=21),
        ):
            return await _skip(inventory, item.id, "requested_limit_or_gap")
    is_repeat = apartment.publication_status == "published"
    stored = apartment_to_ad(apartment)
    ad = None
    stored_fallback = False
    archived = False
    binding = None
    if is_requested:
        from app.managed_cards import managed_bindings
        async with sessions() as session:
            binding = (await managed_bindings(session)).get(apartment.id)
    if binding:
        from app.managed_cards import ManagedCardUnavailable, refresh_managed_card
        try:
            async with LalafoClient(timeout=15, max_retries=0, proxy_url=settings.lalafo_proxy_url) as client:
                ad = await refresh_managed_card(client, binding, stored)
        except (ManagedCardUnavailable, LalafoNotFound) as exc:
            await apartments.set_availability(apartment.id, status='unavailable',
                checked_at=datetime.now(timezone.utc), reason=type(exc).__name__)
            return await _skip(inventory, item.id, 'managed_ad_unavailable')
        except (LalafoError, ValueError, TimeoutError):
            await inventory.finish_item(item.id, status='skipped', error='managed_public_check_unknown')
            return None
    elif (not is_requested and stored.rooms in SOURCE_ALLOWED_ROOMS and
          (not apartment.active or apartment.availability_status == "unavailable")):
        return await _skip(inventory, item.id, "source_unavailable")
    elif apartment.source_url.startswith(PUBLIC_SITE_PREFIXES):
        from app.public_sources import refresh
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                ad = await refresh(client, apartment.source_url)
        except httpx.HTTPError:
            await inventory.retry_item(item.id, error="public_site_unreachable")
            return None
        if ad is None or (ad.phone, ad.seller_type, ad.lalafo_id) != (stored.phone, stored.seller_type, stored.lalafo_id):
            return await _skip(inventory, item.id, "public_offer_changed")
    elif apartment.source_url.startswith("https://t.me/"):
        source_updated = as_utc(apartment.source_updated_at or apartment.updated_at)
        if not is_requested and source_updated < datetime.now(timezone.utc) - timedelta(hours=48):
            return await _skip(inventory, item.id, "stale_telegram")
        from app.availability import AvailabilityService
        status, source_reason = await AvailabilityService(apartments, settings).check_source(apartment.source_url)
        if status == "unavailable":
            await apartments.set_availability(apartment.id, status=status,
                checked_at=datetime.now(timezone.utc), reason=source_reason)
            return await _skip(inventory, item.id, source_reason)
        if status != "active":
            await inventory.retry_item(item.id, error=source_reason)
            return None
        ad = stored
    else:
        # Fresh JSON evidence from the hosted source worker avoids a second
        # slow HTML/proxy read immediately before sending the same apartment.
        checked = apartment.availability_checked_at
        fresh_evidence = (apartment.availability_status == "active"
            and apartment.availability_reason == "public_feed_status_2"
            and checked is not None
            and as_utc(checked) >= datetime.now(timezone.utc)-timedelta(minutes=15))
        from app.requested_verification import VERIFIED
        selected = is_requested and stored.lalafo_id in PUBLIC_REPEAT_PRICES
        if selected:
            fresh_evidence = (checked is not None and apartment.availability_status == "active"
                              and apartment.availability_reason == VERIFIED
                              and as_utc(checked) >= datetime.now(timezone.utc)-timedelta(minutes=5))
        if fresh_evidence:
            ad = stored
        else:
            from app.lalafo.public_feed import PublicFeed, parsed_public_ad
            try:
                async with asyncio.timeout(PUBLIC_DETAIL_REFRESH_SECONDS):
                    async with PublicFeed(proxy_urls=settings.lalafo_proxy_url, verify_routes=True) as source:
                        payload = await source.detail(apartment.lalafo_id)
                        ad = parsed_public_ad(payload)
                await apartments.set_availability(apartment.id, status="active",
                    checked_at=datetime.now(timezone.utc), reason="public_feed_status_2")
            except ValueError as exc:
                if str(exc) == "ListingNotActive":
                    await apartments.set_availability(apartment.id, status="unavailable",
                        checked_at=datetime.now(timezone.utc), reason="source_removed")
                    return await _skip(inventory, item.id, "not_found")
                await inventory.retry_item(item.id, error="source_parse_unknown")
                return None
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (404,410):
                    await apartments.set_availability(apartment.id, status="unavailable",
                        checked_at=datetime.now(timezone.utc), reason="source_removed")
                    return await _skip(inventory,item.id,"not_found")
                await inventory.retry_item(item.id,error="source_http_"+str(exc.response.status_code))
                return None
            except (httpx.TransportError, RuntimeError, TimeoutError) as exc:
                last_seen=as_utc(apartment.last_seen_at or apartment.updated_at)
                if last_seen < datetime.now(timezone.utc)-timedelta(hours=48):
                    return await _skip(inventory,item.id,"stale_"+type(exc).__name__)
                await inventory.retry_item(item.id,error="source_verification_unknown")
                return None

    assert ad is not None
    if is_requested and stored.lalafo_id in PUBLIC_REPEAT_PRICES:
        if (ad.lalafo_id != stored.lalafo_id or ad.price != PUBLIC_REPEAT_PRICES[stored.lalafo_id]
                or ad.rooms != "1" or not ad.phone or ad.phone != stored.phone
                or not ad.photo_urls or not set(ad.photo_urls).intersection(stored.photo_urls)):
            return await _skip(inventory, item.id, "requested_source_changed")
    if not is_requested and stored.seller_type == "owner" and (
        ad.seller_type != "owner" or not ad.owner_listing
    ):
        return await _skip(inventory, item.id, "owner_not_confirmed")
    # Detail responses may omit media even when discovery already saved it.
    # Preserve that snapshot before upsert so future retries can still use it.
    if not ad.photo_urls:
        if not stored.photo_urls:
            return await _skip(inventory, item.id, "missing_source_photos")
        ad = ad.model_copy(update={"photo_urls": stored.photo_urls})
    valid, reason = _valid(ad, settings, allow_chat_contact=bool(binding))
    if not valid:
        return await _skip(inventory, item.id, reason)
    if await apartments.is_duplicate(
        ad,
        repost_before=(datetime.now(timezone.utc) - (
            await requested_repeat_gap(sessions, apartment.id)
            if is_requested else timedelta(hours=REPOST_AFTER_HOURS))),
    ):
        return await _skip(inventory, item.id, "duplicate")

    # Keep the private phone from the discovery snapshot if the public detail
    # endpoint temporarily omits it.
    if not ad.phone:
        ad = ad.model_copy(update={"phone": stored.phone})
    if not archived and not binding and not (is_requested and stored_fallback):
        apartment = await apartments.upsert_discovered(
            ad, discovery_priority=apartment.discovery_priority
        )
    if is_requested:
        now = datetime.now(timezone.utc)
        start = publication_day_start(now).astimezone(timezone.utc)
        if not await requested_send_allowed(
            sessions, apartment_id=apartment.id, now=now, day_start=start,
            day_end=start + timedelta(hours=21),
        ):
            return await _skip(inventory, item.id, "requested_limit_or_gap")
    bot = Bot(token=settings.require_bot_token())
    publisher = TelegramPublisher(
        bot,
        chat_id=settings.telegram_group_id,
        signer=TokenSigner(settings.require_callback_secret()),
        bot_username=settings.telegram_bot_username,
        support_url=settings.support_bot_url,
        max_photos=settings.max_photos_per_apartment,
        card_delay_seconds=settings.showcase_card_interval_seconds,
    )
    try:
        message = await publisher.publish(apartment.id, ad, **({"archived": True} if archived else {}))
        # A Telegram acknowledgement is the point of no return. Mark the queue
        # terminal first so a later DB metadata error can never resend the card.
        await inventory.finish_item(item.id, status="published")
        try:
            await apartments.mark_published(
                apartment.id,
                chat_id=settings.telegram_group_id,
                message_id=message.message_id,
                acknowledged_at=getattr(message, "date", None),
                archived=archived,
                requested_repeat=is_requested and is_repeat,
            )
        except Exception:
            logger.exception(
                "Telegram card is durable but apartment metadata acknowledgement failed"
            )
            return 1
        logger.info("Published queued apartment id=%s", apartment.lalafo_id)
        return 0
    except (TelegramPublishAmbiguousError, asyncio.CancelledError) as exc:
        # Do not blindly replay a request that Telegram may already have sent.
        # The apartment state survives a deployment rebuilding the queue.
        await apartments.mark_publication_uncertain(apartment.id)
        await inventory.finish_item(item.id, status='uncertain', error=type(exc).__name__)
        if isinstance(exc, asyncio.CancelledError):
            raise
        logger.warning('Telegram send requires reconciliation; continuing with another apartment')
        return None
    except TelegramPublishError as exc:
        logger.warning("Queued publication will retry: category=%s cause=%s", str(exc), type(exc.__cause__).__name__ if exc.__cause__ else "validation")
        if binding:
            await inventory.finish_item(item.id, status='skipped', error=type(exc).__name__)
        else:
            await inventory.retry_item(item.id, error=type(exc).__name__)
        # A retryable card must not consume the whole scheduler tick. Its
        # claim has already been safely rescheduled, so continue with another
        # due apartment from the durable queue.
        return None
    except Exception as exc:
        logger.exception("Queued publication failed safely")
        if binding:
            await inventory.finish_item(item.id, status='skipped', error=type(exc).__name__)
        else:
            await inventory.retry_item(item.id, error=type(exc).__name__)
        return None
    finally:
        await bot.session.close()


def main() -> None:
    raise SystemExit(asyncio.run(run()))


if __name__ == "__main__":
    main()
