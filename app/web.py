from __future__ import annotations

from uuid import UUID

import asyncio
import logging
import os
import secrets
import inspect
import json
import sys
import shutil
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import Update
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from app.bot.main import BotRuntime, configure_bot_profile, create_runtime
from app.availability import MAX_LISTING_AGE_DAYS
from app.config import INVENTORY_SEARCH_URLS, get_settings
from app.listing_policy import RENT_MAX_PRICE, TWO_ROOM_MAX_PRICE
from app.inventory import ALLOWED_ROOMS, MAX_PUBLICATIONS_PER_DAY, PUBLICATION_SPACING_MINUTES, REPOST_AFTER_HOURS
from app.lalafo.auto_reply import LalafoAutoResponder
from app.lalafo.models import LalafoAd
from app.payment_plans import SINGLE_PLAN, SINGLE_PRICE, LIFETIME_PLAN, LIFETIME_PRICE, MONTH_PLAN, OFFERED_CONTACT_PLANS, WEEK_PLAN, WEEKLY_PLAN, WEEK_PRICE, PERSONAL_PLAN, plan_price
from app.finik import (
    FinikClient,
    PRODUCTION_WEBHOOK_PUBLIC_KEY,
    canonical_request,
    decode_private_key,
    payment_configuration_id,
    payment_succeeded,
    verify_request,
)
from app.security import TokenSigner
from app.terms import TERMS_TEXT
from app.telegram.keyboards import payment_keyboard
from app.telegram.publisher import TelegramPublisher
from app.telegram.miniapp import mini_app_html, verify_telegram_init_data
from app.lalafo.phone import display_phone
from app.lalafo.mcp_server import lalafo_mcp, lalafo_mcp_app

logger = logging.getLogger(__name__)

# Koyeb dispatches the durable queue and also refills it when stock runs low.
# GitHub remains a second collector, but delayed public cron runs can no longer
# leave the Telegram channel without apartments.
IN_PROCESS_QUEUE_DISPATCHER_ENABLED = True
app = FastAPI(title="Lalafo Telegram service", docs_url=None, redoc_url=None)

_run_lock = asyncio.Lock()
from app.worker_resources import inventory_worker_lock as _inventory_worker_lock
_scraper_task: asyncio.Task[None] | None = None
_bot_runtime: BotRuntime | None = None
_lalafo_bot_runtime: BotRuntime | None = None
_bot_setup_task: asyncio.Task[None] | None = None
_lalafo_bot_setup_task: asyncio.Task[None] | None = None
_legacy_featured_cleanup_task: asyncio.Task[None] | None = None
_keyboard_sync_task: asyncio.Task[None] | None = None
_lalafo_auto_responder: LalafoAutoResponder | None = None
_lalafo_watchdog_task: asyncio.Task[None] | None = None
_lalafo_hourly_task: asyncio.Task[None] | None = None
_lalafo_restart_lock = asyncio.Lock()
_apartment_scheduler_task: asyncio.Task[None] | None = None
_telegram_inventory_state: dict[str, Any] = {"state": "pending", "last_check_at": None, "last_exit_code": None, "last_error": None}
_lalafo_inventory_state: dict[str, Any] = {
    "state": "pending", "last_check_at": None, "last_exit_code": None,
    "last_error": None, "last_result": None, "last_collection_result": None,
    "last_success_at": None,
}
_service_keepalive_task: asyncio.Task[None] | None = None
_background_watchdog_task: asyncio.Task[None] | None = None
_matching_worker_task: asyncio.Task[None] | None = None
_payment_review_worker_task: asyncio.Task[None] | None = None
_shutting_down = False
_lalafo_mcp_context: Any | None = None
_bot_setup_state: dict[str, Any] = {
    "state": "pending",
    "last_configured_at": None,
    "last_error": None,
    "webhook_ready": False,
}
_lalafo_bot_setup_state: dict[str, Any] = {
    "state": "pending",
    "last_configured_at": None,
    "last_error": None,
}
_run_state: dict[str, Any] = {
    "running": False,
    "last_started_at": None,
    "last_finished_at": None,
    "last_exit_code": None,
}
_apartment_scheduler_state: dict[str, Any] = {
    "running_cycle": False,
    "last_check_at": None,
    "last_exit_code": None,
    "last_error": None,
    "recent_published_count": None,
    "latest_published_at": None,
    "schedule_status": None,
    "schedule_due": None,
    "schedule_last_started_at": None,
    "schedule_last_completed_at": None,
}
_service_keepalive_state: dict[str, Any] = {
    "state": "pending",
    "last_success_at": None,
    "last_error": None,
    "consecutive_failures": 0,
}
_background_watchdog_state: dict[str, Any] = {
    "state": "pending",
    "last_check_at": None,
    "last_error": None,
    "restart_count": 0,
}
_lalafo_hourly_state: dict[str, Any] = {
    "state": "disabled",
    "last_check_at": None,
    "last_result": None,
    "last_error": None,
}
_xpay_warm_tasks: set[asyncio.Task] = set()


class MiniAppRequest(BaseModel):
    init_data: str
    start_param: str
    plan: str | None = None
    track_open: bool = True
    check_payment: bool = False
    checkout_click_id: UUID | None = None


class MiniAppEvent(MiniAppRequest):
    event: Literal["tariff_selected", "share_clicked", "checkout_error", "checkout_clicked"]


class LalafoRelayRequest(BaseModel):
    ad: LalafoAd
    district: str | None = None


class LalafoIngestRequest(BaseModel):
    ads: list[LalafoAd]


def _finik_payment_url(settings: Any, plan: str) -> str:
    # Static QR codes do not expire and cannot reflect a price change safely.
    return ""


def _uses_xpay_checkout(settings: Any, plan: str) -> bool:
    # A shared QR cannot identify the paying Telegram account. Whenever the
    # acquiring API is configured, create a request-bound checkout so its
    # signed webhook can grant access automatically. Static links remain the
    # fallback only while provider credentials are unavailable.
    return plan in OFFERED_CONTACT_PLANS and settings.xpay_auto_enabled


async def _xpay_checkout_url(settings, payments, payment_request, *, apartment_id, plan):
    """Create a five-minute XPAY checkout for the existing payment request."""
    from app.xpay import create_checkout
    if plan not in OFFERED_CONTACT_PLANS:
        raise ValueError("Unsupported payment plan")
    url, _ = await create_checkout(payments.sessions, settings, request_id=payment_request.id, expected_plan=plan)
    return url


async def _warm_xpay(settings: Any) -> None:
    """Open the XPAY TLS connection and cache its bearer token ahead of a click."""
    if not getattr(settings, "xpay_auto_enabled", False):
        return
    try:
        from app.xpay import XPayClient
        await XPayClient(settings).warm()
    except Exception as exc:
        logger.warning("XPAY warm-up failed: %s", type(exc).__name__)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _authorize(authorization: str | None) -> None:
    expected = get_settings().require_run_trigger_secret()
    scheme, _, supplied = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _authorize_callback_or_run(authorization: str | None) -> None:
    scheme, _, supplied = (authorization or "").partition(" ")
    settings = get_settings()
    accepted = (
        settings.require_run_trigger_secret(),
        settings.require_callback_secret(),
    )
    if scheme.lower() != "bearer" or not any(
        secrets.compare_digest(supplied, expected) for expected in accepted
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def _configure_main_bot_once() -> None:
    """Apply the webhook/profile with a deadline outside startup."""
    settings = get_settings()
    runtime = _bot_runtime
    if runtime is None:
        return
    async with asyncio.timeout(30.0):
        if not _bot_setup_state.get("webhook_ready"):
            await runtime.bot.set_webhook(
                settings.require_telegram_webhook_url(),
                secret_token=settings.require_telegram_webhook_secret(),
                allowed_updates=runtime.dispatcher.resolve_used_update_types(),
                drop_pending_updates=False,
            )
            _bot_setup_state["webhook_ready"] = True
        await configure_bot_profile(runtime)


async def _configure_main_bot() -> None:
    """Continuously repair Telegram configuration without blocking customers."""
    backoff = 2.0
    while True:
        try:
            if _bot_runtime is None:
                return
            await _configure_main_bot_once()
            _bot_setup_state.update(
                state="ready",
                last_configured_at=_now(),
                last_error=None,
                retry_after_seconds=None,
                next_retry_at=None,
            )
            logger.info("Telegram webhook and commands are ready")
            backoff = 2.0
            # Re-assert the webhook periodically in case an external tool or an
            # old deployment overwrites it. This call is idempotent.
            await asyncio.sleep(6 * 60 * 60)
            _bot_setup_state["webhook_ready"] = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _bot_setup_state.update(
                state="recovering",
                last_error=type(exc).__name__,
            )
            delay = max(backoff, float(exc.retry_after) + 1) if isinstance(exc, TelegramRetryAfter) else backoff
            _bot_setup_state["retry_after_seconds"] = delay
            _bot_setup_state["next_retry_at"] = (datetime.now(UTC)+timedelta(seconds=delay)).isoformat()
            logger.warning("Telegram setup delayed: %s; next attempt in %s seconds", type(exc).__name__,delay)
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, 60.0)


async def _configure_lalafo_bot_once() -> None:
    runtime = _lalafo_bot_runtime
    settings = get_settings()
    if runtime is None or not settings.lalafo_bot_token:
        return
    webhook_url = settings.require_telegram_webhook_url().replace(
        "/telegram/webhook", "/telegram/lalafo-webhook"
    )
    await runtime.bot.set_webhook(
        webhook_url,
        secret_token=settings.require_telegram_webhook_secret(),
        allowed_updates=runtime.dispatcher.resolve_used_update_types(),
        drop_pending_updates=False,
    )


async def _configure_lalafo_bot() -> None:
    """Continuously restore the dedicated manual-link bot webhook."""
    backoff = 2.0
    while True:
        try:
            if _lalafo_bot_runtime is None:
                return
            await _configure_lalafo_bot_once()
            _lalafo_bot_setup_state.update(
                state="ready",
                last_configured_at=_now(),
                last_error=None,
            )
            logger.info("Dedicated Lalafo link bot webhook is ready")
            backoff = 2.0
            await asyncio.sleep(6 * 60 * 60)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _lalafo_bot_setup_state.update(
                state="recovering",
                last_error=type(exc).__name__,
            )
            logger.exception("Dedicated Lalafo link bot setup failed; retrying")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)


