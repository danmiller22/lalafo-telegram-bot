import asyncio, logging
from sqlalchemy import select,func
from app.database import create_engine_and_session
from app.config import get_settings
from app.models import Apartment as A, ApartmentInventoryQueue as Q, RequestedCardPublication as P, LalafoAutoReplyMeta as M, RequestedCardPromotion as R
from app.promotions import THREE_HOUR_REPEAT_PREFIX as PREFIX
ids=[116992102,119103349,118866024,119085832,118911376,116860070,48783779,114595023,118859955]
async def audit():
 logging.disable(logging.CRITICAL)
 engine,sessions=create_engine_and_session(get_settings().database_url)
 try:
  async with sessions() as s:
   for i in ids:
    a=await s.scalar(select(A).where(A.lalafo_id==i))
    if not a:print("RECEIPT",i,"missing");continue
    m=await s.get(M,PREFIX+str(a.id))
    r=await s.get(R,a.id)
    q=await s.scalar(select(Q).where(Q.apartment_id==a.id))
    p=await s.scalar(select(P).where(P.apartment_id==a.id,P.telegram_chat_id==-1004389602150).order_by(P.published_at.desc()).limit(1))
    print("RECEIPT",i,a.price,a.active,a.publication_status,bool(m),bool(r and r.enabled),q.status if q else None,(q.last_error or '')[:45] if q and (q.last_error or '').replace('_','').isalpha() else '-',q.scheduled_at if q else None,p.published_at if p else None,p.telegram_message_id if p else None,a.published_at,a.telegram_message_id)
 finally:await engine.dispose()
async def main():
 for i in range(9):
  await audit()
  if i < 8: await asyncio.sleep(32)
asyncio.run(main())
