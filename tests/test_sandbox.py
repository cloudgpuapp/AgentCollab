"""Per-task Docker sandboxes: safety check, runner, evidence on the hub, gates, worker, MCP tools, CLI.

Most tests use tests/fake_docker.py as the `docker` command so they run anywhere. The ones marked `docker`
start real containers (AGENTCOLLAB_TEST_DOCKER=1; CI runs them)."""

import asyncio
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentcollab import cli, sandbox
from agentcollab.mcp_server import build
from agentcollab.sdk import HubError
from agentcollab.worker import Worker

from .conftest import ADMIN, Background

FAKE = Path(__file__).with_name("fake_docker.py")
COMPOSE = {"services": {"db": {"image": "postgres:17", "ports": ["127.0.0.1::5432"]},
                        "api-mock": {"image": "wiremock/wiremock:3", "ports": ["127.0.0.1:18080:8080"]}}}
SEES_DB = [sys.executable, "-c", "import os; print('db on', os.environ['SANDBOX_DB_PORT'], "
           "'mock on', os.environ['SANDBOX_API_MOCK_PORT_8080'], 'in', os.environ['SANDBOX_PROJECT'])"]


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """The stand-in docker. Returns a function that gives its recorded state (projects still up, calls made)."""
    state = tmp_path / "docker-state.json"
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(state))
    shim = tmp_path / "bin" / ("docker.cmd" if os.name == "nt" else "docker")
    shim.parent.mkdir()
    if os.name == "nt":      # a batch file plays docker.exe
        shim.write_text(f'@"{sys.executable}" "{FAKE}" %*\n', encoding="utf-8")
    else:
        shim.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n", encoding="utf-8")
        shim.chmod(0o755)
    monkeypatch.setenv("AGENTCOLLAB_DOCKER", str(shim))

    def read() -> dict:
        s = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {"projects": {}, "calls": []}
        s["verbs"] = [c[5] for c in s["calls"]]
        return s
    return read


def checkout(tmp_path, compose=None, name="compose.sandbox.yml") -> str:
    d = tmp_path / "checkout"
    d.mkdir(exist_ok=True)
    (d / name).parent.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps(compose if compose is not None else COMPOSE), encoding="utf-8")
    return str(d)


