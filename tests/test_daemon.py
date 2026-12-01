"""The daemon keeps the workers running that people start in the web UI: it starts them, starts one again that
died (waiting longer each time), stops what is no longer wanted, and tells the hub how each is doing."""

import subprocess
import sys

import httpx
import pytest

from agentcollab import cli
from agentcollab import daemon as daemons
from agentcollab.daemon import Daemon
from agentcollab.sdk import HubError

from .conftest import ADMIN

HX = {"HX-Request": "true"}
SLEEPER = [sys.executable, "-c", "import time; time.sleep(120)"]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def machine(admin, tmp_path, monkeypatch):
    """A daemon whose "workers" are small programs it really starts and stops, and whose clock the test moves."""
    monkeypatch.setattr(daemons.shutil, "which", lambda program: f"/usr/bin/{program}")
    admin.create_workspace("shop", "mahi80/shop")
    started = []

    class Fake(Daemon):
        dies = False

        def spawn(self, argv, env, log_path):
            started.append((argv, env))
            log_path.write_text("ModuleNotFoundError: no module named qwen\n" if self.dies else "")
            return subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"] if self.dies else SLEEPER)
    d = Fake(admin, {"shop": str(tmp_path / "shop")}, name="laptop", log_dir=tmp_path / "logs", clock=Clock(),
             log=lambda *_: None)
    d.started = started
    yield d
    d.shutdown()


def test_start_stop_and_a_change_of_what_is_wanted(machine, admin, agent):
    qwen = agent("qwen", "qwen-code", workspaces=["shop"])
    assert machine.step() == 5 and not machine.started                     # nothing asked for yet
    view = admin.fleet()
    assert [(m["name"], m["online"], m["repos"]) for m in view["machines"]] == [
        ("laptop", True, machine.repos)] and view["agents"] == []
    with pytest.raises(HubError, match="403"):
        qwen.start_agent("qwen", "laptop", "qwen")                         # the operator's to decide
    with pytest.raises(HubError, match="unknown CLI"):
        admin.start_agent("qwen", "laptop", "emacs")
    with pytest.raises(HubError, match="no agent"):
        admin.start_agent("mahi", "laptop", "qwen")                        # a person is not started
    admin.start_agent("qwen", "laptop", "qwen", parallel=2)
    assert admin.fleet()["agents"][0]["state"] == "starting"
    machine.step()
    argv, env = machine.started[0]
    assert argv[1:] == ["-m", "agentcollab.cli", "worker", "--preset", "qwen", "--repo", machine.repos["shop"],
                        "--workspace", "shop", "--parallel", "2"]
    assert env["AGENTCOLLAB_URL"] == admin.url and env["AGENTCOLLAB_TOKEN"] != qwen.token
    with pytest.raises(HubError, match="401"):
        qwen.me()                                                          # its token is now the daemon's own
    machine.step()
    row = admin.fleet()["agents"][0]
    assert (row["agent"], row["state"], row["machine"], row["restarts"], row["error"]) == (
        "qwen", "running", "laptop", 0, "")
    assert len(machine.started) == 1                                       # it is left running, not started again
    proc = machine.running[("qwen", "shop")].proc

    admin.start_agent("qwen", "laptop", "qwen", parallel=1)                # asked for differently: started over
    machine.step()
    assert proc.poll() is not None and len(machine.started) == 2 and "--parallel" not in machine.started[1][0]
    proc = machine.running[("qwen", "shop")].proc
    admin.stop_agent("qwen")
    machine.step()
    machine.step()
    assert proc.poll() is not None and not machine.running
    assert admin.fleet()["agents"][0]["state"] == "stopped"
    with pytest.raises(HubError, match="is not run by a machine"):
        admin.stop_agent("nobody")
    assert {"fleet.run", "fleet.stop", "agent.rotate_token"} <= {e["action"] for e in admin.audit()}


def test_a_worker_that_keeps_dying_is_tried_again_more_slowly(machine, admin, agent):
    agent("qwen", "qwen-code")
    machine.dies = True
    admin.start_agent("qwen", "laptop", "qwen")
    machine.step()
    r = machine.running[("qwen", "shop")]
    r.proc.wait(10)
    machine.step()                                                         # found dead: not started at once
    assert (r.state, r.restarts, len(machine.started)) == ("restarting", 1, 1)
    assert "exited with code 3 after 0s: ModuleNotFoundError: no module named qwen" in r.error
    machine.step()
    row = admin.fleet()["agents"][0]
    assert row["state"] == "restarting" and "no module named qwen" in row["error"] and row["restarts"] == 1
    machine.clock.now += 2                                                 # 2 s later: one more try
    machine.step()
    assert len(machine.started) == 2
    r.proc.wait(10)
    machine.step()
    assert r.restarts == 2 and r.next_try == machine.clock.now + 4         # then 4 s, 8 s, … up to 5 minutes
    for _ in range(12):
        machine.clock.now = r.next_try                                     # time to try again
        machine.step()
        r.proc.wait(10)
        machine.clock.now += 1
        machine.step()                                                     # found dead a second later
    assert r.restarts == 14 and r.next_try - machine.clock.now == 300
    machine.dies = False                                                   # fixed: it stays up
    machine.clock.now += 301
    machine.step()
    machine.clock.now += 61
    machine.step()
    machine.step()
    assert admin.fleet()["agents"][0]["state"] == "running"


