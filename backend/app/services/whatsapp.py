"""WhatsApp Cloud API: sending, webhook signature check and payload parsing."""

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import Settings, get_settings


class WhatsAppError(RuntimeError):
    pass


def template_param(value: str) -> str:
    """Meta rejects template parameters with new lines, tabs or more than 4 spaces in a row
    (error 132018): a customer's multi-line address would block the whole message."""
    return re.sub(r"\s+", " ", str(value)).strip() or "-"


def verify_signature(raw_body: bytes, header: str | None, app_secret: str) -> bool:
    """Meta signs webhook bodies with HMAC-SHA256 of the app secret: 'sha256=<hex>'."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), header.removeprefix("sha256=").encode())


def to_e164(wa_id: str) -> str:
    """'573001112233' -> '+573001112233'; empty when Meta sends no phone (username accounts)."""
    digits = "".join(c for c in wa_id if c.isdigit())
    return "+" + digits if digits else ""


class WhatsAppClient:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._s = settings
        self._client = client or httpx.AsyncClient(timeout=20)

    @property
    def configured(self) -> bool:
        return bool(self._s.whatsapp_token and self._s.whatsapp_phone_number_id)

    async def _post(self, payload: dict[str, Any]) -> str:
        response = await self._client.post(
            f"https://graph.facebook.com/{self._s.whatsapp_api_version}/"
            f"{self._s.whatsapp_phone_number_id}/messages",
            json={"messaging_product": "whatsapp", **payload},
            headers={"Authorization": f"Bearer {self._s.whatsapp_token}"},
        )
        if response.status_code >= 400:
            detail = response.json().get("error", {}).get("message", "") if response.content else ""
            raise WhatsAppError(f"send failed: HTTP {response.status_code} {detail}".strip())
        return response.json()["messages"][0]["id"]

    async def send_template(
        self, to: str, name: str, language: str, body_params: list[str]
    ) -> str:
        """Send an approved template. Returns the message id (wamid)."""
        components = []
        if body_params:
            components.append(
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": template_param(p)} for p in body_params
                    ],
                }
            )
        return await self._post(
            {
                "to": to.lstrip("+"),
                "type": "template",
                "template": {
                    "name": name,
                    "language": {"code": language},
                    "components": components,
                },
            }
        )

    async def send_text(self, to: str, body: str) -> str:
        """Free text; only delivered inside the 24h customer-service window."""
        return await self._post(
            {"to": to.lstrip("+"), "type": "text", "text": {"body": body, "preview_url": False}}
        )


@dataclass(slots=True)
class InboundMessage:
    wamid: str
    phone: str
    text: str  # text body, or the button label for button replies
    kind: str  # text | button | other
    context_id: str | None = None  # wamid of our message the customer replied to (buttons)


@dataclass(slots=True)
class StatusUpdate:
    wamid: str
    status: str  # sent | delivered | read | failed
    error: str | None = None


def parse_webhook(payload: dict[str, Any]) -> tuple[list[InboundMessage], list[StatusUpdate]]:
    messages: list[InboundMessage] = []
    statuses: list[StatusUpdate] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for m in value.get("messages", []):
                kind = m.get("type", "other")
                if kind == "text":
                    text = m.get("text", {}).get("body", "")
                elif kind == "button":
                    text = m.get("button", {}).get("text", "")
                elif kind == "interactive":
                    text = m.get("interactive", {}).get("button_reply", {}).get("title", "")
                    kind = "button"
                else:
                    text, kind = "", "other"
                context_id = (m.get("context") or {}).get("id")
                messages.append(
                    InboundMessage(m["id"], to_e164(m.get("from", "")), text, kind, context_id)
                )
            for st in value.get("statuses", []):
                errors = st.get("errors") or []
                error = errors[0].get("title") if errors else None
                statuses.append(StatusUpdate(st["id"], st.get("status", ""), error))
    return messages, statuses


_client: WhatsAppClient | None = None


def get_whatsapp() -> WhatsAppClient:
    """The Meta client; in demo mode the simulator (nothing ever reaches Meta)."""
    global _client
    if _client is None:
        settings = get_settings()
        if settings.demo_mode:
            from app.services.demo_whatsapp import DemoWhatsApp

            _client = DemoWhatsApp(settings)
        else:
            _client = WhatsAppClient(settings)
    return _client


def reset_client() -> None:
    """Forget the cached client (tests, and switching demo mode on or off)."""
    global _client
    _client = None
