from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy.ext.asyncio import AsyncEngine

from app.bot import admin, handlers, lalafo_links
from app.favorites import FavoriteRepository
from app.availability import AvailabilityService
from app.config import get_settings
from app.database import create_engine_and_session, init_db
from app.matching import handlers as matching_handlers
from app.matching.repository import MatchingRepository
from app.payments.repository import ApartmentRepository, PaymentRepository
from app.payments.service import PaymentService
from app.security import TokenSigner
from app.showcase import ShowcaseService
from app.showcase import handlers as showcase_handlers
from app.support import handlers as support_handlers
from app.support.repository import SupportTicketRepository
from app.terms import TermsConsentRepository
from app.wanted import admin as wanted_admin
from app.wanted import handlers as wanted_handlers
from app.wanted.repository import WantedAdRepository


@dataclass(slots=True)
class BotRuntime:
    bot: Bot
    dispatcher: Dispatcher
    engine: AsyncEngine
    workflow_data: dict[str, Any]

    async def close(self) -> None:
        showcase = self.workflow_data.get("showcase")
        if showcase is not None:
            await showcase.close()
        await self.bot.session.close()
        await self.engine.dispose()


async def create_runtime(*, bot_token: str | None = None, lalafo_only: bool = False) -> BotRuntime:
    settings = get_settings()
    signer = TokenSigner(settings.require_callback_secret())
    engine, sessions = create_engine_and_session(settings.database_url)
    await init_db(engine)
    apartments = ApartmentRepository(sessions)
    payments = PaymentRepository(sessions)
    wanted_ads = WantedAdRepository(sessions)
    matching = MatchingRepository(sessions)
    favorites = FavoriteRepository(sessions)
    support_tickets = SupportTicketRepository(sessions)
    terms_consents = TermsConsentRepository(sessions)
    service = PaymentService(apartments, payments, admin_user_id=settings.admin_user_id)
    showcase = ShowcaseService(apartments, matching, favorites, settings, signer)
    availability = AvailabilityService(apartments, settings)
    bot = Bot(token=bot_token or settings.require_bot_token())
    dispatcher = Dispatcher(storage=MemoryStorage())
    if lalafo_only:
        dispatcher.include_router(lalafo_links.router)
    else:
        dispatcher.include_router(wanted_admin.router)
        dispatcher.include_router(admin.router)
        # Global navigation and payment callbacks must win over stateful form
        # fallbacks so /start and menu buttons can always recover the chat.
        dispatcher.include_router(handlers.router)
        dispatcher.include_router(showcase_handlers.router)
        dispatcher.include_router(matching_handlers.router)
        # Manual Lalafo fetching/proxy discovery must run in a separate service:
        # it can exhaust the payment web instance's CPU and memory.
        dispatcher.include_router(support_handlers.router)
        dispatcher.include_router(wanted_handlers.router)
        dispatcher.include_router(lalafo_links.manual_card_router)
        dispatcher.include_router(lalafo_links.owner_router)
    workflow_data = {
        "settings": settings,
        "signer": signer,
        "apartments": apartments,
        "payments": payments,
        "service": service,
        "wanted_ads": wanted_ads,
        "matching": matching,
        "favorites": favorites,
        "showcase": showcase,
        "support_tickets": support_tickets,
        "terms_consents": terms_consents,
        "availability": availability,
    }
    return BotRuntime(bot, dispatcher, engine, workflow_data)


async def configure_bot_profile(runtime: BotRuntime) -> None:
    """Apply non-critical Telegram metadata after the webhook is already usable.

    Telegram profile calls occasionally take tens of seconds from a cloud IP.
    They must never delay FastAPI readiness or customer messages.
    """
    me = await runtime.bot.get_me()
    # Telegram auto-links dotted domain-like display names. Keep the product
    # name plain so the bot header is never presented as an external link.
    from app.branding import BOT_DESCRIPTION, BOT_SHORT_DESCRIPTION
    name, description, short, commands = await asyncio.gather(
        runtime.bot.get_my_name(), runtime.bot.get_my_description(),
        runtime.bot.get_my_short_description(), runtime.bot.get_my_commands(),
    )
    if description.description != BOT_DESCRIPTION:
        await runtime.bot.set_my_description(description=BOT_DESCRIPTION)
    if short.short_description != BOT_SHORT_DESCRIPTION:
        await runtime.bot.set_my_short_description(short_description=BOT_SHORT_DESCRIPTION)
    if not BOT_SHORT_DESCRIPTION:
        russian_short = await runtime.bot.get_my_short_description(language_code="ru")
        if russian_short.short_description:
            await runtime.bot.set_my_short_description(short_description="", language_code="ru")
    if name.name != "Rentify":
        await runtime.bot.set_my_name(name="Rentify")
    if commands:
        await runtime.bot.delete_my_commands()
    logging.getLogger(__name__).info("Bot initialized: @%s (id=%s)", me.username, me.id)


async def run() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    runtime = await create_runtime()
    try:
        await runtime.dispatcher.start_polling(
            runtime.bot,
            **runtime.workflow_data,
        )
    finally:
        await runtime.close()


def main() -> None:
    asyncio.run(run())