async def _keep_service_awake() -> None:
    """Generate minimal inbound traffic so Koyeb Free does not cold-sleep."""
    settings = get_settings()
    health_url = settings.require_public_base_url() + "/health"
    interval = max(300.0, settings.service_keepalive_seconds)
    retry_interval = min(60.0, interval)
    timeout = max(3.0, settings.service_keepalive_timeout_seconds)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        headers={"User-Agent": "lalafo-payment-bot-keepalive/1"},
    ) as client:
        while True:
            delay = interval
            try:
                response = await client.get(health_url)
                response.raise_for_status()
                await _warm_xpay(settings)
                _service_keepalive_state.update(
                    state="running",
                    last_success_at=_now(),
                    last_error=None,
                    consecutive_failures=0,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures = int(
                    _service_keepalive_state.get("consecutive_failures") or 0
                ) + 1
                _service_keepalive_state.update(
                    state="recovering",
                    last_error=type(exc).__name__,
                    consecutive_failures=failures,
                )
                logger.warning("Free-cloud keepalive failed: %s", type(exc).__name__)
                delay = retry_interval
            await asyncio.sleep(delay)


async def _remove_legacy_featured_webhook() -> None:
    """Disconnect the retired advertising bot without delaying the main bot."""
    token = os.environ.get("FEATURED_REVIEW_BOT_TOKEN", "").strip()
    if not token:
        return
    bot = Bot(token=token)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("Retired Lalafo advertising bot webhook removed")
    except Exception:
        logger.exception("Could not remove retired advertising bot webhook")
    finally:
        await bot.session.close()


async def _execute_scraper() -> int:
    async with _run_lock:
        _run_state.update(
            running=True,
            last_started_at=_now(),
            last_finished_at=None,
            last_exit_code=None,
        )
        try:
            from scripts.scrape_publish import run as run_scraper

            if "discovery_only" in inspect.signature(run_scraper).parameters:
                _run_state["last_exit_code"] = await run_scraper(discovery_only=True)
            else:
                # Keeps test/development adapters with the old zero-argument
                # callable shape working without restoring bulk publication.
                _run_state["last_exit_code"] = await run_scraper()
        except Exception:
            _run_state["last_exit_code"] = 1
            logger.exception("Hosted scraper run failed")
        finally:
            _run_state.update(running=False, last_finished_at=_now())
        return int(_run_state["last_exit_code"])


def _build_lalafo_auto_responder() -> LalafoAutoResponder:
    settings = get_settings()
    login, password = settings.require_lalafo_auto_reply_credentials()
    return LalafoAutoResponder(
        login=login,
        password=password,
        database_url=settings.database_url,
        poll_seconds=settings.lalafo_auto_reply_poll_seconds,
    )


async def _restart_lalafo_auto_responder(reason: str) -> None:
    """Restart only the Lalafo worker without touching Telegram or payments."""
    global _lalafo_auto_responder
    async with _lalafo_restart_lock:
        current = _lalafo_auto_responder
        settings = get_settings()
        if current is not None and current.is_healthy(
            stale_after_seconds=settings.lalafo_auto_reply_stale_seconds
        ):
            return
        logger.error("Restarting Lalafo auto-reply worker: %s", reason)
        if current is not None:
            try:
                await asyncio.wait_for(current.close(), timeout=20.0)
            except TimeoutError:
                logger.error("Timed out while stopping stale Lalafo auto-reply worker")
            except Exception:
                logger.exception("Could not stop stale Lalafo auto-reply worker cleanly")
        replacement = _build_lalafo_auto_responder()
        replacement.start()
        _lalafo_auto_responder = replacement


async def _watch_lalafo_auto_responder() -> None:
    settings = get_settings()
    interval = max(10.0, settings.lalafo_auto_reply_watchdog_seconds)
    stale_after = max(60.0, settings.lalafo_auto_reply_stale_seconds)
    while True:
        try:
            await asyncio.sleep(interval)
            responder = _lalafo_auto_responder
            if responder is None:
                await _restart_lalafo_auto_responder("worker is missing")
            elif not responder.is_healthy(stale_after_seconds=stale_after):
                status_snapshot = responder.status(stale_after_seconds=stale_after)
                if status_snapshot.get("last_error") == "security_challenge":
                    # A Lalafo 403/CAPTCHA requires operator intervention. Keep
                    # the web process healthy without retrying the blocked login.
                    continue
                await _restart_lalafo_auto_responder("worker is stopped or stale")
        except asyncio.CancelledError:
            raise
        except Exception:
            # The watchdog itself must survive a failed restart and try again.
            logger.exception("Lalafo auto-reply watchdog cycle failed")


async def _run_hourly_lalafo_reply() -> None:
    """Run one sealed-session inbox pass each hour on the selected web host."""
    from scripts.lalafo_reply_unanswered_once import run_once

    while True:
        try:
            _lalafo_hourly_state.update(state="checking", last_error=None)
            result = await run_once()
            _lalafo_hourly_state.update(
                state="waiting",
                last_check_at=_now(),
                last_result=result,
                last_error=None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _lalafo_hourly_state.update(
                state="waiting",
                last_check_at=_now(),
                last_error=getattr(exc, "kind", type(exc).__name__),
            )
            logger.exception("Hourly Lalafo reply pass failed")
        await asyncio.sleep(3600)


async def _select_hosted_lalafo_proxies() -> None:
    """Refresh cloud proxies before a due publication without touching auto-reply."""
    from scripts.select_lalafo_proxy import find_working_proxies

    settings = get_settings()
    for attempt in range(1, 4):
        try:
            selected = await find_working_proxies()
        except Exception:
            selected = []
            logger.exception("Hosted proxy selection attempt %d failed", attempt)
        if selected:
            settings.lalafo_proxy_url = ",".join(selected)
            logger.info("Hosted publisher selected %d verified proxies", len(selected))
            return
        if attempt < 3:
            await asyncio.sleep(attempt * 10)
    settings.lalafo_proxy_url = ""
    logger.warning("Hosted publisher found no proxy; direct Lalafo route will be tried")


def _record_inventory_collection_result(state: dict[str, Any], result: dict[str, Any]) -> None:
    state["last_result"] = result
    if result.get("status") == "not_due":
        return
    state["last_collection_result"] = result
    if result.get("status") == "collected" and result.get("search_pages", 0) > 0:
        state["last_success_at"] = _now()


async def _run_inventory_worker_process(
    settings: Any, *, module: str = "scripts.publish_inventory_batch",
    report_state: dict[str, Any] | None = None,
) -> int:
    # Two scraper interpreters plus the bot exceed the small instance's RAM.
    # Serialize collection only; payment handlers and queue dispatch stay live.
    async with _inventory_worker_lock:
        return await _run_inventory_worker_process_unlocked(
            settings, module=module, report_state=report_state,
        )


async def _run_inventory_worker_process_unlocked(
    settings: Any, *, module: str, report_state: dict[str, Any] | None,
) -> int:
    env = os.environ.copy()
    env["LALAFO_PROXY_URL"] = settings.lalafo_proxy_url
    process_options: dict[str, Any] = {}
    command = [sys.executable, "-m", module]
    nice = shutil.which("nice") if os.name != "nt" else None
    if nice is not None:
        command = [nice, "-n", "15", *command]
    if report_state is not None:
        process_options["stdout"] = asyncio.subprocess.PIPE
    process = await asyncio.create_subprocess_exec(
        *command,
        env=env,
        **process_options,
    )
    try:
        async with asyncio.timeout(720 if module == "scripts.collect_lalafo_inventory" else 300):
            if report_state is not None:
                assert process.stdout is not None
                async for line in process.stdout:
                    message = line.decode("utf-8", errors="replace").strip()
                    if message.startswith(("LALAFO_COLLECTION_RESULT ", "TELEGRAM_COLLECTION_RESULT ")):
                        try:
                            result = json.loads(message.split(" ", 1)[1])
                            if isinstance(result, dict):
                                _record_inventory_collection_result(report_state, result)
                        except ValueError:
                            logger.warning("Invalid inventory worker result")
            return await process.wait()
    except (asyncio.CancelledError, TimeoutError) as exc:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if isinstance(exc, TimeoutError):
            logger.error("Inventory worker exceeded deadline: %s", module)
            if report_state is not None:
                _record_inventory_collection_result(report_state, {
                    "status": "retryable", "error": "WorkerTimeout", "exit_code": 124,
                })
            return 124
        raise


async def _execute_due_apartment_cycle() -> int:
    async with _run_lock:
        settings = get_settings()
        _apartment_scheduler_state.update(
            running_cycle=True,
            last_check_at=_now(),
            last_error=None,
        )
        _run_state.update(
            running=True,
            last_started_at=_now(),
            last_finished_at=None,
            last_exit_code=None,
        )
        try:
            from scripts.publish_if_due import publication_schedule_status
            from scripts.publish_if_due import publication_window_status

            schedule = await publication_schedule_status(
                window_minutes=settings.hosted_apartment_publish_interval_minutes
            )
            recent_count, latest_published_at = await publication_window_status(
                window_minutes=settings.hosted_apartment_publish_interval_minutes
            )
            _apartment_scheduler_state.update(
                recent_published_count=recent_count,
                latest_published_at=(
                    latest_published_at.isoformat() if latest_published_at else None
                ),
                schedule_status=schedule.status,
                schedule_due=schedule.due,
                schedule_last_started_at=(
                    schedule.last_started_at.isoformat()
                    if schedule.last_started_at
                    else None
                ),
                schedule_last_completed_at=(
                    schedule.last_completed_at.isoformat()
                    if schedule.last_completed_at
                    else None
                ),
            )
            if not schedule.due:
                _apartment_scheduler_state["last_exit_code"] = 0
                _run_state["last_exit_code"] = 0
                logger.info(
                    "Hosted scheduler skipped by shared clock: status=%s lease_active=%s "
                    "last_started_at=%s",
                    schedule.status,
                    schedule.lease_active,
                    schedule.last_started_at,
                )
                return 0

            await _select_hosted_lalafo_proxies()
            # Detail parsing and large HTML pages can monopolize the small web
            # instance. A separate process keeps Telegram webhooks, payments,
            # and /health responsive throughout inventory collection.
            exit_code = await _run_inventory_worker_process(settings)
            after_schedule = await publication_schedule_status(
                window_minutes=settings.hosted_apartment_publish_interval_minutes
            )
            after_count, after_latest = await publication_window_status(
                window_minutes=settings.hosted_apartment_publish_interval_minutes
            )
            _apartment_scheduler_state.update(
                recent_published_count=after_count,
                latest_published_at=after_latest.isoformat() if after_latest else None,
                schedule_status=after_schedule.status,
                schedule_due=after_schedule.due,
                schedule_last_started_at=(
                    after_schedule.last_started_at.isoformat()
                    if after_schedule.last_started_at
                    else None
                ),
                schedule_last_completed_at=(
                    after_schedule.last_completed_at.isoformat()
                    if after_schedule.last_completed_at
                    else None
                ),
                last_error=(
                    "NoApartmentsPublished"
                    if exit_code == 0 and after_count == 0
                    else None
                ),
            )
            _apartment_scheduler_state["last_exit_code"] = exit_code
            _run_state["last_exit_code"] = exit_code
            return exit_code
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _apartment_scheduler_state.update(
                last_exit_code=1,
                last_error=type(exc).__name__,
            )
            _run_state["last_exit_code"] = 1
            logger.exception("Hosted hourly apartment cycle failed")
            return 1
        finally:
            _apartment_scheduler_state["running_cycle"] = False
            _run_state.update(running=False, last_finished_at=_now())


async def _execute_queue_dispatch() -> int:
    from scripts.publish_inventory import run as publish_one_due
    from scripts.publish_if_due import publication_window_status

    _apartment_scheduler_state.update(
        running_cycle=True,
        last_check_at=_now(),
        last_error=None,
    )
    apartments = _bot_runtime.workflow_data.get("apartments") if _bot_runtime is not None else None
    pool_options = {"sessions": apartments.sessions} if apartments is not None else {}
    recent_count, previous_latest = await publication_window_status(
        window_minutes=180, **pool_options
    )
    latest_published_at = previous_latest
    exit_code = 0
    # The publisher skips invalid rows within one pool and sends at most one
    # card. A no-op must not repeat the same claim and schema check four times.
    eligible_until = datetime.now(UTC) + timedelta(minutes=10)
    try:
        # A single stalled Telegram request must not freeze the in-process
        # dispatcher for the rest of the day.  The inventory publisher owns
        # its claim reconciliation, so cancellation is safe and the next
        # scheduler tick can continue with the durable queue.
        async with asyncio.timeout(120):
            exit_code = await publish_one_due(
                eligible_until=eligible_until, lane="ordinary", **pool_options
            )
    except TimeoutError:
        _apartment_scheduler_state.update(
            running_cycle=False,
            last_exit_code=124,
            last_error="QueueDispatchTimeout",
        )
        logger.error("Hosted queue dispatch exceeded 120 seconds")
        return 124
    recent_count, latest_published_at = await publication_window_status(
        window_minutes=180, **pool_options
    )
    _apartment_scheduler_state.update(
        running_cycle=False,
        last_exit_code=exit_code,
        recent_published_count=recent_count,
        latest_published_at=(
            latest_published_at.isoformat()
            if latest_published_at is not None
            else None
        ),
        last_error=None if exit_code == 0 else "QueueDispatchFailed",
    )
    queued_count, due_count, next_scheduled_at = await _inventory_queue_status()
    _apartment_scheduler_state.update(
        queued_count=queued_count,
        due_count=due_count,
        next_scheduled_at=(
            next_scheduled_at.isoformat() if next_scheduled_at is not None else None
        ),
    )
    return exit_code


async def _inventory_queue_status(*, whole_apartments_only: bool = False) -> tuple[int, int, datetime | None]:
    from sqlalchemy import case, func, select

    from app.database import create_engine_and_session
    from app.models import ApartmentInventoryQueue, Apartment

    engine = None
    apartments = _bot_runtime.workflow_data.get("apartments") if _bot_runtime is not None else None
    if apartments is not None:
        sessions = apartments.sessions
    else:
        engine, sessions = create_engine_and_session(get_settings().database_url)
    now = datetime.now(UTC)
    from app.inventory import publication_day_start
    day_start = publication_day_start(now).astimezone(UTC)
    tomorrow = day_start + timedelta(days=1)
    try:
        async with sessions() as session:
            row = (await session.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(case((ApartmentInventoryQueue.scheduled_at <= now, 1), else_=0)), 0),
                    func.min(ApartmentInventoryQueue.scheduled_at),
                    func.count().filter(ApartmentInventoryQueue.scheduled_at < tomorrow),
                    func.count().filter(ApartmentInventoryQueue.scheduled_at >= tomorrow,
                                        ApartmentInventoryQueue.scheduled_at < tomorrow + timedelta(days=1)),
                ).join(Apartment).where(
                    ApartmentInventoryQueue.status == "queued",
                    (
                        ApartmentInventoryQueue.last_error.is_(None)
                        | (ApartmentInventoryQueue.last_error != "missing_source_photos")
                    ) if whole_apartments_only else True,
                    Apartment.rooms.in_(ALLOWED_ROOMS) if whole_apartments_only else True,
                )
            )).one()
            from app.promotions import publication_counts_in_window, publications_in_window
            from app.inventory import MAX_PUBLICATIONS_PER_DAY, is_central_batch_location, publication_window_open
            counts = await publication_counts_in_window(session, day_start, tomorrow)
            published = counts.ordinary
            daily_limit_reached = published >= MAX_PUBLICATIONS_PER_DAY
            quiet_hours = not publication_window_open(now)
            events = await publications_in_window(session, day_start, tomorrow, include_external_repeats=False)
            ordinary_last = next((event.published_at for event in events
                                  if not is_central_batch_location(event.district)), None)
            from app.inventory import as_utc
            next_slot = as_utc(ordinary_last) + timedelta(minutes=10) if ordinary_last else now
            next_slot = max(next_slot, day_start + timedelta(minutes=PUBLICATION_SPACING_MINUTES * published))
            pace_reached = now < next_slot
            slot_at = tomorrow if daily_limit_reached or quiet_hours else max(now, next_slot)
            _apartment_scheduler_state.update(
                daily_published_count=published,
                daily_total_with_external_repeats=counts.total,
                daily_external_repeat_count=counts.total - published,
                daily_remaining_count=max(0, MAX_PUBLICATIONS_PER_DAY - published),
                queued_today=int(row[3]),
                queued_tomorrow=int(row[4]),
                reserve_status=(
                    "future_stock_pending_validation" if not row[1] and row[3] + row[4]
                    else "no_stock_today_or_tomorrow" if not row[1] else "due_stock_present"
                ),
                dispatch_pause_reason=(
                    "daily_limit_reached" if daily_limit_reached else
                    "quiet_hours" if quiet_hours else
                    "waiting_for_daily_slot" if pace_reached else None
                ),
                daily_slot_available_at=slot_at.isoformat(),
            )
            return int(row[0]), int(row[1]), row[2]
    finally:
        if engine is not None:
            await engine.dispose()