# ---------------------------------------------------------------- the safety check and the settings
def test_compose_files_that_reach_the_host_are_refused(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    resolved = {"services": {
        "ok": {"image": "redis:7", "ports": [{"target": 6379, "published": "6379", "host_ip": "127.0.0.1"},
                                             {"target": 9000, "host_ip": "127.0.0.1"}], "expose": ["7000"],
               "volumes": [{"type": "bind", "source": str(wt / "data"), "target": "/data"},
                           {"type": "volume", "source": "cache", "target": "/cache"}],
               "build": {"context": str(wt / "svc")}},
        "a": {"image": "x", "privileged": True, "network_mode": "host", "pid": "host", "cap_add": ["CAP_SYS_ADMIN"],
              "devices": ["/dev/sda:/dev/sda"], "security_opt": ["seccomp:unconfined"]},
        "b": {"image": "x", "volumes": [{"type": "bind", "source": "/var/run/docker.sock", "target": "/s"},
                                        {"type": "bind", "source": str(tmp_path), "target": "/up"}],
              "build": {"context": "/"}, "ports": [{"target": 5432, "published": "5432"}, {"target": 9000},
                                                   {"target": 80, "published": "8080",
                                                    "host_ip": "0.0.0.0"}]}},  # noqa: S104
        "volumes": {"cache": {}, "host": {"driver_opts": {"type": "none", "o": "bind", "device": "/etc"}}}}
    found = sandbox.problems(resolved, str(wt))
    assert not [p for p in found if p.startswith("service ok")]
    for expected in ("service a is privileged", "service a uses the host's network namespace",
                     "service a uses the host's pid namespace", "service a adds capabilities SYS_ADMIN",
                     "service a maps host devices", "service a switches off seccomp or AppArmor",
                     "service b mounts /var/run/docker.sock from outside the checkout",
                     f"service b mounts {tmp_path} from outside the checkout",
                     "service b builds from /, outside the checkout",
                     "service b publishes container port 5432 on every network interface",
                     "service b publishes container port 9000 on every network interface",   # also a random host port
                     "service b publishes container port 80 on every network interface",
                     "volume host is bound to the host path /etc"):
        assert any(expected in p for p in found), (expected, found)
    assert len(found) == 13
    assert sandbox.problems({"services": {"db": {"image": "postgres:17"}}}, str(wt)) == []
    assert sandbox.project_name("Siemens RAG/2", 7) == "ac-siemens-rag-2-t7"


def test_settings_are_validated(admin, agent):
    admin.create_workspace("app", "mahi80/app")
    ws = admin.workspace_settings("app", sandbox={"test": "pytest -q 'tests/it one'", "required": 1, "timeout": 5})
    assert ws["sandbox"] == {"test": ["pytest", "-q", "tests/it one"], "required": True, "verify": False,
                             "timeout": 10, "up_timeout": 300}
    for bad in ({"compose": "../other/compose.yml"}, {"compose": "/etc/compose.yml"}, {"test": [1, 2]},
                {"service": "db; rm -rf /"}, {"timeout": "soon"}):
        with pytest.raises(HubError, match="400"):
            admin.workspace_settings("app", sandbox=bad)
    assert admin.workspace_settings("app", sandbox={})["sandbox"] == {}
    with pytest.raises(HubError, match="403"):
        agent("codex", "codex-cli").workspace_settings("app", sandbox={"test": "true"})


# ---------------------------------------------------------------- one run, start to finish
def test_a_run_starts_tests_records_and_removes(tmp_path, docker):
    wt = checkout(tmp_path)
    rec = sandbox.run_once(wt, {"test": SEES_DB}, "app", 7)
    assert rec["status"] == "passed" and rec["services"] == ["db (running)", "api-mock (running)"]
    assert "db on 49001 mock on 18080 in ac-app-t7" in rec["output"] and rec["logs"] == ""
    d = docker()
    assert d["verbs"][:2] == ["config", "up"] and d["verbs"][-1] == "down" and d["projects"] == {}
    assert d["calls"][1][:5] == ["compose", "-p", "ac-app-t7", "-f", "compose.sandbox.yml"]
    assert d["calls"][-1][5:] == ["down", "-v", "--remove-orphans", "--timeout", "5"]   # volumes go too

    failing = sandbox.run_once(wt, {"test": [sys.executable, "-c", "import sys; print('2 failed'); sys.exit(1)"]},
                               "app", 8)
    assert failing["status"] == "failed" and "2 failed" in failing["output"] and "db is ready" in failing["logs"]
    assert docker()["projects"] == {}

    inside = sandbox.run_once(wt, {"test": ["pytest", "-q"], "service": "db"}, "app", 9)
    assert inside["status"] == "passed" and inside["command"] == "docker compose exec db pytest -q"
    assert "ran in db: pytest -q" in inside["output"]
    assert sandbox.run_once(wt, {"test": ["FAIL"], "service": "db"}, "app", 9)["status"] == "failed"
    assert sandbox.run_once(wt, {}, "app", 10)["output"].startswith("(no test command")    # healthy start is the test
    assert sandbox.run_once(wt, {"test": ["no-such-tool-here"]}, "app", 11)["status"] == "failed"
    garbled = sandbox.run_once(wt, {"test": [sys.executable, "-c",          # bytes that are no text at all
                                             "import sys; sys.stdout.buffer.write(b'\\xff\\xfe 3 passed')"]}, "app", 12)
    assert garbled["status"] == "passed" and garbled["output"].endswith("\ufffd\ufffd 3 passed")

    gated = checkout(tmp_path, {"services": {"db": {"image": "postgres:17"}, "tests": {
        "image": "python:3.12", "healthcheck": {"test": ["CMD", "python", "ready.py"]}}}})
    # a service with a healthcheck is recorded by its health: the run began after it reported healthy
    assert sandbox.run_once(gated, {}, "app", 12)["services"] == ["db (running)", "tests (healthy)"]


def test_a_licence_only_the_operator_can_accept_is_asked_for_by_name(tmp_path, docker, monkeypatch):
    needs = {"services": {"bus": {"image": "mcr.microsoft.com/azure-messaging/servicebus-emulator", "environment": {
        "ACCEPT_EULA": "${ACCEPT_EULA:?set ACCEPT_EULA=Y once you have read the licence terms}"}}}}
    wt = checkout(tmp_path, needs)
    monkeypatch.delenv("ACCEPT_EULA", raising=False)
    rec = sandbox.run_once(wt, {}, "app", 13)
    assert rec["status"] == "error" and docker()["projects"] == {}
    assert "needs a variable in the environment the sandbox is started from: ACCEPT_EULA is missing a value: " \
           "set ACCEPT_EULA=Y once you have read the licence terms" in rec["output"]
    assert "up" not in docker()["verbs"]                                 # nothing was started without it
    monkeypatch.setenv("ACCEPT_EULA", "Y")                               # the operator's decision, in their shell
    assert sandbox.run_once(wt, {}, "app", 14)["status"] == "passed"


def test_a_docker_that_cannot_be_run_is_an_outcome_not_a_crash(tmp_path, monkeypatch):
    wt = checkout(tmp_path)
    broken = tmp_path / "not-docker"
    broken.write_text("this is not a program", encoding="utf-8")
    broken.chmod(0o644)
    monkeypatch.setenv("AGENTCOLLAB_DOCKER", str(broken))
    rec = sandbox.run_once(wt, {"test": SEES_DB}, "app", 15)
    assert rec["status"] == "error" and "Docker is not available on this machine" in rec["output"]
    monkeypatch.setenv("AGENTCOLLAB_DOCKER", str(tmp_path / "nowhere" / "docker"))
    assert "not found" in sandbox.run_once(wt, {"test": SEES_DB}, "app", 16)["output"]


def test_what_cannot_start_is_reported_and_cleaned_up(tmp_path, docker, monkeypatch):
    refused = checkout(tmp_path, {"services": {"db": {"image": "postgres:17", "privileged": True,
                                                      "volumes": ["/var/run/docker.sock:/var/run/docker.sock"]}}})
    rec = sandbox.run_once(refused, {"test": SEES_DB}, "app", 1)
    assert rec["status"] == "error" and "service db is privileged" in rec["output"]
    assert "mounts /var/run/docker.sock from outside the checkout" in rec["output"]
    assert docker()["verbs"] == ["config"]                       # refused before anything was started

    sick = checkout(tmp_path, {"services": {"db": {"image": "postgres:17", "x-unhealthy": True}}})
    rec = sandbox.run_once(sick, {"test": SEES_DB}, "app", 2)
    assert rec["status"] == "error" and "did not come up healthy" in rec["output"] and "is unhealthy" in rec["output"]
    assert docker()["verbs"][-1] == "down" and docker()["projects"] == {}     # half-started containers are removed

    (Path(sick) / "compose.sandbox.yml").write_text("{not a compose file", encoding="utf-8")
    assert "not a valid compose file" in sandbox.run_once(sick, {}, "app", 3)["output"]
    (Path(sick) / "compose.sandbox.yml").unlink()
    assert "no sandbox compose file" in sandbox.run_once(sick, {}, "app", 4)["output"]
    elsewhere = checkout(tmp_path, name="deploy/sandbox.yml")
    rec = sandbox.run_once(elsewhere, {"compose": "deploy/sandbox.yml", "test": SEES_DB}, "app", 5)
    assert rec["status"] == "passed"

    monkeypatch.setenv("AGENTCOLLAB_DOCKER", str(tmp_path / "no-docker-here"))
    rec = sandbox.run_once(checkout(tmp_path), {"test": SEES_DB}, "app", 6)
    assert rec["status"] == "error" and "Docker is not available on this machine" in rec["output"]


# ---------------------------------------------------------------- evidence on the hub, and the gates
def test_a_project_can_require_a_passing_run(admin, agent, fake_github):
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": "pytest -q", "required": True}, pre_push_review=False)
    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    reviewer = agent("qwen", "qwen-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add export")
    dev.claim(task_id=t["id"])
    for attempt in (lambda: dev.open_pr(t["id"]), lambda: dev.mr(t["id"], "diff --git a/x b/x\n+1\n")):
        with pytest.raises(HubError, match="no sandbox run yet"):
            attempt()
    with pytest.raises(HubError, match="403"):
        reviewer.sandbox_report(t["id"], "passed", "pytest -q")              # not somebody else's task
    dev.sandbox_report(t["id"], "failed", "pytest -q", ["db (running)"], "1 failed", "db-1 | FATAL")
    with pytest.raises(HubError, match="the latest sandbox run failed"):
        dev.open_pr(t["id"])
    with pytest.raises(HubError, match="400"):
        dev.sandbox_report(t["id"], "splendid")
    dev.sandbox_report(t["id"], "passed", "pytest -q", ["db (running)"], "12 passed", duration=41.5)
    assert dev.open_pr(t["id"])["pr_number"] == 1

    review = [x for x in admin.tasks() if x["kind"] == "review"][0]
    reviewer.claim(task_id=review["id"])
    shown = reviewer.diff(review["id"])["sandbox"]              # the reviewer sees the run next to the diff
    assert shown["status"] == "passed" and shown["output"] == "12 passed" and shown["agent"] == "codex"
    assert [r["status"] for r in admin.sandbox_runs(t["id"])] == ["passed", "failed"]
    assert any("🧪✅ sandbox passed for task" in m["text"] for m in admin.messages("app", limit=50))
    reviewer.review(review["id"], "approve", "ok")
    assert admin.gates(t["id"])["blockers"] == []
    dev.sandbox_report(t["id"], "failed", "pytest -q", [], "regression")     # e.g. a fix pushed later broke it
    assert admin.gates(t["id"])["blockers"] == ["the latest sandbox run failed"]

    other = admin.create_workspace("lib", "mahi80/lib", ci_required=False)   # not required elsewhere
    t2 = admin.create_task("lib", "No sandbox here")
    dev2 = agent("gemini", "gemini-cli", ["code"], workspaces=["lib"])
    dev2.claim(task_id=t2["id"])
    assert dev2.open_pr(t2["id"])["pr_number"] == 2 and other["sandbox"] == {}


# ---------------------------------------------------------------- the worker runs it around the agent's work
def git_project(tmp_path, monkeypatch, files: dict) -> Path:
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(k, v)
    remote, main = tmp_path / "remote.git", tmp_path / "app"

    def run(*a, cwd=None):
        subprocess.run(a, cwd=cwd, check=True, capture_output=True)
    run("git", "init", "--bare", "-b", "main", str(remote))
    run("git", "clone", str(remote), str(main))
    # these tests compare files byte for byte: a machine-wide core.autocrlf (usual on Windows) must not rewrite them
    run("git", "config", "core.autocrlf", "false", cwd=main)
    for name, text in files.items():
        (main / name).write_bytes(text.encode())
    run("git", "add", "-A", cwd=main)
    run("git", "commit", "-m", "init", cwd=main)
    run("git", "push", "origin", "main", cwd=main)
    return main


def test_worker_runs_the_sandbox_around_the_agent_and_the_reviewer_sees_it(tmp_path, monkeypatch, admin, agent, docker):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE), "README.md": "app\n"})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    # the project's test passes only once the fix exists: the first agent run forgets it
    check = [sys.executable, "-c", "import os,sys; print('port', os.environ['SANDBOX_DB_PORT']); "
             "sys.exit(0 if os.path.exists('fixed.txt') else 3)"]
    admin.workspace_settings("app", sandbox={"test": check, "required": True})
    prompts = tmp_path / "prompts.log"
    coder_cli = [sys.executable, "-c",
                 "import os,sys; p=sys.argv[1]; open(sys.argv[2],'a').write(p+'\\n=====\\n'); "
                 "open('export.py','w').write('x=1\\n'); "
                 "open('saw_port.txt','w').write(os.environ.get('SANDBOX_DB_PORT','none')); "
                 "'sandbox run did not pass' in p and open('fixed.txt','w').write('ok'); print('done')",
                 "{prompt}", str(prompts)]
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    w = Worker(client=coder, command=coder_cli, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None)
    t = admin.create_task("app", "Add export", requires=["code"])
    w.step(wait=0)

    task = admin.task(t["id"])
    assert task["status"] == "review" and task["pr_number"] == 1, task["result"]
    runs = admin.sandbox_runs(t["id"])
    assert [r["status"] for r in runs] == ["passed", "failed"]          # failed, the agent fixed it, passed
    assert runs[0]["services"] == ["db (running)", "api-mock (running)"] and "port 4900" in runs[0]["output"]
    said = prompts.read_text(encoding="utf-8").split("\n=====\n")
    assert "A Docker sandbox for this task is running" in said[0] and "container port 5432 → 127.0.0.1:4900" in said[0]
    assert "sandbox run did not pass" in said[1] and "db is ready" in said[1]      # the fix prompt has the logs
    wt = next(Path(tmp_path).glob(".app-worktrees/*"))
    assert (wt / "saw_port.txt").read_text(encoding="utf-8").startswith("4900")   # the agent could reach the sandbox
    d = docker()
    assert d["projects"] == {} and d["verbs"].count("down") == 1 and d["verbs"].count("up") == 3
    assert {c[2] for c in d["calls"]} == {f"ac-app-t{t['id']}"}         # this task's own compose project

    review_prompt = tmp_path / "review.log"
    approve = [sys.executable, "-c", "import sys; open(sys.argv[2],'w').write(sys.argv[1]); "
               "print('ok'); print('VERDICT: APPROVE')", "{prompt}", str(review_prompt)]
    Worker(client=reviewer, command=approve, workspace="app", poll_wait=0, log=lambda *_: None).step(wait=0)
    seen = review_prompt.read_text(encoding="utf-8")
    assert "Sandbox run recorded by the author's worker (not written by the model): PASSED" in seen
    assert "db (running), api-mock (running)" in seen and admin.task(t["id"])["status"] == "approved"


