from app.auth import create_token, verify_token


def test_token_roundtrip_and_tamper():
    token = create_token("k", now=1000)
    assert verify_token(token, "k", now=1001)
    assert not verify_token(token, "other", now=1001)
    assert not verify_token(token + "x", "k", now=1001)
    assert not verify_token(token, "k", now=1000 + 13 * 3600)  # expired
    assert not verify_token(token, "", now=1001)


async def test_api_routes_require_login(client):
    for path in ("/api/orders", "/api/orders/1", "/api/system/shopify"):
        assert (await client.get(path)).status_code == 401
    bad = await client.get("/api/orders", headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401


async def test_login(client):
    ok = await client.post("/api/auth/login", json={"password": "pw-test"})
    assert ok.status_code == 200
    headers = {"Authorization": f"Bearer {ok.json()['token']}"}
    assert (await client.get("/api/orders", headers=headers)).status_code == 200


async def test_login_wrong_password(client, monkeypatch):
    async def no_sleep(_):  # keep the test fast
        return None

    monkeypatch.setattr("app.api.auth.asyncio.sleep", no_sleep)
    assert (await client.post("/api/auth/login", json={"password": "x"})).status_code == 401
