from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.bot.main import configure_bot_profile


@pytest.mark.asyncio
async def test_bot_profile_removes_command_menu():
    bot = SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(username="arenda312bot", id=1)),
        get_my_name=AsyncMock(return_value=SimpleNamespace(name="Old brand")),
        get_my_description=AsyncMock(return_value=SimpleNamespace(description="Old description")),
        get_my_short_description=AsyncMock(return_value=SimpleNamespace(short_description="Old short")),
        get_my_commands=AsyncMock(return_value=["start"]),
        set_my_name=AsyncMock(),
        set_my_description=AsyncMock(),
        set_my_short_description=AsyncMock(),
        delete_my_commands=AsyncMock(),
    )

    await configure_bot_profile(SimpleNamespace(bot=bot))

    bot.set_my_name.assert_awaited_once_with(name="Rentify")

    bot.delete_my_commands.assert_awaited_once_with()
    assert "не риелторы" in bot.set_my_description.await_args.kwargs["description"]
    assert "ошибаться" in bot.set_my_description.await_args.kwargs["description"]


@pytest.mark.asyncio
async def test_payment_runtime_excludes_manual_lalafo_router(monkeypatch):
    from app.bot import main

    settings = SimpleNamespace(
        require_callback_secret=lambda: "s" * 32,
        require_bot_token=lambda: "123456:test",
        database_url="sqlite+aiosqlite:///:memory:",
        admin_user_id=777,
    )
    dispatcher = Mock()
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "create_engine_and_session", lambda url: (Mock(), Mock()))
    monkeypatch.setattr(main, "init_db", AsyncMock())
    monkeypatch.setattr(main, "Bot", Mock())
    monkeypatch.setattr(main, "Dispatcher", Mock(return_value=dispatcher))

    await main.create_runtime()

    routers = [call.args[0] for call in dispatcher.include_router.call_args_list]
    assert main.handlers.router in routers
    assert main.lalafo_links.manual_card_router in routers
    assert routers.index(main.handlers.router) < routers.index(
        main.lalafo_links.manual_card_router
    )
    assert routers.index(main.handlers.router) < routers.index(
        main.wanted_handlers.router
    )
    assert routers.index(main.lalafo_links.manual_card_router) < routers.index(
        main.lalafo_links.owner_router
    )
    assert main.lalafo_links.main_router not in routers
    assert main.lalafo_links.router not in routers


@pytest.mark.asyncio
async def test_profile_does_not_repeat_unchanged_telegram_writes():
    from app.branding import BOT_DESCRIPTION,BOT_SHORT_DESCRIPTION
    bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username='arenda312bot',id=1)),
        get_my_name=AsyncMock(return_value=SimpleNamespace(name='Rentify')),
        get_my_description=AsyncMock(return_value=SimpleNamespace(description=BOT_DESCRIPTION)),
        get_my_short_description=AsyncMock(return_value=SimpleNamespace(short_description=BOT_SHORT_DESCRIPTION)),
        get_my_commands=AsyncMock(return_value=[]),set_my_name=AsyncMock(),set_my_description=AsyncMock(),
        set_my_short_description=AsyncMock(),delete_my_commands=AsyncMock())
    await configure_bot_profile(SimpleNamespace(bot=bot))
    for call in [bot.set_my_name,bot.set_my_description,bot.set_my_short_description,bot.delete_my_commands]:
        call.assert_not_awaited()


@pytest.mark.asyncio
async def test_profile_rate_limit_does_not_reconfigure_an_acknowledged_webhook(monkeypatch):
    from app import web
    from app.config import Settings
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SetMyDescription
    retry=TelegramRetryAfter(method=SetMyDescription(description='test'),message='rate limited',retry_after=30)
    bot=SimpleNamespace(set_webhook=AsyncMock())
    runtime=SimpleNamespace(bot=bot,dispatcher=SimpleNamespace(resolve_used_update_types=lambda:[]))
    monkeypatch.setattr(web,'_bot_runtime',runtime)
    monkeypatch.setitem(web._bot_setup_state,'webhook_ready',False)
    monkeypatch.setattr(web,'get_settings',lambda:Settings(telegram_webhook_url='https://example.test/telegram/webhook',telegram_webhook_secret='s'*32,callback_secret='profile-rate-test-key'))
    profile=AsyncMock(side_effect=[retry,None])
    monkeypatch.setattr(web,'configure_bot_profile',profile)
    with pytest.raises(TelegramRetryAfter):await web._configure_main_bot_once()
    await web._configure_main_bot_once()
    assert bot.set_webhook.await_count==1 and profile.await_count==2


@pytest.mark.asyncio
async def test_profile_worker_honors_the_server_retry_after(monkeypatch):
    import asyncio
    from app import web
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SetMyDescription
    retry=TelegramRetryAfter(method=SetMyDescription(description='test'),message='rate limited',retry_after=30)
    monkeypatch.setattr(web,'_bot_runtime',object())
    monkeypatch.setattr(web,'_configure_main_bot_once',AsyncMock(side_effect=retry))
    sleep=AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(web.asyncio,'sleep',sleep)
    with pytest.raises(asyncio.CancelledError):await web._configure_main_bot()
    assert sleep.await_args.args[0]==31
    assert web._bot_setup_state['retry_after_seconds']==31


@pytest.mark.asyncio
async def test_empty_about_clears_the_russian_override_too():
    from app.branding import BOT_DESCRIPTION
    bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username='arenda312bot',id=1)),
        get_my_name=AsyncMock(return_value=SimpleNamespace(name='Rentify')),
        get_my_description=AsyncMock(return_value=SimpleNamespace(description=BOT_DESCRIPTION)),
        get_my_short_description=AsyncMock(side_effect=[SimpleNamespace(short_description=''),SimpleNamespace(short_description='Собираем и отбираем собственников')]),
        get_my_commands=AsyncMock(return_value=[]),set_my_name=AsyncMock(),set_my_description=AsyncMock(),
        set_my_short_description=AsyncMock(),delete_my_commands=AsyncMock())
    await configure_bot_profile(SimpleNamespace(bot=bot))
    bot.set_my_short_description.assert_awaited_once_with(short_description='',language_code='ru')
