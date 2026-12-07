"""Private notifications for provider-confirmed housing advertisements."""
import logging

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from sqlalchemy import select, update

from app.models import AdPlacement, WantedAd, WantedPayment, XPayAttempt

logger = logging.getLogger(__name__)


async def notify_ad_payments(repository, settings, bot, *, ad_id=None):
    if not settings.admin_user_id:
        return
    try:
        await _notify_pending(repository.sessions, settings.admin_user_id, bot, ad_id)
    except Exception as exc:
        logger.warning("Ad payment notification processing failed: %s", type(exc).__name__)


async def _notify_pending(sessions, admin_user_id, bot, ad_id):

    async with sessions() as session:
        query = (
            select(WantedPayment.id, WantedAd.id, WantedAd.district, AdPlacement.kind,
                   AdPlacement.seller_type, XPayAttempt.expected_amount)
            .join(WantedAd, WantedPayment.wanted_ad_id == WantedAd.id)
            .outerjoin(AdPlacement, AdPlacement.wanted_ad_id == WantedAd.id)
            .join(XPayAttempt, XPayAttempt.provider_id == WantedPayment.provider_payment_id)
            .where(WantedPayment.admin_notification_status == "pending",
                   WantedPayment.status == "paid", XPayAttempt.status == "paid")
            .order_by(WantedPayment.id)
            .limit(20)
        )
        if ad_id is not None:
            query = query.where(WantedAd.id == ad_id)
        rows = (await session.execute(query)).all()
    for payment_id, wanted_id, district, kind, seller, amount in rows:
        async with sessions.begin() as session:
            claimed = await session.execute(update(WantedPayment).where(
                WantedPayment.id == payment_id, WantedPayment.admin_notification_status == "pending",
            ).values(admin_notification_status="sending"))
        if claimed.rowcount != 1:
            continue
        label = {
            ("rental", "owner"): "Сдаю квартиру · собственник",
            ("rental", "realtor"): "Сдаю квартиру · риелтор",
        }.get((kind, seller), "Ищу квартиру")
        try:
            await bot.send_message(admin_user_id,
                f"✅ XPAY подтвердил оплату рекламы\n{label}\n"
                f"Сумма: {amount} сом\nРайон: {district}\nОбъявление №{wanted_id}",
                parse_mode=None)
        except TelegramRetryAfter:
            result = "pending"
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            result = "blocked"
            logger.warning("Ad payment notification rejected: %s", type(exc).__name__)
        except Exception as exc:
            result = "uncertain"
            logger.warning("Ad payment notification needs reconciliation: %s", type(exc).__name__)
        else:
            result = "sent"
        async with sessions.begin() as session:
            await session.execute(update(WantedPayment).where(
                WantedPayment.id == payment_id, WantedPayment.admin_notification_status == "sending",
            ).values(admin_notification_status=result))
