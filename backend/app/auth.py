"""Panel authentication: one admin password -> short-lived signed bearer token.

Stdlib only (HMAC-SHA256). Fails closed: with ADMIN_PASSWORD or SECRET_KEY empty nobody
can log in and every protected route answers 401.
"""

import base64
import hashlib
import hmac
import time

from fastapi import Depends, Header, HTTPException

from app.config import Settings, get_settings

TOKEN_TTL_SECONDS = 12 * 3600


def _sign(payload: str, secret: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def create_token(secret: str, now: float | None = None) -> str:
    expires = int((now if now is not None else time.time()) + TOKEN_TTL_SECONDS)
    payload = base64.urlsafe_b64encode(f"admin:{expires}".encode()).decode()
    return f"{payload}.{_sign(payload, secret)}"


def verify_token(token: str, secret: str, now: float | None = None) -> bool:
    if not secret or "." not in token:
        return False
    payload, signature = token.rsplit(".", 1)
    if not hmac.compare_digest(signature.encode(), _sign(payload, secret).encode()):
        return False
    try:
        _, expires = base64.urlsafe_b64decode(payload.encode()).decode().split(":")
        return int(expires) > (now if now is not None else time.time())
    except (ValueError, UnicodeDecodeError):
        return False


def check_password(given: str, settings: Settings) -> bool:
    if not settings.admin_password or not settings.secret_key:
        return False
    return hmac.compare_digest(given.encode(), settings.admin_password.encode())


async def require_auth(
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token or not verify_token(token, settings.secret_key):
        raise HTTPException(status_code=401, detail="no autorizado")
