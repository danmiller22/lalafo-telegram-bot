from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, func
from app.config import Settings
from app.models import PaymentHistory, XPayAttempt, WantedAd
from app.payment_plans import WEEKLY_PLAN
from app.xpay import create_checkout, reconcile, XPayClient
from tests.helpers import make_ad


def settings():
    return Settings(_env_file=None, xpay_client_id='id', xpay_client_secret='secret',
        xpay_service_uuid='uuid', telegram_webhook_url='https://example.test/telegram/webhook')


@pytest.mark.asyncio
async def test_contact_payment_checked_and_granted_once(repositories, service, monkeypatch):
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    submission = await payments.submit(user_id=100, apartment_id=apartment.id,
        username=None, first_name=None, plan=WEEKLY_PLAN)
    create = AsyncMock(return_value=('Provider123', 'https://pay.xpay.kg/qr'))
    monkeypatch.setattr(XPayClient, 'create', create)
    url, expires = await create_checkout(sessions, settings(), request_id=submission.request.id)
    assert url == 'https://pay.xpay.kg/qr'
    assert timedelta(minutes=4, seconds=50) < expires - datetime.now(timezone.utc) <= timedelta(minutes=5)
    assert (await create_checkout(sessions, settings(), request_id=submission.request.id))[0] == url
    assert create.await_count == 1
    assert create.await_args.kwargs['amount'] == 499
    assert create.await_args.kwargs['service_name'] == 'Доступ на 7 дней Rentify'
    assert create.await_args.kwargs['comments'] == 'Оплата доступа Rentify на 7 дней'
    async with sessions() as session:
        attempt = await session.scalar(select(XPayAttempt))
        token = attempt.token
    status = AsyncMock(return_value={'qr_transaction_id':'Provider123', 'pay_status':'COMPLETED',
        'request_amount':49800,'amount':49900,'transaction_uuid':'uuid'})
    monkeypatch.setattr(XPayClient, 'status', status)
    assert (await reconcile(sessions, settings(), token))[0] == 'amount_mismatch'
    assert (await service.contact_status(100, apartment.id)).status != 'approved'
    status.return_value['request_amount'] = 49900
    assert (await reconcile(sessions, settings(), token))[0] == 'approved'
    assert (await reconcile(sessions, settings(), token))[0] == 'already_paid'
    result = await service.contact_status(100, apartment.id)
    assert result.status == 'approved' and result.access_expires_at is not None
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentHistory)) == 1


@pytest.mark.asyncio
async def test_search_request_remains_unpaid_until_xpay_completed(repositories, monkeypatch):
    _, _, sessions = repositories
    async with sessions.begin() as session:
        ad = WantedAd(telegram_user_id=101, rooms='1', district='ЦУМ', budget=40000,
            move_in='сейчас', tenants='1', notes='нет', contact='telegram', status='awaiting_payment')
        session.add(ad)
        await session.flush()
        ad_id = ad.id
    create = AsyncMock(return_value=('Search123','https://pay.xpay.kg/qr'))
    monkeypatch.setattr(XPayClient, 'create', create)
    await create_checkout(sessions, settings(), wanted_ad_id=ad_id)
    assert create.await_args.kwargs['service_name'] == 'Заявка на поиск жилья Rentify'
    assert create.await_args.kwargs['comments'] == 'Оплата заявки на поиск Rentify'
    async with sessions() as session:
        attempt = await session.scalar(select(XPayAttempt))
        token = attempt.token
        assert attempt.expected_amount == 50
    status = AsyncMock(return_value={'qr_transaction_id':'Search123', 'pay_status':'PROCESSING',
        'request_amount':5000,'amount':5000,'transaction_uuid':'uuid'})
    monkeypatch.setattr(XPayClient, 'status', status)
    assert (await reconcile(sessions, settings(), token))[0] == 'waiting'
    async with sessions() as session:
        assert (await session.get(WantedAd, ad_id)).status == 'awaiting_payment'
    status.return_value['pay_status'] = 'COMPLETED'
    assert (await reconcile(sessions, settings(), token))[0] == 'approved'
    assert (await reconcile(sessions, settings(), token))[0] == 'already_paid'
    async with sessions() as session:
        assert (await session.get(WantedAd, ad_id)).status == 'paid'

