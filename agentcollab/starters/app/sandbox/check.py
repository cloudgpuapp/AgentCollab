"""Does this sandbox work? One round trip per service, the way your code will talk to it."""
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


def database() -> None:
    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as db:
        key = uuid.uuid4().hex
        db.execute("create table if not exists sandbox_check(id text primary key, note text)")
        db.execute("insert into sandbox_check values (%s, %s)", (key, "hello"))
        same(db.execute("select note from sandbox_check where id = %s", (key,)).fetchone()[0], "hello")


def cache() -> None:
    import redis
    r = redis.Redis.from_url(os.environ["REDIS_URL"])
    key = "k-" + uuid.uuid4().hex[:8]
    r.set(key, "v", ex=60)
    same(r.get(key), b"v")


def external_api() -> None:
    import http.client
    import json
    from urllib.parse import urlsplit
    target = urlsplit(os.environ["PAYMENTS_URL"])
    conn = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=10)
    conn.request("POST", "/v1/charges", body=b"{}", headers={"content-type": "application/json"})
    answer = conn.getresponse()
    same((answer.status, json.load(answer)["status"]), (201, "succeeded"))


if __name__ == "__main__":
    results = [check("PostgreSQL: create, insert, select", database), check("Redis: set, get", cache),
               check("Mocked payments API: POST /v1/charges", external_api)]
    sys.exit(0 if all(results) else 1)