def test_worker_does_not_open_a_pr_for_a_change_that_fails_in_the_sandbox(tmp_path, monkeypatch, admin, agent, docker):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE)})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": [sys.executable, "-c", "import sys; sys.exit(1)"]})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    cli_ = [sys.executable, "-c", "open('export.py','w').write('x=1\\n'); print('done')", "{prompt}"]
    w = Worker(client=coder, command=cli_, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None)
    t = admin.create_task("app", "Add export", requires=["code"])
    w.step(wait=0)
    task = admin.task(t["id"])
    assert task["status"] == "open" and task["pr_number"] is None and "sandbox run failed" in task["progress"]
    assert [r["status"] for r in admin.sandbox_runs(t["id"])] == ["failed", "failed"]   # one fix attempt, then stop
    assert docker()["projects"] == {}


def test_without_docker_work_goes_on_unless_the_project_requires_the_sandbox(tmp_path, monkeypatch, admin, agent):
    monkeypatch.setenv("AGENTCOLLAB_DOCKER", str(tmp_path / "no-docker-here"))
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE)})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": ["true"]})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    cli_ = [sys.executable, "-c", "open('export.py','w').write('x=1\\n'); print('done')", "{prompt}"]
    w = Worker(client=coder, command=cli_, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None)
    t = admin.create_task("app", "Add export", requires=["code"])
    w.step(wait=0)
    assert admin.task(t["id"])["status"] == "review"                    # optional sandbox: the PR still opens…
    runs = admin.sandbox_runs(t["id"])
    assert len(runs) == 1 and runs[0]["status"] == "error" and "Docker is not available" in runs[0]["output"]

    admin.workspace_settings("app", sandbox={"test": ["true"], "required": True})
    t2 = admin.create_task("app", "Add import", requires=["code"])
    w.step(wait=0)
    task = admin.task(t2["id"])                                         # …required: no evidence, no PR
    assert task["pr_number"] is None and "Docker is not available" in task["progress"]