def test_what_cannot_run_here_says_why(machine, admin, agent, monkeypatch):
    admin.create_workspace("elsewhere", "mahi80/elsewhere")
    agent("far", "codex-cli", workspaces=["elsewhere"])
    agent("near", "codex-cli")
    admin.start_agent("far", "laptop", "codex")
    admin.start_agent("near", "laptop", "codex")
    monkeypatch.setattr(daemons.shutil, "which", lambda program: None)
    machine.step()
    machine.step()
    said = {f["agent"]: f for f in admin.fleet()["agents"]}
    assert said["near"]["state"] == "cannot run" and said["near"]["error"] == "`codex` is not on this machine's PATH"
    monkeypatch.setattr(daemons.shutil, "which", lambda program: "/usr/bin/codex")
    machine.step()
    machine.step()
    said = {f["agent"]: f for f in admin.fleet()["agents"]}
    assert said["near"]["state"] == "running" and not machine.notes.get("near")
    assert said["far"]["error"] == "none of its projects has a clone on this machine (here: shop)"
    machine.shutdown()                                                     # the hub hears that they stopped
    assert not any(w["state"] == "running" for m in admin.fleet()["machines"] for w in m["report"])


def test_start_and_stop_in_the_ui(machine, hub, admin, agent):
    agent("qwen", "qwen-code")
    agent("desk", "claude-desktop")
    c = httpx.Client(base_url=hub, follow_redirects=False)
    assert c.post("/ui/login", data={"token": ADMIN}).status_code == 303
    assert "▶ Start" not in c.get("/").text                               # no machine: nothing to start on
    r = c.post("/ui/fleet/qwen/start", headers=HX)
    assert "None of your laptops runs the daemon" in r.text
    assert "agentcollab daemon --repo ." in c.get("/ui/panel/live?room=general").text
    machine.step()
    side = c.get("/ui/sidebar").text
    assert side.count("▶ Start on laptop") == 2 and "⏹ Stop" not in side
    assert c.post("/ui/fleet/qwen/start").status_code == 403               # a write needs htmx's header
    r = c.post("/ui/fleet/desk/start", headers=HX)
    assert "claude-desktop that a worker cannot start" in r.text
    r = c.post("/ui/fleet/qwen/start", headers=HX)
    assert "starting on laptop" in r.text and "⏹ Stop" in r.text
    machine.step()
    machine.step()
    assert "running on laptop" in c.get("/ui/sidebar").text
    live = c.get("/ui/panel/live?room=general").text
    assert "<b>laptop</b>" in live and "reporting" in live and "qwen in shop: running" in live
    r = c.post("/ui/fleet/qwen/stop", headers=HX)
    assert "▶ Start on laptop" in r.text and admin.fleet()["agents"][0]["desired"] == "stop"
    machine.step()
    assert not machine.running

    modal = c.get("/ui/modal/library").text                                # a team that is started for you
    assert "Start them on laptop" in modal and "The daemon on laptop can start them for you." in modal
    r = c.post("/ui/library/team", data={"team": "pair", "ws": "shop", "prefix": "t-", "start": "laptop"},
               headers=HX)
    assert "The daemon on <b>laptop</b> is starting them" in r.text and "AGENTCOLLAB_TOKEN" not in r.text
    wanted = {f["agent"]: f for f in admin.fleet()["agents"] if f["desired"] == "run"}
    assert sorted(wanted) == ["t-coder", "t-reviewer"] and wanted["t-reviewer"]["ask_permission"] is True
    machine.step()
    assert [a[0][a[0].index("--preset") + 1] for a in machine.started[-2:]] == ["qwen", "claude"]
    assert "--ask-permission" in machine.started[-1][0] and "--ask-permission" not in machine.started[-2][0]


def test_the_daemon_command_finds_its_project_or_says_what_to_do(hub, admin, agent, tmp_path, monkeypatch, capsys):
    admin.create_workspace("shop", "mahi80/shop")
    worker = agent("qwen", "qwen-code")
    with pytest.raises(SystemExit, match="this is an agent's token"):
        cli.main(["--url", hub, "--token", worker.token, "daemon", "--repo", str(tmp_path)])
    with pytest.raises(SystemExit, match="not the clone of a project on this hub"):
        cli.main(["--url", hub, "--token", ADMIN, "daemon", "--repo", str(tmp_path)])
    monkeypatch.setattr(daemons.Path, "home", lambda: tmp_path)
    cli.main(["--url", hub, "--token", ADMIN, "daemon", "--repo", f"shop={tmp_path}", "--name", "ci-box", "--once"])
    assert "daemon for shop" in capsys.readouterr().out
    m = admin.fleet()["machines"][0]
    assert (m["name"], m["repos"]) == ("ci-box", {"shop": str(tmp_path)})


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as done:
        cli.main(["--version"])
    assert done.value.code == 0
    assert capsys.readouterr().out.strip() == f"agentcollab {cli.__version__}"
