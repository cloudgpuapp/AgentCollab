"""`agentcollab pilot`: the first run in one command. Here with the stand-in agent and a GitHub that is a small
web server on this machine, so that the real `agentcollab serve` and two real `agentcollab worker`s run."""

import json
import shlex
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from agentcollab import cli, pilot

from .conftest import FakeGitHub
from .fakes import FakeAtlassian


class Hosted(FakeGitHub):
    """The stand-in GitHub, plus the calls that make and describe a repository. Its repositories are bare git
    repositories in a folder here, which is where `clone_url` points."""

    def __init__(self, root):
        super().__init__()
        self.root, self.repos = root, {}

    def info(self, name: str) -> dict:
        return {"full_name": f"mahi80/{name}", "default_branch": "main", "private": True,
                "clone_url": str(self.root / f"{name}.git")}

    def make(self, name: str) -> None:
        bare, seed = self.root / f"{name}.git", self.root / f"{name}-seed"
        for argv, cwd in ((["git", "init", "--bare", "-b", "main", str(bare)], None),
                          (["git", "clone", "--quiet", str(bare), str(seed)], None),
                          (["git", "commit", "--allow-empty", "-m", "Initial commit"], seed),
                          (["git", "push", "--quiet", "origin", "HEAD:main"], seed)):
            subprocess.run(argv, cwd=cwd, check=True, capture_output=True)
        self.repos[name] = self.info(name)

    def handler(self, req: httpx.Request) -> httpx.Response:
        path, m = req.url.path, req.method
        if (m, path) == ("GET", "/user"):
            return httpx.Response(200, json={"login": "mahi80"})
        if (m, path) == ("POST", "/user/repos"):
            name = json.loads(req.content)["name"]
            if name in self.repos:
                return httpx.Response(422, json={"message": "Repository creation failed.", "errors": [
                    {"resource": "Repository", "field": "name", "message": "name already exists on this account"}]})
            self.make(name)
            return httpx.Response(201, json=self.repos[name])
        parts = path.strip("/").split("/")
        if m == "GET" and len(parts) == 3 and parts[0] == "repos":
            found = self.repos.get(parts[2])
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={"message": "Not Found"})
        return super().handler(req)


def on_a_port(handler) -> tuple[ThreadingHTTPServer, str]:
    """A stand-in (a function from request to response) as a web server on this machine: other processes reach it."""
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            with lock:
                got = handler(httpx.Request(self.command, f"http://stand-in.test{self.path}",
                                            headers=dict(self.headers), content=body))
            self.send_response(got.status_code)
            self.send_header("Content-Type", got.headers.get("content-type", "application/json"))
            self.send_header("Content-Length", str(len(got.content)))
            self.end_headers()
            self.wfile.write(got.content)
        do_GET = do_POST = do_PUT = do_DELETE = answer

        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture
def github(tmp_path, monkeypatch):
    """The stand-in GitHub on a port of this machine; GITHUB_API_URL and GITHUB_TOKEN point every process at it."""
    hosted = Hosted(tmp_path)
    server, url = on_a_port(hosted.handler)
    monkeypatch.setattr(pilot, "CLIS", ())      # no test starts an agent CLI that happens to be installed here
    monkeypatch.setenv("GITHUB_API_URL", url)
    monkeypatch.setenv("GITHUB_TOKEN", "ghtest")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    for name, value in (("GIT_AUTHOR_NAME", "Test"), ("GIT_AUTHOR_EMAIL", "t@example.com"),
                        ("GIT_COMMITTER_NAME", "Test"), ("GIT_COMMITTER_EMAIL", "t@example.com")):
        monkeypatch.setenv(name, value)
    yield hosted
    server.shutdown()


def run(*args: str) -> int:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["pilot", *args])
    return stopped.value.code


