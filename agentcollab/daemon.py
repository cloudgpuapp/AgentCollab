"""The daemon: on the machine that has the code and the agent CLIs, it keeps running the workers the hub asks
for (its owner's Start and Stop in the web UI, or the hub's own staffing of a project within the limit a lead
set and the number this laptop's owner accepts), starts one again that died, and tells the hub how each is
doing and which CLIs this machine has.

It reports with the laptop's own token (which can do nothing else) or with its owner's. How many agents the hub
may start here by itself is the owner's to say: `--accept N`, none unless said.

It starts nothing but `agentcollab worker` (and, for an architect that supervises, `agentcollab orchestrate`)
with a preset from a fixed list, in a clone it was pointed at when it was started. The hub names an agent and a
preset; it cannot hand this machine a command or a path."""

from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess  # nosec B404 - starts this package's own worker, by a fixed argument list
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .sdk import Client, HubError
from .worker import PRESETS

LOG = logging.getLogger(__name__)
KNOWN = ("claude", "qwen", "codex", "gemini", "opencode", "copilot", "qoder")   # what a hub may ask for
STEADY = 60          # a worker that ran this long was running, not failing to start
LONGEST_WAIT = 300   # between two attempts to start a worker that keeps dying


@dataclass
class Running:
    agent: str
    workspace: str
    want: tuple                     # (preset, parallel, ask_permission): a change restarts the worker
    command: str = "worker"         # or "orchestrate": the supervisor beside an architect's worker
    proc: subprocess.Popen | None = None
    since: float = 0.0
    restarts: int = 0               # in a row, without a steady run in between
    error: str = ""
    next_try: float = 0.0
    state: str = "starting"