# ---------------------------------------------------------------- the reviewer runs the change itself
WHERE = [sys.executable, "-c", "import os; p = os.environ['SANDBOX_PROJECT']; "
         "print('ran in', p, '| export.py', 'present' if os.path.exists('export.py') else 'missing')"]
WRITE = [sys.executable, "-c", "open('export.py','w').write('x=1\\n'); print('done')", "{prompt}"]


def approving_reviewer(tmp_path) -> tuple[list, Path]:
    seen = tmp_path / "review-prompt.log"
    return [sys.executable, "-c", "import sys; open(sys.argv[2],'w').write(sys.argv[1]); print('fine')\n"
            "print('VERDICT: APPROVE')", "{prompt}", str(seen)], seen


def test_the_reviewer_runs_the_pull_request_in_its_own_sandbox(tmp_path, monkeypatch, admin, agent, docker):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE)})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": WHERE, "required": True, "verify": True})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add export", requires=["code"])
    Worker(client=coder, command=WRITE, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    assert admin.task(t["id"])["status"] == "review"
    assert admin.gates(t["id"])["blockers"] == ["review not approved",
                                                "no sandbox run by the reviewer since the author's last run"]
    review = [x for x in admin.tasks() if x["kind"] == "review"][0]
    reviewer.claim(task_id=review["id"])
    with pytest.raises(HubError, match="the reviewer runs the change in a sandbox before approving"):
        reviewer.review(review["id"], "approve", "looks fine to me")      # reading the diff is not enough here
    reviewer.complete(review["id"], "handing back", "open")

    cmd, seen = approving_reviewer(tmp_path)
    Worker(client=reviewer, command=cmd, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    runs = admin.sandbox_runs(t["id"])
    assert [(r["purpose"], r["agent"], r["status"]) for r in runs] == [("review", "claude-code", "passed"),
                                                                       ("work", "qwen", "passed")]
    head = subprocess.run(["git", "rev-parse", f"origin/{admin.task(t['id'])['branch']}"], cwd=main,
                          capture_output=True, text=True, check=True).stdout.strip()
    assert runs[0]["commit_sha"] == head                         # what was tested is the pull request's head
    assert f"ran in ac-app-t{t['id']}-review | export.py present" in runs[0]["output"]   # its own compose project
    assert "You then ran the change yourself in a fresh sandbox: PASSED" in seen.read_text(encoding="utf-8")
    assert admin.task(t["id"])["status"] == "approved" and admin.gates(t["id"])["blockers"] == []
    shown = reviewer.diff(review["id"])
    assert shown["sandbox"]["agent"] == "qwen" and shown["sandbox_review"]["agent"] == "claude-code"
    worktrees = subprocess.run(["git", "worktree", "list"], cwd=main, capture_output=True, text=True).stdout
    assert "verify-t" not in worktrees and docker()["projects"] == {}       # nothing of the check is left behind
    assert admin.progress("app")["sandbox"] == {"runs": 2, "passed": 2, "failed": 0, "error": 0, "by_reviewers": 1}


def test_a_change_that_fails_for_the_reviewer_is_sent_back_whatever_the_model_says(tmp_path, monkeypatch, admin,
                                                                                    agent, docker):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE)})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    works_on_my_machine = [sys.executable, "-c", "import os, sys; mine = not os.environ['SANDBOX_PROJECT']"
                           ".endswith('-review'); print('ok' if mine else 'connection refused: cache'); "
                           "sys.exit(0 if mine else 1)"]
    admin.workspace_settings("app", sandbox={"test": works_on_my_machine, "verify": True})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add export", requires=["code"])
    Worker(client=coder, command=WRITE, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    cmd, seen = approving_reviewer(tmp_path)                               # the model would approve
    Worker(client=reviewer, command=cmd, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    task = admin.task(t["id"])
    assert task["status"] == "changes_requested" and task["review_verdict"] == "changes"
    assert "your verdict is CHANGES" in seen.read_text(encoding="utf-8")
    fix = [x for x in admin.tasks() if x["kind"] == "fix"][0]
    assert "did not pass in the reviewer's own sandbox run (failed)" in fix["detail"]
    assert "connection refused: cache" in fix["detail"]                     # the author gets the failing output


def test_a_reviewer_that_cannot_run_the_sandbox_does_not_approve(tmp_path, monkeypatch, admin, agent, docker):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE)})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": WHERE, "verify": True})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add export", requires=["code"])
    Worker(client=coder, command=WRITE, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    cmd, _ = approving_reviewer(tmp_path)
    Worker(client=reviewer, command=cmd, workspace="app", poll_wait=0, log=lambda *_: None).step(0)   # no --repo
    review = [x for x in admin.tasks() if x["kind"] == "review"][0]
    assert review["status"] == "blocked" and "started without --repo" in review["result"]
    assert admin.task(t["id"])["status"] == "review"
    assert admin.sandbox_runs(t["id"])[0]["status"] == "error"

    # a person at a terminal can be the independent check: the pull request is fetched and run for them
    with pytest.raises(SystemExit) as done:
        cli.main(["--url", coder.url, "--token", ADMIN, "sandbox", "app", "--run", str(t["id"]), "--as-reviewer",
                  "--repo", str(main)])
    assert done.value.code == 0
    mine = admin.sandbox_runs(t["id"])[0]
    assert (mine["purpose"], mine["agent"], mine["status"]) == ("review", "mahi", "passed") and mine["commit_sha"]
    assert "no sandbox run by the reviewer" not in " ".join(admin.gates(t["id"])["blockers"])


def test_the_reviewer_tests_an_internal_merge_request_before_anything_is_pushed(tmp_path, monkeypatch, admin, agent,
                                                                                docker, fake_github):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE)})
    remote = fake_github.git_dir = tmp_path / "remote.git"
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", pre_push_review=True, sandbox={"test": WHERE, "required": True, "verify": True})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add export", requires=["code"])
    author = Worker(client=coder, command=WRITE, repo=str(main), workspace="app", poll_wait=0, mr_poll=0.2,
                    mr_wait=30, log=lambda *_: None)
    seen = {}

    def review_when_raised():
        for _ in range(400):
            if admin.task(t["id"])["status"] == "mr_review":
                break
            time.sleep(0.05)
        seen["remote_before"] = subprocess.run(["git", "ls-remote", "--heads", str(remote)], capture_output=True,
                                               text=True, check=True).stdout
        cmd, _ = approving_reviewer(tmp_path)
        Worker(client=reviewer, command=cmd, repo=str(main), workspace="app", poll_wait=0,
               log=lambda *_: None).step(0)
        seen["runs"] = admin.sandbox_runs(t["id"])

    reviewing = Background(review_when_raised)
    author.step(0)
    reviewing.finish()
    assert "agent/qwen" not in seen["remote_before"]                       # nothing was on the remote yet…
    mine = seen["runs"][0]
    assert (mine["purpose"], mine["agent"], mine["status"], mine["commit_sha"]) == ("review", "claude-code", "passed",
                                                                                   None)
    assert f"ran in ac-app-t{t['id']}-review | export.py present" in mine["output"]   # …the diff was applied and run
    done = admin.task(t["id"])
    assert done["status"] == "approved" and done["pr_number"] == 1         # approved in the hub, then pushed
    assert docker()["projects"] == {}


