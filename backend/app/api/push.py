"""Web Push API: VAPID public key, browser subscription and a test notification.

Why: the owner gets a phone notification when an order needs a decision.
Invariants:
- A subscription is unique per endpoint; subscribing again updates its keys.
On failure: 503 for the key while the VAPID keys are not configured.
Tests: tests/test_push.py
"""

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
    """Web Push subscription keys."""
    p256dh: str
    auth: str


class SubscriptionIn(BaseModel):
    """Browser Web Push subscription (endpoint and keys)."""
    endpoint: str
    keys: Keys


@router.get(
    "/key",
    summary="Get the VAPID public key",
    responses={
        401: {"description": "Missing, invalid or expired panel token"},
        503: {"description": "VAPID keys not configured"},
    },
)
async def public_key(settings: Settings = Depends(get_settings)) -> dict[str, str]:
    """Public key the browser needs to subscribe to Web Push."""
    if not settings.vapid_public_key or not settings.vapid_private_key:
        raise HTTPException(status_code=503, detail="VAPID sin configurar")
    return {"key": settings.vapid_public_key}


@router.post(
    "/subscribe",
    status_code=201,
    summary="Register a push subscription",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def subscribe(
    body: SubscriptionIn, session: AsyncSession = Depends(get_session)
) -> dict[str, str]:
    """Store the browser's Web Push endpoint and keys, or update them if already known."""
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


@router.post(
    "/test",
    summary="Send a test push",
    responses={401: {"description": "Missing, invalid or expired panel token"}},
)
async def test_push(
    session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)
) -> dict[str, int]:
    """Send a test notification to every stored subscription and return how many were delivered."""
    delivered = await send_push(
        session, settings, {"title": "TuyoYa OS", "body": "Aviso de prueba ✅", "url": "/resumen"}
    )
    return {"delivered": delivered}
