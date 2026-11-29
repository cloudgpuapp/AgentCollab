"""What one client may do to the hub (calls a minute, wrong tokens, request size), and the metrics that show it."""

import pytest
from starlette.testclient import TestClient

from agentcollab import __version__
from agentcollab.hub import create_app
from agentcollab.limits import Failures, Rate

from .conftest import ADMIN

REMOTE, OTHER, LOCAL = ("203.0.113.9", 50000), ("198.51.100.7", 50000), ("127.0.0.1", 50000)
GOOD = {"X-Agent-Token": ADMIN}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_rate_allows_a_burst_then_a_steady_pace():
    clock = Clock()
    rate = Rate(60, clock)
    assert [rate.wait("qwen") for _ in range(60)] == [0.0] * 60          # a full minute's worth at once
    assert rate.wait("qwen") == pytest.approx(1.0)                        # then one a second
    assert rate.wait("codex") == 0.0                                      # each agent has its own allowance
    clock.now += 2.5
    assert [rate.wait("qwen") > 0 for _ in range(3)] == [False, False, True]
    off = Rate(0, clock)
    assert all(off.wait("qwen") == 0 for _ in range(1000))


def test_wrong_tokens_close_the_door_for_that_address_only_and_only_for_a_while():
    clock = Clock()
    failures = Failures(3, window=300, clock=clock)
    assert [failures.failed("203.0.113.9") for _ in range(3)] == [False, False, True]   # the third reaches the limit
    assert failures.blocked("203.0.113.9") == pytest.approx(300) and failures.blocked("198.51.100.7") == 0
    clock.now += 299
    assert 0 < failures.blocked("203.0.113.9") <= 1
    clock.now += 2
    assert failures.blocked("203.0.113.9") == 0 and failures.failed("203.0.113.9") is False     # aged out
    for own_machine in ("127.0.0.1", "::1", ""):
        assert not any(failures.failed(own_machine) for _ in range(10)) and failures.blocked(own_machine) == 0
    assert Failures(0, clock=clock).failed("203.0.113.9") is False


@pytest.fixture
def limited(database, tmp_path):
    """A hub with small limits: 5 calls a minute per agent, 3 wrong tokens per address, 1 MB per request."""
    app = create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files"), rate_limit=5, auth_failures=3,
                     max_body_mb=1, metrics_token="scrape-me")
    yield app
    app.state.store.close()


def test_an_agent_calling_too_fast_is_slowed_down_and_the_operator_never_is(limited):
    remote = TestClient(limited, client=REMOTE)
    _, token = limited.state.store.register_agent("qwen", "qwen-code", ["code"])
    mine = {"X-Agent-Token": token}
    assert [remote.get("/api/rooms", headers=mine).status_code for _ in range(7)] == [200] * 5 + [429] * 2
    refused = remote.get("/api/rooms", headers=mine)
    assert int(refused.headers["retry-after"]) >= 1 and "qwen is calling too fast" in refused.json()["detail"]
    assert {remote.get("/api/rooms", headers=GOOD).status_code for _ in range(25)} == {200}
    _, other = limited.state.store.register_agent("codex", "codex-cli", ["code"])
    assert remote.get("/api/rooms", headers={"X-Agent-Token": other}).status_code == 200   # one agent's limit only


def test_guessing_tokens_from_one_address_is_cut_off(limited):
    remote, elsewhere, here = (TestClient(limited, client=address) for address in (REMOTE, OTHER, LOCAL))
    assert remote.get("/api/rooms").status_code == 401                    # no token at all is not a guess
    guesses = [remote.get("/api/rooms", headers={"X-Agent-Token": f"guess-{n}"}).status_code for n in range(4)]
    assert guesses == [401, 401, 401, 429]
    refused = remote.get("/api/rooms", headers=GOOD)                      # the right token too: nothing is checked now
    assert refused.status_code == 429 and int(refused.headers["retry-after"]) > 200
    assert remote.post("/ui/login", data={"token": ADMIN}).status_code == 429          # and the sign-in form
    assert remote.get("/metrics", headers={"Authorization": "Bearer scrape-me"}).status_code == 429  # the scraper's too
    assert elsewhere.get("/api/rooms", headers=GOOD).status_code == 200  # nobody else is affected
    assert elsewhere.get("/metrics", headers={"Authorization": "Bearer scrape-me"}).status_code == 200
    assert [here.get("/api/rooms", headers={"X-Agent-Token": "x"}).status_code for _ in range(6)] == [401] * 6
    assert here.get("/api/rooms", headers=GOOD).status_code == 200       # this machine is never locked out
    noted = [a for a in limited.state.store.list_audit() if a["action"] == "auth.lockout"]
    assert [a["target"] for a in noted] == ["203.0.113.9"]               # written down once, with the address