async def _refill_saved_inventory() -> int:
    from app.database import create_engine_and_session, init_db
    from app.inventory import InventoryRepository

    settings = get_settings()
    engine = None
    apartments = _bot_runtime.workflow_data.get("apartments") if _bot_runtime is not None else None
    if apartments is not None:
        sessions = apartments.sessions
    else:
        engine, sessions = create_engine_and_session(settings.database_url)
    try:
        if engine is not None:
            await init_db(engine)
        inventory = InventoryRepository(sessions)
        # Only a queue policy migration may rebuild reservations. UI/text
        # deployments must preserve due cards, claims and retry cooldowns.
        from app.inventory import PUBLICATION_POLICY_VERSION
        code_version = PUBLICATION_POLICY_VERSION
        await inventory.reset_publication_history_for_code(code_version)
        return await inventory.schedule_period(now=datetime.now(UTC))
    finally:
        if engine is not None:
            await engine.dispose()


async def _run_telegram_inventory_collector() -> None:
    """Keep reserve sources fresh independently of Lalafo and GitHub cron."""
    try:
        while True:
            _telegram_inventory_state.update(state="collecting", last_check_at=_now(), last_error=None)
            try:
                code = await _run_inventory_worker_process(
                    get_settings(), module="scripts.collect_telegram_inventory",
                    report_state=_telegram_inventory_state,
                )
                _telegram_inventory_state.update(
                    state="waiting", last_exit_code=code,
                    last_error=None if code == 0 else "TelegramCollectionFailed",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _telegram_inventory_state.update(state="retrying", last_error=type(exc).__name__)
                logger.exception("Independent Telegram collection failed; retrying")
            await asyncio.sleep(300)
    finally:
        _telegram_inventory_state["state"] = "stopped"


async def _run_lalafo_inventory_collector() -> None:
    """Maintain the primary source even when GitHub scheduled runs are late."""
    try:
        while True:
            _lalafo_inventory_state.update(state="collecting", last_check_at=_now(), last_result=None)
            try:
                code = await _run_inventory_worker_process(
                    get_settings(), module="scripts.collect_lalafo_inventory",
                    report_state=_lalafo_inventory_state,
                )
                result = _lalafo_inventory_state.get("last_result") or {}
                _lalafo_inventory_state.update(
                    state="waiting" if code == 0 else "retrying", last_exit_code=code,
                )
                if result.get("status") != "not_due":
                    _lalafo_inventory_state["last_error"] = (
                        None if code == 0 else result.get("error") or "LalafoCollectionFailed"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _lalafo_inventory_state.update(state="retrying", last_error=type(exc).__name__)
                logger.exception("Primary Lalafo collection failed; retrying")
            await asyncio.sleep(300)
    finally:
        _lalafo_inventory_state["state"] = "stopped"


async def _run_hosted_apartment_scheduler() -> None:
    from app.inventory import DISCOVERY_RETRY_MINUTES, MIN_HEALTHY_PERIOD_QUEUE

    settings = get_settings()
    check_seconds = max(30.0, settings.hosted_apartment_scheduler_check_seconds)
    next_refill_at = datetime.min.replace(tzinfo=UTC)
    # Apply the current deployment's queue reset before inspecting its size.
    # Otherwise an old healthy-sized queue can survive a code update forever.
    await _refill_saved_inventory()
    next_refill_at = datetime.now(UTC) + timedelta(minutes=DISCOVERY_RETRY_MINUTES)
    from app.rental_feed import run_central_feed, run_rental_feed, run_telegram_feed, run_public_feed
    from functools import partial
    from app.profile_originals import run_profile_originals
    from app.requested_card_repeats import run_requested_card_repeats
    collector_specs = [(partial(run_public_feed, key="diesel_feed"), "diesel-feed"),
                       (partial(run_public_feed, key="myhouse_feed"), "myhouse-feed"),
                       (partial(run_public_feed, key="stroka_feed"), "stroka-feed"),
                       (partial(run_public_feed, key="house_feed"), "house-feed"), (run_rental_feed, "rental-feed"), (run_profile_originals, "profile-originals"),
                       (run_telegram_feed, "telegram-feed"), (run_central_feed, "central-feed"),
                       (run_requested_card_repeats, "requested-card-repeats")]
    collectors = [asyncio.create_task(fn(_bot_runtime), name=name) for fn, name in collector_specs]
    try:
        while True:
            try:
                for index, (fn, name) in enumerate(collector_specs):
                    if collectors[index].done():
                        logger.error("Restarting hosted collector %s", name)
                        collectors[index] = asyncio.create_task(fn(_bot_runtime), name=name)
                queued_count, _, _ = await _inventory_queue_status(whole_apartments_only=True)
                now = datetime.now(UTC)
                if queued_count < MIN_HEALTHY_PERIOD_QUEUE and now >= next_refill_at:
                    next_refill_at = now + timedelta(minutes=DISCOVERY_RETRY_MINUTES)
                    logger.warning(
                        "Apartment queue is thin (%d/%d); scheduling saved stock",
                        queued_count,
                        MIN_HEALTHY_PERIOD_QUEUE,
                    )
                    await _refill_saved_inventory()
                await _execute_queue_dispatch()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _apartment_scheduler_state.update(
                    running_cycle=False,
                    last_exit_code=1,
                    last_error=type(exc).__name__,
                )
                logger.exception("Hosted queue dispatcher recovered from a crash")
            await asyncio.sleep(check_seconds)
    finally:
        for collector in collectors:
            collector.cancel()
        await asyncio.gather(*collectors, return_exceptions=True)


def _task_stopped(task: asyncio.Task[None] | None) -> bool:
    return task is None or task.done()


def _task_error_name(task: asyncio.Task[None] | None) -> str | None:
    if task is None or not task.done() or task.cancelled():
        return None
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return None
    return type(error).__name__ if error is not None else "UnexpectedTaskExit"


async def _repair_background_tasks_once() -> int:
    """Restart only stopped workers; never replace the payment runtime."""
    global _bot_setup_task, _lalafo_bot_setup_task, _lalafo_watchdog_task, _lalafo_hourly_task
    global _apartment_scheduler_task, _service_keepalive_task, _matching_worker_task
    global _payment_review_worker_task
    settings = get_settings()
    if _shutting_down:
        return 0
    restarted = 0

    if settings.run_bot and _task_stopped(_bot_setup_task):
        logger.error(
            "Restarting Telegram setup maintainer after %s",
            _task_error_name(_bot_setup_task) or "stop",
        )
        _bot_setup_task = asyncio.create_task(
            _configure_main_bot(), name="telegram-setup-maintainer"
        )
        restarted += 1

    if (
        settings.run_bot
        and settings.lalafo_bot_token
        and settings.lalafo_bot_cloud_enabled
        and _task_stopped(_lalafo_bot_setup_task)
    ):
        logger.error(
            "Restarting dedicated Lalafo bot setup after %s",
            _task_error_name(_lalafo_bot_setup_task) or "stop",
        )
        _lalafo_bot_setup_task = asyncio.create_task(
            _configure_lalafo_bot(), name="lalafo-telegram-setup-maintainer"
        )
        restarted += 1

    if settings.run_bot and _bot_runtime is not None and _task_stopped(_payment_review_worker_task):
        from app.payments.worker import run_payment_review_worker

        _payment_review_worker_task = asyncio.create_task(
            run_payment_review_worker(_bot_runtime), name="payment-review-worker"
        )
        restarted += 1

    if settings.run_bot and _bot_runtime is not None and _task_stopped(_matching_worker_task):
        from app.matching.worker import run_matching_worker

        logger.error(
            "Restarting personal matching worker after %s",
            _task_error_name(_matching_worker_task) or "stop",
        )
        _matching_worker_task = asyncio.create_task(
            run_matching_worker(_bot_runtime), name="personal-matching-worker"
        )
        restarted += 1

    if (
        settings.run_bot
        and IN_PROCESS_QUEUE_DISPATCHER_ENABLED
        and settings.hosted_apartment_scheduler_enabled
        and _task_stopped(_apartment_scheduler_task)
    ):
        logger.error(
            "Restarting apartment scheduler after %s",
            _task_error_name(_apartment_scheduler_task) or "stop",
        )
        _apartment_scheduler_task = asyncio.create_task(
            _run_hosted_apartment_scheduler(), name="apartment-scheduler"
        )
        restarted += 1

    if (
        settings.lalafo_auto_reply_enabled
        and settings.lalafo_auto_reply_web_enabled
        and _task_stopped(_lalafo_watchdog_task)
    ):
        logger.error(
            "Restarting Lalafo watchdog after %s",
            _task_error_name(_lalafo_watchdog_task) or "stop",
        )
        _lalafo_watchdog_task = asyncio.create_task(
            _watch_lalafo_auto_responder(), name="lalafo-auto-reply-watchdog"
        )
        restarted += 1

    if settings.lalafo_hourly_reply_enabled and _task_stopped(_lalafo_hourly_task):
        logger.error(
            "Restarting hourly Lalafo inbox after %s",
            _task_error_name(_lalafo_hourly_task) or "stop",
        )
        _lalafo_hourly_task = asyncio.create_task(
            _run_hourly_lalafo_reply(), name="lalafo-hourly-reply"
        )
        restarted += 1

    if (
        settings.run_bot
        and settings.service_keepalive_enabled
        and _task_stopped(_service_keepalive_task)
    ):
        logger.error(
            "Restarting free-cloud keepalive after %s",
            _task_error_name(_service_keepalive_task) or "stop",
        )
        _service_keepalive_task = asyncio.create_task(
            _keep_service_awake(), name="free-cloud-keepalive"
        )
        restarted += 1

    if restarted:
        _background_watchdog_state["restart_count"] = int(
            _background_watchdog_state.get("restart_count") or 0
        ) + restarted
    return restarted


async def _watch_background_tasks() -> None:
    interval = max(10.0, get_settings().background_watchdog_seconds)
    while True:
        try:
            await asyncio.sleep(interval)
            await _repair_background_tasks_once()
            _background_watchdog_state.update(
                state="running",
                last_check_at=_now(),
                last_error=None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # This outer watchdog must itself survive every individual repair.
            _background_watchdog_state.update(
                state="recovering",
                last_check_at=_now(),
                last_error=type(exc).__name__,
            )
            logger.exception("Background watchdog cycle failed")


@app.on_event("startup")
async def startup() -> None:
    global _bot_runtime, _lalafo_bot_runtime, _bot_setup_task, _lalafo_bot_setup_task
    global _legacy_featured_cleanup_task
    global _keyboard_sync_task, _lalafo_auto_responder
    global _lalafo_watchdog_task, _lalafo_hourly_task, _apartment_scheduler_task
    global _service_keepalive_task, _background_watchdog_task, _matching_worker_task, _payment_review_worker_task
    global _shutting_down
    global _lalafo_mcp_context
    settings = get_settings()
    _shutting_down = False
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs every proxy probe at INFO. On the 0.1-vCPU free instance this
    # noise can consume more CPU than the actual recovery work.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    _lalafo_mcp_context = lalafo_mcp.session_manager.run()
    await _lalafo_mcp_context.__aenter__()
    settings.require_run_trigger_secret()
    if settings.run_bot and not settings.xpay_auto_enabled:
        try:
            from app.xpay_vault import load_stored_credentials
            await load_stored_credentials(settings)
        except Exception as exc:
            logger.warning("XPAY configuration unavailable: %s", type(exc).__name__)
    if settings.run_bot and settings.xpay_auto_enabled:
        warm_task = asyncio.create_task(_warm_xpay(settings), name="xpay-warmup")
        _xpay_warm_tasks.add(warm_task)
        warm_task.add_done_callback(_xpay_warm_tasks.discard)
    if settings.run_bot:
        # Validate configuration synchronously, but do not wait for Telegram
        # network calls before FastAPI starts accepting customer webhooks.
        settings.require_telegram_webhook_url()
        settings.require_telegram_webhook_secret()
        _bot_runtime = await create_runtime()
        if settings.lalafo_bot_token and settings.lalafo_bot_cloud_enabled:
            _lalafo_bot_runtime = await create_runtime(
                bot_token=settings.require_lalafo_bot_token(), lalafo_only=True
            )
        _bot_setup_state.update(state="configuring", last_error=None)
        _bot_setup_task = asyncio.create_task(
            _configure_main_bot(), name="telegram-setup-maintainer"
        )
        if _lalafo_bot_runtime is not None:
            _lalafo_bot_setup_task = asyncio.create_task(
                _configure_lalafo_bot(), name="lalafo-telegram-setup-maintainer"
            )
        logger.info("Telegram runtime ready; network setup continues in background")
        from app.matching.worker import run_matching_worker

        _matching_worker_task = asyncio.create_task(
            run_matching_worker(_bot_runtime), name="personal-matching-worker"
        )
        logger.info("Personal apartment matching worker enabled")
        from app.payments.worker import run_payment_review_worker

        _payment_review_worker_task = asyncio.create_task(
            run_payment_review_worker(_bot_runtime), name="payment-review-worker"
        )
        # Card presentation changes apply to new publications only.
        # Do not rewrite historical group messages during application startup.
        if (
            IN_PROCESS_QUEUE_DISPATCHER_ENABLED
            and settings.hosted_apartment_scheduler_enabled
        ):
            _apartment_scheduler_task = asyncio.create_task(
                _run_hosted_apartment_scheduler(), name="apartment-scheduler"
            )
            logger.info("Hosted lightweight apartment queue dispatcher enabled")
        if settings.service_keepalive_enabled:
            _service_keepalive_state.update(
                state="starting",
                last_error=None,
                consecutive_failures=0,
            )
            _service_keepalive_task = asyncio.create_task(
                _keep_service_awake(), name="free-cloud-keepalive"
            )
            logger.info("Free-cloud keepalive enabled")
    if settings.lalafo_auto_reply_enabled and settings.lalafo_auto_reply_web_enabled:
        _lalafo_auto_responder = _build_lalafo_auto_responder()
        _lalafo_auto_responder.start()
        _lalafo_watchdog_task = asyncio.create_task(
            _watch_lalafo_auto_responder(), name="lalafo-auto-reply-watchdog"
        )
        logger.info("Lalafo cloud auto-reply supervisor enabled")
    if settings.lalafo_hourly_reply_enabled:
        _lalafo_hourly_state.update(state="starting", last_error=None)
        _lalafo_hourly_task = asyncio.create_task(
            _run_hourly_lalafo_reply(), name="lalafo-hourly-reply"
        )
        logger.info("Hourly sealed-session Lalafo reply enabled")
    # One harmless cleanup call disconnects the old advertising bot.  No
    # advertising runtime, route, scheduler, or publisher is started anymore.
    _legacy_featured_cleanup_task = asyncio.create_task(
        _remove_legacy_featured_webhook(), name="retired-advertising-bot-cleanup"
    )
    _background_watchdog_state.update(state="starting", last_error=None)
    _background_watchdog_task = asyncio.create_task(
        _watch_background_tasks(), name="background-task-watchdog"
    )


@app.on_event("shutdown")
async def shutdown() -> None:
    global _bot_runtime, _lalafo_bot_runtime, _bot_setup_task, _lalafo_bot_setup_task
    global _legacy_featured_cleanup_task
    global _keyboard_sync_task, _lalafo_auto_responder
    global _lalafo_watchdog_task, _lalafo_hourly_task, _apartment_scheduler_task
    global _service_keepalive_task, _background_watchdog_task, _matching_worker_task, _payment_review_worker_task
    global _shutting_down
    global _lalafo_mcp_context
    _shutting_down = True
    try:
        from app.xpay import close_shared_client
        await close_shared_client()
    except Exception:
        logger.debug("XPAY client close failed", exc_info=True)
    if _lalafo_mcp_context is not None:
        await _lalafo_mcp_context.__aexit__(None, None, None)
        _lalafo_mcp_context = None
    if _background_watchdog_task is not None and not _background_watchdog_task.done():
        _background_watchdog_task.cancel()
        with suppress(asyncio.CancelledError):
            await _background_watchdog_task
    _background_watchdog_task = None
    if _lalafo_hourly_task is not None and not _lalafo_hourly_task.done():
        _lalafo_hourly_task.cancel()
        with suppress(asyncio.CancelledError):
            await _lalafo_hourly_task
    _lalafo_hourly_task = None
    if _payment_review_worker_task is not None and not _payment_review_worker_task.done():
        _payment_review_worker_task.cancel()
        with suppress(asyncio.CancelledError):
            await _payment_review_worker_task
    _payment_review_worker_task = None
    if _matching_worker_task is not None and not _matching_worker_task.done():
        _matching_worker_task.cancel()
        with suppress(asyncio.CancelledError):
            await _matching_worker_task
    _matching_worker_task = None
    if _service_keepalive_task is not None and not _service_keepalive_task.done():
        _service_keepalive_task.cancel()
        with suppress(asyncio.CancelledError):
            await _service_keepalive_task
    _service_keepalive_task = None
    if _bot_setup_task is not None and not _bot_setup_task.done():
        _bot_setup_task.cancel()
        with suppress(asyncio.CancelledError):
            await _bot_setup_task
    _bot_setup_task = None
    if (
        _lalafo_bot_setup_task is not None
        and not _lalafo_bot_setup_task.done()
    ):
        _lalafo_bot_setup_task.cancel()
        with suppress(asyncio.CancelledError):
            await _lalafo_bot_setup_task
    _lalafo_bot_setup_task = None
    if (
        _legacy_featured_cleanup_task is not None
        and not _legacy_featured_cleanup_task.done()
    ):
        _legacy_featured_cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await _legacy_featured_cleanup_task
    _legacy_featured_cleanup_task = None
    if _apartment_scheduler_task is not None and not _apartment_scheduler_task.done():
        _apartment_scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await _apartment_scheduler_task
    _apartment_scheduler_task = None
    if _lalafo_watchdog_task is not None and not _lalafo_watchdog_task.done():
        _lalafo_watchdog_task.cancel()
        with suppress(asyncio.CancelledError):
            await _lalafo_watchdog_task
    _lalafo_watchdog_task = None
    if _lalafo_auto_responder is not None:
        await _lalafo_auto_responder.close()
        _lalafo_auto_responder = None
    if _keyboard_sync_task is not None and not _keyboard_sync_task.done():
        _keyboard_sync_task.cancel()
        with suppress(asyncio.CancelledError):
            await _keyboard_sync_task
    _keyboard_sync_task = None
    if _bot_runtime is not None:
        await _bot_runtime.close()
        _bot_runtime = None
    if _lalafo_bot_runtime is not None:
        await _lalafo_bot_runtime.close()
        _lalafo_bot_runtime = None


@app.post("/telegram/lalafo-webhook")
async def lalafo_webhook(
    request: Request,
    secret_token: str | None = Header(
        default=None, alias="X-Telegram-Bot-Api-Secret-Token"
    ),
) -> Response:
    runtime = _lalafo_bot_runtime
    settings = get_settings()
    if runtime is None or not settings.lalafo_bot_token:
        return Response(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    if secret_token != settings.require_telegram_webhook_secret():
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    update = Update.model_validate(await request.json(), context={"bot": runtime.bot})
    try:
        await runtime.dispatcher.feed_update(
            runtime.bot,
            update,
            **runtime.workflow_data,
        )
    except Exception as exc:
        logger.exception("Dedicated Lalafo webhook update failed")
        if update.message is not None:
            await runtime.bot.send_message(
                update.message.chat.id,
                f"⚠️ Ошибка обработки ссылки: {exc}",
            )
    return Response(content="ok")


@app.post("/internal/lalafo/publish")
async def relay_lalafo_publish(
    payload: LalafoRelayRequest,
    relay_secret: str | None = Header(default=None, alias="X-Lalafo-Relay-Secret"),
) -> JSONResponse:
    settings = get_settings()
    expected_secrets = tuple(
        value
        for value in (
            settings.lalafo_relay_secret,
            settings.callback_secret,
            settings.lalafo_bot_token,
        )
        if value
    )
    if not expected_secrets or not any(
        secrets.compare_digest(relay_secret or "", expected)
        for expected in expected_secrets
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid relay secret")
    runtime = _bot_runtime
    if runtime is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Bot is starting")
    ad = payload.ad.model_copy(update={"district": payload.district or payload.ad.district})
    apartments = runtime.workflow_data["apartments"]
    signer = runtime.workflow_data["signer"]
    apartment = await apartments.upsert_discovered(ad, discovery_priority=True)
    publisher = TelegramPublisher(
        runtime.bot,
        chat_id=settings.telegram_group_id,
        signer=signer,
        bot_username=settings.telegram_bot_username,
        support_url=settings.support_bot_url,
        max_photos=settings.max_photos_per_apartment,
    )
    published = await publisher.publish(apartment.id, ad)
    await apartments.mark_published(
        apartment.id,
        chat_id=settings.telegram_group_id,
        message_id=published.message_id,
    )
    return JSONResponse({"ok": True, "lalafo_id": ad.lalafo_id, "message_id": published.message_id})


@app.post("/internal/lalafo/ingest")
async def relay_lalafo_ingest(
    payload: LalafoIngestRequest,
    relay_secret: str | None = Header(default=None, alias="X-Lalafo-Relay-Secret"),
) -> JSONResponse:
    """Accept filtered inventory from the Windows Lalafo network worker."""
    settings = get_settings()
    expected_secrets = tuple(
        value
        for value in (
            settings.lalafo_relay_secret,
            settings.callback_secret,
            settings.lalafo_bot_token,
        )
        if value
    )
    if not expected_secrets or not any(
        secrets.compare_digest(relay_secret or "", expected)
        for expected in expected_secrets
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid relay secret")
    runtime = _bot_runtime
    if runtime is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Bot is starting")
    apartments = runtime.workflow_data["apartments"]
    from scripts.publish_inventory import _valid
    from urllib.parse import urlsplit
    rejected = {}
    stored = 0
    for ad in payload.ads[:240]:
        host = urlsplit(ad.source_url).hostname
        valid, reason = _valid(ad, settings)
        if host not in {"lalafo.kg", "www.lalafo.kg"} or ad.lalafo_id <= 0:
            valid, reason = False, "not_lalafo"
        if not valid:
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        await apartments.upsert_discovered(ad)
        stored += 1
    # The residential collector is now a discovery source, not a publisher.
    # Build the cloud queue immediately after a successful relay so the hosted
    # dispatcher can publish the first card on its next lightweight tick.
    from app.inventory import InventoryRepository

    queued = await InventoryRepository(apartments.sessions).schedule_period()
    return JSONResponse({"ok": True, "stored": stored, "queued": queued, "rejected": rejected})


@app.post("/internal/lalafo/owner-batch")
async def owner_batch(request: Request) -> JSONResponse:
    from app.owner_batch import consume, store
    if _bot_runtime is None:
        raise HTTPException(status_code=503)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8 * 1024 * 1024:
            raise HTTPException(status_code=413)
        body.extend(chunk)
    apartments = _bot_runtime.workflow_data["apartments"]
    if not await consume(apartments.sessions, body):
        raise HTTPException(status_code=425)
    return JSONResponse(await store(apartments, body))


@app.get("/health")
async def health() -> JSONResponse:
    settings = get_settings()
    if settings.run_bot and _bot_runtime is None:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "error", "bot": "stopped"},
        )
    scheduler_running = (
        _apartment_scheduler_task is not None
        and not _apartment_scheduler_task.done()
    )
    auto_reply: dict[str, Any] | str = "disabled"
    if settings.lalafo_hourly_reply_enabled:
        auto_reply = dict(_lalafo_hourly_state)
    if settings.lalafo_auto_reply_enabled and settings.lalafo_auto_reply_web_enabled:
        responder = _lalafo_auto_responder
        auto_reply = (
            responder.status(
                stale_after_seconds=settings.lalafo_auto_reply_stale_seconds
            )
            if responder is not None
            else {"state": "stopped"}
        )
        # The watchdog repairs this auxiliary worker.  Never make Koyeb restart
        # the customer/payment bot merely because Lalafo itself is unavailable.
    hosted_feed = {}
    if _bot_runtime is not None and getattr(_bot_runtime, "workflow_data", {}).get("apartments") is not None:
        from app.models import RentalFeedState
        from sqlalchemy import select
        async with _bot_runtime.workflow_data["apartments"].sessions() as session:
            states = (await session.scalars(select(RentalFeedState).where(
                RentalFeedState.key.in_(["myhouse_feed", "stroka_feed", "house_feed", "diesel_feed", "cloud_owner_feed", "primary_feed", "telegram_feed", "central_feed", "profile_originals", "district_medians", "business_monitor", "queue_reserve", "dec13_repeats"])
            ))).all()
            hosted_feed = {row.key: row.value for row in states}
    return JSONResponse(
        content={
            "status": "ok",
            "hosted_rental_feed": hosted_feed,
            "bot": "running" if settings.run_bot else "disabled",
            "xpay_auto_payment": "ready" if settings.xpay_auto_enabled else "disabled",
            "payment_access_mode": (
                "automatic" if settings.xpay_auto_enabled else "manual"
            ),
            "payment_review_worker": (
                ("recovery_only" if settings.xpay_auto_enabled else "running")
                if settings.run_bot and not _task_stopped(_payment_review_worker_task)
                else "stopped" if settings.run_bot else "disabled"
            ),
            "telegram_inventory": hosted_feed.get("telegram_feed", "starting"),
            "lalafo_inventory": hosted_feed.get("primary_feed", {"state": "starting", "runner": "koyeb"}),
            "listing_validity_days": MAX_LISTING_AGE_DAYS,
            "payment_receipt_required": False,
            "single_contact_tariff": {"plan": SINGLE_PLAN, "price": SINGLE_PRICE, "scope": "apartment", "phone_bound": True},
            "contact_tariff": {"plan": WEEKLY_PLAN, "price": WEEK_PRICE, "expires": True, "days": 7, "storage": "persistent_ledger"},
            "lifetime_tariff": None,
            "payment_review": "ready" if settings.admin_user_id > 0 else "admin_missing",
            "telegram_setup": (
                dict(_bot_setup_state) if settings.run_bot else "disabled"
            ),
            "lalafo_link_bot": (
                dict(_lalafo_bot_setup_state)
                if settings.run_bot
                and settings.lalafo_bot_token
                and settings.lalafo_bot_cloud_enabled
                else (
                    "disabled"
                )
            ),
            "free_cloud_keepalive": (
                dict(_service_keepalive_state)
                if settings.run_bot and settings.service_keepalive_enabled
                else "disabled"
            ),
            "background_watchdog": dict(_background_watchdog_state),
            "personal_matching": (
                "running"
                if settings.run_bot
                and _matching_worker_task is not None
                and not _matching_worker_task.done()
                else "recovering" if settings.run_bot else "disabled"
            ),
            "lalafo_auto_reply": auto_reply,
            "publication_policy": {
                "daily_target": MAX_PUBLICATIONS_PER_DAY, "max_rent_price": TWO_ROOM_MAX_PRICE, "max_rent_by_rooms": {"studio": RENT_MAX_PRICE, "1": RENT_MAX_PRICE, "2": TWO_ROOM_MAX_PRICE}, "start": "05:00", "end": "02:00",
                "timezone": "Asia/Bishkek", "spacing_minutes": PUBLICATION_SPACING_MINUTES, "central_batch_interval_hours": 2, "watermark_check": False,
                "repeat_after_hours": REPOST_AFTER_HOURS, "allowed_sources": ["lalafo.kg", "t.me", "diesel.elcat.kg", "www.house.kg", "stroka.kg", "myhouse.kg"],
                "feed_runner": "koyeb", "minimum_reserve": 20,
                "selection_priority": "named_center_then_value_then_price",
                "market_preference": {"refresh": "daily", "max_median_ratio": 1.1, "minimum_samples": 5},
                "seller_mix": {"mode": "owners_first_with_realtor_backfill", "realtor_min_percent": 0, "realtor_max_percent": 100, "unknown_included": False,
                               "realtor_daily_target": 0, "realtor_daily_max": MAX_PUBLICATIONS_PER_DAY},
                "single_photo_duplicate_guard": True,
                "requested_cards": {"total_publications": 2, "duration_hours": 24, "minimum_gap_hours": 48, "approved_repeat_gap_hours": 3, "included_in_daily_target": False, "initial_send_counts": True},
                "telegram_source_channels": len(settings.telegram_source_channels),
                "source_summary": {
                    "total_sources": 5 + len(settings.telegram_source_channels),
                    "diesel_sections": 2, "house_kg_sources": 1, "stroka_sources": 1, "myhouse_sources": 1,
                    "lalafo_sources": 1,
                    "telegram_sources": len(settings.telegram_source_channels),
                    "lalafo_search_routes": len(INVENTORY_SEARCH_URLS),
                },
                "shared_housing": {"enabled": False, "daily_target": 0},
            },
            "apartment_scheduler": (
                {
                    "state": "running" if scheduler_running else "recovering",
                    **_apartment_scheduler_state,
                }
                if settings.run_bot
                and IN_PROCESS_QUEUE_DISPATCHER_ENABLED
                and settings.hosted_apartment_scheduler_enabled
                else "disabled"
            ),
        }
    )


@app.post("/telegram/webhook", include_in_schema=False)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> Response:
    settings = get_settings()
    runtime = _bot_runtime
    if not settings.run_bot or runtime is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    expected = settings.require_telegram_webhook_secret()
    if not x_telegram_bot_api_secret_token or not secrets.compare_digest(
        x_telegram_bot_api_secret_token, expected
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    update = Update.model_validate(await request.json(), context={"bot": runtime.bot})
    try:
        await runtime.dispatcher.feed_update(
            runtime.bot,
            update,
            **runtime.workflow_data,
        )
    except TelegramForbiddenError:
        # Retrying an update cannot restore a user's permission to message them.
        logger.info("Telegram update could not be delivered: bot access denied")
    except TelegramBadRequest as exc:
        expired = "query is too old" in str(exc).lower() or "query_id_invalid" in str(exc).lower()
        if not isinstance(exc.method, AnswerCallbackQuery) or not expired:
            raise
        logger.info("Telegram callback expired; acknowledging update without retry")
    return Response(status_code=status.HTTP_200_OK)


def _miniapp_context(payload: MiniAppRequest):
    settings = get_settings()
    runtime = _bot_runtime
    if not settings.run_bot or runtime is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Сервис временно недоступен.",
        )
    user = verify_telegram_init_data(
        payload.init_data,
        bot_token=settings.require_bot_token(),
    )
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Не удалось подтвердить пользователя Telegram.",
        )
    signer = TokenSigner(settings.require_callback_secret())
    from app.analytics import unwrap_campaign
    start_param, _ = unwrap_campaign(payload.start_param)
    if start_param.startswith("personal_"):
        start_param = start_param[len("personal_"):]
    apartment_id = signer.verify_start_id("miniapp-apartment", start_param)
    if apartment_id is None:
        apartment_id = signer.decode_public_start_id(start_param)
    if apartment_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ссылка на квартиру недействительна.",
        )
    return settings, runtime, user, apartment_id


async def _miniapp_contact_status(runtime, user_id: int, apartment_id: int, plan: str | None):
    result = await runtime.workflow_data["service"].contact_status(user_id, apartment_id)
    if plan == PERSONAL_PLAN and result.status != "unavailable":
        from app.payments.service import ContactResult
        grant = await runtime.workflow_data["payments"].active_personal_access(user_id)
        if grant is not None:
            return ContactResult("approved", result.apartment, PERSONAL_PLAN, grant.access_expires_at)
        request = await runtime.workflow_data["payments"].get_access(user_id, apartment_id)
        request_status = request.status if request and request.plan == PERSONAL_PLAN else "unpaid"
        if request_status in {"approved", "prepared"}:
            request_status = "unpaid"
        return ContactResult(request_status, result.apartment, PERSONAL_PLAN)
    return result


def _miniapp_result_payload(result) -> dict[str, Any]:
    apartment = result.apartment
    if apartment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Квартира больше недоступна.",
        )
    response: dict[str, Any] = {
        "status": result.status,
        "price": plan_price(getattr(result, "plan", None) or WEEK_PLAN),
        "plan": getattr(result, "plan", None),
        "personal_setup_url": f"https://t.me/{get_settings().telegram_bot_username.lstrip('@')}?start=personal",
    }
    if result.status == "approved":
        response["phone"] = display_phone(apartment.phone)
        response["apartment"] = {
            "rooms": apartment.rooms,
            "district": apartment.district or "Центр",
            "city": apartment.city,
            "price": apartment.price,
            "deposit": apartment.deposit,
            "description": getattr(apartment, "source_description", None) or "",
            "photo_urls": [
                url
                for url in (apartment.photo_urls or [])[:4]
                if isinstance(url, str) and url.startswith(("https://", "http://"))
            ],
        }
        if result.access_expires_at is not None:
            expiry = result.access_expires_at
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=UTC)
            local_expiry = expiry.astimezone(ZoneInfo("Asia/Bishkek"))
            response["expires_at_text"] = local_expiry.strftime("%d.%m.%Y %H:%M")
    return response


