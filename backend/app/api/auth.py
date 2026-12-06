import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import check_password, create_token
from app.config import Settings, get_settings

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginIn(BaseModel):
    password: str


@router.post("/login")
async def login(body: LoginIn, settings: Settings = Depends(get_settings)) -> dict[str, str]:
    if not settings.admin_password or not settings.secret_key:
        raise HTTPException(status_code=503, detail="ADMIN_PASSWORD/SECRET_KEY sin configurar")
    if not check_password(body.password, settings):
        await asyncio.sleep(1)  # slows down password guessing
        raise HTTPException(status_code=401, detail="contraseña incorrecta")
    return {"token": create_token(settings.secret_key)}
