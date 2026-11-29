"""An order API as an Azure Function: Cosmos DB holds the order, Blob Storage the receipt, Redis the cache.

The same code runs in Azure and in the sandbox: only the connection settings differ."""
import json
import os

import azure.functions as func
import redis
from azure.cosmos import CosmosClient, PartitionKey
from azure.storage.blob import BlobServiceClient

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)


def orders():
    client = CosmosClient(os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"],
                          enable_endpoint_discovery=os.environ.get("COSMOS_DISCOVERY", "true") == "true")
    return client.create_database_if_not_exists("shop").create_container_if_not_exists(
        "orders", partition_key=PartitionKey(path="/customer"))


@app.route(route="health", methods=["GET"])
def health(req: func.HttpRequest) -> func.HttpResponse:
    return func.HttpResponse("ok")


@app.route(route="orders", methods=["POST"])
def create_order(req: func.HttpRequest) -> func.HttpResponse:
    order = req.get_json()
    if not {"id", "customer", "total"} <= set(order):
        return func.HttpResponse("id, customer and total are required", status_code=400)
    orders().upsert_item(order)
    receipts = BlobServiceClient.from_connection_string(os.environ["AZURE_STORAGE_CONNECTION_STRING"]) \
        .get_container_client("receipts")
    if not receipts.exists():
        receipts.create_container()
    receipts.upload_blob(f"{order['id']}.json", json.dumps(order), overwrite=True)
    redis.Redis.from_url(os.environ["REDIS_URL"]).set(f"order:{order['id']}:total", order["total"], ex=300)
    return func.HttpResponse(json.dumps({"id": order["id"], "stored": True}), status_code=201,
                             mimetype="application/json")