@pytest.mark.asyncio
async def test_checkout_is_shared_across_apartments_for_same_buyer(repositories, monkeypatch):
    apartments, payments, sessions = repositories
    first = await apartments.upsert_discovered(make_ad(lalafo_id=800001))
    second = await apartments.upsert_discovered(make_ad(lalafo_id=800002))
    req1 = (await payments.submit(user_id=100, apartment_id=first.id, username=None, first_name=None, plan=WEEKLY_PLAN, prepare_only=True)).request
    req2 = (await payments.submit(user_id=100, apartment_id=second.id, username=None, first_name=None, plan=WEEKLY_PLAN)).request
    create = AsyncMock(return_value=('Same123', 'https://pay.xpay.kg/qr'))
    monkeypatch.setattr(XPayClient, 'create', create)
    a = await create_checkout(sessions, settings(), request_id=req1.id)
    b = await create_checkout(sessions, settings(), request_id=req2.id)
    assert a == b and create.await_count == 1
    from app.xpay import claim_contact_status_check
    from app import web

    monkeypatch.setattr(web, '_bot_runtime', SimpleNamespace(workflow_data={'payments': payments}))
    monkeypatch.setattr(web, 'get_settings', settings)
    assert await claim_contact_status_check(sessions, 101, second.id) is None
    token = await claim_contact_status_check(sessions, 100, second.id)
    assert (await web.xpay_check(token)).status_code == 201
    assert await claim_contact_status_check(sessions, 100, second.id) is None

@pytest.mark.asyncio
async def test_xpay_check_url_enforces_five_minute_expiry_and_prevents_repayment(repositories, monkeypatch):
    from fastapi import HTTPException
    from app import web
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=100, apartment_id=apartment.id, username=None, first_name=None, plan=WEEKLY_PLAN)).request
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(XPayAttempt(token='xpay-token', request_id=request.id, provider_id='Provider123',
            expected_amount=399, status='waiting', created_at=now, expires_at=now+timedelta(minutes=5)))
    monkeypatch.setattr(web, '_bot_runtime', SimpleNamespace(workflow_data={'payments':payments}))
    monkeypatch.setattr(web, 'get_settings', lambda: settings())
    assert (await web.xpay_check('xpay-token')).status_code == 201
    async with sessions.begin() as session:
        attempt = await session.scalar(select(XPayAttempt).where(XPayAttempt.token == 'xpay-token'))
        attempt.expires_at = now - timedelta(seconds=1)
    with pytest.raises(HTTPException) as exc:
        await web.xpay_check('xpay-token')
    assert exc.value.status_code == 403

@pytest.mark.asyncio
async def test_api_creates_exact_nonchangeable_dynamic_qr(monkeypatch):
    import httpx
    import json
    seen = []
    async def handler(request):
        seen.append(request)
        if request.url.path.endswith('/developer/login'):
            return httpx.Response(200, json={'status':'Success','data':{'access_token':'token', 'service':[{'uuid':'uuid','currency_code':'KGS'}]}})
        assert request.headers['Authorization'] == 'Bearer token'
        body = json.loads(request.content)
        assert body['uuid'] == 'uuid' and body['amount'] == 39900
        assert body['type'] == 'dynamic' and body['amount_change'] is False
        assert body['service_name'] == 'Доступ на 7 дней Rentify'
        assert body['comments'] == 'Оплата доступа Rentify на 7 дней'
        assert body['check_url'].endswith('/check/token') and body['callback_url'].endswith('/webhook/token')
        return httpx.Response(200, json={'status':'Success','data':{'qr_transaction_id':'Tx123',
            'qr_code':'https://pay.xpay.kg/#qr', 'amount':39900,'request_amount':39900,
            'type':'dynamic','amount_change':False}})
    original = httpx.AsyncClient
    monkeypatch.setattr('app.xpay.httpx.AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler)))
    assert await XPayClient(settings()).create(amount=399,payer_id=10,
        callback_url='https://example.test/webhook/token',check_url='https://example.test/check/token',
        service_name='Доступ на 7 дней Rentify', comments='Оплата доступа Rentify на 7 дней') == ('Tx123','https://pay.xpay.kg/#qr')
    assert len(seen) == 2

def test_vault_encrypts_credentials_and_rejects_wrong_database_key():
    import json
    from cryptography.fernet import InvalidToken
    from app.xpay_vault import encrypt_credentials, cipher
    data = {'client_id':'secret-id','client_secret':'secret-value','uuid':'service'}
    encrypted = encrypt_credentials('postgresql://user:password@db/test', data)
    assert 'secret-value' not in encrypted
    assert json.loads(cipher('postgresql://user:password@db/test').decrypt(encrypted.encode())) == data
    with pytest.raises(InvalidToken):
        cipher('postgresql://user:wrong@db/test').decrypt(encrypted.encode())

@pytest.mark.asyncio
async def test_untrusted_webhook_does_not_grant_without_provider_confirmation(repositories, service, monkeypatch):
    from app import web
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=81, apartment_id=apartment.id, username=None, first_name=None, plan=WEEKLY_PLAN)).request
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(XPayAttempt(token='forged-callback-test', request_id=request.id,
            provider_id='Transaction123', expected_amount=399, status='waiting',
            created_at=now, expires_at=now+timedelta(minutes=5)))
    monkeypatch.setattr(web, '_bot_runtime', SimpleNamespace(workflow_data={'payments':payments}))
    monkeypatch.setattr(web, 'get_settings', lambda: settings())
    monkeypatch.setattr(XPayClient, 'status', AsyncMock(return_value={'qr_transaction_id':'Transaction123', 'pay_status':'WAITING'}))
    from fastapi import BackgroundTasks
    result = await web.xpay_webhook('forged-callback-test', BackgroundTasks())
    assert result == {'status':'waiting'}
    assert (await service.contact_status(81, apartment.id)).status != 'approved'