def test_the_pilot_takes_one_task_from_an_idea_to_a_merged_pull_request(github, tmp_path, capsys):
    where = tmp_path / "run"
    assert run("--new-repo", "agentcollab-pilot", "--coder", "demo", "--reviewer", "demo", "--approve",
               "--dir", str(where), "--timeout", "120", "--poll", "0.3") == 0
    said = capsys.readouterr().out
    assert "PASSED: the task went from an idea to a merged pull request." in said
    assert github.merged == [1] and len(github.deleted) == 1
    assert github.deleted[0].startswith("agent/coder/t1-add-hello-py")       # the branch, removed after the merge
    remote = str(tmp_path / "agentcollab-pilot.git")
    pushed = subprocess.run(["git", "ls-tree", "-r", "--name-only", github.deleted[0]], cwd=remote, check=True,
                            capture_output=True, text=True).stdout.split()
    assert pushed == ["hello.py", "test_hello.py"]                        # the real worker pushed the real change
    report = (where / "pilot-report.md").read_text(encoding="utf-8")
    assert report.startswith("# AgentCollab pilot: passed")
    for step in pilot.STEPS:
        assert f"| {step} | yes |" in report, step
    assert "review: approved" in report and "stand-in" in report
    token = next(line for line in said.splitlines() if "takes this token" in line).rsplit(" ", 1)[-1]
    assert token.startswith("ac_admin_") and token not in report and "ghtest" not in report   # safe to send on
    assert pilot.Started(where).stopped() is None
    with pytest.raises(httpx.HTTPError):                                  # what it started, it stopped
        httpx.get(next(w for w in said.split() if w.startswith("http://127.0.0.1:")) + "/healthz", timeout=2)

    # a second pilot in the same repository, now that the first one's files are on its main branch
    subprocess.run(["git", "branch", "-f", "main", github.deleted[0]], cwd=remote, check=True, capture_output=True)
    assert run("--repo", "mahi80/agentcollab-pilot", "--yes", "--coder", "demo", "--reviewer", "demo", "--approve",
               "--dir", str(tmp_path / "again"), "--timeout", "120", "--poll", "0.3") == 0
    assert "task #1 created: Add hello2.py with greet(name) and a test for it" in capsys.readouterr().out
    added = subprocess.run(["git", "diff", "--name-only", "main", github.deleted[1]], cwd=remote, check=True,
                           capture_output=True, text=True).stdout.split()
    assert added == ["hello2.py", "test_hello2.py"]


def test_the_pilot_says_what_it_needs_before_it_starts_anything(github, tmp_path, capsys, monkeypatch):
    where = tmp_path / "run"
    assert run("--dir", str(where)) == 1
    assert "say which repository to use: --new-repo NAME" in capsys.readouterr().out
    github.make("existing")
    assert run("--repo", "mahi80/existing", "--coder", "demo", "--dir", str(where)) == 1     # nobody said yes
    said = capsys.readouterr().out
    assert "This opens one pull request in mahi80/existing" in said and "add --yes" in said
    assert run("--new-repo", "existing", "--coder", "demo", "--dir", str(where)) == 1      # not new: the same question
    assert "add --yes" in capsys.readouterr().out
    assert run("--repo", "mahi80/no-such", "--yes", "--dir", str(where)) == 1
    assert "GitHub did not give the repository: GitHub 404" in capsys.readouterr().out
    monkeypatch.delenv("GITHUB_TOKEN")
    real = pilot.shutil.which
    monkeypatch.setattr(pilot.shutil, "which", lambda name: None if name == "gh" else real(name))   # no gh to ask
    assert run("--new-repo", "x", "--dir", str(where)) == 1
    assert "the hub needs a GitHub token to open the pull request" in capsys.readouterr().out
    assert not where.exists() and github.prs == {} and list(github.repos) == ["existing"]    # nothing was started


def test_a_pilot_that_does_not_get_there_ends_with_the_reason_and_a_report(github, tmp_path, capsys):
    """What a headless agent CLI does when it may not write: it answers, exits 0 and has changed nothing."""
    where = tmp_path / "run"
    refuses = shlex.join([sys.executable, "-c", "print('I need permission to write hello.py.')", "{prompt}"])
    assert run("--new-repo", "agentcollab-pilot", "--coder", refuses, "--reviewer", "demo", "--approve",
               "--dir", str(where), "--timeout", "120", "--poll", "0.3") == 1
    said = capsys.readouterr().out
    assert "NOT PASSED: task #1 ended blocked: I need permission to write hello.py." in said
    report = (where / "pilot-report.md").read_text(encoding="utf-8")
    assert report.startswith("# AgentCollab pilot: task #1 ended blocked")
    assert "(no changes were made)" in report and "| the coder takes the task | yes |" in report
    assert "| a pull request opens | no |" in report and github.prs == {}


def test_which_agents_run_and_what_the_stand_in_is(tmp_path, monkeypatch):
    assert pilot.choose(None, None, ["claude", "qwen"])[:2] == ("claude", "qwen")       # two vendors when there are
    assert pilot.choose(None, None, ["codex"])[:2] == ("codex", "codex")
    assert "second vendor" in pilot.choose(None, None, ["codex"])[2][0]
    assert pilot.choose(None, None, [])[:2] == ("demo", "demo") and "not an agent" in pilot.choose(None, None, [])[2][0]
    assert pilot.choose("gemini", None, ["claude", "gemini"])[:2] == ("gemini", "claude")
    assert pilot.choose("my-cli {prompt}", "claude", [])[:2] == ("my-cli {prompt}", "claude")
    assert pilot.worker_args("qwen") == ["--preset", "qwen"]
    assert pilot.worker_args("x {prompt}") == ["--cmd", "x {prompt}"]
    assert "--permission-mode acceptEdits" in pilot.describe("claude") and "no model" in pilot.describe("demo")
    monkeypatch.chdir(tmp_path)
    assert pilot.stand_in("... Your LAST line must be exactly `VERDICT: APPROVE` or ...").endswith("VERDICT: APPROVE")
    assert not list(tmp_path.iterdir())                                       # a review writes nothing
    assert "hello.py" in pilot.stand_in("You are in a git worktree on branch `x`.")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["hello.py", "test_hello.py"]


