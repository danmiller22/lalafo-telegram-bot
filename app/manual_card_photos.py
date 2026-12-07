"""Serve only photos explicitly submitted with a manual public Telegram card."""
import base64

from fastapi import APIRouter, HTTPException, Path, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import LalafoAutoReplyMeta

router = APIRouter()


def photo_key(asset_id: str, number: int) -> str:
    return f"public_card_photo:{asset_id}:{number}"


@router.get("/card-photos/{asset_id}/{number}.jpg", include_in_schema=False)
async def card_photo(asset_id: str = Path(pattern=r"^[a-f0-9]{32}$"), number: int = Path(ge=1, le=10)):
    from app import web

    runtime = web._bot_runtime
    if runtime is None:
        raise HTTPException(503)
    sessions: async_sessionmaker[AsyncSession] = runtime.workflow_data["apartments"].sessions
    async with sessions() as session:
        row = await session.get(LalafoAutoReplyMeta, photo_key(asset_id, number))
    if row is None:
        raise HTTPException(404)
    return Response(base64.b64decode(row.value), media_type="image/jpeg", headers={
        "Cache-Control": "public, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    })
