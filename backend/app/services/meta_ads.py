"""Meta Marketing API client and sync: ad spend and delivery per campaign and day.

Why: the real profit of a product needs what was spent advertising it. Meta is the only source
of that number, so the hourly job copies the insights into `ad_spend_daily`.
How: `fetch_insights` reads `/{act}/insights` (level=campaign, one row per campaign per day) and
follows `paging.next`; `sync` upserts the last days (90 when the table is empty) and stores
`meta_synced_at`.
Invariants:
- Spend arrives as a decimal string in the account currency (COP) and is stored as an int.
- Purchases, checkouts and landing views come from the `actions` list: the pixel action first
  ("offsite_conversion.fb_pixel_purchase"), the plain one ("purchase") only when it is missing.
- The token is sent only to graph.facebook.com and never appears in logs or error text: error
  text goes through `safe_error` and the token itself is masked; httpx request logs are redacted.
- Not configured raises `MetaAdsNotConfigured`; any other failure raises `MetaAdsError` with a
  Spanish message. Nothing is written when the fetch fails.
Tests: tests/test_meta_ads.py
"""

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import AdSpendDaily, Setting
from app.services.dropi_errors import safe_error

log = logging.getLogger(__name__)

GRAPH_HOST = "graph.facebook.com"
SYNCED_KEY = "meta_synced_at"
BACKFILL_DAYS = 90
MAX_PAGES = 50
BOGOTA = timezone(timedelta(hours=-5))  # no daylight saving: a fixed offset needs no tzdata
FIELDS = (
    "campaign_id,campaign_name,spend,impressions,reach,clicks,inline_link_clicks,"
    "actions,action_values"
)
PURCHASE = ("offsite_conversion.fb_pixel_purchase", "purchase")
CHECKOUT = ("offsite_conversion.fb_pixel_initiate_checkout", "initiate_checkout")
LANDING = ("landing_page_view",)


class MetaAdsError(RuntimeError):
    """Meta failed or answered with an error. The message is Spanish and has no token."""


class MetaAdsNotConfigured(MetaAdsError):
    """No token (or no ad account): Meta is off."""


@dataclass(frozen=True, slots=True)
class InsightRow:
    day: date
    campaign_id: str
    campaign_name: str
    spend: int  # COP
    impressions: int
    reach: int
    clicks: int
    link_clicks: int
    landing_views: int
    checkouts: int
    meta_purchases: int
    meta_purchase_value: int  # COP


# --- keep the token out of the logs -------------------------------------------------------

_TOKEN_PARAM = re.compile(r"(access_token=)[^&\s\"']+", re.IGNORECASE)


