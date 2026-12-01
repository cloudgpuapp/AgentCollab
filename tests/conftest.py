import json
import os
import socket
import subprocess
import threading
import time
import uuid

import httpx
import pytest
import uvicorn

from agentcollab.github import GitHub
from agentcollab.hub import create_app
from agentcollab.sdk import Client

ADMIN = "ac_admin_test"
WEBHOOK_SECRET = "whsec"
# The stand-in agent CLIs in these tests are small Python programs. Like the real ones they read and write UTF-8,
# whatever the code page of the machine the tests run on (this reaches child processes only).
os.environ["PYTHONUTF8"] = "1"


class Background(threading.Thread):
    """A second actor in a test (the reviewer, while the author waits). What goes wrong in it fails the test."""

    def __init__(self, work):
        super().__init__(daemon=True)
        self.work, self.error = work, None
        self.start()

    def run(self):
        try:
            self.work()
        except BaseException as exc:  # noqa: B036  reported by finish()
            self.error = exc

    def finish(self, timeout: float = 60) -> None:
        self.join(timeout)
        if self.error is not None:
            raise self.error
        assert not self.is_alive(), "the second actor did not finish"


class FakeGitHub:
    """In-memory GitHub REST API: PRs, diffs, comments, check runs, merges."""

    def __init__(self):
        self.prs, self.comments, self.merged, self.deleted = {}, [], [], []
        self.ci: dict[str, str] = {}  # branch -> success | failure | pending
        self.n = 0
        self.compare_text = ""  # what /compare/ returns (branch diff before a PR)
        self.compare_files: list[dict] = []     # ...and as JSON: [{"filename", "status", "sha"}]
        self.git_dir = None     # a bare repository the agents push to: then /compare/ answers from it, as GitHub would
        self.merge_methods, self.updated, self.dispatches = [], [], []
        self.keeps_branches = ""    # set to a reason: GitHub then refuses to delete a branch
        self.refuses_prs = ""       # set to a reason: GitHub then refuses to open a pull request
        self.down: dict[str, int] = {}  # a path fragment -> the status GitHub answers it with (an outage)
        self.merge_bodies: list[dict] = []
        self.before_merge = None    # called just before a merge is done (a push at the last moment)

    def push(self, n: int) -> str:
        """Somebody pushes a new commit to PR n's branch; returns its sha."""
        old = self.prs[n]["head"]["sha"]
        self.prs[n]["head"]["sha"] = f"{int(old[:7]) + 1000:07d}" + "b" * 33
        return self.prs[n]["head"]["sha"]

    def handler(self, req: httpx.Request) -> httpx.Response:
        path, m = req.url.path, req.method
        parts = path.strip("/").split("/")  # repos/o/r/...
        for fragment, status in self.down.items():
            if fragment in path:
                return httpx.Response(status, json={"message": "Service Unavailable"})
        if m == "GET" and "/compare/" in path and self.git_dir:
            span = path.split("/compare/", 1)[1]
            raw = subprocess.run(["git", "diff", "--raw", "--no-abbrev", "--no-renames", span], cwd=self.git_dir,
                                 capture_output=True, text=True, check=True).stdout
            files = []
            for line in raw.splitlines():
                meta, name = line.split("\t", 1)
                _, _, _, new, state = meta.split()
                files.append({"filename": name, "status": "removed" if state == "D" else "modified", "sha": new})
            if req.headers.get("accept") == "application/vnd.github.diff":
                out = subprocess.run(["git", "diff", span], cwd=self.git_dir, capture_output=True, check=True).stdout
                return httpx.Response(200, text=out.decode("utf-8", "replace"))
            return httpx.Response(200, json={"files": files})
        if m == "GET" and "/compare/" in path:
            if req.headers.get("accept") == "application/vnd.github.diff":
                return httpx.Response(200, text=self.compare_text)
            return httpx.Response(200, json={"files": self.compare_files})
        if m == "POST" and path.endswith("/pulls"):
            if self.refuses_prs:
                return httpx.Response(403, json={"message": self.refuses_prs})
            body = json.loads(req.content)
            for pr in self.prs.values():
                if pr["head"]["ref"] == body["head"] and pr["state"] == "open":
                    return httpx.Response(422, json={"message": "Validation Failed",
                                                     "errors": [{"message": "A pull request already exists"}]})
            self.n += 1
            pr = {"number": self.n, "html_url": f"https://github.com/{parts[1]}/{parts[2]}/pull/{self.n}",
                  "head": {"ref": body["head"], "sha": f"{self.n:07d}" + "a" * 33}, "base": body["base"],
                  "title": body["title"], "body": body["body"],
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
            if self.before_merge:
                self.before_merge(n)
            self.merge_bodies.append(json.loads(req.content))
            want = json.loads(req.content).get("sha")
            if want and want != self.prs[n]["head"]["sha"]:      # as GitHub: the head moved since it was checked
                return httpx.Response(409, json={"message": "Head branch was modified. Review and try the merge "
                                                            "again."})
            self.prs[n]["state"] = "closed"
            self.merged.append(n)
            self.merge_methods.append(json.loads(req.content).get("merge_method"))
            return httpx.Response(200, json={"merged": True, "sha": f"sha{n:040d}"[-40:]})
        if m == "PUT" and path.endswith("/update-branch"):
            n = int(parts[-2])
            if self.prs[n].get("conflict"):
                return httpx.Response(422, json={"message": "merge conflict between base and head"})
            if self.prs[n].get("up_to_date"):
                return httpx.Response(422, json={"message": "There are no new commits on the base branch."})
            if self.prs[n].get("update_denied"):
                return httpx.Response(403, json={"message": "Resource not accessible by integration"})
            self.updated.append(n)
            return httpx.Response(202, json={"message": "Updating pull request branch."})
        if m == "POST" and path.endswith("/dispatches"):
            self.dispatches.append((parts[-2], json.loads(req.content)))
            return httpx.Response(204)
        if m == "DELETE" and "/git/refs/heads/" in path:
            if self.keeps_branches:
                return httpx.Response(403, json={"message": self.keeps_branches})
            self.deleted.append(path.split("/git/refs/heads/")[1])
            return httpx.Response(204)
        return httpx.Response(404, json={"message": f"fake: {m} {path}"})


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# Set this to run the whole suite against PostgreSQL, e.g. postgresql://user:pw@127.0.0.1:5432/agentcollab_test
PG_URL = os.environ.get("AGENTCOLLAB_TEST_DATABASE_URL", "")


@pytest.fixture
def database(tmp_path):
    """Where a hub under test keeps its state: a fresh SQLite file or, with AGENTCOLLAB_TEST_DATABASE_URL set,
    a fresh schema in that PostgreSQL database (dropped afterwards)."""
    if not PG_URL:
        yield str(tmp_path / "hub.db")
        return
    import psycopg
    schema = f"test_{uuid.uuid4().hex[:16]}"
    with psycopg.connect(PG_URL, autocommit=True) as c:
        c.execute(f'create schema "{schema}"')
    yield f"{PG_URL}{'&' if '?' in PG_URL else '?'}options=-csearch_path%3D{schema}"
    with psycopg.connect(PG_URL, autocommit=True) as c:
        c.execute(f'drop schema "{schema}" cascade')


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
def fast_hub(database, tmp_path, fake_github):
    """Hub with 1s leases and a fast recovery loop, for crash/stuck tests."""
    gh = GitHub(token="ghtest", transport=httpx.MockTransport(fake_github.handler))
    app = create_app(database, ADMIN, "mahi", github=gh, webhook_secret=WEBHOOK_SECRET,
                     lease_seconds=1, max_attempts=2, reap_interval=0.2, reconcile_interval=0.5,
                     files_dir=str(tmp_path / "files"))
    server, t, url = _serve(app)
    yield url
    server.should_exit = True
    t.join(5)


@pytest.fixture
def fake_github():
    return FakeGitHub()


@pytest.fixture
def hub_app(database, tmp_path, fake_github):
    """The hub application under test (its store is at hub_app.state.store), wired to the fake GitHub."""
    gh = GitHub(token="ghtest", transport=httpx.MockTransport(fake_github.handler))
    return create_app(database, ADMIN, "mahi", github=gh, webhook_secret=WEBHOOK_SECRET,
                      files_dir=str(tmp_path / "files"))


@pytest.fixture
def hub(hub_app):
    """A real hub on a random port. Yields its base URL."""
    server, t, url = _serve(hub_app)
    yield url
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
