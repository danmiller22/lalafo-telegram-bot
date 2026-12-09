import asyncio
import json
import re

from app.config import get_settings
from app.lalafo.managed_ads import LalafoManagedAdsClient, ManagedAdsError


async def main():
    settings = get_settings()
    client = LalafoManagedAdsClient(timeout=15)
    try:
        session = await client.login(*settings.require_lalafo_auto_reply_credentials())
        if session.profile_id not in {18041923, 18225388}:
            print("PREFLIGHT=unexpected_account")
            return
        ads = await client.all_my_ads()
        print("PREFLIGHT=" + json.dumps({"profile_id": session.profile_id, "ads": len(ads)}))
    except ManagedAdsError as exc:
        status = re.search(r"HTTP (\d{3})", str(exc))
        print("PREFLIGHT=" + type(exc).__name__ + (" HTTP " + status[1] if status else ""))
    except Exception as exc:
        print("PREFLIGHT=" + type(exc).__name__)
    finally:
        await client.close()


asyncio.run(main())
