import asyncio, os, re
from datetime import datetime, timezone
from sqlalchemy import select, func
from app.database import create_engine_and_session
from app.models import SupportTicket, PaymentRequest, PaymentHistory

async def main():
 engine,sessions=create_engine_and_session(os.environ['DATABASE_URL'])
 try:
  async with sessions() as s:
   ids=set()
   for model in (SupportTicket,PaymentRequest,PaymentHistory):
    ids.update(await s.scalars(select(model.telegram_user_id).where(func.lower(model.username)=='budushkin_08')))
   print('matched_user_ids:',len(ids))
   if len(ids)!=1: return
   rows=(await s.scalars(select(SupportTicket).where(SupportTicket.telegram_user_id.in_(ids)).order_by(SupportTicket.created_at.desc()).limit(10))).all()
   threshold=datetime(2026,12,15,18,15,34,tzinfo=timezone.utc)
   after=[t for t in rows if t.created_at.replace(tzinfo=t.created_at.tzinfo or timezone.utc)>threshold]
   print('support_tickets_total_recent:',len(rows),'new_since_request:',len(after))
   for t in after:
    text=re.sub(r'\d[\d\s+().-]{5,}\d','[реквизиты скрыты]',t.question)
    print('ticket_time:',t.created_at.isoformat(),'status:',t.status,'message:',text[:700])
 finally: await engine.dispose()
if __name__=='__main__': asyncio.run(main())
