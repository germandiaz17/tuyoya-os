"""Meta Marketing API client: request, pagination, action parsing, errors, token safety, sync."""

import json
import logging
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.models import AdSpendDaily, Setting
from app.services import meta_ads
from app.services.meta_ads import MetaAdsError, MetaAdsNotConfigured

TOKEN = "EAAB-very-secret-token-123"
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)  # 10 Dec, Bogotá
SETTINGS = Settings(meta_ads_token=TOKEN, demo_mode=False)


def raw(day="2026-12-08", cid="111", **kw) -> dict:
    return {"date_start": day, "date_stop": day, "campaign_id": cid,
            "campaign_name": "CAMPAÑA - CREMA CANDELA", "spend": "20000", "impressions": "10000",
            "reach": "8000", "clicks": "300", "inline_link_clicks": "180", **kw}


def transport(handler):
    return httpx.MockTransport(handler)


def page(rows, nxt=None):
    body = {"data": rows}
    if nxt:
        body["paging"] = {"cursors": {}, "next": nxt}
    return httpx.Response(200, json=body)


# --- parsing ----------------------------------------------------------------------------------


def test_spend_is_a_decimal_string_rounded_half_up_to_whole_pesos():
    assert meta_ads.to_int("15230.50") == 15231
    assert meta_ads.to_int("15230.49") == 15230
    assert meta_ads.to_int("0") == 0 and meta_ads.to_int(None) == 0 and meta_ads.to_int("x") == 0


def test_pixel_actions_win_over_plain_ones():
    row = meta_ads.parse_row(raw(
        actions=[
            {"action_type": "purchase", "value": "9"},
            {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "4"},
            {"action_type": "initiate_checkout", "value": "30"},
            {"action_type": "offsite_conversion.fb_pixel_initiate_checkout", "value": "20"},
            {"action_type": "landing_page_view", "value": "150"},
            {"action_type": "link_click", "value": "180"},
        ],
        action_values=[
            {"action_type": "purchase", "value": "999"},
            {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "240000.00"},
        ],
    ))
    assert (row.meta_purchases, row.meta_purchase_value) == (4, 240000)
    assert (row.checkouts, row.landing_views) == (20, 150)
    assert (row.spend, row.impressions, row.reach, row.clicks, row.link_clicks) == (
        20000, 10000, 8000, 300, 180)
    assert (row.day, row.campaign_id) == (date(2026, 12, 8), "111")


def test_plain_actions_are_the_fallback_and_missing_data_is_zero():
    row = meta_ads.parse_row(raw(
        actions=[{"action_type": "purchase", "value": "3"},
                 {"action_type": "initiate_checkout", "value": "7"}],
        action_values=[{"action_type": "purchase", "value": "150000"}]))
    assert (row.meta_purchases, row.meta_purchase_value, row.checkouts) == (3, 150000, 7)
    bare = meta_ads.parse_row({"date_start": "2026-12-08", "campaign_id": "9"})
    assert (bare.spend, bare.link_clicks, bare.meta_purchases, bare.landing_views) == (0, 0, 0, 0)
    assert meta_ads.pick_action("nope", meta_ads.PURCHASE) == 0


# --- the request ------------------------------------------------------------------------------


async def test_request_parameters_and_pagination():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            nxt = (f"https://graph.facebook.com/v21.0/act_38975436942070495/insights"
                   f"?access_token={TOKEN}&after=abc")
            return page([raw(cid="1"), raw(cid="2")], nxt)
        return page([raw(cid="3")])

    rows = await meta_ads.fetch_insights(
        date(2026, 12, 1), date(2026, 12, 8), SETTINGS, transport=transport(handler))
    assert [r.campaign_id for r in rows] == ["1", "2", "3"]
    first = seen[0]
    assert first.url.host == "graph.facebook.com"
    assert first.url.path == "/v21.0/act_38975436942070495/insights"
    q = parse_qs(urlsplit(str(first.url)).query)
    assert q["access_token"] == [TOKEN] and q["level"] == ["campaign"]
    assert q["time_increment"] == ["1"] and q["limit"] == ["500"]
    assert json.loads(q["time_range"][0]) == {"since": "2026-12-01", "until": "2026-12-08"}
    assert q["fields"][0].split(",") == [
        "campaign_id", "campaign_name", "spend", "impressions", "reach", "clicks",
        "inline_link_clicks", "actions", "action_values"]
    assert parse_qs(urlsplit(str(seen[1].url)).query)["after"] == ["abc"]


async def test_not_configured_raises_before_any_request():
    def handler(request):
        raise AssertionError("no request expected")

    for settings in (Settings(meta_ads_token="", demo_mode=False),
                     Settings(meta_ads_token=TOKEN, meta_ad_account_id="", demo_mode=False)):
        with pytest.raises(MetaAdsNotConfigured):
            await meta_ads.fetch_insights(date(2026, 12, 1), date(2026, 12, 2), settings,
                                          transport=transport(handler))
    assert issubclass(MetaAdsNotConfigured, MetaAdsError)


# --- errors never carry the token -------------------------------------------------------------


async def run_error(response: httpx.Response | Exception) -> MetaAdsError:
    def handler(request):
        if isinstance(response, Exception):
            raise response
        return response

    with pytest.raises(MetaAdsError) as caught:
        await meta_ads.fetch_insights(date(2026, 12, 1), date(2026, 12, 2), SETTINGS,
                                      transport=transport(handler))
    return caught.value


