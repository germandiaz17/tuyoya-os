from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.models import PushSubscription
from app.services.push import send_push

router = APIRouter(prefix="/api/push", tags=["push"])


class Keys(BaseModel):
    p256dh: str
    auth: str


class SubscriptionIn(BaseModel):
    endpoint: str
    keys: Keys


@router.get("/key")
async def public_key(settings: Settings = Depends(get_settings)) -> dict[str, str]:
    if not settings.vapid_public_key or not settings.vapid_private_key:
        raise HTTPException(status_code=503, detail="VAPID sin configurar")
    return {"key": settings.vapid_public_key}


@router.post("/subscribe", status_code=201)
async def subscribe(
    body: SubscriptionIn, session: AsyncSession = Depends(get_session)
) -> dict[str, str]:
    existing = (
        await session.execute(
            select(PushSubscription).where(PushSubscription.endpoint == body.endpoint)
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(
            PushSubscription(
                endpoint=body.endpoint, p256dh=body.keys.p256dh, auth=body.keys.auth
            )
        )
    else:
        existing.p256dh, existing.auth = body.keys.p256dh, body.keys.auth
    await session.commit()
    return {"status": "ok"}


@router.post("/test")
async def test_push(
    session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)
) -> dict[str, int]:
    delivered = await send_push(
        session, settings, {"title": "TuyoYa OS", "body": "Aviso de prueba ✅", "url": "/resumen"}
    )
    return {"delivered": delivered}