@pytest.mark.asyncio
async def test_previous_finik_checkout_is_not_replaced_while_payable(repositories, monkeypatch):
    from app.xpay import XPayError
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=90, apartment_id=apartment.id, username=None, first_name=None, plan=WEEKLY_PLAN)).request
    await payments.prepare_provider_payment(request.id, 'old-finik', configuration_id='old')
    await payments.set_provider_payment_url(request.id, 'https://qr.finik.kg/old', configuration_id='old', payment_id='old-finik')
    provider = AsyncMock()
    monkeypatch.setattr(XPayClient, 'create', provider)
    with pytest.raises(XPayError, match='Previous checkout'):
        await create_checkout(sessions, settings(), request_id=request.id)
    provider.assert_not_awaited()

@pytest.mark.asyncio
async def test_expired_checkout_cannot_be_replaced_while_bank_is_processing(repositories, monkeypatch):
    from app.xpay import XPayError
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=91, apartment_id=apartment.id, username=None, first_name=None, plan=WEEKLY_PLAN)).request
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(XPayAttempt(token='processing-old', request_id=request.id, provider_id='Old123', expected_amount=399,
            checkout_plan=WEEKLY_PLAN, status='waiting', created_at=now-timedelta(minutes=6), expires_at=now-timedelta(minutes=1)))
    monkeypatch.setattr(XPayClient, 'status', AsyncMock(return_value={'pay_status':'PROCESSING'}))
    create = AsyncMock()
    monkeypatch.setattr(XPayClient, 'create', create)
    with pytest.raises(XPayError, match='still being confirmed'):
        await create_checkout(sessions, settings(), request_id=request.id)
    create.assert_not_awaited()

@pytest.mark.asyncio
@pytest.mark.parametrize('reported, approved', [(39900, True), ('39900', True), ('39900.00000000', True), (399, False), ('399.00000000', False), (39800, False)])
async def test_production_and_documented_amount_units_are_verified(repositories, monkeypatch, reported, approved):
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=92, apartment_id=apartment.id, username=None, first_name=None, plan=WEEKLY_PLAN)).request
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(XPayAttempt(token='units-test', request_id=request.id, provider_id='Units123', expected_amount=399,
            status='waiting', created_at=now, expires_at=now+timedelta(minutes=5)))
    monkeypatch.setattr(XPayClient, 'status', AsyncMock(return_value={'qr_transaction_id':'Units123', 'pay_status':'COMPLETED',
        'amount':reported, 'request_amount':reported, 'transaction_uuid':'uuid'}))
    outcome = (await reconcile(sessions, settings(), 'units-test'))[0]
    assert outcome == ('approved' if approved else 'amount_mismatch')