async def _record_funnel(
    runtime: Any,
    user_id: int,
    event_name: str,
    *,
    apartment_id: int | None = None,
) -> None:
    matching = runtime.workflow_data.get("matching")
    if matching is not None:
        profile = await matching.profile(user_id)
        await matching.event(
            user_id,
            event_name,
            source=profile.source if profile is not None else "telegram",
            apartment_id=apartment_id,
        )


from app.advertising import router as advertising_router

app.include_router(advertising_router)

from app.manual_card_photos import router as manual_card_photo_router

app.include_router(manual_card_photo_router)



class CatalogRequest(BaseModel):
    init_data: str


@app.get("/catalog", response_class=HTMLResponse, include_in_schema=False)
async def telegram_catalog() -> HTMLResponse:
    from app.telegram.catalog import catalog_html
    return HTMLResponse(catalog_html(), headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self' https://telegram.org 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src https: data:; "
            "connect-src 'self'; frame-ancestors https://web.telegram.org"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    })


@app.post("/catalog/api/list", include_in_schema=False)
async def telegram_catalog_list(payload: CatalogRequest, response: Response) -> dict[str, Any]:
    from app.telegram.catalog import catalog_card
    settings = get_settings()
    runtime = _bot_runtime
    response.headers["Cache-Control"] = "no-store"
    if not settings.run_bot or runtime is None:
        raise HTTPException(status_code=503, detail="Сервис временно недоступен.")
    user = verify_telegram_init_data(payload.init_data, bot_token=settings.require_bot_token())
    if user is None:
        raise HTTPException(status_code=401, detail="Откройте каталог через Telegram.")
    signer = TokenSigner(settings.require_callback_secret())
    apartments = await runtime.workflow_data["matching"].current_apartments(limit=500)
    access = await runtime.workflow_data["payments"].active_weekly_access(user.id)
    # Catalog contains only explicitly approved public fields, never contact details.
    return {
        "apartments": [catalog_card(apartment, signer) for apartment in apartments],
        "access": access is not None,
        "user_id": user.id,
    }


