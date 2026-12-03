"""Authenticated funnel events; first-touch attribution never changes access rights."""
import logging
import asyncio
import re
from datetime import datetime, timezone
from urllib.parse import urlencode
from sqlalchemy import select
from app.models import CustomerAcquisition, RevenueEvent, AccessDelivery

logger = logging.getLogger(__name__)


def clean_source(value):
    return value if re.fullmatch(r'[a-z0-9-]{1,20}', value or '') else 'telegram'


def unwrap_campaign(value):
    if value.startswith('c_') and '__' in value:
        source, token = value[2:].split('__', 1)
        return token, clean_source(source)
    return value, 'telegram'


def tracked_link(signer, apartment_id, *, source='lalafo', bot_username='arenda312bot'):
    token = signer.sign_start_id('miniapp-apartment', apartment_id)
    start = f'c_{clean_source(source)}__{token}'
    if len(start) > 64:
        raise ValueError('StartParameterTooLong')
    return f'https://t.me/{bot_username.lstrip("@")}/access?' + urlencode({'startapp': start})


async def insert_once(session, model, values, key):
    if session.bind.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    await session.execute(insert(model).values(**values).on_conflict_do_nothing(index_elements=[key]))


async def add_event(session, user_id, name, *, source=None, apartment_id=None,
                    request_id=None, plan=None, reason=None, amount=None, dedupe_key=None):
    now = datetime.now(timezone.utc)
    await insert_once(session, CustomerAcquisition,
        dict(telegram_user_id=user_id, source=clean_source(source), apartment_id=apartment_id, first_seen_at=now), 'telegram_user_id')
    first = await session.get(CustomerAcquisition, user_id)
    values = dict(telegram_user_id=user_id, event_name=name, source=first.source,
                  apartment_id=apartment_id, request_id=request_id, plan=plan,
                  reason=(reason or '')[:64] or None, amount=amount, dedupe_key=dedupe_key, created_at=now)
    if dedupe_key:
        await insert_once(session, RevenueEvent, values, 'dedupe_key')
    else:
        session.add(RevenueEvent(**values))


async def record_event(sessions, user_id, name, **kwargs):
    if sessions is None:
        return
    try:
        async with asyncio.timeout(1.0):
            async with sessions.begin() as session:
                await add_event(session, user_id, name, **kwargs)
    except Exception as exc:
        logger.warning('Revenue event unavailable: %s', type(exc).__name__)


async def record_payment(session, request, *, amount, dedupe_key):
    await add_event(session, request.telegram_user_id, 'payment_succeeded',
                    apartment_id=request.apartment_id, request_id=request.id,
                    plan=request.plan, amount=amount, dedupe_key=dedupe_key)
    await insert_once(session, AccessDelivery, dict(request_id=request.id, status='pending',
                      updated_at=datetime.now(timezone.utc)), 'request_id')


async def cohort_report(sessions, *, days=7, now=None):
    """New-user first-touch cohorts, ledger gross, and ordered stage progression."""
    from datetime import timedelta
    from app.models import PaymentHistory
    from app.inventory import as_utc
    from sqlalchemy import func
    now = now or datetime.now(timezone.utc)
    cutoff = now-timedelta(days=days)
    async with sessions() as session:
        firsts = list((await session.scalars(select(CustomerAcquisition).where(
            CustomerAcquisition.first_seen_at>=cutoff,CustomerAcquisition.first_seen_at<=now))).all())
        events = list((await session.scalars(select(RevenueEvent).where(
            RevenueEvent.created_at>=cutoff,RevenueEvent.created_at<=now).order_by(RevenueEvent.created_at))).all())
        paid = list((await session.scalars(select(PaymentHistory).where(
            PaymentHistory.telegram_user_id.in_([f.telegram_user_id for f in firsts])))).all()) if firsts else []
    stages=['card_opened','tariff_viewed','checkout_opened','payment_succeeded','contact_delivered']
    result={}
    for first in firsts:
        user=first.telegram_user_id
        stamp=as_utc(first.first_seen_at)
        if any(p.telegram_user_id==user and as_utc(p.paid_at)<stamp for p in paid):continue
        stats=result.setdefault(first.source,dict(new_users=0,**{s:0 for s in stages},buyers=0,gross_som=0))
        stats['new_users']+=1
        cursor=0
        for event in events:
            if event.telegram_user_id==user and as_utc(event.created_at)>=stamp and cursor<len(stages) and (event.event_name==stages[cursor] or (stages[cursor]=='contact_delivered' and event.event_name=='contact_viewed')):
                stats[stages[cursor]]+=1
                cursor+=1
        payments=[p for p in paid if p.telegram_user_id==user and stamp<=as_utc(p.paid_at)<=now]
        stats['buyers']+=bool(payments)
        stats['gross_som']+=sum(p.amount for p in payments)
    return dict(window_days=days,generated_at=now.isoformat(),measurement='first_touch_new_customer_cohort_v2',
                revenue_basis='ledger_gross_before_fees_and_refunds',sources=result,
                acquisition_link='https://t.me/arenda312bot?start=src_lalafo')


