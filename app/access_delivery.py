"""Durable, non-blind delivery of a paid contact after database commit."""
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from app.models import AccessDelivery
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
