"""Read-only provider/ledger/webhook probe; aggregate output only, no messages."""
import asyncio
from collections import Counter
from datetime import datetime,timedelta,timezone
from decimal import Decimal
import json
import logging
import os

import httpx
from sqlalchemy import select,func,text
from app.config import get_settings
from app.database import create_engine_and_session
from app.models import XPayAttempt,PaymentRequest,PaymentHistory,WantedPayment
from app.xpay import XPayClient,close_shared_client
from app.xpay_vault import load_stored_credentials


async def main():
    logging.basicConfig(level=logging.ERROR)
    now=datetime.now(timezone.utc)
    settings=get_settings()
    engine,sessions=create_engine_and_session(settings.database_url)
    result={'checked_at':now.isoformat()}
    try:
        async with sessions() as session:
            await session.execute(text('SET TRANSACTION READ ONLY'))
            attempts=list((await session.scalars(select(XPayAttempt).join(PaymentRequest,XPayAttempt.request_id==PaymentRequest.id).where(
                XPayAttempt.created_at>=now-timedelta(days=1),XPayAttempt.provider_id.is_not(None),PaymentRequest.status!='prepared'
            ).order_by(XPayAttempt.created_at.desc()).limit(6))).all())
            paid=await session.scalar(select(XPayAttempt).where(XPayAttempt.status=='paid').order_by(XPayAttempt.created_at.desc()).limit(1))
            if paid and all(a.id!=paid.id for a in attempts):attempts.append(paid)
            ledger_ids=set((await session.scalars(select(PaymentHistory.provider_payment_id).where(PaymentHistory.paid_at>=now-timedelta(days=7)))).all())
            latest=await session.scalar(select(func.max(PaymentHistory.paid_at)))
            result['latest_verified_payment_at']=latest.isoformat() if latest else None
            result['wanted_paid_24h']=int(await session.scalar(select(func.count()).select_from(WantedPayment).where(WantedPayment.status=='paid',WantedPayment.paid_at>=now-timedelta(days=1))) or 0)
        try:
            loaded=await load_stored_credentials(settings)
            result['credentials_loaded']=bool(loaded)
            await XPayClient(settings).warm()
            result['provider_auth_ok']=True
        except Exception as exc:
            result['provider_auth_ok']=False
            result['provider_auth_error']=type(exc).__name__
            return result
        counts=Counter();errors=Counter();unrecorded=0;verified_completed=0
        for attempt in attempts:
            try:
                data=await XPayClient(settings).status(attempt.provider_id)
                state=data.get('pay_status')
                counts[state if state in {'WAITING','COMPLETED','ERROR','CANCELED','PROCESSING'} else 'unexpected']+=1
                if state=='COMPLETED':
                    valid=(bool(data.get('transaction_uuid')) and all(Decimal(str(data.get(k)))==attempt.expected_amount*100 for k in ['amount','request_amount']))
                    verified_completed+=int(valid)
                    unrecorded+=int(valid and attempt.provider_id not in ledger_ids)
            except Exception as exc:
                errors[type(exc).__name__]+=1
                if sum(errors.values())>=2:break
        result.update(provider_status_sample=dict(counts),provider_status_errors=dict(errors),
            verified_completed_in_sample=verified_completed,completed_missing_from_ledger=unrecorded)
        async with sessions() as session:
            from zoneinfo import ZoneInfo
            day_start=now.astimezone(ZoneInfo('Asia/Bishkek')).replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc)
            result['wanted_paid_today']=int(await session.scalar(select(func.count()).select_from(WantedPayment).where(WantedPayment.status=='paid',WantedPayment.paid_at>=day_start)) or 0)
            latest_wanted=await session.scalar(select(func.max(WantedPayment.paid_at)))
            result['latest_wanted_payment_at']=latest_wanted.isoformat() if latest_wanted else None
        token=os.environ.get('TELEGRAM_BOT_TOKEN','')
        if token:
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    response=await client.get('https://api.telegram.org/bot'+token+'/getWebhookInfo')
                    response.raise_for_status();body=response.json();info=body.get('result') or {}
                result['telegram_webhook']={'api_ok':bool(body.get('ok')),
                    'expected_url':info.get('url')=='https://statutory-mallissa-2danmiller-f1c1b08d.koyeb.app/telegram/webhook',
                    'pending_updates':info.get('pending_update_count'),'last_error_date':info.get('last_error_date'),
                    'last_error_present':bool(info.get('last_error_message')),
                    'last_error_kind':('webhook_http_503' if '503' in str(info.get('last_error_message','')) else 'other' if info.get('last_error_message') else None)}
            except Exception as exc:result['telegram_webhook']={'error':type(exc).__name__}
        return result
    finally:
        await engine.dispose()
        await close_shared_client()


if __name__=='__main__':
    try:result=asyncio.run(main())
    except Exception as exc:result={'probe_error':type(exc).__name__}
    print('PAYMENT_PROVIDER_PROBE='+json.dumps(result,sort_keys=True),flush=True)
