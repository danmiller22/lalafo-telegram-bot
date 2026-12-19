from __future__ import annotations

import asyncio
import html
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from app.public_sources import PREFIXES as PUBLIC_SITE_PREFIXES
from app.config import Settings
from app.lalafo.client import LalafoClient, LalafoNotFound
from app.listing_lifecycle import MAX_LISTING_AGE_DAYS
from app.payments.repository import ApartmentRepository


_RENTED = re.compile(r"(?iu)\b(?:сдан[аоы]?|снят[аоы]?|неактуальн\w*)\b")
_TAGS = re.compile(r"<[^>]+>")
_BISHKEK = ZoneInfo("Asia/Bishkek")
AVAILABILITY_CACHE_HOURS = 12


@dataclass(frozen=True, slots=True)
class AvailabilityResult:
    status: str
    reason: str
    checked_at: datetime
    cached: bool = False

    @property
    def message(self) -> str:
        stamp = self.checked_at.astimezone(_BISHKEK).strftime("%d.%m.%Y %H:%M")
        if self.status == "active":
            return f"Объявление актуально.\nПоследняя проверка: {stamp}."
        if self.status == "unknown":
            return "Пока не удалось проверить объявление. Попробуйте ещё раз позже."
        return f"Объявление не актуально.\nПоследняя проверка: {stamp}."


class AvailabilityService:
    def __init__(self, apartments: ApartmentRepository, settings: Settings) -> None:
        self.apartments = apartments
        self.settings = settings
        self._cache: dict[int, tuple[datetime, AvailabilityResult]] = {}

    async def check(self, apartment_id: int, *, force: bool = False) -> AvailabilityResult:
        now = datetime.now(timezone.utc)
        cached = self._cache.get(apartment_id)
        if not force and cached and now < cached[0]:
            result = cached[1]
            return AvailabilityResult(result.status, result.reason, result.checked_at, True)
        self._cache.pop(apartment_id, None)
        apartment = await self.apartments.get(apartment_id)
        if apartment is None:
            return AvailabilityResult("unavailable", "missing", datetime.now(timezone.utc))
        now = datetime.now(timezone.utc)
        published_at = apartment.published_at
        if published_at is not None and published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=timezone.utc)
        checked_at = apartment.availability_checked_at
        if checked_at is not None and checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=timezone.utc)
        if (apartment.availability_status == "unavailable"
                and apartment.availability_reason in {"source_removed", "marked_unavailable"}
                and checked_at is not None
                and (published_at is None or checked_at >= published_at)):
            return AvailabilityResult("unavailable", apartment.availability_reason, checked_at, True)
        if published_at:
            # A newly published card receives one complete 48-hour window.
            # Reposts must not inherit an old removal check from an earlier card.
            deadline = published_at + timedelta(days=MAX_LISTING_AGE_DAYS)
            status = "active" if now < deadline else "unavailable"
            reason = "publication_age_window" if status == "active" else "listing_age_limit"
            seen = getattr(apartment, "last_seen_at", None)
            if seen is not None and seen.tzinfo is None:
                seen = seen.replace(tzinfo=timezone.utc)
            fresh_revalidation = (status == "unavailable" and apartment.availability_reason == "source_revalidated"
                and seen is not None and seen > now - timedelta(days=MAX_LISTING_AGE_DAYS))
            if not fresh_revalidation and (force or apartment.availability_status != status or apartment.active != (status == "active")):
                await self.apartments.set_availability(
                    apartment_id, status=status, checked_at=now, reason=reason,
                )
            result = AvailabilityResult(status, reason, now)
            expires = now + timedelta(seconds=30)
            if status == "active":
                expires = min(expires, deadline)
            if len(self._cache) >= 512:
                self._cache.pop(next(iter(self._cache)))
            self._cache[apartment_id] = (expires, result)
            return result
        checked = apartment.availability_checked_at
        if checked is not None and checked.tzinfo is None:
            checked = checked.replace(tzinfo=timezone.utc)
        cache_age = (timedelta(minutes=1) if apartment.availability_status == "unknown"
                     else timedelta(hours=AVAILABILITY_CACHE_HOURS))
        if not force and checked and now - checked < cache_age:
            return AvailabilityResult(
                apartment.availability_status, apartment.availability_reason or "cached", checked, True
            )

        status, reason = await self.check_source(apartment.source_url)
        await self.apartments.set_availability(
            apartment_id, status=status, checked_at=now, reason=reason
        )
        return AvailabilityResult(status, reason, now)

    async def check_source(self, url: str) -> tuple[str, str]:
        """Check upstream independently of the public card's display lifetime."""
        if url.startswith(PUBLIC_SITE_PREFIXES):
            from app.public_sources import refresh
            try:
                async with httpx.AsyncClient(timeout=7) as client:
                    ad = await refresh(client, url)
                return ("active", "source_available") if ad else ("unavailable", "source_removed")
            except httpx.HTTPError:
                return "unknown", "source_temporarily_unavailable"
        if "lalafo.kg/" in url:
            return await self._check_lalafo(url)
        elif url.startswith("https://t.me/"):
            return await self._check_telegram(url)
        return "unknown", "source_not_checkable"

    async def _check_lalafo(self, url: str) -> tuple[str, str]:
        try:
            async with LalafoClient(
                timeout=min(6, self.settings.http_timeout_seconds),
                max_retries=0,
                proxy_url=self.settings.lalafo_proxy_url,
            ) as client:
                async with asyncio.timeout(8):
                    await client.detail(url)
            return "active", "source_available"
        except LalafoNotFound:
            return "unavailable", "source_removed"
        except Exception:
            return "unknown", "source_temporarily_unavailable"

    async def _check_telegram(self, url: str) -> tuple[str, str]:
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=7) as client:
                response = await client.get(url, params={"embed": "1"})
            if response.status_code == 404:
                return "unavailable", "source_removed"
            if response.status_code >= 400:
                return "unknown", "source_temporarily_unavailable"
            plain = html.unescape(_TAGS.sub(" ", response.text))
            if _RENTED.search(plain):
                return "unavailable", "marked_unavailable"
            if "tgme_widget_message" not in response.text:
                return "unavailable", "source_removed"
            return "active", "source_available"
        except (httpx.HTTPError, TimeoutError):
            return "unknown", "source_temporarily_unavailable"
