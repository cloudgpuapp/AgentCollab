"""Integration test: call the function over HTTP, then look for what it should have left in each service."""
import json
import os
import uuid

import redis
from azure.cosmos import CosmosClient
from azure.storage.blob import BlobServiceClient


def test_an_order_lands_in_cosmos_blob_storage_and_redis(api):
    order = {"id": uuid.uuid4().hex[:12], "customer": "acme", "total": 42}
    status, body = api("POST", "/api/orders", order)
    assert status == 201, body
    assert json.loads(body) == {"id": order["id"], "stored": True}

    cosmos = CosmosClient(os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"], enable_endpoint_discovery=False)
    stored = cosmos.get_database_client("shop").get_container_client("orders").read_item(order["id"], "acme")
    assert stored["total"] == 42
    receipt = BlobServiceClient.from_connection_string(os.environ["AZURE_STORAGE_CONNECTION_STRING"]) \
        .get_blob_client("receipts", f"{order['id']}.json").download_blob().readall()
    assert json.loads(receipt) == order
    assert redis.Redis.from_url(os.environ["REDIS_URL"]).get(f"order:{order['id']}:total") == b"42"


def test_a_bad_order_is_refused_and_leaves_nothing(api):
    status, body = api("POST", "/api/orders", {"id": "x1"})
    assert status == 400 and "required" in body
    assert redis.Redis.from_url(os.environ["REDIS_URL"]).get("order:x1:total") is None
