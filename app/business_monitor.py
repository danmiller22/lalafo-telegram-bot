"""Persistent business health: no customer data or channel spam."""
from datetime import datetime, timedelta, timezone
import logging
from sqlalchemy import select, func, text
from app.models import ApartmentInventoryQueue, AccessDelivery, RentalFeedState
from app.inventory import publication_day_start, publication_window_open, MAX_PUBLICATIONS_PER_DAY, as_utc
from app.promotions import publication_window
from app.analytics import insert_once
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
        deliveries = int(await session.scalar(select(func.count()).select_from(AccessDelivery).where(
            AccessDelivery.status.in_(['pending','sending','uncertain']),
            AccessDelivery.updated_at<now-timedelta(minutes=5))) or 0)
        if deliveries:issues.append('paid_contact_delivery_unconfirmed')
        feed = await session.get(RentalFeedState,'primary_feed')
        if feed and feed.value.get('state')=='error':issues.append('source_collector_error')
        value = dict(checked_at=now.isoformat(),status='attention' if issues else 'ok',
                     issues=issues,empty_runs=streak,queued=queued,published=total,unconfirmed_deliveries=deliveries)
        new = set(issues)-set(old.get('issues',[]))
        state.value=value
    if new:
        logger.warning('Business health requires attention: %s', ','.join(sorted(new)))
        settings=runtime.workflow_data['settings']
        if settings.admin_user_id:
            try:
                messages = {
                    'publication_stalled': 'Публикации остановились более чем на 35 минут при невыполненном дневном плане.',
                    'queue_empty_two_checks': 'Очередь квартир пуста две проверки подряд.',
                    'paid_contact_delivery_unconfirmed': 'Есть подтверждённая оплата без подтверждения доставки контакта.',
                    'source_collector_error': 'Сборщик квартир завершил проход с ошибкой.',
                }
                alert_text = 'Rentify: ' + ' '.join(messages[issue] for issue in sorted(new))
                if 'publication_stalled' in new:
                    alert_text += f' Опубликовано {total} из {MAX_PUBLICATIONS_PER_DAY}, в очереди {queued}.'
                await runtime.bot.send_message(settings.admin_user_id, alert_text)
            except Exception as exc:
                logger.warning('Business alert acknowledgement missing: %s',type(exc).__name__)
    return value