@app.get("/miniapp", response_class=HTMLResponse, include_in_schema=False)
async def telegram_mini_app() -> HTMLResponse:
    settings = get_settings()
    payment_urls = {} if settings.xpay_auto_enabled else {WEEK_PLAN: _finik_payment_url(settings, WEEK_PLAN)}
    return HTMLResponse(
        mini_app_html(
            payment_urls=payment_urls,
            support_url=f"https://t.me/{settings.telegram_bot_username.lstrip(chr(64))}?start=support",
            prefetch_checkout=bool(settings.xpay_auto_enabled and settings.miniapp_prefetch_checkout),
        ),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self' https://telegram.org 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; img-src https: data:; "
                "connect-src 'self'; frame-ancestors https://web.telegram.org"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/miniapp/api/session", include_in_schema=False)
async def miniapp_session(payload: MiniAppRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
    settings, runtime, user, apartment_id = _miniapp_context(payload)
    result = await _miniapp_contact_status(runtime, user.id, apartment_id, payload.plan)
    if result.status != "approved" and payload.check_payment and settings.xpay_auto_enabled:
        from app.xpay import claim_contact_status_check, reconcile

        sessions = runtime.workflow_data["payments"].sessions
        try:
            async with asyncio.timeout(4):
                token = await claim_contact_status_check(sessions, user.id, apartment_id)
                if token is not None:
                    outcome, request_id, _ = await reconcile(sessions, settings, token)
                    if outcome in {"approved", "already_paid"} and request_id is not None:
                        background_tasks.add_task(_deliver_verified_finik_access, runtime, settings, request_id)
                        result = await _miniapp_contact_status(runtime, user.id, apartment_id, payload.plan)
        except Exception as exc:
            logger.warning("XPAY customer status check unavailable: %s", type(exc).__name__)
    if result.status == "unavailable":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Квартира больше недоступна.",
        )
    response = _miniapp_result_payload(result)
    if result.status != "approved" and getattr(result.apartment, "price", None) is not None:
        apartment = result.apartment
        response["listing_preview"] = {
            "district": getattr(apartment, "district", None) or "",
            "price": apartment.price,
        }
    response["automatic_payment"] = bool(
        getattr(settings, "xpay_auto_enabled", False)
    )
    response["lifetime_available"] = False
    response["monthly_available"] = False
    bot_url = f"https://t.me/{settings.telegram_bot_username.lstrip('@')}"
    response["privacy_url"] = f"{bot_url}?start=privacy"
    response["personal_setup_url"] = f"{bot_url}?start=personal"
    from app.analytics import tracked_link, unwrap_campaign
    if getattr(settings, "callback_secret", None):
        response["share_url"] = tracked_link(TokenSigner(settings.callback_secret), apartment_id,
                                            source="share", bot_username=settings.telegram_bot_username)
    if payload.track_open:
        background_tasks.add_task(_record_miniapp_open, runtime, user.id, apartment_id)
        from app.analytics import record_event
        matching = runtime.workflow_data.get("matching")
        sessions = getattr(matching, "sessions", None)
        background_tasks.add_task(record_event, sessions, user.id, "card_opened",
                                  source=unwrap_campaign(payload.start_param)[1], apartment_id=apartment_id)
        if result.status not in {"approved", "unavailable"}:
            background_tasks.add_task(record_event, sessions, user.id, "tariff_viewed", apartment_id=apartment_id)
    if result.status == "approved":
        from app.analytics import record_event
        matching = runtime.workflow_data.get("matching")
        background_tasks.add_task(record_event, getattr(matching, "sessions", None), user.id, "contact_viewed",
                                  apartment_id=apartment_id, dedupe_key=f"viewed:{user.id}:{apartment_id}")
        request_id = getattr(result, "payment_request_id", None)
        if request_id:
            payments = runtime.workflow_data.get("payments")
            background_tasks.add_task(
                record_event, getattr(payments, "sessions", None), user.id, "paid_contact_opened",
                apartment_id=apartment_id, request_id=request_id,
                dedupe_key=f"paid-contact-open:{request_id}",
            )
    return response


@app.post("/miniapp/api/event", include_in_schema=False)
async def miniapp_event(payload: MiniAppEvent):
    _, runtime, user, apartment_id = _miniapp_context(payload)
    from app.analytics import record_checkout_click, record_event, unwrap_campaign
    if payload.event == "checkout_clicked" and payload.checkout_click_id:
        sessions = getattr(runtime.workflow_data.get("payments"), "sessions", None)
        await record_checkout_click(sessions, user.id, apartment_id, payload.plan,
                                    payload.checkout_click_id, "clicked")
        return {"ok": True}
    matching = runtime.workflow_data.get("matching")
    await record_event(getattr(matching, "sessions", None), user.id, payload.event,
                       source=unwrap_campaign(payload.start_param)[1], apartment_id=apartment_id,
                       plan=payload.plan if payload.plan in OFFERED_CONTACT_PLANS else None)
    return {"ok": True}


async def _record_miniapp_open(runtime: Any, user_id: int, apartment_id: int) -> None:
    try:
        await _record_funnel(runtime, user_id, "card_opened", apartment_id=apartment_id)
    except Exception:
        logger.exception("Could not record Mini App open")


async def _record_payment_funnel_safely(
    runtime: Any, user_id: int, event_name: str, apartment_id: int
) -> None:
    try:
        await _record_funnel(
            runtime, user_id, event_name, apartment_id=apartment_id
        )
    except Exception:
        logger.exception("Could not record payment funnel event %s", event_name)


async def _notify_payment_admin_safely(
    runtime: Any, settings: Any, payments: Any, request: Any
) -> None:
    from app.payments.review import notify_payment_admin

    try:
        await notify_payment_admin(
            runtime.bot,
            payments,
            settings,
            TokenSigner(settings.require_callback_secret()),
            request,
        )
    except Exception:
        # The persistent review worker retries the pending row. The customer
        # should still see an accepted claim instead of a misleading error.
        logger.exception("Could not notify payment administrator")


@app.post("/miniapp/api/consent", include_in_schema=False)
async def miniapp_consent(payload: MiniAppRequest) -> dict[str, Any]:
    settings, runtime, user, apartment_id = _miniapp_context(payload)
    await runtime.workflow_data["terms_consents"].accept(user.id)
    result = await _miniapp_contact_status(runtime, user.id, apartment_id, payload.plan)
    response = _miniapp_result_payload(result)
    response["lifetime_available"] = False
    response["monthly_available"] = False
    response["terms_accepted"] = True
    response["terms_text"] = TERMS_TEXT
    bot_url = f"https://t.me/{settings.telegram_bot_username.lstrip('@')}"
    response["privacy_url"] = f"{bot_url}?start=privacy"
    response["personal_setup_url"] = f"{bot_url}?start=personal"
    response["support_url"] = f"{bot_url}?start=support"
    return response


@app.post("/miniapp/api/availability", include_in_schema=False)
async def miniapp_availability(payload: MiniAppRequest) -> dict[str, Any]:
    _, runtime, _, apartment_id = _miniapp_context(payload)
    result = await runtime.workflow_data["availability"].check(apartment_id)
    return {"status": result.status, "checked_at": result.checked_at.isoformat(), "message": result.message}


@app.post("/miniapp/api/prepare", include_in_schema=False)
async def miniapp_prepare_payment(payload: MiniAppRequest) -> dict[str, Any]:
    settings, runtime, user, apartment_id = _miniapp_context(payload)
    plan = payload.plan or WEEKLY_PLAN
    if plan not in OFFERED_CONTACT_PLANS:
        raise HTTPException(status_code=400, detail="Неизвестный тариф.")
    if (
        plan == LIFETIME_PLAN
        and not _finik_payment_url(settings, plan)
        and not _uses_xpay_checkout(settings, plan)
    ):
        raise HTTPException(status_code=503, detail="Бессрочный тариф временно недоступен.")
    result = await _miniapp_contact_status(runtime, user.id, apartment_id, payload.plan)
    if result.status in {"approved", "unavailable", "pending"}:
        return _miniapp_result_payload(result)
    payments = runtime.workflow_data["payments"]
    try:
        submission = await payments.submit(
            user_id=user.id, apartment_id=apartment_id, username=user.username,
            first_name=user.first_name, plan=plan, prepare_only=True,
        )
        if submission.outcome == "approved":
            return _miniapp_result_payload(await _miniapp_contact_status(runtime, user.id, apartment_id, plan))
        if getattr(submission.request, "plan", plan) != plan:
            return _miniapp_result_payload(await _miniapp_contact_status(runtime, user.id, apartment_id, plan))
        url = await _xpay_checkout_url(settings, payments, submission.request,
                                        apartment_id=apartment_id, plan=plan)
        prepared = await payments.get_request(submission.request.id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Квартира больше недоступна.") from exc
    except Exception as exc:
        logger.exception("Could not prepare XPAY checkout")
        raise HTTPException(status_code=503, detail="Не удалось подготовить оплату. Попробуйте ещё раз.") from exc
    created = prepared.created_at if _uses_xpay_checkout(settings, plan) else datetime.now(UTC)
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return {"payment_url": url, "expires_at_ms": int(created.timestamp() * 1000) + 300_000}


@app.post("/miniapp/api/discard", include_in_schema=False)
async def miniapp_discard_prefetched_checkout(payload: MiniAppRequest) -> dict[str, Any]:
    """Drop a prefetched checkout the customer never opened (tariff switch)."""
    settings, runtime, user, apartment_id = _miniapp_context(payload)
    plan = payload.plan or WEEKLY_PLAN
    if plan not in OFFERED_CONTACT_PLANS or not settings.xpay_auto_enabled:
        return {"discarded": False}
    from app.xpay import discard_unopened_checkout
    payments = runtime.workflow_data["payments"]
    return {"discarded": await discard_unopened_checkout(payments.sessions, user_id=user.id, plan=plan, apartment_id=apartment_id)}


@app.post("/miniapp/api/start", include_in_schema=False)
async def miniapp_start_payment(
    payload: MiniAppRequest, background_tasks: BackgroundTasks
) -> dict[str, Any]:
    context = _miniapp_context(payload)
    _, runtime, user, apartment_id = context
    click_id = payload.checkout_click_id
    sessions = getattr(runtime.workflow_data.get("payments"), "sessions", None)
    from app.analytics import record_checkout_click

    try:
        response = await _start_miniapp_checkout(payload, background_tasks, context)
    except Exception as exc:
        if click_id:
            await record_checkout_click(sessions, user.id, apartment_id, payload.plan, click_id, "clicked")
            await record_checkout_click(sessions, user.id, apartment_id, payload.plan, click_id,
                                        "error", reason=str(getattr(exc, "status_code", "unexpected")))
        raise
    if click_id:
        url = response.get("payment_url")
        background_tasks.add_task(record_checkout_click, sessions, user.id, apartment_id,
                                  payload.plan, click_id, "clicked")
        background_tasks.add_task(record_checkout_click, sessions, user.id, apartment_id,
                                  payload.plan, click_id, "link" if url else "no_link", url=url)
    return response


async def _start_miniapp_checkout(payload, background_tasks, context):
    settings, runtime, user, apartment_id = context
    service = runtime.workflow_data["service"]
    plan = payload.plan or WEEKLY_PLAN
    if plan not in (*OFFERED_CONTACT_PLANS, WEEK_PLAN):
        raise HTTPException(status_code=400, detail="Неизвестный тариф.")
    result = await _miniapp_contact_status(runtime, user.id, apartment_id, plan)
    if result.status in {"approved", "unavailable", "pending"}:
        return _miniapp_result_payload(result)
    if plan == WEEK_PLAN:
        raise HTTPException(status_code=400, detail="Обновите Mini App и выберите тариф.")
    if (
        plan == LIFETIME_PLAN
        and not _finik_payment_url(settings, plan)
        and not _uses_xpay_checkout(settings, plan)
    ):
        raise HTTPException(status_code=503, detail="Бессрочный тариф временно недоступен.")
    payment_url = (
        "" if _uses_xpay_checkout(settings, plan) else _finik_payment_url(settings, plan)
    )
    if not payment_url and not _uses_xpay_checkout(settings, plan):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Этот тариф временно недоступен.",
        )
    payment_request = None
    if result.status != "approved":
        await runtime.workflow_data["terms_consents"].accept(user.id)
        payment_sessions = getattr(runtime.workflow_data.get("payments"), "sessions", None)
        if settings.xpay_auto_enabled and payment_sessions is not None:
            # A previous Mini App may have prefetched a different tariff.
            # Close only checkouts that were never opened, before submit()
            # changes the account's request plan.
            from app.xpay import discard_unopened_checkout
            for previous_plan in OFFERED_CONTACT_PLANS:
                if previous_plan != plan:
                    await discard_unopened_checkout(
                        payment_sessions,
                        user_id=user.id, plan=previous_plan, apartment_id=apartment_id,
                    )
        try:
            submission = await service.begin_payment(
                user_id=user.id,
                apartment_id=apartment_id,
                username=user.username,
                first_name=user.first_name,
                plan=plan,
            )
            payment_request = submission.request
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Квартира больше недоступна.",
            ) from exc
    if payment_request is not None and payment_request.status == "approved":
        return _miniapp_result_payload(await _miniapp_contact_status(runtime, user.id, apartment_id, plan))
    if payment_request is not None and not payment_url:
        try:
            payment_url = await _xpay_checkout_url(
                settings,
                runtime.workflow_data["payments"],
                payment_request,
                apartment_id=apartment_id,
                plan=plan,
            )
        except Exception as exc:
            from app.xpay import CheckoutPreparing, CheckoutTariffActive

            logger.warning("Could not create XPAY checkout: %s", type(exc).__name__)
            detail = "Не удалось открыть оплату. Попробуйте ещё раз."
            if isinstance(exc, CheckoutPreparing):
                detail = "XPAY ещё готовит ссылку. Нажмите «Оплатить» ещё раз через несколько секунд."
            elif isinstance(exc, CheckoutTariffActive):
                detail = "У вас открыта оплата другого тарифа. Вернитесь к нему или дождитесь окончания срока ссылки."
            from app.analytics import record_event
            matching = runtime.workflow_data.get("matching")
            await record_event(getattr(matching, "sessions", None), user.id, "checkout_error",
                               apartment_id=apartment_id, plan=plan, reason=type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=detail,
            ) from exc
    response = _miniapp_result_payload(result)
    if payment_request is not None:
        response["status"] = payment_request.status
        response["plan"] = getattr(payment_request, "plan", plan)
    from app.analytics import record_event
    matching = runtime.workflow_data.get("matching")
    background_tasks.add_task(record_event, getattr(matching, "sessions", None), user.id, "checkout_opened",
                              apartment_id=apartment_id, request_id=getattr(payment_request, "id", None),
                              plan=plan, amount=plan_price(plan))
    response["payment_url"] = payment_url
    response["price"] = plan_price(response.get("plan") or plan)
    response["automatic_payment"] = _uses_xpay_checkout(settings, plan)
    response["lifetime_available"] = False
    response["monthly_available"] = False
    background_tasks.add_task(
        _record_payment_funnel_safely,
        runtime,
        user.id,
        "payment_opened",
        apartment_id,
    )
    return response


