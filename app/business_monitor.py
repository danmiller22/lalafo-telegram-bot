"""Persistent business health: no customer data or channel spam."""
from datetime import datetime, timedelta, timezone
import logging
from sqlalchemy import select, func, text
from app.models import ApartmentInventoryQueue, AccessDelivery, RentalFeedState, PaymentRequest
from app.inventory import publication_day_start, publication_window_open, MAX_PUBLICATIONS_PER_DAY, as_utc
from app.promotions import publication_window
from app.analytics import insert_once
from app.access_delivery import confirmed_access_view
logger = logging.getLogger(__name__)


async def check(runtime, *, now=None):
    now = now or datetime.now(timezone.utc)
    sessions = runtime.workflow_data['payments'].sessions
    start = as_utc(publication_day_start(now))
    async with sessions.begin() as session:
        if session.bind.dialect.name == 'postgresql':
            await session.execute(text('SELECT pg_advisory_xact_lock(731290519)'))
        await insert_once(session, RentalFeedState, dict(key='business_monitor',value={}), 'key')
        state = await session.get(RentalFeedState,'business_monitor',with_for_update=True)
        old = state.value
        if old.get('checked_at') and now-datetime.fromisoformat(old['checked_at'])<timedelta(seconds=55):
            return old
        queued = int(await session.scalar(select(func.count()).select_from(ApartmentInventoryQueue).where(ApartmentInventoryQueue.status=='queued')) or 0)
        events = publication_window(start, start+timedelta(days=1), include_external_repeats=False)
        total = int(await session.scalar(select(func.count()).select_from(events)) or 0)
        latest = await session.scalar(select(func.max(events.c.published_at)))
        active = publication_window_open(now) and total < MAX_PUBLICATIONS_PER_DAY
        streak = int(old.get('empty_runs',0))+1 if active and queued==0 else 0
        issues = []
        if streak>=2:issues.append('queue_empty_two_checks')
        last_clock = as_utc(latest) if latest else start
        if active and now-last_clock>timedelta(minutes=35):issues.append('publication_stalled')
        unresolved = select(func.count()).select_from(AccessDelivery).outerjoin(
            PaymentRequest, PaymentRequest.id == AccessDelivery.request_id
        ).where(
            AccessDelivery.status.in_(["pending", "sending", "uncertain", "blocked"]),
            AccessDelivery.updated_at < now - timedelta(minutes=5),
        )
        viewed = confirmed_access_view()
        deliveries = int(await session.scalar(unresolved.where(~viewed)) or 0)
        via_app = int(await session.scalar(unresolved.where(viewed)) or 0)
        if deliveries:issues.append('paid_contact_delivery_unconfirmed')
        feed = await session.get(RentalFeedState,'primary_feed')
        if feed and feed.value.get('state')=='error':issues.append('source_collector_error')
        value = dict(checked_at=now.isoformat(),status='attention' if issues else 'ok',
                     issues=issues,empty_runs=streak,queued=queued,published=total,unconfirmed_deliveries=deliveries,contacts_viewed_despite_dm_issue=via_app)
        new = set(issues)-set(old.get('issues',[]))
        state.value=value
    if new:
        logger.warning('Business health requires attention: %s', ','.join(sorted(new)))
    return value
