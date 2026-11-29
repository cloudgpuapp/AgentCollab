import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from agentcollab.github import GitHub
from agentcollab.hub import create_app
from agentcollab.sdk import Client

ADMIN = "ac_admin_test"
WEBHOOK_SECRET = "whsec"


class FakeGitHub:
    """In-memory GitHub REST API: PRs, diffs, comments, check runs, merges."""

    def __init__(self):
        self.prs, self.comments, self.merged, self.deleted = {}, [], [], []
        self.ci: dict[str, str] = {}  # branch -> success | failure | pending
        self.n = 0
        self.compare_text = ""  # what /compare/ returns (branch diff before a PR)
        self.merge_methods, self.updated, self.dispatches = [], [], []

    def handler(self, req: httpx.Request) -> httpx.Response:
        path, m = req.url.path, req.method
        parts = path.strip("/").split("/")  # repos/o/r/...
        if m == "GET" and "/compare/" in path:
            return httpx.Response(200, text=self.compare_text)
        if m == "POST" and path.endswith("/pulls"):
            body = json.loads(req.content)
            for pr in self.prs.values():
                if pr["head"] == body["head"] and pr["state"] == "open":
                    return httpx.Response(422, json={"message": "Validation Failed",
                                                     "errors": [{"message": "A pull request already exists"}]})
            self.n += 1
            pr = {"number": self.n, "html_url": f"https://github.com/{parts[1]}/{parts[2]}/pull/{self.n}",
                  "head": body["head"], "base": body["base"], "title": body["title"], "body": body["body"],
                  "state": "open"}
            self.prs[self.n] = pr
            return httpx.Response(201, json=pr)
        if m == "GET" and "/pulls/" in path:
            pr = self.prs[int(parts[-1])]
            if req.headers.get("accept") == "application/vnd.github.diff":
                return httpx.Response(200, text=f"diff --git a/x.py b/x.py\n+print('{pr['title']}')\n")
            return httpx.Response(200, json=pr)
        if m == "POST" and path.endswith("/comments"):
            self.comments.append(json.loads(req.content)["body"])
            return httpx.Response(201, json={})
        if m == "GET" and path.endswith("/check-runs"):
            ref = "/".join(parts[parts.index("commits") + 1:-1])
            st = self.ci.get(ref, "pending")
            run = {"status": "completed" if st != "pending" else "in_progress",
                   "conclusion": {"success": "success", "failure": "failure"}.get(st)}
            return httpx.Response(200, json={"check_runs": [run]})
        if m == "GET" and path.endswith("/status"):
            return httpx.Response(200, json={"state": "pending", "statuses": []})
        if m == "PUT" and path.endswith("/merge"):
            n = int(parts[-2])
            self.prs[n]["state"] = "closed"
            self.merged.append(n)
            self.merge_methods.append(json.loads(req.content).get("merge_method"))
            return httpx.Response(200, json={"merged": True, "sha": f"sha{n:040d}"[-40:]})
        if m == "PUT" and path.endswith("/update-branch"):
            n = int(parts[-2])
            if self.prs[n].get("conflict"):
                return httpx.Response(422, json={"message": "merge conflict between base and head"})
            self.updated.append(n)
            return httpx.Response(202, json={"message": "Updating pull request branch."})
        if m == "POST" and path.endswith("/dispatches"):
            self.dispatches.append((parts[-2], json.loads(req.content)))
            return httpx.Response(204)
        if m == "DELETE" and "/git/refs/heads/" in path:
            self.deleted.append(path.split("/git/refs/heads/")[1])
            return httpx.Response(204)
        return httpx.Response(404, json={"message": f"fake: {m} {path}"})


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(autouse=True)
def _offline_rules(monkeypatch):
    monkeypatch.setenv("AGENTCOLLAB_RULES", "none")  # tests never fetch Ponytail from GitHub


def _serve(app):
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.02)
    return server, t, f"http://127.0.0.1:{port}"


@pytest.fixture
def fast_hub(tmp_path, fake_github):
    """Hub with 1s leases and a fast recovery loop, for crash/stuck tests."""
    gh = GitHub(token="ghtest", transport=httpx.MockTransport(fake_github.handler))
    app = create_app(str(tmp_path / "fast.db"), ADMIN, "mahi", github=gh, webhook_secret=WEBHOOK_SECRET,
                     lease_seconds=1, max_attempts=2, reap_interval=0.2, reconcile_interval=0.5)
    server, t, url = _serve(app)
    yield url
    server.should_exit = True
    t.join(5)


@pytest.fixture
def fake_github():
    return FakeGitHub()


@pytest.fixture
def hub(tmp_path, fake_github):
    """A real hub on a random port, wired to the fake GitHub. Yields its base URL."""
    gh = GitHub(token="ghtest", transport=httpx.MockTransport(fake_github.handler))
    app = create_app(str(tmp_path / "hub.db"), ADMIN, "mahi", github=gh, webhook_secret=WEBHOOK_SECRET)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(5)


@pytest.fixture
def admin(hub):
    return Client(hub, ADMIN)


@pytest.fixture
def agent(hub, admin):
    def make(name, runtime="custom", caps=None, workspace=None, workspaces=None):
        token = admin.register(name, runtime, caps or [], workspaces=workspaces)["token"]
        return Client(hub, token, workspace=workspace)
    return make