@app.post("/miniapp/api/access", include_in_schema=False)
async def miniapp_issue_access(
    payload: MiniAppRequest, background_tasks: BackgroundTasks
) -> dict[str, Any]:
    settings, runtime, user, apartment_id = _miniapp_context(payload)
    service = runtime.workflow_data["service"]
    current = await _miniapp_contact_status(runtime, user.id, apartment_id, payload.plan)
    if current.status == "approved":
        return _miniapp_result_payload(current)
    if settings.xpay_auto_enabled:
        raise HTTPException(
            status_code=409,
            detail="Оплата подтверждается XPAY автоматически. Подождите несколько секунд.",
        )
    if not settings.admin_user_id:
        raise HTTPException(status_code=503, detail="Проверка оплаты временно недоступна. Обратитесь в поддержку.")
    if current.status not in {"awaiting_receipt", "pending"}:
        raise HTTPException(status_code=409, detail="Сначала откройте оплату.")
    payments = runtime.workflow_data["payments"]
    request = await payments.mark_payment_claimed(user_id=user.id, apartment_id=apartment_id)
    if request is None:
        raise HTTPException(status_code=409, detail="Сначала откройте оплату.")
    background_tasks.add_task(
        _record_payment_funnel_safely,
        runtime,
        user.id,
        "payment_claimed",
        apartment_id,
    )
    background_tasks.add_task(
        _notify_payment_admin_safely, runtime, settings, payments, request
    )
    return _miniapp_result_payload(await _miniapp_contact_status(runtime, user.id, apartment_id, payload.plan))


