"""A first run in one command: a hub, a coding agent, a reviewing agent and one small task, on a repository where
nothing can go wrong.

    agentcollab pilot --new-repo agentcollab-pilot      a private repository of yours, created for this
    agentcollab pilot --repo you/throwaway              or one that exists and has a commit

It runs what docs/PILOT.md describes by hand, with the same commands: `agentcollab serve`, and one
`agentcollab worker` each for a coder and a reviewer, on the agent CLIs found on this machine. It creates one task
and follows it to the merge. Everything it starts runs here and is stopped when it ends, and what happened, step
by step, is written to pilot-report.md.
"""

from __future__ import annotations

import contextlib
import difflib
import getpass
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess  # nosec B404
import sys
import time
from pathlib import Path

import httpx

from . import __version__
from .atlassian import AtlassianError, Confluence, Jira, category
from .github import GitHub, GitHubError
from .sdk import Client, HubError
from .worker import PRESETS, edit_flags

CLIS = ("claude", "codex", "qwen", "gemini")          # looked for on PATH, in this order
RUNTIMES = {"claude": "claude-code", "codex": "codex-cli", "qwen": "qwen-code", "gemini": "gemini-cli"}
TASK = "Add {name}.py with greet(name) and a test for it"
DETAIL = ("Create `{name}.py` with a function `greet(name: str) -> str` that returns `Hello, <name>!`, and "
          "`test_{name}.py` with one pytest test for it. Change nothing else.")
# what the pilot publishes to Confluence: the things a page's markup is rewritten for (list, table, code)
NOTES = """# AgentCollab pilot

Published by the hub's pilot run. It has **bold** text, `code` and a [link](https://github.com/mahi80/AgentCollab).

- a list
  - with a nested item
- a second item

| Step | Result |
| --- | --- |
| publish | this page |

```py
def greet(name):
    return f"Hello, {name}!"
```
"""
EDIT = ("a second item", "a second item, edited in Confluence")
COMMENT = "Written in Jira by the pilot, the way a person would: call {{greet()}} from *hello.py*."
COMMENT_HERE = "call `greet()` from **hello.py**"
STEPS = ("the coder takes the task", "a pull request opens", "the reviewer takes the review",
         "the review approves", "the merge waits for a person", "the pull request is merged")
ENDED = ("merged", "failed", "blocked", "cancelled")


class Stop(Exception):
    """The pilot cannot go on; the text says why and what to do."""


def stand_in(prompt: str) -> str:
    """The `demo` preset: no model. Asked for a review it approves; given a task in a worktree it writes the two
    files of the pilot's task. It shows that the hub, git and GitHub are wired up, and nothing about an agent."""
    if "VERDICT:" in prompt:
        return "(stand-in reviewer: no model read this change)\nVERDICT: APPROVE"
    if "git worktree" in prompt:
        asked = re.search(r"Create `(\w+)\.py`", prompt)
        module = asked.group(1) if asked else "hello"
        Path(f"{module}.py").write_text('"""A greeting."""\n\n\ndef greet(name: str) -> str:\n'
                                        '    return f"Hello, {name}!"\n', encoding="utf-8")
        Path(f"test_{module}.py").write_text(f"from {module} import greet\n\n\ndef test_greet():\n"
                                             '    assert greet("Ada") == "Hello, Ada!"\n', encoding="utf-8")
        return f"(stand-in coder: no model wrote this) {module}.py and test_{module}.py written"
    return "(stand-in: nothing to do)"


def free_name(clone: Path) -> str:
    """`hello`, or `hello2`, `hello3`… where an earlier pilot has left its files in this repository."""
    n, name = 1, "hello"
    while (clone / f"{name}.py").exists():
        n += 1
        name = f"hello{n}"
    return name


def choose(coder: str | None, reviewer: str | None, found: list[str]) -> tuple[str, str, list[str]]:
    """Which agents run: the ones asked for, else the first two CLIs found here, and `demo` when there is none."""
    notes = []
    if not coder:
        coder = found[0] if found else "demo"
    if not reviewer:
        reviewer = next((c for c in found if c != coder), coder)
    if "demo" in (coder, reviewer):
        notes.append("`demo` is a stand-in, not an agent: it shows that the hub, git and GitHub work together. "
                     "Install an agent CLI (claude, codex, qwen or gemini) for a real run.")
    elif coder == reviewer:
        notes.append(f"Coder and reviewer are both `{coder}`: with a second vendor's CLI one would review the other.")
    return coder, reviewer, notes