PICTURE = bytes(range(256)) * 8
DIGEST = [sys.executable, "-c", "import hashlib\nfor n in ('logo.png', 'notes.txt', 'app.py'):\n"
          "    print(n, hashlib.sha256(open(n, 'rb').read()).hexdigest()[:16])"]


def digests(files: dict) -> str:
    import hashlib
    return "".join(f"{n} {hashlib.sha256(files[n]).hexdigest()[:16]}\n" for n in ("logo.png", "notes.txt", "app.py"))


def test_the_reviewer_runs_exactly_the_authors_files_picture_and_crlf_included(tmp_path, monkeypatch, admin, agent,
                                                                              docker, fake_github):
    """As text (v0.7) this change never reached the reviewer's sandbox: a picture, CRLF line ends, text that is not
    UTF-8 and a hunk whose last line is blank each made `git apply` refuse it."""
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE), "app.py": "a\nb\nc\n\n"})
    fake_github.git_dir = tmp_path / "remote.git"
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", pre_push_review=True, sandbox={"test": DIGEST, "required": True, "verify": True})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    after = {"logo.png": PICTURE, "notes.txt": b"caf\xe9\r\nau lait\r\n", "app.py": b"a\nb\nC\n\n"}
    write = [sys.executable, "-c", f"for n, c in {after!r}.items(): open(n, 'wb').write(c)\nprint('done')", "{prompt}"]
    t = admin.create_task("app", "Add the logo", requires=["code"])
    author = Worker(client=coder, command=write, repo=str(main), workspace="app", poll_wait=0, mr_poll=0.2,
                    mr_wait=30, log=lambda *_: None)
    cmd, prompt = approving_reviewer(tmp_path)

    def review_when_raised():
        for _ in range(400):
            if admin.task(t["id"])["status"] == "mr_review":
                break
            time.sleep(0.05)
        Worker(client=reviewer, command=cmd, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)

    reviewing = Background(review_when_raised)
    author.step(0)
    reviewing.finish()
    theirs, mine = [next(r for r in admin.sandbox_runs(t["id"]) if r["purpose"] == p) for p in ("work", "review")]
    assert (mine["status"], mine["agent"]) == ("passed", "claude-code"), mine["output"]
    assert mine["output"] == theirs["output"] == digests(after)            # the same bytes on both sides
    read = prompt.read_text(encoding="utf-8")
    assert "Binary file (contents not shown)" in read and "literal " not in read and "+C" in read
    done = admin.task(t["id"])
    assert done["status"] == "approved" and done["pr_number"] == 1
    assert admin.diff(t["id"], source="mr")["has_patch"] is False          # pushed: the branch is the change now
    assert docker()["projects"] == {}


def test_the_author_stops_waiting_for_a_review_that_does_not_come(tmp_path, monkeypatch, admin, agent):
    main = git_project(tmp_path, monkeypatch, {"app.py": "a\n"})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", pre_push_review=True)
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add export", requires=["code"])
    started = time.monotonic()
    Worker(client=coder, command=WRITE, repo=str(main), workspace="app", poll_wait=0, mr_poll=0.05, mr_wait=0.5,
           log=lambda *_: None).step(0)
    assert time.monotonic() - started < 30
    waiting = admin.task(t["id"])
    assert waiting["status"] == "mr_review" and waiting["pr_number"] is None   # still to be reviewed, nothing pushed


def test_a_change_git_cannot_read_ends_the_task_with_the_reason(tmp_path, monkeypatch, admin, agent):
    from agentcollab import gitutil
    main = git_project(tmp_path, monkeypatch, {"app.py": "a\n"})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", pre_push_review=True)
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add export", requires=["code"])

    def broken(wt, base):
        raise RuntimeError("git diff: fatal: bad revision 'origin/main...HEAD'")
    monkeypatch.setattr(gitutil, "branch_patch", broken)
    Worker(client=coder, command=WRITE, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    done = admin.task(t["id"])
    assert done["status"] == "failed" and "could not read the change for a merge request" in done["result"]
    assert "bad revision" in done["result"] and not [x for x in admin.tasks() if x["kind"] == "review"]


def test_a_merge_request_that_came_as_text_says_why_it_cannot_be_run(tmp_path, monkeypatch, admin, agent, docker):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE), "app.py": "a\n"})
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=main, capture_output=True, text=True, check=True).stdout
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": WHERE, "verify": True})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add the logo", requires=["code"])
    coder.claim(task_id=t["id"])
    as_text = ("diff --git a/logo.png b/logo.png\nnew file mode 100644\nindex 0000000..1111111\n"
               "Binary files /dev/null and b/logo.png differ\n")
    coder.mr(t["id"], as_text, "a logo, pasted as text", base.strip())
    cmd, _ = approving_reviewer(tmp_path)
    Worker(client=reviewer, command=cmd, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    mine = admin.sandbox_runs(t["id"])[0]
    assert mine["status"] == "error" and "came as text only" in mine["output"] and "binary files" in mine["output"]
    assert admin.task(t["id"])["status"] == "claimed" and not admin.task(t["id"])["mr_approved"]   # sent back
    assert docker()["calls"] == []                                          # nothing was started for it

    # the same kind of change as plain text still runs: an older worker keeps working with a newer hub
    coder.mr(t["id"], "diff --git a/export.py b/export.py\nnew file mode 100644\n--- /dev/null\n+++ b/export.py\n"
                      "@@ -0,0 +1 @@\n+x = 1\n", "text that applies", base.strip())
    Worker(client=reviewer, command=cmd, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    assert admin.sandbox_runs(t["id"])[0]["status"] == "passed" and admin.task(t["id"])["mr_approved"]


def test_a_desktop_app_raises_a_merge_request_from_its_checkout_and_another_runs_it(tmp_path, monkeypatch, admin,
                                                                                   agent, docker):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE), "app.py": "a\nb\nc\n\n"})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": DIGEST, "verify": True})
    coder = agent("cursor", "cursor", ["code"], workspaces=["app"])
    reviewer = agent("claude", "claude-desktop", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add the logo", requires=["code"])
    coder.claim(task_id=t["id"])
    after = {"logo.png": PICTURE, "notes.txt": b"one\r\ntwo\r\n", "app.py": b"a\nb\nC\n\n"}

    async def call(server, name, **args):
        res = await server.call_tool(name, args)
        if isinstance(res, tuple):
            res = res[0]
        return getattr(res, "content", res)[0].text

    async def run():
        theirs, mine = build(coder), build(reviewer)
        nothing = await call(theirs, "submit_internal_mr", task_id=t["id"], summary="logo", path=str(main))
        assert "empty diff" in nothing                                      # nothing committed on the branch yet
        elsewhere = await call(theirs, "submit_internal_mr", task_id=t["id"], summary="logo", path=str(tmp_path))
        assert "could not read the change from" in elsewhere
        subprocess.run(["git", "checkout", "-q", "-b", "logo"], cwd=main, check=True)
        for name, content in after.items():
            (main / name).write_bytes(content)
        subprocess.run(["git", "add", "-A"], cwd=main, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "logo"], cwd=main, check=True)
        raised = await call(theirs, "submit_internal_mr", task_id=t["id"], summary="logo", path=str(main))
        assert '"status": "mr_review"' in raised
        with pytest.raises(SystemExit) as by_hand:                         # a person at a terminal runs it as well
            cli.main(["--url", coder.url, "--token", ADMIN, "sandbox", "app", "--run", str(t["id"]),
                      "--as-reviewer", "--repo", str(main)])
        person = admin.sandbox_runs(t["id"])[0]
        assert by_hand.value.code == 0 and (person["agent"], person["output"]) == ("mahi", digests(after))
        review = [x for x in admin.tasks() if x["kind"] == "review"][0]
        reviewer.claim(task_id=review["id"])
        read = await call(mine, "get_pr_diff", task_id=review["id"])
        assert "Binary file (contents not shown)" in read and "+C" in read and "literal " not in read
        ran = await call(mine, "sandbox_verify", review_task_id=review["id"], path=str(main))
        assert "your sandbox run passed" in ran and digests(after) in ran
        await call(mine, "submit_review", task_id=review["id"], verdict="approve", comments="ran it myself")
    asyncio.run(run())
    assert admin.task(t["id"])["mr_approved"]
    assert subprocess.run(["git", "status", "--porcelain"], cwd=main, capture_output=True, text=True,
                          check=True).stdout == ""                          # the author's checkout was not touched


