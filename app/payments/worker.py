"""Retry pending administrator notifications; this worker never issues access."""
from __future__ import annotations

import asyncio
import logging

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from app.payments.review import notify_payment_admin, notify_verified_payment_admin
from app.listing_lifecycle import listing_expired
from app.payment_plans import SINGLE_PLAN, WEEK_PLAN, OFFERED_CONTACT_PLANS, plan_label, plan_price
from app.telegram.keyboards import payment_reminder_keyboard

logger = logging.getLogger(__name__)


async def process_payment_reviews(runtime) -> int:
    payments = runtime.workflow_data["payments"]
    settings = runtime.workflow_data["settings"]
    if settings.xpay_auto_enabled:
        retired = 0
        signer = runtime.workflow_data["signer"]
        for request in await payments.pending_notifications():
            try:
                retired += bool(await notify_payment_admin(
                    runtime.bot, payments, settings, signer, request
                ))
            except Exception:
                logger.exception(
                    "Could not notify administrator about recovery payment %s",
                    request.id,
                )
        for request in await payments.pending_provider_admin_notifications():
            try:
                retired += bool(await notify_verified_payment_admin(
                    runtime.bot, payments, settings, request
                ))
            except Exception:
                logger.exception(
                    "Could not notify administrator about verified payment %s",
                    request.id,
                )
        return retired
    signer = runtime.workflow_data["signer"]
    sent = 0
    for request in await payments.pending_notifications():
        try:
            sent += bool(await notify_payment_admin(runtime.bot, payments, settings, signer, request))
        except Exception:
            logger.exception("Could not notify administrator about payment %s", request.id)
    return sent


async def process_checkout_recoveries(runtime) -> int:
    """Send one useful reminder after a customer leaves Finik without claiming."""
    payments = runtime.workflow_data["payments"]
    settings = runtime.workflow_data["settings"]
    signer = runtime.workflow_data["signer"]
    sent = 0
    for request in await payments.claim_payment_reminders():
        if request.plan not in OFFERED_CONTACT_PLANS:
            await payments.finish_payment_reminder(request.id, include_siblings=False)
            continue
        apartment = request.apartment
        if (
            apartment is None
            or not apartment.phone
            or apartment.availability_status == "unavailable"
            or listing_expired(apartment)
        ):
            await payments.finish_payment_reminder(request.id, include_siblings=False)
            continue
        try:
            from app.web import _xpay_checkout_url

            checkout_url = await _xpay_checkout_url(
                settings,
                payments,
                request,
                apartment_id=request.apartment_id,
                plan=request.plan,
            )
        except Exception:
            await payments.release_payment_reminder(request.id)
            logger.exception(
                "Could not prepare checkout recovery for request %s", request.id
            )
            continue
        price = plan_price(request.plan)
        markup = payment_reminder_keyboard(
            request.apartment_id,
            signer=signer,
            payment_url=checkout_url,
            support_url=settings.support_bot_url,
            price=price,
            manual_claim=not settings.xpay_auto_enabled,
        )
        offer = (f"Бессрочный доступ ко всем номерам — {price} сом"
                 if request.plan == WEEK_PLAN else f"Доступ ко всем номерам — {price} сом {plan_label(request.plan).lower()}")
        if request.plan == SINGLE_PLAN:
            offer = f"Номер выбранной квартиры — {price} сом"
        next_step = (
            "После оплаты доступ откроется автоматически."
            if settings.xpay_auto_enabled
            else "Если уже оплатили, нажмите «Я оплатил(а)» — администратор проверит поступление."
        )
        text = (
            "Вы открывали оплату контактов квартиры.\n\n"
            f"{offer}.\n\n"
            f"{next_step}"
        )
        try:
            await runtime.bot.send_message(
                request.telegram_user_id, text, reply_markup=markup
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            # A customer who blocked the bot must not be retried indefinitely.
            await payments.finish_payment_reminder(request.id)
        except (Exception, asyncio.CancelledError):
            await payments.release_payment_reminder(request.id)
            raise
        else:
            await payments.finish_payment_reminder(request.id)
            matching = runtime.workflow_data.get("matching")
            if matching is not None:
                try:
                    profile = await matching.profile(request.telegram_user_id)
                    await matching.event(
                        request.telegram_user_id,
                        "payment_reminder_sent",
                        source=(profile.source if profile is not None else "telegram"),
                        apartment_id=request.apartment_id,
                    )
                except Exception:
                    logger.exception(
                        "Could not record checkout recovery metric for request %s",
                        request.id,
                    )
            sent += 1
    return sent


async def run_payment_review_worker(runtime) -> None:
    while True:
        try:
            from app.access_delivery import recover
            await recover(runtime)
        except Exception as exc:
            logger.warning("Delivery recovery iteration: %s", type(exc).__name__)
        try:
            from app.business_monitor import check
            await check(runtime)
        except Exception as exc:
            logger.warning("Business monitor iteration: %s", type(exc).__name__)
        try:
            await process_payment_reviews(runtime)
        except Exception:
            logger.exception("Payment review notification iteration failed")
        try:
            await process_checkout_recoveries(runtime)
        except Exception:
            logger.exception("Checkout recovery iteration failed")
        try:
            from sqlalchemy import select
            from app.models import WantedAd
            from app.wanted.finik import publish_paid
            from app.wanted.notifications import notify_ad_payments

            wanted = runtime.workflow_data.get("wanted_ads")
            if wanted is not None and runtime.workflow_data["settings"].xpay_auto_enabled:
                await notify_ad_payments(wanted, runtime.workflow_data["settings"], runtime.bot)
                async with wanted.sessions() as session:
                    ids = list((await session.scalars(select(WantedAd.id).where(WantedAd.status == "paid").limit(20))).all())
                for ad_id in ids:
                    await publish_paid(wanted, runtime.workflow_data["settings"], runtime.bot, ad_id)
        except Exception:
            logger.exception("Paid search-request publication recovery failed")
        try:
            if runtime.workflow_data["settings"].xpay_auto_enabled:
                from sqlalchemy import select
                from app.models import XPayAttempt
                from app.web import _reconcile_xpay
                sessions = runtime.workflow_data["payments"].sessions
                async with sessions() as session:
                    tokens = list((await session.scalars(select(XPayAttempt.token).where(
                        XPayAttempt.status == "waiting", XPayAttempt.provider_id.is_not(None)
                    ).order_by(XPayAttempt.last_checked_at.asc().nullsfirst(), XPayAttempt.id).limit(20))).all())
                for token in tokens:
                    try:
                        await _reconcile_xpay(runtime, runtime.workflow_data["settings"], token)
                    except Exception as exc:
                        logger.warning("XPAY polling failed: %s", type(exc).__name__)
        except Exception:
            logger.exception("XPAY recovery iteration failed")
        await asyncio.sleep(30)
