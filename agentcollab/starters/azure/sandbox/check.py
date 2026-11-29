"""Does this sandbox's Azure side work? One round trip per service, through the official SDKs."""
import os
import sys
import time
import uuid


def check(name: str, round_trip, wait: float = 60) -> bool:
    """Run one round trip. A service may still be starting, so a failure is retried for a while before it counts."""
    deadline = time.monotonic() + wait
    while True:
        try:
            round_trip()
            print(f"PASS  {name}", flush=True)
            return True
        except Exception as exc:
            if time.monotonic() > deadline:
                print(f"FAIL  {name}: {type(exc).__name__}: {str(exc)[:300]}", flush=True)
                return False
            time.sleep(3)


def same(got, want) -> None:
    if got != want:
        raise ValueError(f"got {got!r}, wanted {want!r}")


STORAGE = os.environ["AZURE_STORAGE_CONNECTION_STRING"]


def blob() -> None:
    from azure.storage.blob import BlobServiceClient
    container = BlobServiceClient.from_connection_string(STORAGE).get_container_client("c" + uuid.uuid4().hex[:12])
    container.create_container()
    container.upload_blob("hello.txt", b"hello")
    same(container.download_blob("hello.txt").readall(), b"hello")


def queue() -> None:
    from azure.storage.queue import QueueClient
    q = QueueClient.from_connection_string(STORAGE, "q" + uuid.uuid4().hex[:12])
    q.create_queue()
    q.send_message("hello")
    same([m.content for m in q.receive_messages()], ["hello"])


def table() -> None:
    from azure.data.tables import TableServiceClient
    t = TableServiceClient.from_connection_string(STORAGE).create_table_if_not_exists("t" + uuid.uuid4().hex[:12])
    t.upsert_entity({"PartitionKey": "p", "RowKey": "r", "total": 42})
    same(t.get_entity("p", "r")["total"], 42)


def cosmos() -> None:
    from azure.cosmos import CosmosClient, PartitionKey
    # the emulator is one local endpoint: do not let the SDK look for "regions" it would report as localhost
    client = CosmosClient(os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"], enable_endpoint_discovery=False)
    orders = client.create_database_if_not_exists("sandbox").create_container_if_not_exists(
        "c" + uuid.uuid4().hex[:12], partition_key=PartitionKey(path="/customer"))
    orders.upsert_item({"id": "1", "customer": "acme", "total": 42})
    same(orders.read_item("1", partition_key="acme")["total"], 42)
    found = orders.query_items("SELECT c.id FROM c WHERE c.total > 40", partition_key="acme")
    same([i["id"] for i in found], ["1"])


def cache() -> None:
    import redis
    r = redis.Redis.from_url(os.environ["REDIS_URL"])
    key = "k-" + uuid.uuid4().hex[:8]
    r.set(key, "v", ex=60)
    same(r.get(key), b"v")


if __name__ == "__main__":
    results = [check("Blob Storage: upload, download", blob), check("Queue Storage: send, receive", queue),
               check("Table Storage: upsert, read", table), check("Cosmos DB: upsert, read, query", cosmos),
               check("Azure Cache for Redis: set, get", cache)]
    sys.exit(0 if all(results) else 1)
