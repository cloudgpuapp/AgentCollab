"""Shared by the sandbox tests: the Function app's HTTP API, once its host is up."""
import http.client
import json
import os
import time
from urllib.parse import urlsplit

import pytest


class Api:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def __call__(self, method: str, path: str, body: dict | None = None) -> tuple[int, str]:
        """Call the Function app. `path` is /api/... or a whole http(s) URL (a pipeline builds whole URLs)."""
        url = urlsplit(path if "://" in path else self.base + path)
        connect = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        connection = connect(url.netloc, timeout=60)
        try:
            connection.request(method, url.path + (f"?{url.query}" if url.query else ""),
                               body=json.dumps(body) if body is not None else None,
                               headers={"content-type": "application/json"})
            response = connection.getresponse()
            return response.status, response.read().decode()
        finally:
            connection.close()


@pytest.fixture(scope="session")
def api() -> Api:
    call = Api(os.environ["FUNCTION_URL"])
    deadline = time.monotonic() + 180            # the Functions host needs a moment to load the Python worker
    while True:
        try:
            if call("GET", "/api/health") == (200, "ok"):
                return call
        except OSError:
            pass
        assert time.monotonic() < deadline, "the Function app never answered /api/health"
        time.sleep(3)