@pytest.mark.asyncio
async def test_previous_wanted_checkout_keeps_its_original_amount(repositories, monkeypatch):
    from app.models import WantedPayment
    from app.xpay import XPayError
    _, _, sessions = repositories
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        ad = WantedAd(telegram_user_id=103, rooms='1', district='ЦУМ', budget=40000,
            move_in='сейчас', tenants='1', notes='нет', contact='telegram', status='awaiting_payment')
        session.add(ad)
        await session.flush()
        ad_id = ad.id
        session.add(XPayAttempt(token='old-price', wanted_ad_id=ad_id, provider_id='OldPrice123',
            payment_url='https://pay.xpay.kg/old', expected_amount=100, status='waiting',
            created_at=now, expires_at=now+timedelta(minutes=4)))
        session.add(WantedPayment(wanted_ad_id=ad_id, provider_payment_id='OldPrice123', status='created', created_at=now))
    create = AsyncMock()
    monkeypatch.setattr(XPayClient, 'create', create)
    with pytest.raises(XPayError, match='different price'):
        await create_checkout(sessions, settings(), wanted_ad_id=ad_id)
    create.assert_not_awaited()
    monkeypatch.setattr(XPayClient, 'status', AsyncMock(return_value={'qr_transaction_id':'OldPrice123',
        'pay_status':'COMPLETED','amount':10000,'request_amount':10000,'transaction_uuid':'uuid'}))
    assert (await reconcile(sessions, settings(), 'old-price'))[0] == 'approved'
    async with sessions() as session:
        assert (await session.get(WantedAd, ad_id)).status == 'paid'

@pytest.mark.asyncio
async def test_legacy_attempts_keep_original_plan_and_amount(repositories, monkeypatch):
    from app.payment_plans import PERSONAL_PLAN, WEEK_PLAN
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=909, apartment_id=apartment.id,
        username=None, first_name=None, plan=WEEK_PLAN)).request
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        for plan, amount, token in [(WEEK_PLAN, 999, "OldWeek999Test"),
                                    (PERSONAL_PLAN, 999, "Personal999Test")]:
            session.add(XPayAttempt(request_id=request.id, token=token, provider_id=token,
                checkout_plan=plan, expected_amount=amount, status="waiting",
                created_at=now, expires_at=now + timedelta(minutes=5)))
    async with sessions() as session:
        attempts = list((await session.scalars(select(XPayAttempt).order_by(XPayAttempt.id))).all())
    assert [a.expected_amount for a in attempts] == [999, 999]
    assert [a.checkout_plan for a in attempts] == [WEEK_PLAN, PERSONAL_PLAN]
    status = AsyncMock(return_value={'pay_status':'COMPLETED','amount':99900,
        'request_amount':99900,'transaction_uuid':'verified'})
    monkeypatch.setattr(XPayClient, 'status', status)
    assert (await reconcile(sessions, settings(), attempts[0].token))[0] == 'approved'
    assert await payments.active_personal_access(909) is None
    status.return_value.update(amount=49900, request_amount=49900)
    assert (await reconcile(sessions, settings(), attempts[1].token))[0] == 'amount_mismatch'
    status.return_value.update(amount=99900, request_amount=99900)
    assert (await reconcile(sessions, settings(), attempts[1].token))[0] == 'approved'
    assert (await reconcile(sessions, settings(), attempts[1].token))[0] == 'already_paid'
    grant = await payments.active_personal_access(909)
    assert grant.amount == 999 and grant.plan == PERSONAL_PLAN
    assert grant.access_expires_at - grant.paid_at == timedelta(days=30)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentHistory)) == 2

@pytest.mark.asyncio
async def test_retired_personal_checkout_is_rejected(repositories, monkeypatch):
    from app.xpay import XPayError
    from app.payment_plans import PERSONAL_PLAN, WEEK_PLAN
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=1001, apartment_id=apartment.id,
        username=None, first_name=None, plan=PERSONAL_PLAN)).request
    create = AsyncMock()
    monkeypatch.setattr(XPayClient, 'create', create)
    with pytest.raises(XPayError, match="Payment request unavailable"):
        await create_checkout(sessions, settings(), request_id=request.id, expected_plan=PERSONAL_PLAN)
    create.assert_not_called()


@pytest.mark.asyncio
async def test_existing_399_weekly_checkout_settles_after_price_increase(repositories, monkeypatch):
    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=919, apartment_id=apartment.id,
        username=None, first_name=None, plan=WEEKLY_PLAN)).request
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(XPayAttempt(request_id=request.id, token='BeforePriceDrop',
            provider_id='BeforePriceDrop', checkout_plan=WEEKLY_PLAN, expected_amount=399,
            status='waiting', created_at=now, expires_at=now+timedelta(minutes=5)))
    monkeypatch.setattr(XPayClient, 'status', AsyncMock(return_value={
        'pay_status':'COMPLETED', 'amount':39900, 'request_amount':39900,
        'transaction_uuid':'verified-original-amount'}))
    assert (await reconcile(sessions, settings(), 'BeforePriceDrop'))[0] == 'approved'
    async with sessions() as session:
        ledger = await session.scalar(select(PaymentHistory).where(PaymentHistory.telegram_user_id==919))
        assert ledger.amount == 399 and ledger.plan == WEEKLY_PLAN
        assert ledger.access_expires_at-ledger.paid_at == timedelta(days=7)


