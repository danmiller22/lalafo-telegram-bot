from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import select,func,update
from app.analytics import record_event,tracked_link,unwrap_campaign,cohort_report
from app.models import RevenueEvent,CustomerAcquisition,AccessDelivery,PaymentHistory
from app.access_delivery import claim,finish,recover
from app.security import TokenSigner
from app.branding import BOT_DESCRIPTION,BOT_SHORT_DESCRIPTION
from app.wanted.keyboards import main_menu_keyboard
from app.telegram.miniapp import mini_app_html
from app.config import Settings
from tests.helpers import make_ad


def test_product_has_consistent_offer_and_no_new_personal_matching():
    assert len(BOT_DESCRIPTION)<=512 and len(BOT_SHORT_DESCRIPTION)<=120
    assert BOT_DESCRIPTION == 'Rentify — сервис по подбору квартир.'
    keys=[b for r in main_menu_keyboard('https://t.me/arenda312bot').inline_keyboard for b in r]
    assert not any((b.callback_data or '').startswith('matching:') for b in keys)
    html=mini_app_html()
    assert '499 сом - все контакты на 7 дней' in html
    assert '999 сом - все контакты навсегда' not in html
    assert html.index('id="pay-weekly"') < html.index('id="access-benefits"') < html.index('id="pay-now"')
    assert 'Один платёж для просмотра нескольких квартир' not in html
    assert 'Автором объявления может быть посредник.' not in html
    assert 'Rentify' in html and 'Arenda.' not in html


def test_lalafo_campaign_link_preserves_signed_apartment_and_telegram_limit():
    signer=TokenSigner('revenue-tracking-test-key')
    from urllib.parse import urlsplit,parse_qs
    link=tracked_link(signer,12345,source='lalafo')
    start=parse_qs(urlsplit(link).query)['startapp'][0]
    assert len(start)<=64
    token,source=unwrap_campaign(start)
    assert source=='lalafo'
    assert signer.verify_start_id('miniapp-apartment',token)==12345
    assert unwrap_campaign('old-token')==('old-token','telegram')


@pytest.mark.asyncio
async def test_first_touch_is_immutable_and_payment_events_are_idempotent(repositories):
    _,_,sessions=repositories
    await record_event(sessions,10,'card_opened',source='lalafo')
    await record_event(sessions,10,'tariff_viewed',source='share')
    for _ in range(2):await record_event(sessions,10,'payment_succeeded',dedupe_key='paid:one',amount=499)
    async with sessions() as session:
        assert (await session.get(CustomerAcquisition,10)).source=='lalafo'
        assert await session.scalar(select(func.count()).select_from(RevenueEvent).where(RevenueEvent.event_name=='payment_succeeded'))==1
        assert set((await session.scalars(select(RevenueEvent.source))).all())=={'lalafo'}


@pytest.mark.asyncio
async def test_cohort_uses_ordered_stages_and_ledger_gross_not_clicks(repositories):
    _,_,sessions=repositories
    for event in ['card_opened','tariff_viewed','checkout_opened','payment_succeeded','contact_delivered']:
        await record_event(sessions,20,event,source='lalafo')
    now=datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(PaymentHistory(payment_request_id=1,telegram_user_id=20,apartment_id=1,
            plan='weekly_7d',amount=499,provider_payment_id='cohort-paid',paid_at=now,
            access_expires_at=now+timedelta(days=7)))
    await record_event(sessions,21,'checkout_opened',source='lalafo')
    report=await cohort_report(sessions)
    stats=report['sources']['lalafo']
    assert stats['new_users']==2 and stats['card_opened']==1 and stats['checkout_opened']==1
    assert stats['buyers']==1 and stats['gross_som']==499 and stats['contact_delivered']==1


@pytest.mark.asyncio
async def test_delivery_receipt_survives_restart_and_prevents_blind_repeat(repositories):
    _,payments,sessions=repositories
    assert await claim(sessions,42)
    assert not await claim(sessions,42)
    async with sessions.begin() as session:
        await session.execute(update(AccessDelivery).where(AccessDelivery.request_id==42).values(
            updated_at=datetime.now(timezone.utc)-timedelta(minutes=10)))
    runtime=SimpleNamespace(workflow_data={'payments':payments,'settings':Settings()})
    await recover(runtime)
    async with sessions() as session:assert (await session.get(AccessDelivery,42)).status=='uncertain'
    assert not await claim(sessions,42)


