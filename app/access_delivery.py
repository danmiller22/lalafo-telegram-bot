"""Durable, non-blind delivery of a paid contact after database commit."""
from datetime import datetime, timedelta, timezone
from sqlalchemy import and_, or_, select
from app.models import AccessDelivery, PaymentRequest, RevenueEvent
from app.payment_plans import SINGLE_PLAN, WEEKLY_PLAN
from app.analytics import insert_once, record_event


async def claim(sessions, request_id):
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        await insert_once(session, AccessDelivery, dict(request_id=request_id,status='pending',updated_at=now),'request_id')
        row = await session.get(AccessDelivery, request_id, with_for_update=True)
        if row.status != 'pending':
            return False
        row.status, row.updated_at = 'sending', now
    return True


async def finish(sessions, request_id, status, reason=None):
    async with sessions.begin() as session:
        row = await session.get(AccessDelivery, request_id, with_for_update=True)
        if row:
            row.status, row.last_error, row.updated_at = status, reason, datetime.now(timezone.utc)


async def recover(runtime):
    sessions = runtime.workflow_data['payments'].sessions
    now = datetime.now(timezone.utc)
    async with sessions.begin() as session:
        stale = list((await session.scalars(select(AccessDelivery).where(
            AccessDelivery.status=='sending', AccessDelivery.updated_at<now-timedelta(minutes=5)))).all())
        for row in stale:
            # The send might have reached Telegram before a restart. No blind resend.
            row.status, row.last_error, row.updated_at = 'uncertain', 'SendAcknowledgementMissing', now
        ids = list((await session.scalars(select(AccessDelivery.request_id).where(
            AccessDelivery.status=='pending').limit(20))).all())
    from app.web import _deliver_verified_finik_access
    for request_id in ids:
        await _deliver_verified_finik_access(runtime,runtime.workflow_data['settings'],request_id)

def confirmed_access_view():
    """Evidence of use, separate from the Telegram delivery receipt.

    Older mini apps recorded only a user and apartment. Count a dated
    subscription view only inside its paid interval. A single purchase
    always needs the specific apartment. Never infer delivery to Telegram.
    """
    p, e = PaymentRequest, RevenueEvent
    return select(e.id).where(
        p.status == "approved",
        e.telegram_user_id == p.telegram_user_id,
        e.created_at >= p.approved_at,
        or_(p.access_expires_at.is_(None), e.created_at < p.access_expires_at),
        or_(p.plan != SINGLE_PLAN, e.apartment_id == p.apartment_id),
        or_(
            and_(e.event_name == "paid_contact_opened", e.request_id == p.id),
            and_(e.event_name == "contact_viewed", e.apartment_id.is_not(None),
                 or_(p.plan == SINGLE_PLAN,
                     and_(p.plan == WEEKLY_PLAN, p.access_expires_at.is_not(None)))),
        ),
    ).correlate(p).exists()