@pytest.mark.asyncio
async def test_miniapp_return_verifies_payment_and_opens_contact_without_webhook(repositories, service, monkeypatch):
    from fastapi import BackgroundTasks
    from app import web

    apartments, payments, sessions = repositories
    apartment = await apartments.upsert_discovered(make_ad())
    request = (await payments.submit(user_id=42, apartment_id=apartment.id, username=None,
                                     first_name=None, plan=WEEKLY_PLAN)).request
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(XPayAttempt(token='return-to-miniapp', request_id=request.id, provider_id='Return123',
                                expected_amount=499, checkout_plan=WEEKLY_PLAN, status='waiting',
                                created_at=now, expires_at=now + timedelta(minutes=5)))
    monkeypatch.setattr(XPayClient, 'status', AsyncMock(return_value={
        'pay_status': 'COMPLETED', 'transaction_uuid': 'verified', 'amount': 49900, 'request_amount': 49900,
    }))
    runtime = SimpleNamespace(workflow_data={'payments': payments, 'service': service})
    monkeypatch.setattr(web, '_miniapp_context', lambda _: (settings(), runtime, SimpleNamespace(id=42), apartment.id))
    tasks = BackgroundTasks()
    payload = web.MiniAppRequest(init_data='signed', start_param='card', track_open=False, check_payment=True)
    result = await web.miniapp_session(payload, tasks)
    assert result['status'] == 'approved'
    assert result['apartment']['price'] == apartment.price
    assert result['phone']
    assert any(task.func == web._deliver_verified_finik_access for task in tasks.tasks)


@pytest.mark.asyncio
async def test_single_contact_invoices_grant_only_the_paid_listing(repositories, service, monkeypatch):
    from app.payment_plans import SINGLE_PLAN
    from app.xpay import claim_contact_status_check
    apartments, payments, sessions = repositories
    ads = [await apartments.upsert_discovered(make_ad(lalafo_id=934000+i)) for i in range(3)]
    create = AsyncMock(side_effect=[(f"Single{i}", f"https://pay.xpay.kg/test{i}") for i in range(2)])
    monkeypatch.setattr(XPayClient, "create", create)
    for i, ad in enumerate(ads[:2]):
        request = (await payments.submit(user_id=99, apartment_id=ad.id,
            username=None, first_name=None, plan=SINGLE_PLAN)).request
        for _ in range(2):
            url, _ = await create_checkout(sessions, settings(), request_id=request.id)
            assert url == f"https://pay.xpay.kg/test{i}"
    assert create.await_count == 2
    assert all(call.kwargs["amount"] == 199 for call in create.await_args_list)
    assert await claim_contact_status_check(sessions, 99, ads[2].id) is None
    token = await claim_contact_status_check(sessions, 99, ads[0].id)
    status = AsyncMock(return_value={"qr_transaction_id":"Single0", "pay_status":"COMPLETED",
        "request_amount":19900, "amount":19800, "transaction_uuid":"uuid"})
    monkeypatch.setattr(XPayClient, "status", status)
    assert (await reconcile(sessions, settings(), token))[0] == "amount_mismatch"
    status.return_value["amount"] = 19900
    assert (await reconcile(sessions, settings(), token))[0] == "approved"
    assert (await reconcile(sessions, settings(), token))[0] == "already_paid"
    assert await payments.active_weekly_access(99) is None
    assert (await service.contact_status(99, ads[0].id)).status == "approved"
    assert (await service.contact_status(99, ads[1].id)).status == "awaiting_receipt"
    assert (await service.contact_status(99, ads[2].id)).status == "unpaid"
    assert (await service.contact_status(100, ads[0].id)).status == "unpaid"
    async with sessions() as session:
        receipt = (await session.scalars(select(PaymentHistory))).one()
        assert (receipt.amount, receipt.apartment_id, receipt.plan) == (199, ads[0].id, SINGLE_PLAN)