async def test_error_text_is_spanish_and_never_has_the_token():
    leaky = httpx.Response(400, json={"error": {
        "message": f"Invalid parameter access_token={TOKEN} and also {TOKEN}", "code": 100}})
    err = await run_error(leaky)
    assert TOKEN not in str(err) and "error 400" in str(err)
    expired = await run_error(httpx.Response(400, json={"error": {"message": "x", "code": 190}}))
    assert "token de Meta" in str(expired) and TOKEN not in str(expired)
    assert "token de Meta" in str(await run_error(httpx.Response(401, text="no")))
    limited = await run_error(httpx.Response(400, json={"error": {"message": "x", "code": 17}}))
    assert "limitando" in str(limited)
    html = await run_error(httpx.Response(502, text="<html>bad gateway</html>"))
    assert "502" in str(html)


async def test_network_failure_and_bad_payload_and_foreign_next_page():
    net = await run_error(httpx.ConnectError(f"cannot reach ?access_token={TOKEN}"))
    assert "No pude conectar con Meta" in str(net) and TOKEN not in str(net)
    junk = await run_error(httpx.Response(200, text="not json"))
    assert "datos que no entiendo" in str(junk)
    missing = await run_error(httpx.Response(200, json={"data": [{"campaign_id": "1"}]}))
    assert "datos que no entiendo" in str(missing)
    foreign = await run_error(page([raw()], "https://evil.example.com/steal?access_token=x"))
    assert "no es de Meta" in str(foreign)


async def test_endless_pagination_is_cut():
    def handler(request):
        return page([raw()], "https://graph.facebook.com/v21.0/act_1/insights?after=x")

    with pytest.raises(MetaAdsError, match="demasiadas páginas"):
        await meta_ads.fetch_insights(date(2026, 12, 1), date(2026, 12, 2), SETTINGS,
                                      transport=transport(handler))


async def test_token_is_masked_in_the_http_logs(caplog):
    def handler(request):
        return page([raw()])

    with caplog.at_level(logging.INFO):
        await meta_ads.fetch_insights(date(2026, 12, 1), date(2026, 12, 2), SETTINGS,
                                      transport=transport(handler))
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "graph.facebook.com" in logged and TOKEN not in logged and "[oculto]" in logged


# --- sync -------------------------------------------------------------------------------------


class Recorder:
    def __init__(self, rows):
        self.rows, self.ranges = rows, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        q = parse_qs(urlsplit(str(request.url)).query)
        self.ranges.append(json.loads(q["time_range"][0]))
        return page(self.rows)


async def test_first_sync_backfills_90_days_then_three_and_upserts(session_factory):
    rec = Recorder([raw("2026-12-08", "1", spend="1000.4"), raw("2026-12-09", "1")])
    async with session_factory() as s:
        assert await meta_ads.sync(s, SETTINGS, NOW, transport=transport(rec)) == 2
    assert rec.ranges[0] == {"since": "2026-09-12", "until": "2026-12-10"}  # 90 days, today incl.
    again = Recorder([raw("2026-12-08", "1", spend="1500"), raw("2026-12-10", "2")])
    async with session_factory() as s:
        await meta_ads.sync(s, SETTINGS, NOW, transport=transport(again))
        assert again.ranges[0] == {"since": "2026-12-08", "until": "2026-12-10"}  # 3 days
        rows = (await s.execute(select(AdSpendDaily).order_by(AdSpendDaily.day,
                                                              AdSpendDaily.campaign_id))
                ).scalars().all()
        assert [(r.day.isoformat(), r.campaign_id, r.spend) for r in rows] == [
            ("2026-12-08", "1", 1500),  # updated, not duplicated
            ("2026-12-09", "1", 20000), ("2026-12-10", "2", 20000)]
        stamp = (await s.get(Setting, "meta_synced_at")).value["at"]
        assert stamp == NOW.isoformat()


async def test_sync_days_setting_and_bogota_today(session_factory):
    late = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)  # still 9 Dec 22:00 in Bogotá
    async with session_factory() as s:
        s.add(AdSpendDaily(day=date(2026, 12, 1), campaign_id="x"))
        await s.commit()
        rec = Recorder([])
        await meta_ads.sync(s, Settings(meta_ads_token=TOKEN, meta_sync_days=5, demo_mode=False),
                            late, transport=transport(rec))
    assert rec.ranges[0] == {"since": "2026-12-05", "until": "2026-12-09"}


async def test_a_failed_fetch_writes_nothing(session_factory):
    def handler(request):
        return httpx.Response(500, text="boom")

    async with session_factory() as s:
        with pytest.raises(MetaAdsError):
            await meta_ads.sync(s, SETTINGS, NOW, transport=transport(handler))
        await s.rollback()
        assert (await s.execute(select(func.count(AdSpendDaily.id)))).scalar() == 0
        assert await s.get(Setting, "meta_synced_at") is None


async def test_sync_without_token_raises_not_configured(session_factory):
    async with session_factory() as s:
        with pytest.raises(MetaAdsNotConfigured):
            await meta_ads.sync(s, Settings(meta_ads_token="", demo_mode=False), NOW)


def test_settings_defaults():
    s = Settings(demo_mode=False)
    assert s.meta_ad_account_id == "act_38975436942070495" and s.meta_api_version == "v21.0"
    assert s.meta_sync_days == 3 and s.metrics_default_freight == 12000
    assert s.dropi_commission_pct == 0 and not s.meta_configured
    assert (NOW - timedelta(days=0)).tzinfo is not None
