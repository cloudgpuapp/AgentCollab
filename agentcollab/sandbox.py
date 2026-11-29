"""Per-task Docker sandboxes: an agent's change is started as a real environment and tested before anyone reviews it.

A project keeps a compose file for its sandbox in the repo (default `compose.sandbox.yml`): the app plus whatever
it talks to, each simulated by a container (a database, a queue, a mock of an external API, a cloud emulator…).
Services publish their ports as "127.0.0.1::<port>", so every sandbox gets its own free local ports.
For every task the worker starts that file as its own compose project, so parallel agents never share state:

    check the file  ->  docker compose up --wait  ->  agent works with the services running
                    ->  run the project's test command  ->  record the outcome on the hub  ->  down -v

The outcome (command, services, output, logs) is recorded by the worker, not written by the model, and the
reviewing agent sees it next to the diff. A project can require a passing run before a merge request, a pull
request and a merge.

Docker access is root-equivalent on the machine that runs it. The check below refuses the usual ways a compose
file reaches the host (privileged mode, host namespaces, mounts outside the checkout, ports open to the network),
but it is a guard rail, not a jail: run sandbox workers on a machine you would let that code run on.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import gitutil
from .store import StoreError

COMPOSE_FILES = ("compose.sandbox.yml", "compose.sandbox.yaml", "docker-compose.sandbox.yml",
                 "sandbox/compose.yml", "sandbox/docker-compose.yml")
STARTERS = Path(__file__).parent / "starters"   # ready-made sandboxes: app, azure, azure-messaging, aws, gcp
RISKY_CAPS = {"ALL", "SYS_ADMIN", "SYS_MODULE", "SYS_PTRACE", "SYS_RAWIO", "NET_ADMIN", "DAC_READ_SEARCH"}
LOCAL = ("127.0.0.1", "::1", "localhost")


class SandboxError(Exception):
    pass


def check_config(cfg: dict) -> dict:
    """Validate a workspace's sandbox settings (the hub stores them; workers act on them)."""
    if not cfg:
        return {}
    out: dict = {}
    compose = str(cfg.get("compose") or "").strip()
    if compose:
        if compose.startswith(("/", "~")) or ".." in Path(compose).parts or "\\" in compose:
            raise StoreError("sandbox.compose must be a path inside the repository")
        out["compose"] = compose
    test = cfg.get("test") or []
    if isinstance(test, str):
        test = shlex.split(test)
    if not isinstance(test, list) or not all(isinstance(x, str) and x for x in test):
        raise StoreError("sandbox.test must be a command: a string, or a list of arguments")
    out["test"] = test
    service = str(cfg.get("service") or "").strip()
    if service and not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,62}$", service):
        raise StoreError("sandbox.service must be the name of a service in the compose file")
    if service:
        out["service"] = service
    out["required"] = bool(cfg.get("required", False))   # the author's worker must record a passing run
    out["verify"] = bool(cfg.get("verify", False))       # the reviewing agent must run the change itself, too
    for key, default, low, high in (("timeout", 900, 10, 7200), ("up_timeout", 300, 10, 3600)):
        try:
            out[key] = min(high, max(low, int(cfg.get(key, default))))
        except (TypeError, ValueError) as exc:
            raise StoreError(f"sandbox.{key} must be a number of seconds") from exc
    return out


def starters() -> dict[str, dict]:
    """The ready-made sandboxes shipped with AgentCollab: {name: {description, test, service, files}}."""
    out = {}
    for folder in sorted(p for p in STARTERS.iterdir() if (p / "starter.json").is_file()):
        meta = json.loads((folder / "starter.json").read_text(encoding="utf-8"))
        meta["files"] = sorted(f.relative_to(folder).as_posix() for f in folder.rglob("*")
                               if f.is_file() and f.name != "starter.json" and "__pycache__" not in f.parts)
        out[folder.name] = meta
    return out


def init_starter(name: str, repo: str, force: bool = False) -> dict:
    """Copy a starter into a checkout. Files that already exist are kept unless `force`. Returns what was written
    and kept, and the sandbox settings that go with the starter."""
    known = starters()
    if name not in known:
        raise StoreError(f"no sandbox starter {name!r}: choose one of {', '.join(known)}")
    written, kept = [], []
    for rel in known[name]["files"]:
        target = Path(repo) / rel
        if target.exists() and not force:
            kept.append(rel)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((STARTERS / name / rel).read_bytes())
        written.append(rel)
    return {"written": written, "kept": kept,
            "settings": {"test": known[name]["test"], "service": known[name]["service"]}}


