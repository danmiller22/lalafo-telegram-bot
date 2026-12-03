"""Print aggregate payment-funnel health without customer identifiers."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import distinct, func, select

from app.analytics import checkout_attempt_report
from app.database import create_engine_and_session
from app.models import CustomerFunnelEvent, PaymentHistory, PaymentRequest


async def _period(session, *, start: datetime, end: datetime) -> dict[str, object]:
    event_rows = await session.execute(
        select(
            CustomerFunnelEvent.event_name,
            func.count(CustomerFunnelEvent.id),
            func.count(distinct(CustomerFunnelEvent.telegram_user_id)),
        )
        .where(CustomerFunnelEvent.created_at >= start, CustomerFunnelEvent.created_at < end)
        .group_by(CustomerFunnelEvent.event_name)
    )
    events = {
        str(name): {"events": int(count), "users": int(users)}
        for name, count, users in event_rows
    }
    request_rows = await session.execute(
        select(PaymentRequest.status, func.count(PaymentRequest.id))
        .where(PaymentRequest.created_at >= start, PaymentRequest.created_at < end)
        .group_by(PaymentRequest.status)
    )
    provider_rows = await session.execute(
        select(PaymentRequest.provider_status, func.count(PaymentRequest.id))
        .where(
            PaymentRequest.created_at >= start,
            PaymentRequest.created_at < end,
            PaymentRequest.provider_status.is_not(None),
        )
        .group_by(PaymentRequest.provider_status)
    )
    paid_count, paid_users, paid_som = (
        await session.execute(
            select(
                func.count(PaymentHistory.id),
                func.count(distinct(PaymentHistory.telegram_user_id)),
                func.coalesce(func.sum(PaymentHistory.amount), 0),
            )
            .where(PaymentHistory.paid_at >= start, PaymentHistory.paid_at < end)
        )
    ).one()
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "events": events,
        "checkout_attempts": await checkout_attempt_report(session, start, end),
        "requests": {str(status): int(count) for status, count in request_rows},
        "provider": {str(status): int(count) for status, count in provider_rows},
        "paid": {
            "count": int(paid_count),
            "users": int(paid_users),
            "som": int(paid_som),
        },
    }


async def main() -> None:
    database_url = os.environ["DATABASE_URL"]
    engine, sessions = create_engine_and_session(database_url)
    now = datetime.now(timezone.utc)
    timezone_name = os.environ.get("PAYMENT_AUDIT_TIMEZONE", "Asia/Bishkek")
    local_timezone = ZoneInfo(timezone_name)
    local_now = now.astimezone(local_timezone)
    today_start = local_now.replace(
        hour=0, minute=0, second=0, microsecond=0
    ).astimezone(timezone.utc)
    yesterday_start = today_start - timedelta(days=1)
    try:
        async with sessions() as session:
            result = {
                "generated_at": now.isoformat(),
                "timezone": timezone_name,
                "today": await _period(
                    session, start=today_start, end=now
                ),
                "yesterday": await _period(
                    session,
                    start=yesterday_start,
                    end=today_start,
                ),
                "last_24h": await _period(session, start=now - timedelta(days=1), end=now),
                "last_7d": await _period(session, start=now - timedelta(days=7), end=now),
                "previous_7d": await _period(
                    session, start=now - timedelta(days=14), end=now - timedelta(days=7)
                ),
            }
            from app.models import AccessDelivery, RevenueEvent
            delivery = AccessDelivery
            opened = select(RevenueEvent.id).where(
                RevenueEvent.request_id == delivery.request_id,
                RevenueEvent.event_name.in_(["paid_contact_opened", "contact_delivered"]),
            ).exists()
            rows = await session.execute(
                select(delivery.status, delivery.last_error, PaymentRequest.plan,
                       PaymentRequest.status, func.min(delivery.updated_at), func.max(delivery.updated_at),
                       func.count(), func.count().filter(opened))
                .outerjoin(PaymentRequest, PaymentRequest.id == delivery.request_id)
                .where(delivery.status.in_(["pending", "sending", "uncertain"]))
                .group_by(delivery.status, delivery.last_error, PaymentRequest.plan, PaymentRequest.status)
            )
            for status, error, plan, payment, first, last, count, opened_count in rows:
                print("DELIVERY_AUDIT=" + json.dumps(dict(status=status, error=error, plan=plan,
                    payment_status=payment, first=first.isoformat(), last=last.isoformat(),
                    count=count, open_or_delivered=opened_count)))
        from app.analytics import cohort_report
        result["cohorts_v2"] = await cohort_report(sessions, now=now)
        print("PAYMENT_FUNNEL_AUDIT=" + json.dumps(result, ensure_ascii=False, sort_keys=True))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
