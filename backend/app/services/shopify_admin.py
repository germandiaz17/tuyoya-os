"""Shopify Admin API client (GraphQL).

The Dev Dashboard app "TuyoYa OS" has no permanent token: we exchange the client id/secret for
a token that lasts ~24h (client credentials grant) and refresh it shortly before it expires.
"""

import time
from typing import Any

import httpx

from app.config import Settings, get_settings


class ShopifyError(RuntimeError):
    pass


class ShopifyAdmin:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._s = settings
        self._client = client or httpx.AsyncClient(timeout=20)
        self._token: str | None = None
        self._expires_at = 0.0

    @property
    def configured(self) -> bool:
        s = self._s
        return bool(s.shopify_shop_domain and s.shopify_client_id and s.shopify_client_secret)

    async def _get_token(self) -> str:
        if self._token and time.monotonic() < self._expires_at - 300:
            return self._token
        if not self.configured:
            raise ShopifyError("Shopify credentials are not configured")
        response = await self._client.post(
            f"https://{self._s.shopify_shop_domain}/admin/oauth/access_token",
            json={
                "client_id": self._s.shopify_client_id,
                "client_secret": self._s.shopify_client_secret,
                "grant_type": "client_credentials",
            },
        )
        if response.status_code != 200:
            raise ShopifyError(f"token request failed: HTTP {response.status_code}")
        data = response.json()
        self._token = data["access_token"]
        self._expires_at = time.monotonic() + float(data.get("expires_in", 86399))
        return self._token

    async def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        token = await self._get_token()
        response = await self._client.post(
            f"https://{self._s.shopify_shop_domain}/admin/api/{self._s.shopify_api_version}"
            "/graphql.json",
            json={"query": query, "variables": variables or {}},
            headers={"X-Shopify-Access-Token": token},
        )
        if response.status_code != 200:
            raise ShopifyError(f"GraphQL request failed: HTTP {response.status_code}")
        body = response.json()
        if body.get("errors"):
            raise ShopifyError(f"GraphQL errors: {body['errors']}")
        return body["data"]

    async def shop_name(self) -> str:
        data = await self.graphql("{ shop { name myshopifyDomain } }")
        return data["shop"]["name"]

    async def add_tags(self, order_id: int, tags: list[str]) -> None:
        data = await self.graphql(
            "mutation($id: ID!, $tags: [String!]!) {"
            " tagsAdd(id: $id, tags: $tags) { userErrors { message } } }",
            {"id": f"gid://shopify/Order/{order_id}", "tags": tags},
        )
        errors = data["tagsAdd"]["userErrors"]
        if errors:
            raise ShopifyError(f"tagsAdd failed: {errors}")


_admin: ShopifyAdmin | None = None


def get_shopify_admin() -> ShopifyAdmin:
    global _admin
    if _admin is None:
        _admin = ShopifyAdmin(get_settings())
    return _admin