def worker_args(agent: str) -> list[str]:
    return ["--preset", agent] if agent in PRESETS else ["--cmd", agent]


def describe(agent: str) -> str:
    """The command line a worker gives this agent, as a person would type it."""
    if agent not in PRESETS:
        return f"`{agent}`"
    if agent == "demo":
        return "the built-in stand-in (no model)"
    shown = " ".join("…" if a == "{prompt}" else a for a in PRESETS[agent])
    extra = " ".join(edit_flags(PRESETS[agent]))
    return f"`{shown}`" + (f", plus `{extra}` where it works on the task's files" if extra else "")


def version_of(program: str) -> str:
    try:
        p = subprocess.run([program, "--version"], capture_output=True, encoding="utf-8",  # noqa: S603 # nosec B603
                           errors="replace", timeout=30, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return "not found"
    return ((p.stdout or p.stderr).strip().splitlines() or ["?"])[0][:80]


def github_token() -> tuple[str, str]:
    """The token the hub gets for GitHub, and where it came from. It is never printed."""
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(name):
            return os.environ[name], f"${name}"
    gh = shutil.which("gh")
    if gh:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            p = subprocess.run([gh, "auth", "token"], capture_output=True, encoding="utf-8",  # noqa: S603 # nosec B603
                               errors="replace", timeout=30, check=False, stdin=subprocess.DEVNULL)
            if p.returncode == 0 and p.stdout.strip():
                return p.stdout.strip(), "the gh CLI's sign-in"
    return "", ""


def git(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}        # a missing credential is an error, not a question
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, encoding="utf-8",  # noqa: S603, S607 # nosec B603 B607
                          errors="replace", timeout=300, check=False, stdin=subprocess.DEVNULL)


