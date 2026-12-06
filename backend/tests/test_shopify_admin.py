import httpx

from app.config import Settings
from app.services.shopify_admin import ShopifyAdmin, ShopifyError


def make_admin(handler) -> tuple[ShopifyAdmin, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    settings = Settings(
        shopify_shop_domain="shop.myshopify.com",
        shopify_client_id="id",
        shopify_client_secret="sec",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    return ShopifyAdmin(settings, client), seen


def ok_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/oauth/access_token"):
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 86399})
    return httpx.Response(200, json={"data": {"shop": {"name": "TuyoYa"}}})


async def test_token_is_requested_once_and_used():
    admin, seen = make_admin(ok_handler)
    assert await admin.shop_name() == "TuyoYa"
    assert await admin.shop_name() == "TuyoYa"
    token_calls = [r for r in seen if r.url.path.endswith("/oauth/access_token")]
    assert len(token_calls) == 1
    graphql = [r for r in seen if r.url.path.endswith("/graphql.json")]
    assert graphql[0].headers["X-Shopify-Access-Token"] == "tok"
    assert "/admin/api/2026-10/" in str(graphql[0].url)


async def test_add_tags_raises_on_user_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/access_token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 86399})
        return httpx.Response(
            200, json={"data": {"tagsAdd": {"userErrors": [{"message": "nope"}]}}}
        )

    admin, _ = make_admin(handler)
    try:
        await admin.add_tags(1, ["x"])
    except ShopifyError as exc:
        assert "nope" in str(exc)
    else:
        raise AssertionError("expected ShopifyError")


async def test_bad_credentials_surface_as_error():
    admin, _ = make_admin(lambda r: httpx.Response(401, json={"error": "invalid_client"}))
    try:
        await admin.shop_name()
    except ShopifyError as exc:
        assert "401" in str(exc)
    else:
        raise AssertionError("expected ShopifyError")


async def test_unconfigured_check_endpoint(client, auth):
    response = await client.get("/api/system/shopify", headers=auth)
    assert response.json()["connected"] is False