@pytest.mark.asyncio
async def test_single_prefetch_discard_is_scoped_to_selected_apartment(repositories, monkeypatch):
    from app.payment_plans import SINGLE_PLAN
    from app.xpay import discard_unopened_checkout
    apartments, payments, sessions = repositories
    create = AsyncMock(side_effect=[(f"Single{i}", f"https://pay.xpay.kg/test{i}") for i in range(2)])
    monkeypatch.setattr(XPayClient, "create", create)
    ads = []
    for i in range(2):
        ad = await apartments.upsert_discovered(make_ad(lalafo_id=935000+i))
        ads.append(ad)
        request = (await payments.submit(user_id=99, apartment_id=ad.id, username=None,
            first_name=None, plan=SINGLE_PLAN, prepare_only=(i==1))).request
        await create_checkout(sessions, settings(), request_id=request.id)
    assert not await discard_unopened_checkout(sessions, user_id=99, plan=SINGLE_PLAN, apartment_id=ads[0].id)
    assert await discard_unopened_checkout(sessions, user_id=99, plan=SINGLE_PLAN, apartment_id=ads[1].id)
    async with sessions() as session:
        assert list(await session.scalars(select(XPayAttempt.status).order_by(XPayAttempt.id))) == ["waiting", "closed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", [None, "week", "weekly_7d", "lifetime"])
async def test_199_cannot_grant_an_account_plan(repositories, service, monkeypatch, plan):
    from app.payment_plans import SINGLE_PLAN
    apartments, payments, sessions = repositories
    ad = await apartments.upsert_discovered(make_ad())
    req = (await payments.submit(user_id=51, apartment_id=ad.id, username=None,
                                 first_name=None, plan=SINGLE_PLAN)).request
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        session.add(XPayAttempt(request_id=req.id, token="bad-plan", provider_id="bad-plan",
            checkout_plan=plan, expected_amount=199, status="waiting",
            created_at=now, expires_at=now + timedelta(minutes=5)))
    monkeypatch.setattr(XPayClient, "status", AsyncMock(return_value={
        "pay_status": "COMPLETED", "amount": 19900, "request_amount": 19900, "transaction_uuid": "test"}))
    assert (await reconcile(sessions, settings(), "bad-plan"))[0] == "amount_mismatch"
    assert await payments.active_weekly_access(51) is None
    assert (await service.contact_status(51, ad.id)).status != "approved"


@pytest.mark.asyncio
async def test_single_contact_does_not_follow_changed_phone(repositories, service, monkeypatch):
    from app import web
    from app.models import Apartment, AccessDelivery
    from app.payment_plans import SINGLE_PLAN
    from app.telegram.private_delivery import format_private_contact
    apartments, payments, sessions = repositories
    ad = await apartments.upsert_discovered(make_ad(source_description="Additional contact 0700 222 333"))
    req = (await payments.submit(user_id=52, apartment_id=ad.id, username=None,
                                 first_name=None, plan=SINGLE_PLAN)).request
    await payments.mark_payment_claimed(user_id=52, apartment_id=ad.id)
    assert await payments.decide(req.id, approve=True, admin_id=12) == "approved"
    for _ in range(2):
        result = await service.contact_status(52, ad.id)
        assert result.status == "approved"
        payload = web._miniapp_result_payload(result)
        assert payload["price"] == 199 and payload["apartment"]["description"] == ""
        assert ad.source_url not in format_private_contact(result.apartment)
        assert result.apartment.phone == ad.phone
    assert (await apartments.get(ad.id)).source_description == ad.source_description
    async with sessions.begin() as session:
        (await session.get(Apartment, ad.id)).phone = "0" + ad.phone[-9:]
    assert (await service.contact_status(52, ad.id)).status == "approved"
    async with sessions.begin() as session:
        (await session.get(Apartment, ad.id)).phone = "+996555000209"
    result = await service.contact_status(52, ad.id)
    assert result.status == "unavailable" and "phone" not in web._miniapp_result_payload(result)
    assert await payments.active_weekly_access(52) is None
    assert await payments.active_personal_access(52) is None
    bot = SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock(), send_media_group=AsyncMock())
    runtime = SimpleNamespace(bot=bot, workflow_data={"payments": payments})
    monkeypatch.setattr("app.payments.review.notify_verified_payment_admin", AsyncMock())
    await web._deliver_verified_finik_access(runtime, settings(), req.id)
    bot.send_photo.assert_not_awaited()
    bot.send_media_group.assert_not_awaited()
    assert bot.send_message.await_count == 1 and "поддержку" in bot.send_message.await_args.args[1]
    async with sessions() as session:
        assert (await session.get(AccessDelivery, req.id)).status == "closed"