async def record_checkout_click(sessions, user_id, apartment_id, plan, click_id, stage, *, url=None, reason=None):
    """Capture one customer click and tie its issued URL to the internal XPAY attempt."""
    if sessions is None:
        return
    from app.models import PaymentRequest, XPayAttempt

    try:
        async with asyncio.timeout(1), sessions.begin() as session:
            attempt = None
            if url:
                attempt = await session.scalar(
                    select(XPayAttempt).join(PaymentRequest, XPayAttempt.request_id == PaymentRequest.id)
                    .where(PaymentRequest.telegram_user_id == user_id, XPayAttempt.payment_url == url)
                    .order_by(XPayAttempt.id.desc()).limit(1)
                )
            await add_event(
                session, user_id, f"checkout_attempt_{stage}",
                apartment_id=apartment_id, plan=plan,
                request_id=attempt.request_id if attempt else None,
                reason=str(attempt.id) if attempt else reason,
                dedupe_key=f"miniapp-click:{click_id}:{stage}",
            )
    except Exception as exc:
        logger.warning("Checkout measurement unavailable: %s", type(exc).__name__)


async def record_paid_contact_open(payments, user_id, apartment_id):
    from app.models import PaymentRequest

    try:
        async with asyncio.timeout(1):
            grant = await payments.active_weekly_access(user_id)
            if isinstance(grant, PaymentRequest):
                await record_event(payments.sessions, user_id, "paid_contact_opened", apartment_id=apartment_id,
                                   request_id=grant.id, dedupe_key=f"paid-contact-open:{grant.id}")
    except Exception as exc:
        logger.warning("Paid contact measurement unavailable: %s", type(exc).__name__)


async def checkout_attempt_report(session, start, end):
    from app.models import XPayAttempt

    events = list(await session.scalars(select(RevenueEvent).where(
        RevenueEvent.event_name.like("checkout_attempt_%"),
        RevenueEvent.created_at >= start, RevenueEvent.created_at < end,
    )))
    links = [event for event in events if event.event_name == "checkout_attempt_link"]
    ids = {int(event.reason) for event in links if event.reason and event.reason.isdecimal()}
    paid = list(await session.scalars(select(XPayAttempt).where(
        XPayAttempt.id.in_(ids), XPayAttempt.status == "paid",
    ))) if ids else []
    requests = {attempt.request_id for attempt in paid if attempt.request_id}
    opened = set(await session.scalars(select(RevenueEvent.request_id).where(
        RevenueEvent.event_name == "paid_contact_opened", RevenueEvent.request_id.in_(requests),
    ))) if requests else set()
    return {
        "clicks": sum(event.event_name == "checkout_attempt_clicked" for event in events),
        "links_issued": len(links),
        "errors": sum(event.event_name == "checkout_attempt_error" for event in events),
        "no_link": sum(event.event_name == "checkout_attempt_no_link" for event in events),
        "linked_xpay_attempts": len(ids),
        "paid_xpay_attempts": len(paid),
        "paid_contacts_opened": len(opened),
    }
