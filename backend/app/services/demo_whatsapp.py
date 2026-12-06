"""Demo mode: WhatsApp without Meta. Messages are stored like real ones (Chats shows them) but
`_post` never touches the network, even when a WhatsApp token is configured (P3)."""

import uuid
from collections import deque
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import Message, MessageDirection
from app.services.conversations import apply_status
from app.services.whatsapp import StatusUpdate, WhatsAppClient

DEMO_WAMID_PREFIX = "wamid.DEMO."


class DemoWhatsApp(WhatsAppClient):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.sent: deque[dict[str, Any]] = deque(maxlen=50)

    @property
    def configured(self) -> bool:
        return True

    async def _post(self, payload: dict[str, Any]) -> str:
        self.sent.append(payload)
        return DEMO_WAMID_PREFIX + uuid.uuid4().hex


async def settle_messages(session: AsyncSession) -> int:
    """Outgoing demo messages go from 'sent' to 'delivered' (the caller commits)."""
    rows = (
        await session.execute(
            select(Message).where(
                Message.direction == MessageDirection.OUTBOUND,
                Message.external_id.like(DEMO_WAMID_PREFIX + "%"),
                Message.status == "sent",
            )
        )
    ).scalars()
    wamids = [m.external_id for m in rows if m.external_id]
    for wamid in wamids:
        await apply_status(session, StatusUpdate(wamid, "delivered"))
    return len(wamids)


async def mark_read(session: AsyncSession, phone: str) -> int:
    """The customer opened the chat: demo messages to that phone become 'read'."""
    rows = (
        await session.execute(
            select(Message).where(
                Message.direction == MessageDirection.OUTBOUND,
                Message.phone == phone,
                Message.external_id.like(DEMO_WAMID_PREFIX + "%"),
                Message.status.in_(("sent", "delivered")),
            )
        )
    ).scalars()
    wamids = [m.external_id for m in rows if m.external_id]
    for wamid in wamids:
        await apply_status(session, StatusUpdate(wamid, "read"))
    return len(wamids)
