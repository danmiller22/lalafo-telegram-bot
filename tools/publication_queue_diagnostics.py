import asyncio,json
from sqlalchemy import select
from app.config import get_settings
from app.database import create_engine_and_session
from app.models import Apartment
from app.lalafo.exclusions import is_excluded_agency
from app.lalafo.models import PHONE_SOURCE_VERSION

async def main():
 engine,sessions=create_engine_and_session(get_settings().database_url)
 try:
  async with sessions() as s:
   ids=[35385978, 44501955, 49824022, 73274603, 84731829, 87437886, 111006590, 112345466, 113326948, 113760440, 114767373, 115221841, 115356796, 115470791, 115645446, 115726927, 116908254, 116956058, 116992102, 117050212, 117238045, 117327025, 117426667, 118214994, 118570382, 118693203, 118699581, 118792258, 118802347, 118833425, 118842835, 118866024, 118910536, 118911376, 118918983, 118925958, 118930833, 118942773, 118949508, 118960893, 118962990, 118983620, 119004426, 119004693, 119015297, 119016652, 119016702, 119076840, 119085832, 119089780, 119098411, 119103231, 119103252, 119103345, 119103349, 119110243, 119117313, 119125187]
   rows=(await s.scalars(select(Apartment).where(Apartment.lalafo_id.in_(ids)))).all()
   for a in rows:
    if is_excluded_agency(a) or not a.phone or a.phone_source_version!=PHONE_SOURCE_VERSION or not a.active or a.availability_status=='unavailable' or a.rooms!='1' or not 25000<=a.price<=45000:continue
    print('CANDIDATE='+json.dumps({'id':a.lalafo_id,'url':a.source_url,'price':a.price,'district':a.district,'photos':a.photo_urls,'published':a.publication_status,'seen':a.last_seen_at.isoformat() if a.last_seen_at else None}),flush=True)
 finally:await engine.dispose()
if __name__=='__main__':asyncio.run(main())