@pytest.mark.asyncio
async def test_weekly_checkout_recovery_uses_current_tariff_once(repositories,monkeypatch):
    from app.models import PaymentRequest
    from app.payments.worker import process_checkout_recoveries
    apartments,payments,sessions=repositories
    row=await apartments.upsert_discovered(make_ad())
    req=(await payments.submit(user_id=55,apartment_id=row.id,username=None,first_name=None,plan='weekly_7d')).request
    async with sessions.begin() as session:
        await session.execute(update(PaymentRequest).where(PaymentRequest.id==req.id).values(
            created_at=datetime.now(timezone.utc)-timedelta(minutes=8)))
    monkeypatch.setattr('app.web._xpay_checkout_url',AsyncMock(return_value='https://pay.xpay.kg/test'))
    bot=SimpleNamespace(send_message=AsyncMock())
    runtime=SimpleNamespace(bot=bot,workflow_data={'payments':payments,'settings':Settings(),
                'signer':TokenSigner('recovery-current-weekly-key')})
    assert await process_checkout_recoveries(runtime)==1
    assert await process_checkout_recoveries(runtime)==0
    assert '499' in bot.send_message.await_args.args[1]


@pytest.mark.asyncio
async def test_monitor_records_empty_queue_without_sending_telegram_alerts(repositories):
    from app.business_monitor import check
    from app.inventory import publication_day_start
    _,payments,_=repositories
    start=publication_day_start(datetime.now(timezone.utc)).astimezone(timezone.utc)
    bot=SimpleNamespace(send_message=AsyncMock())
    runtime=SimpleNamespace(bot=bot,workflow_data={'payments':payments,'settings':Settings(admin_user_id=1)})
    one=await check(runtime,now=start+timedelta(minutes=1))
    assert 'queue_empty_two_checks' not in one['issues']
    two=await check(runtime,now=start+timedelta(minutes=2))
    assert 'queue_empty_two_checks' in two['issues']
    await check(runtime,now=start+timedelta(minutes=3))
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_revenue_report_is_admin_only_and_has_no_customer_identifiers(repositories):
    from app.bot.admin import revenue_stats_callback,revenue_stats_text
    apartments,_,sessions=repositories
    callback=SimpleNamespace(from_user=SimpleNamespace(id=555),answer=AsyncMock(),message=SimpleNamespace(answer=AsyncMock()))
    await revenue_stats_callback(callback,Settings(admin_user_id=999),apartments)
    callback.message.answer.assert_not_awaited()
    await record_event(sessions,123456789,'card_opened',source='lalafo')
    text=await revenue_stats_text(sessions)
    assert '123456789' not in text and 'src_lalafo' in text and 'lalafo: новых 1' in text
    assert 'до комиссий и возвратов' in text


@pytest.mark.asyncio
async def test_tracked_entry_authenticates_user_and_client_cannot_forge_payment(repositories,monkeypatch):
    from app import web
    from app.matching.repository import MatchingRepository
    from tests.test_web import miniapp_init_data
    from fastapi import HTTPException
    import httpx
    _,_,sessions=repositories
    settings=Settings(_env_file=None,run_bot=True,telegram_bot_token='123456:tracking-test',callback_secret='tracking-callback-test-key')
    runtime=SimpleNamespace(workflow_data={'matching':MatchingRepository(sessions)})
    monkeypatch.setattr(web,'get_settings',lambda:settings)
    monkeypatch.setattr(web,'_bot_runtime',runtime)
    signer=TokenSigner(settings.callback_secret)
    from urllib.parse import parse_qs,urlsplit
    start=parse_qs(urlsplit(tracked_link(signer,42,source='lalafo')).query)['startapp'][0]
    payload=web.MiniAppEvent(init_data=miniapp_init_data(bot_token=settings.telegram_bot_token,user_id=72),start_param=start,event='tariff_selected',plan='weekly_7d')
    assert web._miniapp_context(payload)[3]==42
    assert (await web.miniapp_event(payload))['ok']
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),base_url='http://test') as client:
        forged=await client.post('/miniapp/api/event',json={**payload.model_dump(),'event':'payment_succeeded'})
        assert forged.status_code==422
        denied=await client.post('/miniapp/api/event',json={**payload.model_dump(),'init_data':'forged'})
        assert denied.status_code==401
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(RevenueEvent).where(RevenueEvent.event_name=='payment_succeeded'))==0