def project_name(workspace: str, task_id: int, tag: str = "") -> str:
    """Compose project for one task: its own containers, network and volumes. `tag` keeps a second run of the
    same task (the reviewer's) apart from the author's, even on one machine."""
    return (("ac-" + re.sub(r"[^a-z0-9]+", "-", workspace.lower()).strip("-"))[:40] + f"-t{task_id}"
            + (f"-{tag}" if tag else ""))


def find_compose(worktree: str, cfg: dict) -> str | None:
    names = [cfg["compose"]] if cfg.get("compose") else COMPOSE_FILES
    return next((n for n in names if (Path(worktree) / n).is_file()), None)


def problems(config: dict, worktree: str) -> list[str]:
    """Why a resolved compose file (`docker compose config --format json`) may not be started as a sandbox."""
    root, out = Path(worktree).resolve(), []

    def inside(path: str) -> bool:
        try:
            Path(path).resolve().relative_to(root)
            return True
        except ValueError:
            return False

    for name, svc in (config.get("services") or {}).items():
        if svc.get("privileged"):
            out.append(f"service {name} is privileged")
        for key in ("network_mode", "pid", "ipc", "userns_mode", "uts", "cgroup"):
            if str(svc.get(key) or "") == "host":
                out.append(f"service {name} uses the host's {key.removesuffix('_mode')} namespace")
        caps = {str(c).upper().removeprefix("CAP_") for c in svc.get("cap_add") or []} & RISKY_CAPS
        if caps:
            out.append(f"service {name} adds capabilities {', '.join(sorted(caps))}")
        if svc.get("devices"):
            out.append(f"service {name} maps host devices")
        if any("unconfined" in str(o) for o in svc.get("security_opt") or []):
            out.append(f"service {name} switches off seccomp or AppArmor")
        for vol in svc.get("volumes") or []:
            if isinstance(vol, dict) and vol.get("type") == "bind" and not inside(str(vol.get("source") or "/")):
                out.append(f"service {name} mounts {vol.get('source')} from outside the checkout")
        build = svc.get("build")
        context = build.get("context") if isinstance(build, dict) else build
        if context and not inside(str(context)):
            out.append(f"service {name} builds from {context}, outside the checkout")
        for port in svc.get("ports") or []:   # without a host address Docker publishes on every interface
            if isinstance(port, dict) and str(port.get("host_ip") or "") not in LOCAL:
                out.append(f"service {name} publishes container port {port.get('target')} on every network "
                           f"interface: write \"127.0.0.1::{port.get('target')}\" (a free local port for each "
                           "sandbox)")
    for name, vol in (config.get("volumes") or {}).items():
        if isinstance(vol, dict) and (vol.get("driver_opts") or {}).get("device"):
            out.append(f"volume {name} is bound to the host path {vol['driver_opts']['device']}")
    return out


