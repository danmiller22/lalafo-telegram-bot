import asyncio,json
from datetime import datetime,timezone
from sqlalchemy import select
from app.config import get_settings
from app.database import create_engine_and_session
from app.models import Apartment
from app.lalafo.exclusions import is_excluded_contact,is_excluded_agency
from app.lalafo.models import PHONE_SOURCE_VERSION

async def main():
 engine,sessions=create_engine_and_session(get_settings().database_url)
 ids=[119110243,118817103,119013601,87437886,119089780,118833425,119084762,119085832,116908254,118693203,115300569,118644411,119103345,119098411,119076840,117486179,49824022,118918983]
 try:
  async with sessions() as s:
   rows=(await s.scalars(select(Apartment).where(Apartment.lalafo_id.in_(ids)))).all()
   for a in rows:
    print('CANDIDATE='+json.dumps({'id':a.lalafo_id,'url':a.source_url,'price':a.price,'district':a.district,'rooms':a.rooms,'blocked':is_excluded_contact(a),'agency_excluded':is_excluded_agency(a),'verified_contact':bool(a.phone and a.phone_source_version==PHONE_SOURCE_VERSION),'active':a.active,'state':a.availability_status,'published':a.publication_status,'last_seen':a.last_seen_at.isoformat() if a.last_seen_at else None}),flush=True)
 finally: await engine.dispose()
if __name__=='__main__':asyncio.run(main())
