"""Dropi login durability: transient token errors keep the login; a rotated token is no failure."""

from app.services import mcp_oauth


def test_transient_statuses_keep_login():
    assert {429, 500, 502, 503, 504} <= mcp_oauth.TRANSIENT_STATUSES
    assert 400 not in mcp_oauth.TRANSIENT_STATUSES and 401 not in mcp_oauth.TRANSIENT_STATUSES


def test_refresh_margin_renews_early():
    assert mcp_oauth.REFRESH_MARGIN >= 600
