"""Per-task Docker sandboxes: safety check, runner, evidence on the hub, gates, worker, MCP tools, CLI.

Most tests use tests/fake_docker.py as the `docker` command so they run anywhere. The ones marked `docker`
start real containers (AGENTCOLLAB_TEST_DOCKER=1; CI runs them)."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentcollab import cli, sandbox
from agentcollab.mcp_server import build
from agentcollab.sdk import HubError
from agentcollab.worker import Worker

from .conftest import ADMIN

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
    shim = tmp_path / "bin" / "docker"
    shim.parent.mkdir()
    shim.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
    shim.chmod(0o755)
    monkeypatch.setenv("AGENTCOLLAB_DOCKER", str(shim))

    def read() -> dict:
        s = json.loads(state.read_text()) if state.exists() else {"projects": {}, "calls": []}
        s["verbs"] = [c[5] for c in s["calls"]]
        return s
    return read


def checkout(tmp_path, compose=None, name="compose.sandbox.yml") -> str:
    d = tmp_path / "checkout"
    d.mkdir(exist_ok=True)
    (d / name).parent.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps(compose if compose is not None else COMPOSE))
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
    assert ws["sandbox"] == {"test": ["pytest", "-q", "tests/it one"], "required": True, "timeout": 10,
                             "up_timeout": 300}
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

    (Path(sick) / "compose.sandbox.yml").write_text("{not a compose file")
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
    for name, text in files.items():
        (main / name).write_text(text)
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
    said = prompts.read_text().split("\n=====\n")
    assert "A Docker sandbox for this task is running" in said[0] and "container port 5432 → 127.0.0.1:4900" in said[0]
    assert "sandbox run did not pass" in said[1] and "db is ready" in said[1]      # the fix prompt has the logs
    wt = next(Path(tmp_path).glob(".app-worktrees/*"))
    assert (wt / "saw_port.txt").read_text().startswith("4900")         # the agent's process could reach the sandbox
    d = docker()
    assert d["projects"] == {} and d["verbs"].count("down") == 1 and d["verbs"].count("up") == 3
    assert {c[2] for c in d["calls"]} == {f"ac-app-t{t['id']}"}         # this task's own compose project

    review_prompt = tmp_path / "review.log"
    approve = [sys.executable, "-c", "import sys; open(sys.argv[2],'w').write(sys.argv[1]); "
               "print('ok'); print('VERDICT: APPROVE')", "{prompt}", str(review_prompt)]
    Worker(client=reviewer, command=approve, workspace="app", poll_wait=0, log=lambda *_: None).step(wait=0)
    seen = review_prompt.read_text()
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


# ---------------------------------------------------------------- desktop agents (MCP) and the terminal
def test_mcp_sandbox_tools_and_cli(tmp_path, hub, admin, agent, docker, capsys):
    wt = checkout(tmp_path)
    admin.create_workspace("app", "mahi80/app")
    cli.main(["--url", hub, "--token", ADMIN, "sandbox", "app", "--test", f"{sys.executable} -c pass",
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
    cli.main(["--url", hub, "--token", ADMIN, "sandbox", "app", "--off"])
    assert "no sandbox configured" in capsys.readouterr().out
    cli.main(["--url", hub, "--token", ADMIN, "twin", "app"])
    assert "not connected" in capsys.readouterr().out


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
    assert rec["services"] == ["cache (running)"] and "redis says b'+PONG" in rec["output"]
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
def test_real_docker_accepts_the_example_file(tmp_path):
    import shutil
    wt = tmp_path / "project"
    shutil.copytree(Path(__file__).parents[1] / "examples" / "sandbox", wt)
    (wt / "Dockerfile").write_text("FROM scratch\n")
    box = sandbox.open_sandbox(str(wt), {}, "ci", 31)
    assert box.compose == "compose.sandbox.yml" and box.check() == []      # the documented starting point passes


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