class _RedactToken(logging.Filter):
    """httpx logs every request URL; the token travels in the query, so mask it there."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _TOKEN_PARAM.sub(r"\1[oculto]", record.msg)
        if record.args:
            args = record.args if isinstance(record.args, tuple) else (record.args,)
            record.args = tuple(
                _TOKEN_PARAM.sub(r"\1[oculto]", str(a)) if "access_token" in str(a) else a
                for a in args
            )
        return True


for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).addFilter(_RedactToken())


def _clean(text: object, token: str) -> str:
    """Error text fit to store and show: no token (as a param or bare), no personal data."""
    out = str(text if text is not None else "")
    if token:
        out = out.replace(token, "[oculto]")
    return safe_error(_TOKEN_PARAM.sub(r"\1[oculto]", out), 160)


# --- parsing ------------------------------------------------------------------------------


def to_int(value: object) -> int:
    """Meta sends numbers as strings ("1234", "15230.50"); money rounds half up to a whole peso."""
    try:
        return int(Decimal(str(value)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return 0


def pick_action(actions: object, types: tuple[str, ...]) -> int:
    """Value of the first action type of `types` that is present (preference order)."""
    if not isinstance(actions, list):
        return 0
    found = {
        str(a.get("action_type")): a.get("value")
        for a in actions
        if isinstance(a, dict) and a.get("action_type") is not None
    }
    for kind in types:
        if kind in found:
            return to_int(found[kind])
    return 0


def parse_row(raw: dict[str, Any]) -> InsightRow:
    """One Insights row (campaign level, one day) -> InsightRow. Missing numbers are 0."""
    return InsightRow(
        day=date.fromisoformat(str(raw["date_start"])[:10]),
        campaign_id=str(raw.get("campaign_id") or ""),
        campaign_name=str(raw.get("campaign_name") or ""),
        spend=to_int(raw.get("spend")),
        impressions=to_int(raw.get("impressions")),
        reach=to_int(raw.get("reach")),
        clicks=to_int(raw.get("clicks")),
        link_clicks=to_int(raw.get("inline_link_clicks")),
        landing_views=pick_action(raw.get("actions"), LANDING),
        checkouts=pick_action(raw.get("actions"), CHECKOUT),
        meta_purchases=pick_action(raw.get("actions"), PURCHASE),
        meta_purchase_value=pick_action(raw.get("action_values"), PURCHASE),
    )


# --- the client ---------------------------------------------------------------------------


def _error_message(response: httpx.Response, token: str) -> str:
    detail = ""
    code = None
    try:
        error = (response.json() or {}).get("error") or {}
        detail, code = str(error.get("message") or ""), error.get("code")
    except ValueError:
        pass
    if response.status_code in (401, 403) or code == 190:
        return "El token de Meta no es válido o venció: genera uno nuevo y ponlo en META_ADS_TOKEN"
    if code in (4, 17, 32, 613) or response.status_code == 429:
        return "Meta está limitando las consultas: se reintenta en la próxima hora"
    suffix = f": {_clean(detail, token)}" if detail else ""
    return f"Meta respondió con error {response.status_code}{suffix}"


async def fetch_insights(
    since: date,
    until: date,
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[InsightRow]:
    """Campaign-level insights, one row per campaign and day, from `since` to `until` inclusive.

    Raises: MetaAdsNotConfigured without token; MetaAdsError (Spanish) on any failure.
    """
    token = settings.meta_ads_token.strip()
    account = settings.meta_ad_account_id.strip()
    if not token or not account:
        raise MetaAdsNotConfigured("Meta no está configurado: falta META_ADS_TOKEN")
    url: str | None = f"https://{GRAPH_HOST}/{settings.meta_api_version}/{account}/insights"
    params: dict[str, Any] | None = {
        "access_token": token,
        "level": "campaign",
        "time_increment": 1,
        "time_range": json.dumps({"since": since.isoformat(), "until": until.isoformat()}),
        "fields": FIELDS,
        "limit": 500,
    }
    rows: list[InsightRow] = []
    async with httpx.AsyncClient(timeout=30, transport=transport) as client:
        for _ in range(MAX_PAGES):
            try:
                response = await client.get(url, params=params)
            except httpx.HTTPError as exc:
                # Only the class name: the text of an httpx error may carry the URL (and token).
                raise MetaAdsError(
                    f"No pude conectar con Meta ({type(exc).__name__}): se reintenta en la "
                    "próxima hora"
                ) from None
            if response.status_code >= 400:
                raise MetaAdsError(_error_message(response, token))
            try:
                body = response.json()
                rows.extend(parse_row(r) for r in body.get("data") or [])
            except (ValueError, KeyError, AttributeError, TypeError):
                raise MetaAdsError("Meta respondió con datos que no entiendo") from None
            url = ((body.get("paging") or {}).get("next")) or None
            params = None  # the next URL already carries every parameter
            if url is None:
                break
            if urlsplit(url).hostname != GRAPH_HOST:
                raise MetaAdsError("Meta devolvió una página siguiente que no es de Meta")
        else:
            raise MetaAdsError("Meta devolvió demasiadas páginas de resultados")
    return rows


# --- sync ---------------------------------------------------------------------------------


def today_bogota(now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(BOGOTA).date()


async def sync(
    session: AsyncSession,
    settings: Settings,
    now: datetime | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Upsert the last META_SYNC_DAYS days (90 when the table is empty). Returns rows written.

    Nothing is written when Meta fails. On success `meta_synced_at` is stored.
    """
    now = now or datetime.now(UTC)
    today = today_bogota(now)
    empty = not (await session.execute(select(func.count(AdSpendDaily.id)))).scalar()
    days = BACKFILL_DAYS if empty else max(settings.meta_sync_days, 1)
    since = today - timedelta(days=days - 1)
    fetched = await fetch_insights(since, today, settings, transport=transport)

    existing = {
        (r.day, r.campaign_id): r
        for r in (
            await session.execute(select(AdSpendDaily).where(AdSpendDaily.day >= since))
        ).scalars()
    }
    for item in fetched:
        fields = {
            "campaign_name": item.campaign_name[:200], "spend": item.spend,
            "impressions": item.impressions, "reach": item.reach, "clicks": item.clicks,
            "link_clicks": item.link_clicks, "landing_views": item.landing_views,
            "checkouts": item.checkouts, "meta_purchases": item.meta_purchases,
            "meta_purchase_value": item.meta_purchase_value, "synced_at": now,
        }
        row = existing.get((item.day, item.campaign_id))
        if row is None:
            row = AdSpendDaily(day=item.day, campaign_id=item.campaign_id[:40], **fields)
            session.add(row)
            existing[(item.day, item.campaign_id)] = row
        else:
            for name, value in fields.items():
                setattr(row, name, value)
    stamp = {"at": now.isoformat()}
    marker = await session.get(Setting, SYNCED_KEY)
    if marker is None:
        session.add(Setting(key=SYNCED_KEY, value=stamp))
    else:
        marker.value = stamp
    await session.commit()
    return len(fetched)
