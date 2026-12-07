"""Panel login: POST /api/auth/login trades the admin password for a bearer token.

Why: the panel has a single owner, so one password and an HMAC-signed token are enough.
Invariants:
- Fails closed: 503 while ADMIN_PASSWORD or SECRET_KEY is empty.
- A wrong password waits 1 s before the 401 answer.
On failure: 401 (wrong password) or 503 (not configured); nothing is stored.
Tests: tests/test_auth.py
"""

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import check_password, create_token
from app.config import Settings, get_settings

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginIn(BaseModel):
    """Panel login body: the admin password."""
    password: str


@router.post(
    "/login",
    summary="Log in to the panel",
    responses={
        401: {"description": "Wrong password"},
        503: {"description": "ADMIN_PASSWORD or SECRET_KEY not configured"},
    },
)
async def login(body: LoginIn, settings: Settings = Depends(get_settings)) -> dict[str, str]:
    """Exchange the admin password for a signed bearer token valid for 12 hours.

    Public. A wrong password waits 1 s before the 401; while ADMIN_PASSWORD or SECRET_KEY is
    empty nobody can log in.
    """
    if not settings.admin_password or not settings.secret_key:
        raise HTTPException(status_code=503, detail="ADMIN_PASSWORD/SECRET_KEY sin configurar")
    if not check_password(body.password, settings):
        await asyncio.sleep(1)  # slows down password guessing
        raise HTTPException(status_code=401, detail="contraseña incorrecta")
    return {"token": create_token(settings.secret_key)}