async def _deliver_verified_finik_access(
    runtime: Any, settings: Any, request_id: int
) -> None:
    """Deliver from a persistent receipt, preserving uncertain sends across restarts."""
    sessions = getattr(runtime.workflow_data["payments"], "sessions", None)
    if sessions is not None:
        from app.access_delivery import claim
        if not await claim(sessions, request_id):
            return
    delivered = False
    try:
        payment_request = await runtime.workflow_data["payments"].get_request(
            request_id
        )
        if payment_request is None or payment_request.status != "approved":
            if sessions is not None:
                from app.access_delivery import finish
                await finish(sessions, request_id, "closed", "NoApprovedAccess")
            return
        try:
            from app.payments.review import notify_verified_payment_admin

            await notify_verified_payment_admin(
                runtime.bot,
                runtime.workflow_data["payments"],
                settings,
                payment_request,
            )
        except Exception:
            # The payment worker retries this durable notification lease.
            logger.exception(
                "Could not notify administrator about verified payment %s",
                request_id,
            )
        from app.payments.single_contact import contact_view
        delivery_apartment = contact_view(payment_request, payment_request.apartment)
        if payment_request.plan == PERSONAL_PLAN:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            bot_url = f"https://t.me/{settings.telegram_bot_username.lstrip('@')}"
            await runtime.bot.send_message(
                payment_request.telegram_user_id,
                "✅ Тариф «Под вас» активен на 30 дней. "
                "Подходящие квартиры с номерами будут приходить в личный чат. "
                "Укажите бюджет, районы и число комнат. Доступ к контактам открыт.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="⚙️ Указать требования", url=f"{bot_url}?start=personal")
                ]]),
            )
        elif delivery_apartment is None:
            await runtime.bot.send_message(
                payment_request.telegram_user_id,
                ("Оплата подтверждена. Откройте выбранную карточку или напишите в поддержку."
                 if payment_request.plan == SINGLE_PLAN else
                 "Оплата подтверждена автоматически. Доступ ко всем контактам открыт."),
            )
            if payment_request.plan == SINGLE_PLAN:
                if sessions is not None:
                    from app.access_delivery import finish
                    await finish(sessions, request_id, "closed", "SingleContactChanged")
                return
        if delivery_apartment is not None:
            from app.telegram.private_delivery import send_private_contact

            await send_private_contact(
                runtime.bot,
                user_id=payment_request.telegram_user_id,
                apartment=delivery_apartment,
                support_url=settings.support_bot_url,
                max_photos=settings.max_photos_per_apartment,
                allow_photo_failure=True,
            )
        delivered = True
        if sessions is not None:
            from app.access_delivery import finish
            from app.analytics import record_event
            await finish(sessions, request_id, "delivered")
            await record_event(sessions, payment_request.telegram_user_id, "contact_delivered",
                               request_id=request_id, apartment_id=payment_request.apartment_id,
                               dedupe_key=f"delivery:{request_id}")
        matching = runtime.workflow_data.get("matching")
        if matching is not None:
            profile = await matching.profile(payment_request.telegram_user_id)
            await matching.event(
                payment_request.telegram_user_id,
                "access_granted",
                source=profile.source if profile is not None else "telegram",
                apartment_id=payment_request.apartment_id,
            )
    except Exception as exc:
        if sessions is not None and not delivered:
            from app.access_delivery import finish
            chat_unavailable = isinstance(exc, TelegramBadRequest) and any(
                reason in str(exc).casefold() for reason in ("chat not found", "user is deactivated")
            )
            await finish(sessions, request_id,
                         "blocked" if chat_unavailable or isinstance(exc, TelegramForbiddenError) else "uncertain",
                         "PrivateChatUnavailable" if chat_unavailable else type(exc).__name__)
        # The database grant is authoritative. Telegram delivery can fail when
        # the customer has blocked the bot; the Mini App will still show access.
        logger.exception(
            "Could not deliver verified payment access for request %s", request_id
        )