class Started:
    """What the pilot started. Each runs in a process group of its own, so that stopping a worker also stops the
    agent CLI it is in the middle of."""

    def __init__(self, logs: Path):
        self.logs, self.running = logs, []

    def start(self, name: str, argv: list[str], env: dict, cwd: str | None = None) -> subprocess.Popen:
        # the log and the process outlive this call: stop() ends the one and closes the other
        # pylint: disable=consider-using-with
        log = open(self.logs / f"{name}.log", "w", encoding="utf-8")   # noqa: SIM115
        own_group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                     else {"start_new_session": True})
        p = subprocess.Popen(argv, env={**env, "PYTHONUNBUFFERED": "1"}, cwd=cwd, stdout=log,  # noqa: S603 # nosec B603
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **own_group)
        self.running.append((name, p, log))
        return p

    def stopped(self) -> tuple[str, int] | None:
        return next(((name, p.returncode) for name, p, _ in self.running if p.poll() is not None), None)

    def _signal(self, p: subprocess.Popen, hard: bool) -> None:
        with contextlib.suppress(OSError):
            if os.name != "nt":
                os.killpg(p.pid, signal.SIGKILL if hard else signal.SIGTERM)
            elif hard:
                p.kill()
            else:
                p.terminate()

    def stop(self) -> None:
        for _, p, _ in reversed(self.running):
            if p.poll() is None:
                self._signal(p, hard=False)
        deadline = time.monotonic() + 10
        for _, p, log in self.running:
            try:
                p.wait(max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                self._signal(p, hard=True)
            log.close()
        self.running = []


def user_name() -> str:
    try:
        return getpass.getuser() or "human"
    except (KeyError, OSError):       # no such user in this container's user database
        return "human"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def tail(path: Path, lines: int = 40) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


class Pilot:
    def __init__(self, args, out=print):
        self.args, self.out = args, out
        self.t0 = time.monotonic()
        self.events: list[tuple[str, str]] = []
        self.done: dict[str, str] = {}             # step -> when it happened
        self.facts: list[tuple[str, str]] = []     # the report's first table
        self.notes: list[str] = []
        self.outcome = "did not start"
        self.dir = Path(args.dir or f"agentcollab-pilot-{time.strftime('%Y%m%d-%H%M%S')}").resolve()
        self.started: Started | None = None
        self.admin: Client | None = None
        self.task_id: int | None = None
        self.twin: dict | None = None              # what reached Jira and Confluence, when that was asked for
        self.doc: int | None = None                # the document published to Confluence
        self.checks: list[tuple[str, bool, str]] = []   # there and back: what, did it, detail

    # ---------- telling what happens ----------
    def clock(self) -> str:
        s = int(time.monotonic() - self.t0)
        return f"{s // 60:02d}:{s % 60:02d}"

    def say(self, text: str, step: str | None = None) -> None:
        self.events.append((self.clock(), text))
        if step and step not in self.done:
            self.done[step] = self.clock()
        self.out(f"{self.clock()}  {text}")

    # ---------- before anything is started ----------
    def prepare(self) -> dict:
        a = self.args
        if not shutil.which("git"):
            raise Stop("git is not installed on this machine")
        if not (a.repo or a.new_repo):
            raise Stop("say which repository to use: --new-repo NAME creates a private one of yours for this, "
                       "--repo OWNER/NAME uses one that exists (it gets one pull request with two small files)")
        if (a.jira_project or a.confluence_space) and not (os.environ.get("JIRA_URL") and os.environ.get("JIRA_TOKEN")):
            raise Stop("--jira-project and --confluence-space need the hub to reach your site: set JIRA_URL, "
                       "JIRA_EMAIL and JIRA_TOKEN (an API token) in this terminal first")
        token, source = github_token()
        if not token:
            raise Stop("the hub needs a GitHub token to open the pull request: sign in with `gh auth login`, or "
                       "set GITHUB_TOKEN (fine-grained: contents and pull requests, read and write, on the "
                       "pilot's repository)")
        found = [c for c in CLIS if shutil.which(c)]
        coder, reviewer, self.notes = choose(a.coder, a.reviewer, found)
        gh = GitHub(token=token)
        try:
            info = gh.create_repo(a.new_repo, description="AgentCollab pilot: safe to delete") if a.new_repo \
                else gh.repo(a.repo)
        except GitHubError as e:
            raise Stop(f"GitHub did not give the repository: {e}") from e
        self.facts += [
            ("AgentCollab", __version__),
            ("System", f"{platform.system()} {platform.release()}, Python {platform.python_version()}, "
                       f"{version_of('git')}"),
            ("Repository", f"{info['full_name']} ({'private' if info.get('private') else 'public'}), "
                           f"base branch `{info['default_branch']}`"),
            ("GitHub token", f"from {source}"),
            ("Agent CLIs found here", ", ".join(found) or "none"),
            ("Coder", f"{coder}" + (f" ({version_of(coder)})" if coder in CLIS else "") + f": {describe(coder)}"),
            ("Reviewer", f"{reviewer}" + (f" ({version_of(reviewer)})" if reviewer in CLIS else "")
                         + f": {describe(reviewer)}"),
        ]
        if a.jira_project or a.confluence_space:
            self.facts.append(("Jira and Confluence", f"{os.environ['JIRA_URL']}: project "
                               f"{a.jira_project or '-'}, space {a.confluence_space or '-'}"))
        return {"token": token, "info": info, "coder": coder, "reviewer": reviewer}

    def confirm(self, info: dict) -> None:
        """One pull request is opened and merged in this repository: a person says yes to that."""
        a = self.args
        self.out(f"This opens one pull request in {info['full_name']} (two small files) and merges it into "
                 f"`{info['default_branch']}` once it is reviewed and approved.")
        if a.yes or (a.new_repo and info.get("created_now")):
            return
        if not sys.stdin.isatty():
            raise Stop("nobody is at a terminal to confirm that: add --yes")
        if input("Go on? [y/N] ").strip().lower() not in ("y", "yes"):
            raise Stop("stopped before anything was started")

    def clone(self, info: dict) -> Path:
        clone = self.dir / "repo"
        p = git("clone", "--quiet", info["clone_url"], str(clone))
        if p.returncode != 0:
            raise Stop(f"git could not clone {info['clone_url']}:\n{(p.stderr or p.stdout).strip()[:600]}\n"
                       "The workers push with this machine's git credentials, not with the hub's token. "
                       "`gh auth setup-git` lets git use the gh sign-in.")
        if git("rev-parse", "--verify", "--quiet", "HEAD", cwd=str(clone)).returncode != 0:
            raise Stop(f"{info['full_name']} has no commit yet: add a README on GitHub and start again")
        if not git("config", "user.email", cwd=str(clone)).stdout.strip():
            git("config", "user.name", "AgentCollab pilot", cwd=str(clone))
            git("config", "user.email", "pilot@agentcollab.invalid", cwd=str(clone))
        push = git("push", "--dry-run", "origin", "HEAD:refs/heads/agentcollab-pilot-check", cwd=str(clone))
        if push.returncode != 0:
            raise Stop(f"git on this machine cannot push to {info['full_name']}:\n"
                       f"{(push.stderr or push.stdout).strip()[:600]}\n`gh auth setup-git` lets git use the gh "
                       "sign-in.")
        return clone

    # ---------- the hub, the project, the two workers ----------
    def start_hub(self, token: str) -> str:
        port = free_port()
        url = f"http://127.0.0.1:{port}"
        admin_token = "ac_admin_" + secrets.token_urlsafe(18)
        human = os.environ.get("AGENTCOLLAB_HUMAN") or user_name()
        env = {**os.environ, "AGENTCOLLAB_ADMIN_TOKEN": admin_token, "AGENTCOLLAB_HUMAN": human,
               "GITHUB_TOKEN": token, "AGENTCOLLAB_FILES": str(self.dir / "files")}
        hub = self.started.start("hub", [sys.executable, "-m", "agentcollab.cli", "serve", "--port", str(port),
                                         "--db", str(self.dir / "hub.db")], env)
        deadline = time.monotonic() + 60
        while True:
            if hub.poll() is not None:
                raise Stop(f"the hub did not start (exit {hub.returncode}):\n{tail(self.dir / 'hub.log', 15)}")
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(url + "/healthz", timeout=2).status_code == 200:
                    break
            if time.monotonic() > deadline:
                raise Stop(f"the hub did not answer on {url} within a minute: see {self.dir / 'hub.log'}")
            time.sleep(0.2)
        self.admin = Client(url, admin_token)
        self.say(f"hub up: {url}")
        self.out(f"       its web UI takes this token until the pilot ends: {admin_token}")   # not in the report
        return url

    def start_agents(self, url: str, plan: dict, clone: Path) -> None:
        a, admin, info = self.args, self.admin, plan["info"]
        admin.create_workspace("pilot", info["full_name"], info["default_branch"], ci_required=False)
        if a.pre_push_review:
            admin.workspace_settings("pilot", pre_push_review=True)
        twin = {}
        if a.jira_project:     # this task only: issues waiting in the project for agents are not the pilot's to start
            twin["jira"] = {"project": a.jira_project, "import_label": ""}
        if a.confluence_space:
            twin["confluence"] = {"space": a.confluence_space,
                                  **({"parent": a.confluence_parent} if a.confluence_parent else {})}
        if twin:
            admin.workspace_settings("pilot", twin=twin)
        if a.confluence_space:
            self.doc = admin.add_artifact(f"AgentCollab pilot {time.strftime('%Y-%m-%d %H.%M.%S')}", "doc", "pilot",
                                          text=NOTES)["id"]
        for name, agent, cap in (("coder", plan["coder"], "code"), ("reviewer", plan["reviewer"], "review")):
            token = admin.register(name, RUNTIMES.get(agent, "custom"), [cap], workspaces=["pilot"])["token"]
            argv = [sys.executable, "-m", "agentcollab.cli", "worker", *worker_args(agent), "--repo", str(clone),
                    "--workspace", "pilot", "--timeout", str(a.agent_timeout), "--instance", f"pilot:{name}",
                    "--poll", str(a.poll)]
            if a.checks and name == "coder":
                argv += ["--checks", a.checks]
            env = {**os.environ, "AGENTCOLLAB_URL": url, "AGENTCOLLAB_TOKEN": token, "GIT_TERMINAL_PROMPT": "0"}
            self.started.start(name, argv, env, cwd=str(clone))
        self.say(f"two workers up: coder = {plan['coder']}, reviewer = {plan['reviewer']}")

    # ---------- one task, followed to its end ----------
    def decide_merge(self, approval: dict, pr: int | None) -> bool:
        """The merge is a person's decision. Returns False when the pilot ends here."""
        a = self.args
        if not a.approve:
            if not sys.stdin.isatty():
                self.outcome = ("stopped at the merge approval: everything before it worked, and nobody was at a "
                                "terminal to approve (run again with --approve to include the merge)")
                return False
            if input(f"Merge pull request #{pr}? [y/N] ").strip().lower() not in ("y", "yes"):
                self.outcome = "stopped at the merge approval: you said no"
                return False
        try:
            self.admin.decide(approval["id"], True, "pilot")
            self.say("approved" + (" (--approve)" if a.approve else " by you"))
        except HubError as e:
            self.say(f"the merge did not go through: {e}")
        return True

    def follow(self) -> None:
        admin, tid = self.admin, self.task_id
        seen: set = set()
        deadline, synced = time.monotonic() + self.args.timeout, time.monotonic()
        self.outcome = f"not finished after {self.args.timeout:.0f} seconds"

        def once(key, text: str, step: str | None = None) -> bool:
            if key in seen:
                return False
            seen.add(key)
            self.say(text, step)
            return True
        while time.monotonic() < deadline:
            time.sleep(self.args.poll)
            gone = self.started.stopped()
            if gone:
                self.outcome = f"the {gone[0]} process stopped (exit {gone[1]}): see {gone[0]}.log"
                return
            try:
                t, tasks, waiting = admin.task(tid), admin.tasks(), admin.approvals("pending")
            except HubError as e:
                once(("hub", str(e)), f"the hub answered with an error: {e}")
                continue
            if t["claimed_by"]:
                once("claimed", f"{t['claimed_by']} took task #{tid} · branch {t['branch']}", STEPS[0])
            if t.get("has_live_diff"):
                once("diff", "its uncommitted changes are visible in the hub (Changes tab)")
            if t["status"] == "mr_review":
                once("mr", "internal merge request raised: nothing is pushed until a reviewer approves it")
            if t["pr_number"]:
                once("pr", f"pull request #{t['pr_number']} opened: {t['pr_url']}", STEPS[1])
            children = [x for x in tasks if x.get("parent_id") == tid]
            for x in children:
                if x["kind"] == "review" and x["claimed_by"]:
                    once(("review", x["id"]), f"{x['claimed_by']} took review task #{x['id']}", STEPS[2])
                if x["kind"] == "fix":
                    once(("fix", x["id"]), f"fix task #{x['id']} for the coder: {x['title']}")
                if x["status"] in ("blocked", "failed"):
                    once(("stuck", x["id"]), f"{x['kind']} task #{x['id']} is {x['status']}: "
                                             f"{(x['result'] or '')[:300]}")
            if t["review_verdict"]:
                once(("verdict", t["review_verdict"], sum(x["kind"] == "review" for x in children)),
                     "review: approved" if t["review_verdict"] == "approve" else "review: changes requested",
                     STEPS[3] if t["review_verdict"] == "approve" else None)
            approval = next((x for x in waiting if x.get("task_id") == tid and x["kind"] == "merge"), None)
            if approval and once(("approval", approval["id"]),
                                 f"approval #{approval['id']}: the merge waits for a person", STEPS[4]):
                if not self.decide_merge(approval, t["pr_number"]):
                    return
                continue
            if t["status"] == "merged":
                self.say(f"pull request #{t['pr_number']} merged into {t['base']}", STEPS[5])
                self.outcome = "passed"
                return
            if t["status"] in ENDED:
                self.outcome = f"task #{tid} ended {t['status']}: {(t['result'] or '').strip()[:600]}"
                return
            if t["pr_number"] and time.monotonic() - synced > 15:      # no webhook reaches a hub on localhost
                synced = time.monotonic()
                with contextlib.suppress(HubError):
                    admin.sync(tid)

    def check(self, what: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((what, ok, detail))
        self.say(f"{'ok' if ok else 'NOT OK'}: {what}" + (f" ({detail.splitlines()[0][:150]})" if detail else ""))
        return ok

    def link(self, system: str, local_id: int | None) -> dict | None:
        return next((x for x in (self.twin or {}).get("links", []) if x["system"] == system
                     and x["local_id"] == local_id and not x["pending"]), None)

    def mirror(self) -> None:
        """What reached Jira and Confluence, and whether what people do there comes back. The pilot does what a
        person would, with the account the hub uses: a comment on the issue, a changed word on the page."""
        a, admin = self.args, self.admin
        if not (a.jira_project or a.confluence_space):
            return
        try:
            self.twin = admin.twin_sync("pilot")
            issue = self.link("jira", self.task_id) if a.jira_project else None
            page = self.link("confluence", self.doc) if a.confluence_space else None
            if a.jira_project and self.check("the task is an issue in Jira", bool(issue), (issue or {}).get("url", "")):
                jira = Jira()
                there = jira.get_issue(issue["remote"])["fields"]
                if not a.task:
                    self.check("its text is in Jira's markup", "{{" in (there.get("description") or ""),
                               (there.get("description") or "").split("\n")[0][:150])
                if self.outcome == "passed":
                    status = there.get("status") or {}
                    self.check("the issue is done", category({"fields": there}) == "done", status.get("name", ""))
                jira.comment(issue["remote"], COMMENT)
            if a.confluence_space and self.check("the document is a page in Confluence", bool(page),
                                                 (page or {}).get("url", "")):
                confluence = Confluence()
                there = confluence.get_page(page["remote"])
                if self.check("the page holds the text", EDIT[0] in there["body"]):
                    confluence.update_page(there["id"], there["title"], there["body"].replace(*EDIT),
                                           there["version"] + 1, "edited by the pilot, the way a person would")
            said = proposed = None
            for _ in range(6):                       # Jira's search needs a moment to see a new comment
                time.sleep(a.poll)
                self.twin = admin.twin_sync("pilot")
                said = issue and any(COMMENT_HERE in m["text"] for m in admin.messages("pilot", limit=100))
                versions = admin.artifact(self.doc)["versions"] if page else []
                proposed = versions[-1] if versions and versions[-1]["status"] == "proposed" else None
                if (said or not issue) and (proposed or not page):
                    break
            if issue:
                self.check("a comment written in Jira reached the room, as Markdown", bool(said))
            if page and self.check("an edit made on the page came back as a proposal", bool(proposed),
                                   (proposed or {}).get("summary", "")):
                text = admin.artifact_text(self.doc, version=proposed["version"])["text"]
                diff = "\n".join(difflib.unified_diff(NOTES.replace(*EDIT).splitlines(), text.splitlines(),
                                                       "published, with the edit", "came back", lineterm=""))
                self.check("the proposal is the same document with that edit in it", not diff, diff[:2000])
        except (HubError, AtlassianError, httpx.HTTPError) as e:
            self.check("Jira and Confluence could be asked", False, str(e))
        for x in (self.twin or {}).get("links", []):
            if x["system"] != "github":
                self.say(f"{x['system']}: {x['remote']} for {x['local'][:60]} ({x['state']})"
                         + (f" · problem: {x['error']}" if x["error"] else ""))
        for problem in ((self.twin or {}).get("report") or {}).get("errors", []):
            self.check("a pass over Jira and Confluence without a problem", False, problem)
        failed = [what for what, ok, _ in self.checks if not ok]
        if failed and self.outcome == "passed":
            self.outcome = "the task was merged, but with Jira and Confluence this did not hold: " + "; ".join(failed)

    # ---------- what is left behind ----------
    def report(self) -> Path:
        lines = [f"# AgentCollab pilot: {self.outcome.splitlines()[0][:120]}", "",
                 f"{time.strftime('%Y-%m-%d %H:%M')}, took {self.clock()}.", "", "| | |", "|---|---|"]
        lines += [f"| {k} | {v} |" for k, v in self.facts]
        lines += ["", *[f"> {n}" for n in self.notes], "", "## What was expected", "", "| Step | Happened | At |",
                  "|---|---|---|"]
        lines += [f"| {s} | {'yes' if s in self.done else 'no'} | {self.done.get(s, '')} |" for s in STEPS]
        lines += ["", "## Timeline", "", "```", *[f"{at}  {text}" for at, text in self.events], "```", ""]
        if self.outcome != "passed":
            lines += ["## Where it stopped", "", "```", self.outcome, "```", ""]
        admin = self.admin
        if admin and self.task_id:
            with contextlib.suppress(HubError, httpx.HTTPError):
                t = admin.task(self.task_id)
                lines += ["## The task", "", f"Status `{t['status']}`, attempts {t['attempts']}.", "", "```",
                          (t["result"] or "(no result text)").strip()[:3000], "```", ""]
                spend = admin.tokens("pilot")
                if spend.get("agents"):
                    lines += ["## Agent runs, as the hub recorded them", "", "| Agent | Runs | Tokens | Cost (USD) |",
                              "|---|---|---|---|"]
                    lines += [f"| {name} | {s['runs']} | {s['tokens']:,} | {s['cost_usd'] or ''} |"
                              for name, s in spend["agents"].items()]
                    lines.append("")
                lines += ["## The project's room", "", "```"]
                lines += [f"{m['sender']}: {m['text'][:400]}" for m in admin.messages("pilot", limit=60)]
                lines += ["```", ""]
        if self.twin or self.checks:
            lines += ["## Jira and Confluence", "", "| System | There | Here | State | Problem |",
                      "|---|---|---|---|---|"]
            lines += [f"| {x['system']} | [{x['remote']}]({x['url']}) | {x['local'][:70]} | {x['state']} | "
                      f"{x['error']} |" for x in (self.twin or {}).get("links", []) if x["system"] != "github"]
            lines += ["", "| There and back | Held | |", "|---|---|---|"]
            lines += [f"| {what} | {'yes' if ok else 'NO'} | {detail.splitlines()[0][:200] if detail else ''} |"
                      for what, ok, detail in self.checks]
            lines += ["", *[f"```diff\n{detail}\n```\n" for _, ok, detail in self.checks
                            if not ok and "\n" in detail]]
        for name in ("coder", "reviewer", "hub"):
            text = tail(self.dir / f"{name}.log")
            if text:
                lines += [f"## {name}.log (last lines)", "", "```", text[-6000:], "```", ""]
        lines += ["When something did not work, this file is what to send back, together with the versions above.", ""]
        path = self.dir / "pilot-report.md"
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def run(self) -> int:
        with contextlib.suppress(ValueError, OSError):     # not the main thread, or no such signal here
            # `kill <pid>` ends the pilot the way Ctrl+C does: what it started is stopped, the report is written
            signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            plan = self.prepare()
            self.confirm(plan["info"])
            self.dir.mkdir(parents=True, exist_ok=True)
            self.started = Started(self.dir)
            for k, v in self.facts:
                self.out(f"  {k + ':':<24}{v}")
            for n in self.notes:
                self.out(f"  note: {n}")
            clone = self.clone(plan["info"])
            url = self.start_hub(plan["token"])
            self.start_agents(url, plan, clone)
            name = free_name(clone)
            title = self.args.task or TASK.format(name=name)
            self.task_id = self.admin.create_task("pilot", title, "" if self.args.task else DETAIL.format(name=name),
                                                  requires=["code"])["id"]
            self.say(f"task #{self.task_id} created: {title}")
            self.follow()
            self.mirror()
        except Stop as e:
            self.outcome = str(e)
        except (HubError, httpx.HTTPError) as e:
            self.outcome = f"the hub could not be reached or refused a call: {e}"
        except KeyboardInterrupt:
            self.outcome = "interrupted"
        finally:
            path = None
            if self.dir.exists():
                with contextlib.suppress(OSError):
                    path = self.report()
            if self.started:
                self.started.stop()
        self.out("")
        self.out("PASSED: the task went from an idea to a merged pull request."
                 + (" Jira and Confluence: there and back." if self.checks else "") if self.outcome == "passed"
                 else f"NOT PASSED: {self.outcome}")
        if path:
            self.out(f"Report: {path}")
        return 0 if self.outcome == "passed" else 1


if __name__ == "__main__":      # the `demo` preset runs this file as its agent
    print(stand_in(sys.argv[1] if len(sys.argv) > 1 else ""))