def test_the_pilot_can_mirror_its_task_into_jira(github, tmp_path, capsys, monkeypatch):
    where = tmp_path / "run"
    assert run("--new-repo", "p", "--coder", "demo", "--jira-project", "APP", "--dir", str(where)) == 1
    assert "set JIRA_URL, JIRA_EMAIL and JIRA_TOKEN" in capsys.readouterr().out and not where.exists()
    site = FakeAtlassian(token="jira-secret-7c1")
    waiting = site.add_issue("Somebody's work, labelled for agents", labels=["agent-ready"])
    server, url = on_a_port(site.handler)
    for name, value in (("JIRA_URL", url), ("JIRA_EMAIL", site.email), ("JIRA_TOKEN", site.token),
                        ("CONFLUENCE_URL", url + "/wiki")):
        monkeypatch.setenv(name, value)
    try:
        assert run("--new-repo", "agentcollab-pilot", "--coder", "demo", "--reviewer", "demo", "--approve",
                   "--jira-project", "APP", "--confluence-space", "ENG", "--dir", str(where), "--timeout", "120",
                   "--poll", "0.3") == 0
    finally:
        server.shutdown()
    assert site.comments[waiting] == [] and site.category(waiting) == "new"     # the pilot starts its own task only
    issue = next(i for i in site.issues.values() if i["key"] != waiting)
    task = pilot.TASK.format(name="hello")
    assert issue["fields"]["summary"] == task and issue["fields"]["status"]["name"] == "Done"
    assert any("merged" in c["body"].lower() for c in site.comments[issue["key"]])        # the milestones, as comments
    report = (where / "pilot-report.md").read_text(encoding="utf-8")
    assert f"| jira | [{issue['key']}]({url}/browse/{issue['key']}) | task #1: {task} | merged |  |" in report
    assert site.token not in report
    # …and back: the pilot wrote a comment on the issue and changed a word on the page, as a person would
    [page] = site.pages.values()
    assert page["title"].startswith("AgentCollab pilot 20") and page["version"] == 2
    assert "a second item, edited in Confluence</p></li>" in page["storage"]
    assert site.comments[issue["key"]][-1]["body"] == pilot.COMMENT
    held = report.split("| There and back | Held | |")[1].split("\n\n")[0].splitlines()[2:]
    assert all(" | yes | " in line for line in held) and [line.split(" | ")[0].lstrip("| ") for line in held] == [
        "the task is an issue in Jira", "its text is in Jira's markup", "the issue is done",
        "the document is a page in Confluence", "the page holds the text",
        "a comment written in Jira reached the room, as Markdown", "an edit made on the page came back as a proposal",
        "the proposal is the same document with that edit in it"]
    assert "| NO |" not in report and "Jira and Confluence: there and back." in capsys.readouterr().out


def test_the_pilot_says_what_did_not_come_back_from_confluence(github, tmp_path, capsys, monkeypatch):
    site = FakeAtlassian(token="jira-secret-7c1")
    server, url = on_a_port(site.handler)
    for name, value in (("JIRA_URL", url), ("JIRA_EMAIL", site.email), ("JIRA_TOKEN", site.token),
                        ("CONFLUENCE_URL", url + "/wiki")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(pilot, "NOTES", pilot.NOTES.replace("| publish | this page |", "| publish | that page |"))
    monkeypatch.setattr(pilot, "EDIT", ("a second item", "a 2nd item"))
    real = pilot.Confluence.update_page                 # the edit changes more than the pilot meant to change
    monkeypatch.setattr(pilot.Confluence, "update_page", lambda self, i, title, body, n, why: real(
        self, i, title, body.replace("that page", "another page"), n, why))
    try:
        assert run("--new-repo", "agentcollab-pilot", "--coder", "demo", "--reviewer", "demo", "--approve",
                   "--confluence-space", "ENG", "--dir", str(tmp_path / "run"), "--timeout", "120",
                   "--poll", "0.3") == 1
    finally:
        server.shutdown()
    out = capsys.readouterr().out
    assert "NOT PASSED: the task was merged, but with Jira and Confluence this did not hold: the proposal is the " \
           "same document with that edit in it" in out
    report = (tmp_path / "run" / "pilot-report.md").read_text(encoding="utf-8")
    assert "| the proposal is the same document with that edit in it | NO |" in report
    assert "-| publish | that page |\n+| publish | another page |" in report and not site.issues