@app.api_route("/xpay/check/{token}", methods=["GET", "POST"], include_in_schema=False)
async def xpay_check(token: str) -> Response:
    """XPAY must receive 201 before a QR can be paid."""
    from sqlalchemy import select
    from app.models import XPayAttempt, PaymentRequest, WantedAd
    from app.xpay import utc
    runtime = _bot_runtime
    if runtime is None or not get_settings().xpay_auto_enabled:
        raise HTTPException(status_code=503)
    async with runtime.workflow_data["payments"].sessions() as session:
        attempt = await session.scalar(select(XPayAttempt).where(XPayAttempt.token == token))
        if not attempt or attempt.status != "waiting" or utc(attempt.expires_at) <= datetime.now(UTC):
            raise HTTPException(status_code=403)
        if attempt.request_id:
            payment = await session.get(PaymentRequest, attempt.request_id)
            if (payment is None or payment.status == "approved"
                    or (attempt.checkout_plan is not None and payment.plan != attempt.checkout_plan)):
                raise HTTPException(status_code=403)
        else:
            wanted = await session.get(WantedAd, attempt.wanted_ad_id)
            if wanted is None or wanted.status not in {"awaiting_payment", "rejected"}:
                raise HTTPException(status_code=403)
    return Response(status_code=201)


async def _reconcile_xpay(runtime, settings, token, background_tasks=None):
    from app.xpay import reconcile
    outcome, request_id, wanted_id = await reconcile(runtime.workflow_data["payments"].sessions, settings, token)
    if outcome == "approved" and request_id is not None:
        if background_tasks is None:
            await _deliver_verified_finik_access(runtime, settings, request_id)
        else:
            background_tasks.add_task(_deliver_verified_finik_access, runtime, settings, request_id)
    elif outcome == "approved" and wanted_id is not None:
        from app.wanted.finik import publish_paid
        from app.wanted.notifications import notify_ad_payments

        wanted = runtime.workflow_data["wanted_ads"]
        if background_tasks is None:
            await notify_ad_payments(wanted, settings, runtime.bot, ad_id=wanted_id)
            await publish_paid(wanted, settings, runtime.bot, wanted_id)
        else:
            background_tasks.add_task(notify_ad_payments, wanted, settings, runtime.bot, ad_id=wanted_id)
            background_tasks.add_task(publish_paid, wanted, settings, runtime.bot, wanted_id)
    return outcome


@app.api_route("/xpay/webhook/{token}", methods=["GET", "POST"], include_in_schema=False)
async def xpay_webhook(token: str, background_tasks: BackgroundTasks) -> dict[str, str]:
    # Callback content is untrusted; only the authenticated XPAY status is authoritative.
    settings, runtime = get_settings(), _bot_runtime
    if runtime is None or not settings.xpay_auto_enabled:
        raise HTTPException(status_code=503)
    try:
        outcome = await _reconcile_xpay(runtime, settings, token, background_tasks)
    except Exception as exc:
        logger.warning("XPAY verification failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503) from exc
    if outcome == "amount_mismatch":
        raise HTTPException(status_code=409)
    return {"status": outcome}


@app.post("/finik/webhook", include_in_schema=False)
async def finik_webhook(
    request: Request, background_tasks: BackgroundTasks
) -> dict[str, str]:
    """Verify a provider callback and atomically grant the purchased access."""
    settings = get_settings()
    runtime = _bot_runtime
    if not settings.run_bot or runtime is None or not settings.finik_auto_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    signature = request.headers.get("signature", "")
    timestamp = request.headers.get("x-api-timestamp", "")
    try:
        timestamp_ms = int(timestamp)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED) from exc
    if abs(int(datetime.now(UTC).timestamp() * 1000) - timestamp_ms) > 5 * 60 * 1000:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST) from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    api_headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower().startswith("x-api-")
    }
    signed = canonical_request(
        method="POST",
        path=request.url.path,
        host=request.headers.get("host", ""),
        headers=api_headers,
        body=body,
    )
    public_key = (
        settings.finik_webhook_public_key_pem.replace("\\n", "\n")
        or PRODUCTION_WEBHOOK_PUBLIC_KEY
    )
    if not signature or not verify_request(signed, signature, public_key):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    fields = body.get("fields") if isinstance(body.get("fields"), dict) else {}
    payment_id = str(fields.get("paymentId") or body.get("transactionId") or "")
    provider_status = body.get("status")
    amount = body.get("amount", fields.get("amount"))
    if not payment_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    if payment_id.startswith("wanted-"):
        from app.wanted.finik import apply_result, publish_paid
        repository = runtime.workflow_data["wanted_ads"]
        outcome, ad_id = await apply_result(repository, payment_id, payment_succeeded(provider_status), amount)
        if outcome == "amount_mismatch":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT)
        if outcome in ("approved", "already_paid") and ad_id is not None:
            background_tasks.add_task(publish_paid, repository, settings, runtime.bot, ad_id)
        return {"status": outcome}
    outcome, payment_request = await runtime.workflow_data["payments"].apply_provider_result(
        payment_id,
        succeeded=payment_succeeded(provider_status),
        amount=amount,
    )
    if outcome == "amount_mismatch":
        logger.error("Finik amount mismatch for payment request %s", payment_request.id)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT)
    if outcome == "approved" and payment_request is not None:
        background_tasks.add_task(
            _deliver_verified_finik_access,
            runtime,
            settings,
            payment_request.id,
        )
    return {"status": outcome}


@app.get("/pay/{token}", include_in_schema=False)
async def open_finik_payment(token: str) -> RedirectResponse:
    settings = get_settings()
    runtime = _bot_runtime
    if not settings.run_bot or runtime is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    signer = TokenSigner(settings.require_callback_secret())
    values = signer.verify_values("finik-redirect", token, count=3)
    if values is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    apartment_id, chat_id, message_id = values
    start_param = signer.sign_start_id("miniapp-apartment", apartment_id)
    checkout_url = f"https://t.me/{settings.telegram_bot_username.lstrip('@')}/access?startapp={start_param}"
    try:
        await runtime.bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=payment_keyboard(
                apartment_id,
                signer=signer,
                payment_url=checkout_url,
                support_url=settings.support_bot_url,
            ),
        )
    except Exception:
        logger.exception("Could not replace payment button with paid confirmation")
    return RedirectResponse(checkout_url, status_code=status.HTTP_302_FOUND)


@app.get("/status")
async def scraper_status(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(authorization)
    return dict(_run_state)


@app.post("/run")
async def trigger_scraper(authorization: str | None = Header(default=None)) -> dict[str, str | int]:
    _authorize(authorization)
    if _run_lock.locked():
        return {"status": "already_running"}
    exit_code = await _execute_scraper()
    return {"status": "completed", "exit_code": exit_code}


@app.post("/internal/lalafo/auto-reply-preflight")
async def lalafo_auto_reply_preflight(
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Test the hosted Lalafo inbox route without sending any messages."""
    _authorize_callback_or_run(authorization)
    from scripts.lalafo_reply_unanswered_once import preflight_once

    try:
        return {"status": "ready", **await preflight_once()}
    except Exception as exc:
        logger.warning("Koyeb Lalafo preflight failed: %s", type(exc).__name__)
        return {
            "status": "blocked",
            "error": getattr(exc, "kind", type(exc).__name__),
        }


# Keep this catch-all mount last so the existing Telegram and service routes win.
app.mount("/", lalafo_mcp_app)