@pytest.mark.asyncio
async def test_revenue_stats_never_leak_into_a_public_chat(repositories):
    from app.bot.admin import revenue_stats_callback
    apartments,_,_=repositories
    callback=SimpleNamespace(from_user=SimpleNamespace(id=999),answer=AsyncMock(),message=SimpleNamespace(chat=SimpleNamespace(type='supergroup'),answer=AsyncMock()))
    await revenue_stats_callback(callback,Settings(admin_user_id=999),apartments)
    callback.message.answer.assert_not_awaited()
    assert callback.answer.await_args.kwargs['show_alert']


@pytest.mark.asyncio
async def test_checkout_report_links_only_the_attempt_used_by_the_customer(repositories):
    from uuid import uuid4
    from app.analytics import checkout_attempt_report, record_checkout_click
    from app.models import PaymentRequest, XPayAttempt
    from tests.helpers import make_ad

    apartments, _, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    now = datetime.now(timezone.utc)
    url = "https://pay.xpay.kg/test-checkout"
    async with sessions.begin() as session:
        request = PaymentRequest(telegram_user_id=20, apartment_id=apartment.id, plan="weekly_7d")
        session.add(request)
        await session.flush()
        request_id = request.id
        session.add(XPayAttempt(token="test-attempt", request_id=request_id, expected_amount=499,
                                payment_url=url, status="waiting", expires_at=now + timedelta(minutes=5)))
    click = uuid4()
    for _ in range(2):
        await record_checkout_click(sessions, 20, apartment.id, "weekly_7d", click, "clicked")
    await record_checkout_click(sessions, 20, apartment.id, "weekly_7d", click, "link", url=url)
    async with sessions.begin() as session:
        attempt = await session.scalar(select(XPayAttempt).where(XPayAttempt.token == "test-attempt"))
        attempt.status, attempt.payment_url = "paid", None
    await record_event(sessions, 20, "paid_contact_opened", request_id=request_id)
    async with sessions() as session:
        report = await checkout_attempt_report(session, now - timedelta(seconds=1),
                                               datetime.now(timezone.utc))
    assert report["clicks"] == report["links_issued"] == report["linked_xpay_attempts"] == 1
    assert report["paid_xpay_attempts"] == report["paid_contacts_opened"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["weekly_7d", "single_contact"])
async def test_monitor_matches_views_to_paid_term_and_specific_single(repositories, plan):
    from app.business_monitor import check
    from app.models import PaymentRequest
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=9)
    req = (await payments.submit(user_id=51, apartment_id=apartment.id, username=None,
                                 first_name=None, plan=plan)).request
    runtime = SimpleNamespace(workflow_data={"payments": payments})
    async with sessions.begin() as session:
        row = await session.get(PaymentRequest, req.id)
        row.status = "approved"
        row.approved_at = start
        row.access_expires_at = start + timedelta(days=7) if plan == "weekly_7d" else None
        session.add(AccessDelivery(request_id=req.id, status="uncertain", updated_at=start))
        for user, apt, stamp in [(52, apartment.id, start), (51, apartment.id, start-timedelta(seconds=1)),
                                 (51, apartment.id+1, now)]:
            session.add(RevenueEvent(telegram_user_id=user, apartment_id=apt, event_name="contact_viewed",
                                     source="telegram", created_at=stamp))
    assert (await check(runtime, now=now))["unconfirmed_deliveries"] == 1
    async with sessions.begin() as session:
        session.add(RevenueEvent(telegram_user_id=51, apartment_id=apartment.id + int(plan=="weekly_7d"),
                                 event_name="contact_viewed", source="telegram", created_at=start+timedelta(days=1)))
    stats = await check(runtime, now=now+timedelta(minutes=2))
    assert stats["unconfirmed_deliveries"] == 0 and stats["contacts_viewed_despite_dm_issue"] == 1
    assert not await claim(sessions, req.id)