def test_the_sign_in_form_counts_wrong_tokens_too(limited):
    browser = TestClient(limited, client=OTHER, follow_redirects=False)
    assert [browser.post("/ui/login", data={"token": f"nope-{n}"}).status_code for n in range(3)] == [401] * 3
    late = browser.post("/ui/login", data={"token": ADMIN})
    assert late.status_code == 429 and "Too many wrong tokens" in late.text
    fresh = TestClient(limited, client=REMOTE, follow_redirects=False)
    assert fresh.post("/ui/login", data={"token": ADMIN}).status_code == 303           # another address signs in


def test_a_request_body_above_the_cap_is_refused(limited):
    remote = TestClient(limited, client=REMOTE)
    declared = remote.post("/api/rooms/general/messages", json={"text": "x" * (1024 * 1024 + 10)}, headers=GOOD)
    assert declared.status_code == 413 and declared.json() == {"detail": "request body too large"}

    def stream():                                                         # no Content-Length: counted as it arrives
        yield b'{"text": "'
        for _ in range(300):
            yield b"y" * 8192
        yield b'"}'
    streamed = remote.post("/api/rooms/general/messages", content=stream(),
                           headers={**GOOD, "content-type": "application/json"})
    assert streamed.status_code == 413 and streamed.json() == {"detail": "request body too large"}
    assert remote.post("/api/rooms/general/messages", json={"text": "fits"}, headers=GOOD).status_code == 200
    assert [m["text"] for m in limited.state.store.list_messages("general")] == ["fits"]   # nothing half-read got in


def test_metrics_are_for_the_operator_or_the_scrape_token(limited):
    remote = TestClient(limited, client=REMOTE)
    store = limited.state.store
    _, agent_token = store.register_agent("qwen", "qwen-code", ["code"])
    assert remote.get("/metrics").status_code == 401
    assert remote.get("/metrics", headers={"X-Agent-Token": agent_token}).status_code == 403
    task = store.create_task("general", "one", "", "mahi")
    store.add_sandbox_run(task["id"], "qwen", "passed")
    store.request_approval("general", "qwen", "merge it", "")
    scraped = remote.get("/metrics", headers={"Authorization": "Bearer scrape-me"})
    assert scraped.status_code == 200 and scraped.headers["content-type"].startswith("text/plain; version=0.0.4")
    text = scraped.text
    for line in (f'agentcollab_info{{version="{__version__}",database="{store.db.name}"}} 1',
                 'agentcollab_tasks{status="open"} 1', 'agentcollab_tasks{status="merged"} 0',
                 "agentcollab_approvals_pending 1", "agentcollab_sessions 0",
                 'agentcollab_sandbox_runs_total{purpose="work",status="passed"} 1',
                 'agentcollab_http_requests_total{method="GET",status="4xx"} 2',
                 'agentcollab_refused_total{reason="rate"} 0', 'agentcollab_refused_total{reason="size"} 0',
                 "# TYPE agentcollab_tasks gauge", "# TYPE agentcollab_http_requests_total counter"):
        assert line in text.splitlines(), line
    for _ in range(7):
        remote.get("/api/rooms", headers={"X-Agent-Token": agent_token})
    remote.post("/api/rooms/general/messages", json={"text": "x" * (1024 * 1024 + 10)}, headers=GOOD)
    again = remote.get("/metrics", headers=GOOD).text.splitlines()
    assert 'agentcollab_refused_total{reason="rate"} 2' in again
    assert 'agentcollab_refused_total{reason="size"} 1' in again
    assert remote.get("/metrics", headers={"Authorization": "Bearer scrape-m"}).status_code == 401   # a wrong token


def test_the_sdk_slows_down_when_the_hub_asks_instead_of_failing_the_work(monkeypatch):
    import httpx

    from agentcollab import sdk
    answers = [httpx.Response(429, headers={"retry-after": "2"}, json={"detail": "calling too fast"}),
               httpx.Response(429, headers={"retry-after": "1"}, json={"detail": "calling too fast"}),
               httpx.Response(200, json=[{"name": "general"}])]
    slept = []
    monkeypatch.setattr(sdk.time, "sleep", slept.append)
    client = sdk.Client("http://hub", "t", transport=httpx.MockTransport(lambda request: answers.pop(0)))
    assert client.rooms() == [{"name": "general"}] and slept == [2, 1]

    # a long wait is the answer to wrong tokens from this address: that is an error to show, not to sit out
    locked = httpx.Response(429, headers={"retry-after": "280"}, json={"detail": "too many wrong tokens"})
    client = sdk.Client("http://hub", "t", transport=httpx.MockTransport(lambda request: locked))
    with pytest.raises(sdk.HubError, match="429: too many wrong tokens"):
        client.rooms()
    busy = httpx.Response(429, headers={"retry-after": "1"}, json={"detail": "calling too fast"})
    client = sdk.Client("http://hub", "t", transport=httpx.MockTransport(lambda request: busy))
    with pytest.raises(sdk.HubError, match="429: calling too fast"):       # it gives up after three tries
        client.rooms()
    assert slept == [2, 1, 1, 1, 1]
