"""Integration test: call the function over HTTP, then look for what it should have left in each service."""
import json
import os
import time
import urllib.error
import urllib.request
import uuid

import pytest
import redis
from azure.cosmos import CosmosClient
from azure.storage.blob import BlobServiceClient

URL = os.environ["FUNCTION_URL"]


def call(method: str, path: str, body: dict | None = None) -> tuple[int, str]:
    req = urllib.request.Request(URL + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


@pytest.fixture(scope="session", autouse=True)
def function_host_is_up():
    deadline = time.monotonic() + 180            # the Functions host needs a moment to load the Python worker
    while True:
        try:
            if call("GET", "/api/health") == (200, "ok"):
                return
        except OSError:
            pass
        assert time.monotonic() < deadline, "the Function app never answered /api/health"
        time.sleep(3)


def test_an_order_lands_in_cosmos_blob_storage_and_redis():
    order = {"id": uuid.uuid4().hex[:12], "customer": "acme", "total": 42}
    status, body = call("POST", "/api/orders", order)
    assert (status, json.loads(body)) == (201, {"id": order["id"], "stored": True}), body

    cosmos = CosmosClient(os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"], enable_endpoint_discovery=False)
    stored = cosmos.get_database_client("shop").get_container_client("orders").read_item(order["id"], "acme")
    assert stored["total"] == 42
    receipt = BlobServiceClient.from_connection_string(os.environ["AZURE_STORAGE_CONNECTION_STRING"]) \
        .get_blob_client("receipts", f"{order['id']}.json").download_blob().readall()
    assert json.loads(receipt) == order
    assert redis.Redis.from_url(os.environ["REDIS_URL"]).get(f"order:{order['id']}:total") == b"42"


def test_a_bad_order_is_refused_and_leaves_nothing():
    status, body = call("POST", "/api/orders", {"id": "x1"})
    assert status == 400 and "required" in body
    assert redis.Redis.from_url(os.environ["REDIS_URL"]).get("order:x1:total") is None
