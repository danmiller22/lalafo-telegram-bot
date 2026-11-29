from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from tests.helpers import make_ad
from app.config import Settings


@pytest.mark.asyncio
async def test_copy_repair_edits_recent_cards_without_touching_older_posts(repositories,monkeypatch):
    from scripts import restore_managed_card_buttons as repair
    apartments,_,sessions=repositories
    now=datetime.now(timezone.utc)
    old=await apartments.upsert_discovered(make_ad(lalafo_id=881111))
    recent=await apartments.upsert_discovered(make_ad(lalafo_id=881112))
    await apartments.mark_published(old.id,chat_id=-1001,message_id=101,acknowledged_at=now-timedelta(days=5))
    await apartments.mark_published(recent.id,chat_id=-1001,message_id=102,acknowledged_at=now-timedelta(hours=1))
    bot=SimpleNamespace(edit_message_text=AsyncMock(),edit_message_caption=AsyncMock(),session=SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(repair,'Bot',lambda **kw:bot)
    monkeypatch.setattr(repair,'get_settings',lambda:Settings(telegram_bot_token='12345:test',callback_secret='card-repair-test-key',telegram_group_id=-1001))
    monkeypatch.setattr(repair,'create_engine_and_session',lambda _: (SimpleNamespace(dispose=AsyncMock()),sessions))
    monkeypatch.setenv('ALL_PUBLIC_CARDS','true');monkeypatch.setenv('RECENT_HOURS','48')
    monkeypatch.delenv('BUTTONS_ONLY',raising=False);monkeypatch.delenv('FOLLOW_PUBLICATION_RUN',raising=False)
    assert await repair.run()==0
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.kwargs['message_id']==102
    text=bot.edit_message_text.await_args.kwargs['text']
    assert 'Ищешь квартиру? Смотри варианты в' in text and 'Подайте заявку' not in text
    bot.edit_message_caption.assert_not_awaited()