@dataclass
class Sandbox:
    worktree: str
    compose: str                       # compose file, relative to the worktree
    project: str
    cfg: dict = field(default_factory=dict)
    docker: str = field(default_factory=lambda: os.environ.get("AGENTCOLLAB_DOCKER", "docker"))
    started: bool = False

    def _compose(self, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
        cmd = [self.docker, "compose", "-p", self.project, "-f", self.compose, *args]
        try:
            # what Docker and the tests print is for reading: a byte that is not UTF-8 shows as U+FFFD
            return subprocess.run(cmd, cwd=self.worktree, capture_output=True, encoding="utf-8",  # noqa: S603 # nosec B603
                                  errors="replace", timeout=timeout, check=False)
        except FileNotFoundError as exc:
            raise SandboxError(f"Docker is not available on this machine ({self.docker} not found)") from exc
        except OSError as exc:   # there, but not something this machine can run (no permission, wrong format)
            why = exc.strerror or str(exc)
            raise SandboxError(f"Docker is not available on this machine ({self.docker}: {why})") from exc
        except subprocess.TimeoutExpired as exc:
            raise SandboxError(f"`docker compose {' '.join(args[:2])}` did not finish in {int(timeout)}s") from exc

    def check(self) -> list[str]:
        """Problems that stop this compose file from being started (empty = fine)."""
        p = self._compose("config", "--format", "json", timeout=60)
        if p.returncode != 0:
            why = (p.stderr or p.stdout).strip()[-800:]
            if "is not a docker command" in why:
                raise SandboxError("this Docker has no `compose` command (Docker Compose v2 is needed)")
            if "required variable " in why:   # ${NAME:?why} in the file, e.g. a licence only the operator can accept
                need = why.split("required variable ", 1)[1].strip()
                raise SandboxError(f"{self.compose} needs a variable in the environment the sandbox is started "
                                   f"from: {need}")
            raise SandboxError(f"{self.compose} is not a valid compose file: {why}")
        try:
            return problems(json.loads(p.stdout), self.worktree)
        except ValueError as exc:
            raise SandboxError("could not read the resolved compose file") from exc

    def up(self) -> None:
        found = self.check()
        if found:
            raise SandboxError("the sandbox compose file was refused: " + "; ".join(found))
        self.started = True   # from here on there may be containers to remove
        p = self._compose("up", "-d", "--build", "--wait", "--quiet-pull", timeout=self.cfg.get("up_timeout", 300))
        if p.returncode != 0:
            raise SandboxError("the sandbox did not come up healthy: " + (p.stderr or p.stdout).strip()[-1500:]
                               + "\n" + self.logs(40))

    def services(self) -> list[dict]:
        p = self._compose("ps", "--all", "--format", "json", timeout=60)
        text = (p.stdout or "").strip()
        if p.returncode != 0 or not text:
            return []
        try:   # one JSON array, or one JSON object per line, depending on the compose version
            rows = json.loads(text) if text.startswith("[") else [json.loads(x) for x in text.splitlines() if x.strip()]
        except ValueError:
            return []
        out = []
        for row in rows:
            ports = sorted({(int(pub["TargetPort"]), int(pub["PublishedPort"])) for pub in row.get("Publishers") or []
                            if pub.get("PublishedPort")})
            out.append({"service": row.get("Service") or row.get("Name") or "?", "state": row.get("State") or "",
                        "health": row.get("Health") or "", "ports": ports})
        return out

    def env(self) -> dict[str, str]:
        """How the tests (and the agent) reach the services: SANDBOX_<SERVICE>_PORT[_<container port>]."""
        env = {"SANDBOX_PROJECT": self.project, "COMPOSE_PROJECT_NAME": self.project, "COMPOSE_FILE": self.compose}
        for svc in self.services():
            name = re.sub(r"[^A-Z0-9]+", "_", svc["service"].upper())
            for target, published in svc["ports"]:
                env.setdefault(f"SANDBOX_{name}_PORT", str(published))
                env[f"SANDBOX_{name}_PORT_{target}"] = str(published)
            if svc["ports"]:
                env[f"SANDBOX_{name}_HOST"] = "127.0.0.1"
        return env

    def describe(self) -> str:
        lines = []
        for svc in self.services():
            where = ", ".join(f"container port {t} → 127.0.0.1:{p}" for t, p in svc["ports"]) or "no published port"
            lines.append(f"- {svc['service']} ({svc['state']}{' ' + svc['health'] if svc['health'] else ''}): {where}")
        return "\n".join(lines)

    def test(self) -> tuple[int, str, str]:
        """Run the project's test command against the running sandbox. Returns (exit code, output, command)."""
        argv = list(self.cfg.get("test") or [])
        if not argv:
            return 0, "(no test command configured: the sandbox came up healthy)", ""
        timeout = self.cfg.get("timeout", 900)
        if self.cfg.get("service"):
            shown = f"docker compose exec {self.cfg['service']} {shlex.join(argv)}"
            p = self._compose("exec", "-T", self.cfg["service"], *argv, timeout=timeout)
            return p.returncode, ((p.stdout or "") + (p.stderr or ""))[-12000:], shown
        try:
            # the command comes from the project's settings (set by a person), never from model output
            p = subprocess.run(argv, cwd=self.worktree, capture_output=True, encoding="utf-8",  # noqa: S603 # nosec B603
                               errors="replace", timeout=timeout, check=False, env={**os.environ, **self.env()})
        except FileNotFoundError:
            return 127, f"{argv[0]}: command not found on this machine", shlex.join(argv)
        except subprocess.TimeoutExpired:
            return 124, f"the test command did not finish in {timeout}s", shlex.join(argv)
        return p.returncode, ((p.stdout or "") + (p.stderr or ""))[-12000:], shlex.join(argv)

    def logs(self, tail: int = 60) -> str:
        try:
            p = self._compose("logs", "--no-color", "--tail", str(tail), timeout=60)
        except SandboxError:
            return ""
        return ((p.stdout or "") + (p.stderr or ""))[-8000:]

    def down(self) -> None:
        if self.started:
            try:
                self._compose("down", "-v", "--remove-orphans", "--timeout", "5", timeout=180)
            except SandboxError:
                pass
            self.started = False

    def evidence(self, started_at: float | None = None) -> dict:
        """Run the test command and return what the hub records. The sandbox must be up."""
        t0 = time.monotonic()
        code, output, command = self.test()
        # a service with a healthcheck is recorded by its health: `up --wait` returned after it reported healthy
        services = [f"{s['service']} ({s['health'] or s['state']})" for s in self.services()]
        return {"status": "passed" if code == 0 else "failed", "command": command, "services": services,
                "output": output, "logs": "" if code == 0 else self.logs(),
                "duration": round(time.monotonic() - (started_at or t0), 1)}


def open_sandbox(worktree: str, cfg: dict, workspace: str, task_id: int, tag: str = "") -> Sandbox | None:
    """The sandbox for a task, or None when the checkout has no sandbox compose file."""
    compose = find_compose(worktree, cfg)
    return Sandbox(worktree, compose, project_name(workspace, task_id, tag), cfg) if compose else None


def verify_change(repo: str, change: dict, cfg: dict, workspace: str, task_id: int) -> dict:
    """Run somebody else's change in a fresh sandbox, from a throwaway worktree of `repo`: the pull request's
    head as pushed, or (internal merge request, nothing pushed yet) its patch applied to the commit it started
    from. `change` is what the hub's diff endpoint returns, with the patch (sdk: diff(..., with_patch=True)).
    Always returns a record for the hub."""
    def error(why: str) -> dict:
        return {"status": "error", "command": "", "services": [], "logs": "", "duration": 0, "output": why,
                "commit_sha": None}
    wt, sha = None, None
    try:
        if change.get("source") == "mr":
            if not change.get("base_sha"):
                return error("the merge request does not say which commit it starts from")
            wt = gitutil.checkout_detached(repo, change["base_sha"], f"verify-t{task_id}")
            if change.get("patch"):
                gitutil.apply_patch(wt, gitutil.decode_patch(change["patch"]))
            else:   # only text reached the hub: it applies unless the change has what text cannot carry
                try:
                    gitutil.apply_diff(wt, change.get("diff") or "")
                except RuntimeError as exc:
                    return error(f"{exc}\nThis merge request came as text only (an older worker, a pasted diff, or a "
                                 "change too large to send whole), and text does not carry binary files, CRLF line "
                                 "ends or other encodings. Raise it again from an up-to-date worker, or push the "
                                 "branch and review the pull request.")
        elif change.get("branch") and change.get("source") in ("pr", "branch"):
            wt = gitutil.checkout_detached(repo, f"origin/{change['branch']}", f"verify-t{task_id}")
            sha = gitutil.git("rev-parse", "HEAD", cwd=wt)
        else:
            return error("there is no pushed branch or merge request to check out yet")
        return {**run_once(wt, cfg, workspace, task_id, tag="review"), "commit_sha": sha}
    except (RuntimeError, OSError, ValueError) as exc:
        return error(f"could not get the change into a worktree: {exc}")
    finally:
        if wt:
            gitutil.remove_worktree(repo, wt)


def run_once(worktree: str, cfg: dict, workspace: str, task_id: int, tag: str = "") -> dict:
    """Start, test, collect, remove: one complete sandbox run. Always returns a record for the hub."""
    t0 = time.monotonic()
    box = open_sandbox(worktree, cfg, workspace, task_id, tag)
    if box is None:
        want = cfg.get("compose") or COMPOSE_FILES[0]
        return {"status": "error", "command": "", "services": [], "logs": "", "duration": 0,
                "output": f"no sandbox compose file in this checkout (expected {want})"}
    try:
        box.up()
        return box.evidence(t0)
    except SandboxError as exc:
        return {"status": "error", "command": "", "services": [], "logs": box.logs() if box.started else "",
                "output": str(exc), "duration": round(time.monotonic() - t0, 1)}
    finally:
        box.down()