# ---------------------------------------------------------------- the orchestrator watches the runs
def test_the_orchestrator_pauses_a_task_whose_sandbox_keeps_failing(admin, agent):
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": "pytest -q", "required": True, "verify": True},
                             policy={"max_sandbox_failures": 2})
    boss = agent("claude-desktop", "claude-desktop", ["orchestrate"], workspaces=["app"])
    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add export")
    dev.claim(task_id=t["id"])
    brief = dev.brief(task_id=t["id"])
    assert "## Sandbox" in brief and "Test command: `pytest -q`" in brief
    assert "A passing run is required" in brief and "The reviewer runs the change in its own sandbox" in brief

    refused = "the sandbox compose file was refused: service db is privileged"
    dev.sandbox_report(t["id"], "error", output=refused)
    task = admin.task(t["id"])
    assert task["status"] == "claimed"                                     # a finding, the agent may still fix it
    assert [(v["rule"], v["severity"]) for v in task["violations"]] == [("sandbox-file", "warn")]
    assert any("⚠️ Orchestrator (sandbox)" in m["text"] and "service db is privileged" in m["text"]
               for m in admin.messages("app", limit=50))

    dev.sandbox_report(t["id"], "failed", "pytest -q", output="collected 3 items\n1 failed, 2 passed")
    task = admin.task(t["id"])
    assert task["status"] == "blocked"                                     # two in a row: stop and ask a person
    assert [v["rule"] for v in task["violations"]] == ["sandbox"]
    assert "2 sandbox runs in a row did not pass; the last said: 1 failed, 2 passed" in task["violations"][0]["detail"]
    pending = [a for a in admin.approvals("pending") if a["kind"] == "policy"]
    assert len(pending) == 1 and pending[0]["task_id"] == t["id"]
    assert any("🛑 Orchestrator paused task" in m["text"] and "(sandbox)" in m["text"]
               for m in admin.messages("app", limit=50))
    assert boss.me()["name"] == "claude-desktop"

    admin.decide(pending[0]["id"], False, "fix the fixture first")         # sent back; a pass clears the finding
    dev2 = admin.task(t["id"])
    assert dev2["status"] in ("open", "claimed", "blocked")
    admin.sandbox_report(t["id"], "passed", "pytest -q", output="3 passed")
    assert admin.task(t["id"])["violations"] == []
    assert admin.progress("app")["sandbox"] == {"runs": 3, "passed": 1, "failed": 1, "error": 1, "by_reviewers": 0}