@dataclass
class Daemon:
    client: Client                  # this laptop's own token, or its owner's
    repos: dict[str, str]           # project -> its main clone on this machine
    name: str = field(default_factory=lambda: socket.gethostname().split(".")[0] or "machine")
    accept: int = 0                 # how many agents the hub may start here by itself; the owner says
    accept_in: tuple = ()           # ... in these projects (none named: every project there is a clone of)
    log_dir: Path = field(default_factory=lambda: Path.home() / ".agentcollab" / "daemon")
    clock: object = time.monotonic
    log: object = print

    def __post_init__(self) -> None:
        self.running: dict[tuple, Running] = {}     # (agent, project); a supervisor: (agent, project, "orchestrate")
        self.tokens: dict[str, str] = {}
        self.notes: dict[str, dict] = {}        # an agent that cannot run here, and why
        self.log_dir.mkdir(parents=True, exist_ok=True)

    # ----- what is started -----
    def argv(self, want: dict, workspace: str, command: str = "worker") -> list[str]:
        argv = [sys.executable, "-m", "agentcollab.cli", command, "--preset", want["preset"],
                "--repo", self.repos[workspace], "--workspace", workspace]
        if command != "worker":         # the supervisor reads what the others write; it changes no files
            return argv
        if want["parallel"] > 1:
            argv += ["--parallel", str(want["parallel"])]
        if want["ask_permission"] and want["preset"] == "claude":
            argv.append("--ask-permission")
        return argv

    def clis(self) -> list[str]:
        """The agent CLIs this machine has: what the hub picks from for a worker it places here."""
        return [p for p in KNOWN if shutil.which(PRESETS[p][0])]

    def spawn(self, argv: list[str], env: dict, log_path: Path) -> subprocess.Popen:
        with open(log_path, "ab") as out:       # the child keeps its own handle
            return subprocess.Popen(argv, env=env, stdout=out, stderr=subprocess.STDOUT,  # noqa: S603 # nosec B603
                                    stdin=subprocess.DEVNULL)

    def start(self, r: Running, want: dict) -> None:
        if r.agent not in self.tokens:          # its own token for this machine: nobody else holds it
            self.tokens[r.agent] = self.client.machine_agent_token(self.name, r.agent)
        env = {**os.environ, "AGENTCOLLAB_URL": self.client.url, "AGENTCOLLAB_TOKEN": self.tokens[r.agent]}
        r.proc = self.spawn(self.argv(want, r.workspace, r.command), env, self.log_path(r))
        r.since, r.state = self.clock(), "running"
        what = "" if r.command == "worker" else " as supervisor"
        self.log(f"[{self.name}] started {r.agent}{what} in {r.workspace} ({want['preset']}), pid {r.proc.pid}")

    def log_path(self, r: Running) -> Path:
        part = "" if r.command == "worker" else f".{r.command}"
        return self.log_dir / f"{r.agent}.{r.workspace}{part}.log"

    def last_lines(self, r: Running, n: int = 400) -> str:
        try:
            return self.log_path(r).read_bytes()[-n:].decode("utf-8", "replace").strip()
        except OSError:
            return ""

    def stop(self, r: Running, why: str = "stopped") -> None:
        if r.proc and r.proc.poll() is None:
            r.proc.terminate()
            try:
                r.proc.wait(10)
            except subprocess.TimeoutExpired:
                r.proc.kill()
            what = "" if r.command == "worker" else " (supervisor)"
            self.log(f"[{self.name}] stopped {r.agent}{what} in {r.workspace}")
        r.proc, r.state = None, why

    # ----- one round: report, learn what is wanted, make it so -----
    def projects_of(self, agent: dict) -> list[str]:
        """The clones here that this agent may work in."""
        return sorted(w for w in self.repos if not agent["workspaces"] or w in agent["workspaces"])

    def reconcile(self, wanted: list[dict], agents: dict[str, dict]) -> None:
        keep: set[tuple[str, str]] = set()
        self.notes = {}
        for want in wanted:
            name = want["agent"]
            if want["desired"] != "run" or name not in agents:
                continue
            projects = self.projects_of(agents[name])
            why = self.cannot(want["preset"], projects)
            if why:
                self.notes[name] = {"state": "cannot run", "error": why}
                continue
            for ws in projects:
                shapes = {(name, ws): (want["preset"], want["parallel"], want["ask_permission"])}
                if want.get("supervise"):       # an architect that also watches the others' work as it is written
                    shapes[(name, ws, "orchestrate")] = (want["preset"],)
                for key, shape in shapes.items():
                    keep.add(key)
                    r = self.running.get(key)
                    if r and r.want != shape:       # asked for differently: start it over as asked
                        self.stop(r)
                        r = None
                    if r is None:
                        r = self.running[key] = Running(name, ws, shape, key[2] if len(key) > 2 else "worker")
                    self.tend(r, want)
        for key in [k for k in self.running if k not in keep]:
            self.stop(self.running.pop(key))

    def cannot(self, preset: str, projects: list[str]) -> str:
        """Why a worker for this CLI cannot be started here; '' when it can."""
        if preset not in KNOWN:
            return f"this daemon does not know the CLI {preset}"
        if not shutil.which(PRESETS[preset][0]):
            return f"`{PRESETS[preset][0]}` is not on this machine's PATH"
        if not projects:
            return f"none of its projects has a clone on this machine (here: {', '.join(sorted(self.repos)) or 'none'})"
        return ""

    def tend(self, r: Running, want: dict) -> None:
        now = self.clock()
        if r.proc is not None and r.proc.poll() is not None:       # it died
            ran = now - r.since
            r.restarts = 1 if ran >= STEADY else r.restarts + 1
            r.error = f"exited with code {r.proc.returncode} after {int(ran)}s: {self.last_lines(r)}"[:600]
            r.proc, r.state = None, "restarting"
            r.next_try = now + min(LONGEST_WAIT, 2 ** r.restarts)
            self.log(f"[{self.name}] {r.agent} in {r.workspace} {r.error.splitlines()[0]}")
        if r.proc is None and now >= r.next_try:
            try:
                self.start(r, want)
            except (HubError, OSError) as e:
                r.restarts += 1
                r.error, r.state = f"could not be started: {e}"[:600], "restarting"
                r.next_try = now + min(LONGEST_WAIT, 2 ** r.restarts)

    def report(self) -> list[dict]:
        said = [{"agent": r.agent, "workspace": r.workspace, "command": r.command, "state": r.state,
                 "restarts": r.restarts,
                 "error": r.error if r.state != "running" or r.restarts else "",
                 "since": time.time() - (self.clock() - r.since) if r.proc else None,
                 "pid": r.proc.pid if r.proc else None} for r in self.running.values()]
        return said + [{"agent": a, "workspace": "", "command": "worker", "restarts": 0, "since": None, "pid": None,
                        **n} for a, n in self.notes.items()]

    def beat(self) -> dict:
        return self.client.machine_heartbeat(self.name, socket.gethostname(), __version__, self.repos, self.report(),
                                             self.clis(), self.accept, list(self.accept_in))

    def step(self) -> float:
        got = self.beat()
        for agent in [a for a in self.tokens if a not in {w["agent"] for w in got["agents"]}]:
            del self.tokens[agent]      # no longer asked for here: if it comes back, it gets a new token
        self.reconcile(got["agents"], {w["agent"]: w for w in got["agents"]})
        return float(got.get("interval", 5))

    def run(self, once: bool = False) -> None:
        self.log(f"[{self.name}] daemon for {', '.join(f'{w} ({p})' for w, p in sorted(self.repos.items()))} "
                 f"on {self.client.url}; logs in {self.log_dir}")
        try:
            while True:
                try:
                    wait = self.step()
                except (HubError, OSError) as e:        # the hub is away: keep what runs, ask again
                    LOG.debug("round failed: %r", e)
                    wait = 5.0
                if once:
                    return
                time.sleep(wait)
        except KeyboardInterrupt:
            pass
        finally:
            if not once:
                self.shutdown()

    def shutdown(self) -> None:
        for r in self.running.values():
            self.stop(r)
        try:
            self.beat()
        except (HubError, OSError):
            pass
