"""Limits that keep one client from hurting the hub: how much a request may carry, how fast one agent may call,
and how many wrong tokens one address may try. All state is in memory: a restart forgets it."""

from __future__ import annotations

import ipaddress
import math
import time
from collections import Counter, deque
from collections.abc import Callable


class Rate:
    """At most `per_minute` calls a minute for each key, with bursts up to that many (a token bucket).
    0 switches it off."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic):
        self.limit, self.clock = max(0, int(per_minute)), clock
        self._left: dict[str, tuple[float, float]] = {}

    def wait(self, key: str) -> float:
        """Count one call. Returns 0 when it may go ahead, otherwise the seconds until the next one may."""
        if not self.limit:
            return 0.0
        now = self.clock()
        left, at = self._left.get(key, (float(self.limit), now))
        left = min(float(self.limit), left + (now - at) * self.limit / 60)
        if left < 1:
            self._left[key] = (left, now)
            return (1 - left) * 60 / self.limit
        self._left[key] = (left - 1, now)
        return 0.0


class Failures:
    """Wrong tokens per address. After `limit` of them within `window` seconds the address is refused, valid
    token or not, until the oldest has aged out: otherwise every further guess would still be checked.
    Loopback is never refused: on one machine every client shares it, and one agent with a stale token must
    not lock the operator out. 0 switches it off."""

    def __init__(self, limit: int, window: float = 300, clock: Callable[[], float] = time.monotonic):
        self.limit, self.window, self.clock = max(0, int(limit)), window, clock
        self._seen: dict[str, deque[float]] = {}

    @staticmethod
    def _exempt(address: str) -> bool:
        try:
            return ipaddress.ip_address(address).is_loopback
        except ValueError:
            return not address          # no address to hold responsible

    def _recent(self, address: str) -> deque[float]:
        seen = self._seen.get(address) or deque()
        while seen and seen[0] <= self.clock() - self.window:
            seen.popleft()
        return seen

    def blocked(self, address: str) -> float:
        """Seconds this address still has to wait; 0 when it may try."""
        if not self.limit or self._exempt(address):
            return 0.0
        seen = self._recent(address)
        if len(seen) < self.limit:
            return 0.0
        return max(0.0, seen[0] + self.window - self.clock())

    def failed(self, address: str) -> bool:
        """Record a wrong token. True when this one reached the limit (worth one line in the audit log)."""
        if not self.limit or self._exempt(address):
            return False
        if len(self._seen) > 10_000:    # forget addresses that have gone quiet
            for quiet in [a for a in self._seen if not self._recent(a)]:
                del self._seen[quiet]
        seen = self._recent(address)
        seen.append(self.clock())
        self._seen[address] = seen
        return len(seen) == self.limit


def retry_after(seconds: float) -> dict[str, str]:
    return {"Retry-After": str(max(1, math.ceil(seconds)))}


class Gate:
    """ASGI middleware: refuses a request body above `max_body` bytes (declared, or counted while it streams in)
    and counts every answer by method and status class for /metrics."""

    def __init__(self, app, max_body: int, counts: Counter):
        self.app, self.max_body, self.counts = app, max_body, counts

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        method, seen, too_large, answered = scope.get("method", "GET"), 0, False, False

        async def answer(message):
            nonlocal answered
            if message["type"] == "http.response.start":
                answered = True
                self.counts[("requests", method, f"{message['status'] // 100}xx")] += 1
            await send(message)

        async def refuse():
            self.counts[("refused", "size")] += 1
            body = b'{"detail":"request body too large"}'
            await answer({"type": "http.response.start", "status": 413,
                          "headers": [(b"content-type", b"application/json"),
                                      (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})

        declared = dict(scope.get("headers") or []).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.max_body:
            return await refuse()

        async def counted_receive():
            nonlocal seen, too_large
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body") or b"")
                if seen > self.max_body:      # stop feeding the app: to it, the client has gone away
                    too_large = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):      # whatever the app makes of the cut-off body, the answer is 413
            if not too_large:
                await answer(message)
            elif not answered:
                await refuse()

        await self.app(scope, counted_receive, guarded_send)
        if too_large and not answered:
            await refuse()