def test_a_paused_task_stops_the_worker_instead_of_burning_another_attempt(tmp_path, monkeypatch, admin, agent, docker):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE)})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": [sys.executable, "-c", "raise SystemExit(1)"]},
                             policy={"max_sandbox_failures": 1})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    calls = tmp_path / "calls.log"
    cli_ = [sys.executable, "-c", "import sys; open(sys.argv[2],'a').write('run\\n'); "
            "open('export.py','w').write('x=1\\n'); print('done')", "{prompt}", str(calls)]
    t = admin.create_task("app", "Add export", requires=["code"])
    Worker(client=coder, command=cli_, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    task = admin.task(t["id"])
    assert task["status"] == "blocked" and task["pr_number"] is None
    assert calls.read_text(encoding="utf-8").count("run") == 1             # no fix attempt after the pause
    assert len(admin.sandbox_runs(t["id"])) == 1 and docker()["projects"] == {}


# ---------------------------------------------------------------- desktop agents (MCP) and the terminal
def test_mcp_sandbox_tools_and_cli(tmp_path, hub, admin, agent, docker, capsys):
    wt = checkout(tmp_path)
    admin.create_workspace("app", "mahi80/app")
    cli.main(["--url", hub, "--token", ADMIN, "sandbox", "app", "--test", shlex.join([sys.executable, "-c", "pass"]),
              "--required", "on"])
    assert json.loads(capsys.readouterr().out)["required"] is True
    claude = agent("claude", "claude-desktop", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add export")
    claude.claim(task_id=t["id"])
    server = build(claude)

    async def call(name, **args):
        res = await server.call_tool(name, args)
        if isinstance(res, tuple):
            res = res[0]
        return getattr(res, "content", res)[0].text

    async def run():
        assert {"sandbox_up", "sandbox_run", "sandbox_down", "twin_status", "twin_sync"} <= {
            x.name for x in await server.list_tools()}
        up = await call("sandbox_up", task_id=t["id"], path=wt)
        assert f"sandbox ac-app-t{t['id']} is up" in up and "SANDBOX_DB_PORT" in up
        assert list(docker()["projects"]) == [f"ac-app-t{t['id']}"]
        assert "removed" in await call("sandbox_down", task_id=t["id"], path=wt)
        assert docker()["projects"] == {}
        assert "sandbox run passed" in await call("sandbox_run", task_id=t["id"], path=wt)
        assert "no sandbox compose file" in await call("sandbox_up", task_id=t["id"], path=str(tmp_path))
        assert json.loads(await call("twin_status", workspace="app"))["jira"] == {"connected": False, "site": ""}
        assert "error" in await call("twin_sync", workspace="app")       # not connected: says so, does not crash
    asyncio.run(run())
    assert admin.sandbox_runs(t["id"])[0]["agent"] == "claude"
    assert claude.open_pr is not None and admin.gates(t["id"])["blockers"][0] == "no pull request yet"

    capsys.readouterr()
    with pytest.raises(SystemExit) as done:
        cli.main(["--url", hub, "--token", ADMIN, "sandbox", "app", "--run", str(t["id"]), "--repo", wt])
    assert done.value.code == 0 and "sandbox run passed" in capsys.readouterr().out
    cli.main(["--url", hub, "--token", ADMIN, "sandbox", "app", "--up-timeout", "900", "--timeout", "1200"])
    slow = json.loads(capsys.readouterr().out)
    assert (slow["up_timeout"], slow["timeout"]) == (900, 1200) == tuple(
        admin.workspaces()[0]["sandbox"][k] for k in ("up_timeout", "timeout"))
    cli.main(["--url", hub, "--token", ADMIN, "sandbox", "app", "--off"])
    assert "no sandbox configured" in capsys.readouterr().out
    cli.main(["--url", hub, "--token", ADMIN, "twin", "app"])
    assert "not connected" in capsys.readouterr().out


def test_starters_ship_with_the_package_and_copy_into_a_checkout(tmp_path, hub, admin, agent, docker, capsys):
    known = sandbox.starters()
    assert set(known) == {"app", "azure", "azure-messaging", "aws", "gcp"}
    for name, meta in known.items():
        assert {"compose.sandbox.yml", "sandbox/check.py", "sandbox/requirements.txt"} <= set(meta["files"]), name
        assert meta["service"] == "tests" and meta["test"][0] == "sh" and meta["description"]
        text = (sandbox.STARTERS / name / "compose.sandbox.yml").read_text(encoding="utf-8")
        assert "privileged" not in text and "docker.sock" not in text and "ports:" not in text   # nothing published
    # Microsoft's messaging emulators have licence terms: the starter names them and never accepts them itself
    messaging = (sandbox.STARTERS / "azure-messaging" / "compose.sandbox.yml").read_text(encoding="utf-8")
    assert "${ACCEPT_EULA:?set ACCEPT_EULA=Y once you have read" in messaging
    assert not re.search(r"ACCEPT_EULA:\s*[\"']?[Yy]", messaging)
    assert messaging.count("EMULATOR_EULA") == 2 and "mssql/server" in messaging
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "compose.sandbox.yml").write_text("# mine\n", encoding="utf-8")
    done = sandbox.init_starter("azure", str(repo))
    assert done["kept"] == ["compose.sandbox.yml"]
    assert (repo / "compose.sandbox.yml").read_text(encoding="utf-8") == "# mine\n"
    assert "Cosmos DB: upsert, read, query" in (repo / "sandbox" / "check.py").read_text(encoding="utf-8")
    assert sandbox.init_starter("azure", str(repo), force=True)["kept"] == []
    assert "cosmosdb/linux/azure-cosmos-emulator" in (repo / "compose.sandbox.yml").read_text(encoding="utf-8")
    with pytest.raises(Exception, match="choose one of app, aws, azure, azure-messaging, gcp"):
        sandbox.init_starter("oracle", str(repo))

    admin.create_workspace("app", "mahi80/app")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    cli.main(["--url", hub, "--token", ADMIN, "sandbox", "app", "--init", "gcp", "--repo", str(fresh),
              "--required", "on", "--verify", "on"])
    out = capsys.readouterr().out
    assert "wrote compose.sandbox.yml" in out and (fresh / "sandbox" / "requirements.txt").exists()
    ws = admin.workspaces()[0]["sandbox"]
    assert ws["service"] == "tests" and ws["required"] and ws["verify"] and "sandbox/check.py" in ws["test"][-1]

    server = build(agent("claude", "claude-desktop", workspaces=["app"]))

    async def call(tool_, **args):
        res = await server.call_tool(tool_, args)
        if isinstance(res, tuple):
            res = res[0]
        return getattr(res, "content", res)[0].text

    async def run():
        assert set(json.loads(await call("sandbox_starter"))) == {"app", "azure", "azure-messaging", "aws", "gcp"}
        aws = json.loads(await call("sandbox_starter", name="aws"))
        assert "ministackorg/ministack" in aws["files"]["compose.sandbox.yml"] and aws["settings"]["service"] == "tests"
        assert "choose one of" in await call("sandbox_starter", name="nope")
    asyncio.run(run())

    # without a hub: one run in a checkout, exit code says how it went
    wt = checkout(tmp_path)
    capsys.readouterr()
    with pytest.raises(SystemExit) as done:
        cli.main(["sandbox-try", "--repo", wt, "--test", shlex.join([sys.executable, "-c", "print('it works')"])])
    assert done.value.code == 0 and "sandbox run passed" in (out := capsys.readouterr().out) and "it works" in out
    with pytest.raises(SystemExit) as done:
        cli.main(["sandbox-try", "--repo", wt, "--test", "FAIL", "--service", "db"])
    assert done.value.code == 1 and "service logs:" in capsys.readouterr().out
    assert docker()["projects"] == {}


def test_a_reviewer_on_a_desktop_app_verifies_through_mcp(tmp_path, monkeypatch, admin, agent, docker):
    main = git_project(tmp_path, monkeypatch, {"compose.sandbox.yml": json.dumps(COMPOSE)})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", sandbox={"test": WHERE, "verify": True})
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude", "claude-desktop", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add export", requires=["code"])
    Worker(client=coder, command=WRITE, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    review = [x for x in admin.tasks() if x["kind"] == "review"][0]
    reviewer.claim(task_id=review["id"])
    server = build(reviewer)

    async def call(name, **args):
        res = await server.call_tool(name, args)
        if isinstance(res, tuple):
            res = res[0]
        return getattr(res, "content", res)[0].text

    async def run():
        assert "in a sandbox before approving" in await call("submit_review", task_id=review["id"], verdict="approve")
        ran = await call("sandbox_verify", review_task_id=review["id"], path=str(main))
        assert "your sandbox run passed" in ran and f"ac-app-t{t['id']}-review | export.py present" in ran
        await call("submit_review", task_id=review["id"], verdict="approve", comments="ran it myself")
    asyncio.run(run())
    assert admin.task(t["id"])["status"] == "approved"
    assert admin.sandbox_runs(t["id"])[0]["agent"] == "claude"


# ---------------------------------------------------------------- real Docker (CI)
docker_only = pytest.mark.skipif(os.environ.get("AGENTCOLLAB_TEST_DOCKER") != "1",
                                 reason="needs a Docker daemon: set AGENTCOLLAB_TEST_DOCKER=1")
PING = [sys.executable, "-c",
        "import os, socket; s = socket.create_connection(('127.0.0.1', int(os.environ['SANDBOX_CACHE_PORT'])), 5); "
        "s.sendall(b'PING\\r\\n'); answer = s.recv(16); print('redis says', answer); "
        "assert answer.startswith(b'+PONG')"]
REDIS = {"image": "redis:7-alpine", "ports": ["127.0.0.1::6379"],
         "healthcheck": {"test": ["CMD", "redis-cli", "ping"], "interval": "1s", "timeout": "3s", "retries": 30}}


def containers(project: str) -> list[str]:
    out = subprocess.run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project}",
                          "--format", "{{.Names}}"], capture_output=True, text=True, check=True).stdout
    return out.split()


