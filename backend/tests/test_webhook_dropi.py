from app.api.webhooks_dropi import DEBOUNCE_SECONDS
from app.config import Settings, get_settings
from app.main import app


def use_secret(secret: str):
    app.dependency_overrides[get_settings] = lambda: Settings(dropi_webhook_secret=secret)


async def test_valid_token_queues_one_debounced_sweep(client, queue):
    use_secret("s3cret")
    resp = await client.post("/webhooks/dropi?token=s3cret", json={"anything": 1})
    assert resp.status_code == 202
    assert len(queue.jobs) == 1
    function, args, job_id = queue.jobs[0]
    assert (function, args) == ("sweep_shipments", ())
    assert job_id.startswith("dropi-webhook:")  # a time bucket, see tests/test_qa_ingest.py
    assert queue.deferred[job_id] == DEBOUNCE_SECONDS


async def test_wrong_or_missing_token_is_rejected(client, queue):
    use_secret("s3cret")
    assert (await client.post("/webhooks/dropi?token=nope", json={})).status_code == 401
    assert (await client.post("/webhooks/dropi", json={})).status_code == 401
    assert queue.jobs == []


async def test_disabled_without_secret(client, queue):
    use_secret("")
    assert (await client.post("/webhooks/dropi?token=", json={})).status_code == 401
    assert queue.jobs == []
