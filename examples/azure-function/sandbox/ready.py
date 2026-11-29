"""Does everything the tests need answer? Exit 0 when it does.

The `tests` container's healthcheck runs this, so `docker compose up --wait` (how every sandbox run starts) only
returns once the emulators and the Function app can be used. Without it the first request races the Cosmos DB
emulator, which needs some seconds after its container is up."""
import http.client
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import redis
from azure.cosmos import CosmosClient
from azure.storage.blob import BlobServiceClient


def cosmos() -> None:
    client = CosmosClient(os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"], enable_endpoint_discovery=False,
                          connection_timeout=3, retry_total=0)
    list(client.list_databases())


def storage() -> None:
    client = BlobServiceClient.from_connection_string(os.environ["AZURE_STORAGE_CONNECTION_STRING"],
                                                      connection_timeout=3, retry_total=0)
    next(iter(client.list_containers(results_per_page=1)), None)


def cache() -> None:
    redis.Redis.from_url(os.environ["REDIS_URL"], socket_connect_timeout=3, socket_timeout=3).ping()


def function() -> None:
    url = urlsplit(os.environ["FUNCTION_URL"])
    connection = http.client.HTTPConnection(url.netloc, timeout=5)
    try:
        connection.request("GET", "/api/health")
        status = connection.getresponse().status
    finally:
        connection.close()
    if status != 200:
        raise RuntimeError(f"/api/health answered {status}")


def main() -> int:
    for check in (cosmos, storage, cache, function):
        try:
            check()
        except Exception as exc:   # whatever the reason, it is not ready yet  # noqa: BLE001
            print(f"not ready: {check.__name__}: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
            return 1
    Path("/run/sandbox-ready").touch()     # the healthcheck stops asking once this exists
    return 0


if __name__ == "__main__":
    sys.exit(main())