@docker_only
@pytest.mark.docker
def test_real_docker_run_and_cleanup(tmp_path):
    wt = checkout(tmp_path, {"services": {"cache": REDIS}})
    rec = sandbox.run_once(wt, {"test": PING}, "ci", 1)
    assert rec["status"] == "passed", rec
    assert rec["services"] == ["cache (healthy)"] and "redis says b'+PONG" in rec["output"]   # up waited for its check
    assert containers("ac-ci-t1") == []                         # nothing left behind

    rec = sandbox.run_once(wt, {"test": ["redis-cli", "ping"], "service": "cache"}, "ci", 2)
    assert rec["status"] == "passed" and "PONG" in rec["output"], rec
    rec = sandbox.run_once(wt, {"test": [sys.executable, "-c", "raise SystemExit('boom')"]}, "ci", 3)
    assert rec["status"] == "failed" and "boom" in rec["output"] and "Ready to accept connections" in rec["logs"]
    assert containers("ac-ci-t3") == []


@docker_only
@pytest.mark.docker
def test_real_docker_two_tasks_do_not_share_anything(tmp_path):
    wt = checkout(tmp_path, {"services": {"cache": REDIS}})
    one, two = sandbox.open_sandbox(wt, {}, "ci", 11), sandbox.open_sandbox(wt, {}, "ci", 12)
    try:
        one.up()
        two.up()
        a, b = one.env()["SANDBOX_CACHE_PORT"], two.env()["SANDBOX_CACHE_PORT"]
        assert a != b and len(containers("ac-ci-t11")) == 1 and len(containers("ac-ci-t12")) == 1
        subprocess.run(["docker", "compose", "-p", "ac-ci-t11", "-f", "compose.sandbox.yml", "exec", "-T", "cache",
                        "redis-cli", "set", "who", "one"], cwd=wt, check=True, capture_output=True)
        other = subprocess.run(["docker", "compose", "-p", "ac-ci-t12", "-f", "compose.sandbox.yml", "exec", "-T",
                                "cache", "redis-cli", "get", "who"], cwd=wt, check=True, capture_output=True,
                               text=True)
        assert other.stdout.strip() == ""                       # the other task's sandbox never saw that key
    finally:
        one.down()
        two.down()
    assert containers("ac-ci-t11") == [] and containers("ac-ci-t12") == []


@docker_only
@pytest.mark.docker
@pytest.mark.parametrize("name", ["app", "azure", "azure-messaging", "aws", "gcp", "examples/azure-function",
                                  "examples/sandbox/candidates/floci-az", "examples/sandbox/candidates/floci-gcp"])
def test_real_docker_accepts_every_shipped_compose_file(tmp_path, monkeypatch, name):
    """Parsed and checked by the real `docker compose` (nothing is pulled or started here; the `sandboxes`
    workflow starts them)."""
    import shutil
    monkeypatch.setenv("ACCEPT_EULA", "Y")     # only read by the file that asks for it; nothing runs in this test
    wt = tmp_path / "project"
    if "/" in name:
        shutil.copytree(Path(__file__).parents[1] / name, wt)
    else:
        wt.mkdir()
        sandbox.init_starter(name, str(wt))
    box = sandbox.open_sandbox(str(wt), {}, "ci", 31)
    assert box.compose == "compose.sandbox.yml" and box.check() == []


@docker_only
@pytest.mark.docker
def test_real_docker_asks_for_the_licence_instead_of_starting_the_messaging_emulators(tmp_path, monkeypatch):
    monkeypatch.delenv("ACCEPT_EULA", raising=False)
    wt = tmp_path / "project"
    wt.mkdir()
    sandbox.init_starter("azure-messaging", str(wt))
    rec = sandbox.run_once(str(wt), {}, "ci", 32)
    assert rec["status"] == "error" and "ACCEPT_EULA is missing a value" in rec["output"], rec
    assert "set ACCEPT_EULA=Y once you have read the emulator licence terms" in rec["output"]
    assert containers("ac-ci-t32") == []


@docker_only
@pytest.mark.docker
def test_real_docker_refuses_and_reports(tmp_path):
    risky = checkout(tmp_path, {"services": {"cache": {**REDIS, "privileged": True, "ports": ["6379:6379"],
                                                       "volumes": ["/var/run/docker.sock:/var/run/docker.sock"]}}})
    rec = sandbox.run_once(risky, {"test": PING}, "ci", 21)
    assert rec["status"] == "error" and containers("ac-ci-t21") == []
    for expected in ("service cache is privileged", "mounts /var/run/docker.sock from outside the checkout",
                     "publishes container port 6379 on every network interface"):
        assert expected in rec["output"], rec["output"]

    sick = checkout(tmp_path, {"services": {"cache": {**REDIS, "healthcheck": {
        "test": ["CMD", "false"], "interval": "1s", "timeout": "2s", "retries": 2}}}})
    rec = sandbox.run_once(sick, {"test": PING, "up_timeout": 120}, "ci", 22)
    assert rec["status"] == "error" and "did not come up healthy" in rec["output"], rec
    assert containers("ac-ci-t22") == []
