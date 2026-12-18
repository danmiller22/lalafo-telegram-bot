import asyncio, logging
from sqlalchemy import select,func,text
from datetime import datetime,timezone
from app.inventory import INVENTORY_CLAIM_LOCK_ID
from app.promotions import register_requested
from scripts.publish_inventory import _valid
from scripts.scrape_publish import apartment_to_ad
from app.database import create_engine_and_session
from app.config import get_settings
from app.models import Apartment as A, ApartmentInventoryQueue as Q, RequestedCardPublication as P, LalafoAutoReplyMeta as M, RequestedCardPromotion as R
from app.promotions import THREE_HOUR_REPEAT_PREFIX as PREFIX
ids=[116992102,119103349,118866024,119085832,118911376,116860070,48783779,114595023,118859955]
async def main():
 logging.disable(logging.CRITICAL)
 engine,sessions=create_engine_and_session(get_settings().database_url)
 try:
  async with sessions.begin() as s:
   await s.execute(text('SELECT pg_advisory_xact_lock(:k)'),{'k':INVENTORY_CLAIM_LOCK_ID})
   for i in ids:
    a=await s.scalar(select(A).where(A.lalafo_id==i))
    if not a:print("RECEIPT",i,"missing");continue
    m=await s.get(M,PREFIX+str(a.id))
    r=await s.get(R,a.id)
    q=await s.scalar(select(Q).where(Q.apartment_id==a.id))
    p=await s.scalar(select(P).where(P.apartment_id==a.id,P.telegram_chat_id==-1004389602150).order_by(P.published_at.desc()).limit(1))
    if i in (116992102,119103349) and a.price=={116992102:32000,119103349:37000}[i] and a.active and p and a.publication_status=='published' and a.telegram_message_id==p.telegram_message_id and a.rooms=="1" and _valid(apartment_to_ad(a),get_settings())[0]:
     if q and q.status=="uncertain" and q.last_error=="CancelledError" and p.published_at>q.updated_at and p.published_at>q.scheduled_at and (not q.claimed_at or p.published_at>q.claimed_at):
      print("RECONCILED",i,q.updated_at,p.published_at)
      q.status="published"
      q.published_at=p.published_at
      q.last_error=None
      q.claimed_at=None
     if not m and (not q or q.status=="published"):
      await register_requested(s,a,now=datetime.now(timezone.utc))
      s.add(M(key=PREFIX+str(a.id),value=str(i)))
      print("ENROLLED",i)
    print("RECEIPT",i,a.price,a.active,a.publication_status,bool(m),bool(r and r.enabled),q.status if q else None,(q.last_error or '')[:45] if q and (q.last_error or '').replace('_','').isalpha() else '-',q.scheduled_at if q else None,p.published_at if p else None,p.telegram_message_id if p else None,a.published_at,a.telegram_message_id)
 finally:await engine.dispose()
asyncio.run(main())
