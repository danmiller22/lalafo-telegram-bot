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
from app.models import AccessDelivery, CustomerFunnelEvent, PaymentHistory, PaymentRequest, RevenueEvent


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
    checkout_errors = await session.execute(select(RevenueEvent.reason, func.count()).where(
        RevenueEvent.event_name == "checkout_error", RevenueEvent.created_at >= start,
        RevenueEvent.created_at < end,
    ).group_by(RevenueEvent.reason))
    delivery_states = await session.execute(select(AccessDelivery.status, AccessDelivery.last_error, func.count()).where(
        AccessDelivery.updated_at >= start, AccessDelivery.updated_at < end,
    ).group_by(AccessDelivery.status, AccessDelivery.last_error))
    return {
        "checkout_error_types": {reason or "unknown": int(count) for reason, count in checkout_errors},
        "delivery_states": [{"status": state, "reason": reason, "count": int(count)}
                            for state, reason, count in delivery_states],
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
            # Count unresolved deliveries by cause, never expose customer records.
            d, p, e = AccessDelivery, PaymentRequest, RevenueEvent
            opened = select(e.id).where(e.request_id == d.request_id,
                e.event_name == "paid_contact_opened").exists()
            views = select(e.id).where(
                e.telegram_user_id == p.telegram_user_id,
                e.event_name == "contact_viewed",
                e.created_at >= p.approved_at, e.created_at <= p.access_expires_at,
            ).exists()
            rows = await session.execute(select(d.status, d.last_error, p.plan, p.status,
                p.access_expires_at < now, d.updated_at < now - timedelta(days=7), views)
                .select_from(d).outerjoin(p, p.id == d.request_id)
                .where(d.status.in_(["pending","sending","uncertain","blocked"]),
                       d.updated_at < now - timedelta(minutes=5), ~opened))
            from collections import Counter
            counts = Counter(tuple(row) for row in rows)
            print("DELIVERY_DIAG", json.dumps([dict(state=a, reason=b if b and b.isalpha() else "other",
                plan=c, payment=f, expired=g, older_than_week=h, viewed_during_access=j, count=i)
                for (a,b,c,f,g,h,j),i in counts.items()]), flush=True)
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
        from app.analytics import cohort_report
        result["cohorts_v2"] = await cohort_report(sessions, now=now)
        print("PAYMENT_FUNNEL_AUDIT=" + json.dumps(result, ensure_ascii=False, sort_keys=True))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
