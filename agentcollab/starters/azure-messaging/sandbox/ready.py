"""Do both emulators answer? Exit 0 when they do.

The `tests` container's healthcheck runs this, so `docker compose up --wait` (how every sandbox run starts) only
returns once Service Bus and Event Hubs can be used. They need a while: the Service Bus emulator first sets up its
database. Standard library only: this runs before the test command has installed anything."""
import http.client
import socket
import sys
from pathlib import Path


def servicebus() -> None:
    connection = http.client.HTTPConnection("servicebus", 5300, timeout=5)
    try:
        connection.request("GET", "/health")
        status = connection.getresponse().status
    finally:
        connection.close()
    if status != 200:
        raise RuntimeError(f"/health answered {status}")


def eventhubs() -> None:
    socket.create_connection(("eventhubs", 5672), timeout=5).close()


def main() -> int:
    for check in (servicebus, eventhubs):
        try:
            check()
        except Exception as exc:   # whatever the reason, it is not ready yet  # noqa: BLE001
            print(f"not ready: {check.__name__}: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
            return 1
    Path("/run/sandbox-ready").touch()     # the healthcheck stops asking once this exists
    return 0


if __name__ == "__main__":
    sys.exit(main())
