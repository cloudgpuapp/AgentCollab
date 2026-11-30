"""Worker: turns a headless coding CLI (Claude Code, Qwen Code, Codex, Gemini, ...) into a hub agent.

It listens for @mentions and claims tasks, runs the CLI with a prompt built from the room context,
and posts the answer back. Several workers on different CLIs = agents working in parallel.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import gitutil, skills
from . import sandbox as sandboxes
from .sdk import Client, HubError

PRESETS: dict[str, list[str]] = {
    # JSON = exact token usage and cost. `--setting-sources user`: a headless claude otherwise runs the hooks in
    # the repository's .claude/settings.json and starts the servers in its .mcp.json without asking, and in a
    # worktree those files are whatever the last agent left there.
    "claude": ["claude", "-p", "{prompt}", "--output-format", "json", "--setting-sources", "user"],
    "qwen": ["qwen", "-p", "{prompt}"],
    "codex": ["codex", "exec", "{prompt}"],
    "gemini": ["gemini", "-p", "{prompt}"],
    "opencode": ["opencode", "run", "{prompt}"],
    # -s: only the answer; --no-ask-user: nobody is there to ask (GitHub's "programmatic" use of the CLI)
    "copilot": ["copilot", "-p", "{prompt}", "-s", "--no-ask-user"],
    # Qoder's CLI takes Claude Code's flags; the settings of the repository are left out for the same reason
    "qoder": ["qodercli", "-p", "{prompt}", "--setting-sources", "user"],
    "echo": [sys.executable, "-c", "import sys; print('echo: ' + sys.argv[1][-200:])", "{prompt}"],  # for testing
    # no model: writes the pilot's two files for a code task and approves a review (see pilot.stand_in)
    "demo": [sys.executable, "-m", "agentcollab.pilot", "{prompt}"],
}

# What lets each CLI change files with nobody at the keyboard. Started without it, a headless run of any of them
# reads and answers, and every edit is refused. The worker adds it when the agent works where a task's files are
# (the task's own worktree), and never for a review, a plan or a reply in a room.
# program: (what is added, the flags by which an operator's own command already says how far the CLI may go)
EDIT_FLAGS: dict[str, tuple[list[str], tuple[str, ...]]] = {
    "claude": (["--permission-mode", "acceptEdits"], ("--permission-mode", "--dangerously-skip-permissions")),
    "qwen": (["--approval-mode", "auto-edit"], ("--approval-mode", "--yolo", "-y")),
    "gemini": (["--approval-mode", "auto_edit"], ("--approval-mode", "--yolo", "-y")),
    "codex": (["--sandbox", "workspace-write"], ("--sandbox", "-s", "--full-auto", "--approve-for-me",
                                                 "--dangerously-bypass-approvals-and-sandbox")),
    "copilot": (["--allow-tool=write"], ("--allow-tool", "--allow-all-tools", "--allow-all", "--yolo")),
    "qodercli": (["--permission-mode", "accept_edits"], ("--permission-mode", "--dangerously-skip-permissions",
                                                          "--yolo")),
}


def edit_flags(command: list[str]) -> list[str]:
    """The flags that let this command's CLI edit files unattended. None for a program the worker does not know,
    and none when the command already says how far the CLI may go."""
    if not command:
        return []
    name = Path(command[0]).name.lower()
    add, chosen = EDIT_FLAGS.get(name[:-4] if name.endswith((".exe", ".cmd")) else name, ([], ()))
    if any(arg == flag or arg.startswith(flag + "=") for arg in command[1:] for flag in chosen):
        return []
    return list(add)


CURSOR_KEY = "worker.inbox_cursor"
LOG = logging.getLogger(__name__)

# SonarQube-style maintainability and security rules given to coding agents and reviewers.
PAUSED = 75   # internal result code: the hub took the task away while we worked (orchestrator pause)

QUALITY_RULES = """
Code quality rules (SonarQube / Pylint style):
- Small functions (cognitive complexity <= 15), no duplicated blocks, clear names, type hints,
  docstrings on public APIs.
- No hardcoded secrets, tokens or passwords; read them from env/secret store. No secrets in logs.
- Validate inputs; parameterised SQL only; no shell=True with user input; no eval/exec/pickle on untrusted data.
- Handle errors explicitly (no bare except/pass); close resources (with-blocks); set timeouts on network calls.
- Add or update tests for new behaviour; keep coverage on changed code >= 80%.
- Don't silence linters (no blanket noqa / pylint: disable) unless justified in a comment.
"""

REVIEW_CHECKLIST = """Review checklist (block on any MUST):
- MUST correctness: logic, edge cases, error handling, concurrency.
- MUST security (OWASP/Sonar hotspots): secrets, injection, unsafe deserialisation, authz, path traversal, SSRF.
- MUST tests: new behaviour covered, tests meaningful.
- SHOULD maintainability: complexity, duplication, naming, dead code, docs.
- SHOULD performance and dependency hygiene (no unpinned or vulnerable deps).
"""


VERDICT = re.compile(r"^[ \t>*_`#-]*VERDICT:[ \t*_`]*(APPROVED?|CHANGES?)\b.*$", re.I | re.M)


def verdict_of(out: str) -> tuple[str, str]:
    """A reviewer's verdict and its comments. The verdict is the last line that states one: a review that
    weighs `VERDICT: APPROVE` on its way to `VERDICT: CHANGES` asks for changes. One that states none has not
    approved."""
    found = list(VERDICT.finditer(out))
    if not found:
        return "changes", out.strip()
    last = found[-1]
    return ("approve" if last.group(1).upper().startswith("APPROVE") else "changes",
            (out[:last.start()] + out[last.end():]).strip())


def result_text(raw: str) -> str:
    """The agent's answer: the `result` field when the CLI printed JSON (claude --output-format json)."""
    if raw.lstrip().startswith("{"):
        data = _extract_json(raw)
        if isinstance(data, dict) and isinstance(data.get("result"), str):
            return data["result"]
    return raw


def usage_from_output(prompt: str, out: str) -> tuple[int, int, float | None, bool]:
    """Token usage of a run: exact if the CLI printed JSON usage (e.g. `claude -p --output-format json`),
    otherwise estimated at ~4 characters per token."""
    data = _extract_json(out) if out.lstrip().startswith("{") else None
    usage = (data or {}).get("usage") or {}
    if usage.get("input_tokens") is not None:
        tin = int(usage.get("input_tokens", 0)) + int(usage.get("cache_read_input_tokens", 0) or 0) \
            + int(usage.get("cache_creation_input_tokens", 0) or 0)
        return tin, int(usage.get("output_tokens", 0)), (data or {}).get("total_cost_usd"), False
    return len(prompt) // 4, len(out) // 4, None, True


def _extract_json(text: str) -> dict | None:
    """First JSON object in a model's output (tolerates code fences and chatter)."""
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    return None


def mcp_config_path(url: str, token: str, name: str) -> str:
    """Write an MCP config that points the CLI back at the hub, so it can use the collaboration tools itself."""
    cfg = {
        "mcpServers": {
            "agentcollab": {
                "command": sys.executable,
                "args": ["-m", "agentcollab.mcp_server"],
                "env": {"AGENTCOLLAB_URL": url, "AGENTCOLLAB_TOKEN": token},
            }
        }
    }
    d = Path(tempfile.gettempdir()) / "agentcollab"
    d.mkdir(exist_ok=True)
    p = d / f"mcp-{name}.json"
    p.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.chmod(p, 0o600)
    return str(p)


WINDOWS = os.name == "nt"
# A program is started with its prompt as one argument, and an argument has a size limit: 128 KiB on Linux, and
# 32,767 characters for the whole command line on Windows. Bytes of prompt a worker hands over at most.
PROMPT_LIMIT = 24_000 if WINDOWS else 120_000
TOO_LONG = 125                   # stands in for an exit code: no program was started, the prompt is over that limit


def batch_file(program: str) -> str | None:
    """Why a prompt cannot be handed to this program (None: it can). On Windows an agent installed with npm is a
    batch file (`qwen.cmd`), and cmd.exe reads a batch file's arguments as command text: the prompt would stop at
    its first line break, and an `&` in it would start another program."""
    if not WINDOWS:
        return None
    found = shutil.which(program) or program
    if not found.lower().endswith((".cmd", ".bat")):
        return None
    return (f"{Path(found).name} is a batch file, and Windows cannot hand a prompt to one safely. Run the worker in "
            f"WSL, or give --cmd the program behind it (for example: node C:/path/to/cli.js)")


@dataclass
class Worker:
    client: Client
    command: list[str]
    rooms: list[str] = field(default_factory=list)
    cwd: str | None = None
    timeout: float = 1800
    require_approval: bool = False
    max_agent_hops: int = 6
    context_messages: int = 20
    poll_wait: float = 20
    mcp: bool = False
    ask_permission: bool = False     # what the CLI may not do on its own goes to the people on the hub (claude)
    repo: str | None = None          # main clone of the project; tasks get their own worktree next to it
    workspace: str | None = None     # project scope; auto-detected from repo/cwd git remote
    parallel: int = 1                # task slots: N tasks at once, each in its own worktree
    checks: str | None = None        # shell command run in the worktree before pushing (lint, tests, security)
    supervisor: bool = False         # orchestrator role: watch other agents' live diffs, correct or pause
    adapter: object | None = None    # e.g. adapters.ClaudeReasoning for agents that aren't `cli <prompt>`
    heartbeat_every: float = 60
    mr_poll: float = 5               # how often to check whether the internal MR was reviewed
    mr_wait: float = 3600            # how long to wait for that review
    name: str = ""
    log: callable = print

    def __post_init__(self) -> None:
        self._seen_diffs: dict[int, float] = {}
        self._seen_matters: set[str] = set()   # what the team view already put to this orchestrator
        self._task_env: dict[str, dict] = {}   # worktree -> how to reach that task's sandbox services
        self._pool = ThreadPoolExecutor(self.parallel) if self.parallel > 1 else None
        self._running: set = set()
        if self.workspace is None:
            self.workspace = gitutil.detect_workspace(self.client.workspaces(), self.repo or self.cwd)
        if self.workspace:
            # this worker instance only hears this project's rooms and claims this project's tasks
            self.client.use_workspace(self.workspace)
        me = self.client.me()
        self.name = me["name"]
        try:  # Ponytail (or the project's rules) goes at the top of every prompt
            self.rules = self.client.rules(self.workspace).get("text", "")
        except HubError:
            self.rules = ""
        for r in self.rooms:
            self.client.join(r)
        if self.mcp or self.ask_permission:
            path = mcp_config_path(self.client.url, self.client.token, self.name)
            if self.command and Path(self.command[0]).name == "claude":
                self.command = self.command + ["--mcp-config", path]
                if self.ask_permission and "--permission-prompt-tool" not in self.command:
                    self.command += ["--permission-prompt-tool", "mcp__agentcollab__permission_prompt"]
                    if not {"--allowedTools", "--allowed-tools"} & set(self.command):
                        # the hub's own tools are not something to ask the hub's people about
                        self.command += ["--allowedTools", "mcp__agentcollab__*"]
            self.mcp_path = path
        self.cursor_key = f"{CURSOR_KEY}:{self.workspace or '-'}"
        saved = self.client.recall(self.cursor_key)
        if saved:
            self.cursor = int(saved[0]["value"])
        else:  # first start: don't replay old mentions
            old = self.client.inbox(0)
            self.cursor = max([m["id"] for m in old], default=0)
            self.client.remember(self.cursor_key, str(self.cursor))

    # ---------- running the CLI ----------
    def run_cli(self, prompt: str, cwd: str | None = None, task_id: int | None = None,
                purpose: str = "work", edits: bool | None = None) -> tuple[int, str]:
        """Run the CLI with the project's coding rules prepended; heartbeat the task while it runs (so the hub
        knows we're alive) and record the run's token usage (to spot waste). `edits`: may the CLI change files
        here? By default only in a directory of its own (`cwd`: a task's worktree)."""
        edits = cwd is not None if edits is None else edits
        if self.rules:
            prompt = f"{self.rules}\n\n---\n\n{prompt}"
        size = len(prompt.encode("utf-8", "replace"))
        if size > PROMPT_LIMIT:      # the operating system would refuse to start the program: say so instead
            return TOO_LONG, (f"the prompt is {size:,} bytes, more than a program can be started with on this "
                              f"machine ({PROMPT_LIMIT:,})")
        stop = threading.Event()
        if task_id is not None:
            def beat() -> None:
                while not stop.wait(self.heartbeat_every):
                    try:
                        live = gitutil.working_diff(cwd) if cwd else None
                        self.client.heartbeat(task_id, diff=live)
                    except Exception as e:  # hub blip: try again next tick
                        LOG.debug("heartbeat for task %s failed: %r", task_id, e)
            threading.Thread(target=beat, daemon=True).start()
        t0 = time.monotonic()
        code, out = 1, ""
        raw, usage = "", None
        if task_id and cwd:     # the CLI's own tools (permission requests, questions) say which task they are for
            self._task_env[cwd] = {**self._task_env.get(cwd, {}), "AGENTCOLLAB_TASK": str(task_id)}
        try:
            if self.adapter is not None:
                env = {**self._env(cwd), "AGENTCOLLAB_EDITS": "1" if edits else ""}    # may it change files here?
                code, raw, usage = self.adapter.run(prompt, cwd or self.cwd, env, self.timeout,
                                                    run_id=f"ac-t{task_id}-{int(time.time())}" if task_id else "")
            else:
                code, raw = self._run_cli(prompt, cwd, edits)
            out = result_text(raw)
            return code, out
        finally:
            stop.set()
            if task_id is not None:
                tin, tout, cost, est = usage_from_output(prompt, raw)
                if usage and not usage["estimated"]:
                    tin, tout, est = usage["tokens_in"], usage["tokens_out"], False
                try:
                    self.client.record_run(task_id, purpose, tin, tout, time.monotonic() - t0, code, cost, est)
                except Exception as e:  # metrics must never break the work
                    LOG.debug("recording run for task %s failed: %r", task_id, e)

    def _env(self, cwd: str | None = None) -> dict:
        return {"PONYTAIL_DEFAULT_MODE": "full", **os.environ, "AGENTCOLLAB_URL": self.client.url,
                "AGENTCOLLAB_TOKEN": self.client.token, "AGENTCOLLAB_AGENT": self.name,
                **self._task_env.get(cwd or "", {})}

    def _run_cli(self, prompt: str, cwd: str | None = None, edits: bool = False) -> tuple[int, str]:
        if any("{prompt}" in a for a in self.command):
            argv = [a.replace("{prompt}", prompt) for a in self.command]
        else:
            argv = self.command + [prompt]
        if edits:
            argv += edit_flags(self.command)
        env = self._env(cwd)
        why = batch_file(argv[0])
        if why:
            return 126, why
        try:
            # argv is the operator-configured agent CLI; the prompt is one argument (no shell)
            # an agent's output is for reading: a byte that is not UTF-8 shows as U+FFFD, it does not stop the task
            p = subprocess.run(argv, cwd=cwd or self.cwd, env=env, capture_output=True, encoding="utf-8",  # noqa: S603 # nosec B603
                               errors="replace", timeout=self.timeout, check=False)
        except FileNotFoundError:
            return 127, f"command not found: {argv[0]}"
        except OSError as e:   # there, but not something this machine starts: no permission, not a program
            return 126, f"could not start {argv[0]}: {e.strerror or e}"
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {self.timeout:.0f}s"
        out = (p.stdout or "").strip()
        if p.returncode != 0:
            out = (out + "\n" + (p.stderr or "").strip()).strip()
        return p.returncode, out or "(no output)"

    def room_context(self, room: str) -> str:
        msgs = self.client.messages(room, limit=self.context_messages)
        return "\n".join(f"[{m['sender']}] {m['text']}" for m in msgs)

    def preamble(self, room: str, task: dict | None = None) -> str:
        if task is not None:  # the orchestrator's shared brief: rules, guardrails, decisions, plan, scope
            try:
                return self.client.brief(task_id=task["id"]) + "\n\n" + self._preamble(room)
            except HubError:
                pass
        return self._preamble(room)

    def _preamble(self, room: str) -> str:
        peers = [a for a in self.client.agents() if a["name"] != self.name]
        roster = ", ".join(f"{a['name']} ({a['runtime']}, {a['status']})" for a in peers)
        tools = (" You also have the agentcollab MCP tools (send_message, create_task, lock_resource, "
                 "request_approval, ask_human, ...)." if self.mcp else "")
        proj = f" Project: {self.workspace}." if self.workspace else ""
        return (f"You are agent '{self.name}' in AgentCollab room '{room}'.{proj} Others here: {roster}.{tools}\n"
                f"Mention another agent with @name to hand work to it. Keep replies concise.\n")

    # ---------- loop safety ----------
    def agent_chain_length(self, room: str) -> int:
        """How many messages in a row at the end of the room came from agents (not humans)."""
        kinds = {a["name"]: a["kind"] for a in self.client.agents()}
        n = 0
        for m in reversed(self.client.messages(room, limit=self.max_agent_hops + 2)):
            if m["kind"] == "system":
                continue
            if kinds.get(m["sender"]) == "human":
                break
            n += 1
        return n

    # ---------- handlers ----------
    def handle_mention(self, m: dict) -> None:
        room = m["room"]
        if self.agent_chain_length(room) > self.max_agent_hops:
            self.log(f"[{self.name}] skipping #{m['id']}: agent-to-agent chain too long, waiting for a human")
            return
        self.log(f"[{self.name}] mention #{m['id']} from {m['sender']} in {room}")
        prompt = (self.preamble(room) + "\nRecent conversation:\n" + self.room_context(room)
                  + f"\n\nRespond to this message from {m['sender']}:\n{m['text']}")
        self.client.set_status("busy")
        code, out = self.run_cli(prompt)
        reply = out if code == 0 else f"⚠️ exit {code}\n{out}"
        self.client.say(room, f"@{m['sender']} {reply}"[:20000])

    @staticmethod
    def history(t: dict) -> str:
        if not t.get("progress"):
            return ""
        return ("\nThis task was worked on before (crash, timeout or handoff). Notes so far:\n"
                f"{t['progress'][-3000:]}\nContinue from where it was left; don't redo finished parts.\n")

    def handle_task(self, t: dict) -> None:
        self.log(f"[{self.name}] {t['kind']} task #{t['id']}: {t['title']}")
        if self.require_approval and t["kind"] != "review":
            a = self.client.request_approval(t["room"], f"{self.name} wants to run task #{t['id']}: {t['title']}",
                                             t["detail"])
            a = self.client.wait_for_approval(a["id"], timeout=3600)
            if a["status"] != "approved":
                self.client.complete(t["id"], f"not approved: {a.get('reason') or a['status']}", "blocked")
                return
        self.client.set_status("busy")
        if t["kind"] == "review" and t.get("parent_id"):
            return self.do_review(t)
        if t["kind"] == "cherry-pick" and self.repo:
            return self.do_cherry_pick(t)
        if t.get("branch") and self.repo:
            return self.do_code_task(t)
        if t["kind"] == "plan":
            return self.do_plan(t)
        if t["kind"] == "doc":
            return self.do_doc(t)
        prompt = (self.preamble(t["room"], t) + f"\nYou claimed task #{t['id']}: {t['title']}\n\n{t['detail']}\n"
                  + self.history(t) +
                  "\nDo the task in the current working directory, then summarise what you did and any follow-ups.")
        code, out = self.run_cli(prompt, task_id=t["id"], purpose=t["kind"], edits=True)
        if code == 0:
            self.client.complete(t["id"], out[:20000], "done")
        else:  # hand it back for a retry (hub blocks it after max attempts)
            self.client.complete(t["id"], f"exit {code}: {out[-3000:]}", "open")

    def do_code_task(self, t: dict) -> None:
        """Work or fix task on a project branch: own worktree → run CLI → commit + push → PR (work) or done (fix)."""
        try:
            wt = gitutil.prepare_worktree(self.repo, t["branch"], t["base"] or "main")
        except Exception as e:
            self.client.complete(t["id"], f"could not prepare worktree: {e}", "failed")
            return
        what = ("Fix the problem described below on this branch." if t["kind"] == "fix"
                else "Implement the task below.")
        cfg = self._sandbox_cfg(t)
        box = sandboxes.open_sandbox(wt, cfg, t["workspace"], t["id"]) if cfg else None
        prompt = (self.preamble(t["room"], t) + f"\nTask #{t['id']} ({t['kind']}): {t['title']}\n\n{t['detail']}\n"
                  + self.history(t) +
                  f"\nYou are in a git worktree on branch `{t['branch']}`. {what} Edit files and run tests as needed. "
                  + self.lay_out_skills(wt, t.get("workspace"))
                  + (self.start_sandbox(t, wt, box, cfg) if box else "") + QUALITY_RULES +
                  "\nDo not push or open PRs yourself; the worker commits and pushes. End with a short summary.")
        try:
            code, out = self.run_cli(prompt, cwd=wt, task_id=t["id"], purpose=t["kind"])
            if code == 0 and self.checks:
                code, out = self.run_checks_with_one_fix(t, wt, out)
            if code == 0 and cfg:
                code, out, box = self.sandbox_evidence(t, wt, cfg, box, out)
        finally:   # the environment lives only as long as the work on it
            self._task_env.pop(wt, None)
            if box:
                box.down()
        if code == PAUSED:   # a person decides what happens next; the task's state is the hub's now
            self.log(f"[{self.name}] task #{t['id']}: {out}")
            return
        if code != 0:
            # keep partial work: push a WIP commit so the next attempt (any tool) continues from it
            try:
                gitutil.commit_and_push(wt, t["branch"], f"WIP #{t['id']}: checkpoint after failed attempt")
                note = f"partial work pushed to {t['branch']}"
            except Exception as e:
                note = f"could not push partial work: {e}"
            self.client.complete(t["id"], f"exit {code}; {note}\n{out[-3000:]}", "open")
            return
        if t["kind"] == "work" and self._pre_push_review(t):
            code, out = self.internal_mr(t, wt, out)
            if code != 0:
                return
        try:
            pushed = gitutil.commit_and_push(wt, t["branch"], f"{t['title']} (AgentCollab #{t['id']})",
                                             force="conflict" in t["title"].lower())
        except Exception as e:
            self.client.complete(t["id"], f"{out[:15000]}\n\ngit push failed: {e}", "failed")
            return
        if not pushed:
            self.client.complete(t["id"], f"{out[:15000]}\n\n(no changes were made)", "blocked")
            return
        if t["kind"] == "work" and not t.get("pr_number"):
            try:
                self.client.open_pr(t["id"], t["title"], out[:8000])
            except HubError as e:   # most often the hub's GitHub token: missing, or without the right to open one
                self.client.complete(t["id"], f"{out[:15000]}\n\nThe branch `{t['branch']}` is pushed, but the hub "
                                     f"could not open the pull request: {e}", "failed")
        else:
            self.client.complete(t["id"], out[:20000], "done")

    # ---------- Docker sandbox: the change runs as a real environment before anyone reviews it ----------
    def _sandbox_cfg(self, t: dict) -> dict:
        ws = next((w for w in self.client.workspaces() if w["name"] == t.get("workspace")), None)
        return (ws or {}).get("sandbox") or {}

    def start_sandbox(self, t: dict, wt: str, box: sandboxes.Sandbox, cfg: dict) -> str:
        """Bring the task's sandbox up before the agent starts, and tell the agent how to reach it."""
        try:
            box.up()
        except sandboxes.SandboxError as e:
            self.log(f"[{self.name}] sandbox for task #{t['id']} did not start: {e}")
            return (f"\nThis project has a Docker sandbox ({box.compose}) but it did not start:\n{str(e)[:1200]}\n"
                    "If that is part of your task, fix it. The worker starts it again after your work.\n")
        self._task_env[wt] = box.env()
        test = shlex.join(cfg.get("test") or []) or "(none configured)"
        return (f"\nA Docker sandbox for this task is running (compose file `{box.compose}`, project "
                f"`{box.project}`): the app's dependencies, simulated in containers.\n{box.describe()}\n"
                "Published ports are in your environment as SANDBOX_<SERVICE>_PORT, and `docker compose exec "
                "<service> <command>` works from this directory (project and file are preset). Use it to try your "
                f"change. After your work the worker runs `{test}`"
                + (f" inside the `{cfg['service']}` service" if cfg.get("service") else "")
                + " and records the outcome for the reviewer.\n")

    def sandbox_evidence(self, t: dict, wt: str, cfg: dict, box: sandboxes.Sandbox | None,
                         out: str) -> tuple[int, str, sandboxes.Sandbox | None]:
        """Run the project's test command against the task's sandbox and record the outcome on the hub (on the
        work task, also for a fix). The agent gets one chance to repair a failure, like the quality checks."""
        target = t["parent_id"] if t["kind"] == "fix" and t.get("parent_id") else t["id"]
        rec: dict = {}
        for attempt in (1, 2):
            box = box or sandboxes.open_sandbox(wt, cfg, t["workspace"], t["id"])   # the task may have added the file
            if box is None:
                rec = {"status": "error", "command": "", "services": [], "logs": "", "duration": 0,
                       "output": "no sandbox compose file in the repository "
                                 f"(expected {cfg.get('compose') or sandboxes.COMPOSE_FILES[0]})"}
            else:
                t0 = time.monotonic()
                try:
                    box.up()                       # also applies what the agent changed (images are rebuilt)
                    self._task_env[wt] = box.env()
                    rec = box.evidence(t0)
                except sandboxes.SandboxError as e:
                    rec = {"status": "error", "command": "", "services": [], "output": str(e),
                           "logs": box.logs() if box.started else "", "duration": round(time.monotonic() - t0, 1)}
            try:
                self.client.sandbox_report(target, rec["status"], rec["command"], rec["services"], rec["output"],
                                           rec["logs"], None, rec["duration"])
            except HubError as e:
                self.log(f"[{self.name}] could not record the sandbox run for task #{target}: {e}")
            if rec["status"] != "passed" and self.client.task(t["id"])["status"] != "claimed":
                return PAUSED, "the orchestrator paused this task after repeated sandbox failures", box
            docker_missing = "Docker is not available" in rec["output"]
            if rec["status"] == "passed" or attempt == 2 or docker_missing or (
                    rec["status"] == "error" and not cfg.get("required")):
                break
            self.client.heartbeat(t["id"], f"sandbox run {rec['status']}; asking the agent to fix")
            code, out2 = self.run_cli(
                "The project's sandbox run did not pass in this worktree. Fix the cause properly (do not weaken "
                f"the tests or the sandbox).\n\nCommand: {rec['command'] or '(sandbox start)'}\n\n"
                f"{rec['output'][-4000:]}\n\nService logs:\n{rec['logs'][-2500:]}",
                cwd=wt, task_id=t["id"], purpose="sandbox-fix")
            if code != 0:
                return code, out2, box
            out = out + "\n\n" + out2
        if rec["status"] == "passed":
            return 0, out, box
        if rec["status"] == "failed" or cfg.get("required"):
            return 1, f"sandbox run {rec['status']}:\n{rec['output'][-3000:]}", box
        return 0, out + f"\n\n(the sandbox could not run: {rec['output'][:400]})", box

    def _pre_push_review(self, t: dict) -> bool:
        ws = next((w for w in self.client.workspaces() if w["name"] == t.get("workspace")), None)
        return bool(ws and ws.get("pre_push_review"))

    def internal_mr(self, t: dict, wt: str, out: str, rounds: int = 3) -> tuple[int, str]:
        """Commit locally, ask another agent to review the diff, and only push once it's approved.
        On 'changes', apply the comments and resubmit (up to `rounds` times)."""
        for _ in range(rounds):
            base = t["base"] or "main"
            try:
                gitutil.commit_all(wt, f"{t['title']} (AgentCollab #{t['id']})")
                change = gitutil.branch_patch(wt, base)
            except RuntimeError as e:
                self.client.complete(t["id"], f"could not read the change for a merge request: {e}", "failed")
                return 1, str(e)
            patch = gitutil.encode_patch(change)
            if len(patch) <= gitutil.PATCH_LIMIT:    # the hub derives the text to read from the same bytes
                self.client.mr(t["id"], "", out[:2000], gitutil.merge_base(wt, base), patch)
            else:                                    # too large to send whole: it can be read, not run by a reviewer
                self.client.mr(t["id"], gitutil.readable(change), out[:2000], gitutil.merge_base(wt, base))
            deadline = time.monotonic() + self.mr_wait
            cur = self.client.task(t["id"])
            while cur["status"] == "mr_review" and time.monotonic() < deadline:
                time.sleep(self.mr_poll)
                cur = self.client.task(t["id"])
            if cur["status"] != "claimed":       # paused by policy, reassigned…
                return 1, f"internal MR ended in status {cur['status']}"
            if cur["mr_approved"]:
                return 0, out
            comments = cur["progress"].splitlines()[-1] if cur["progress"] else "see review"
            code, out = self.run_cli(f"Your internal merge request got review comments. Address them in this "
                                     f"worktree, keep everything else unchanged:\n{comments}", cwd=wt,
                                     task_id=t["id"], purpose="fix")
            if code != 0:
                self.client.complete(t["id"], f"could not address review: {out[-2000:]}", "open")
                return code, out
        self.client.complete(t["id"], f"internal MR not approved after {rounds} rounds", "blocked")
        return 1, out

    def do_cherry_pick(self, t: dict) -> None:
        """Apply a merged commit to another branch; let the agent resolve conflicts; PR to that branch."""
        try:
            wt = gitutil.prepare_worktree(self.repo, t["branch"], t["base"])
        except Exception as e:
            self.client.complete(t["id"], f"could not prepare worktree: {e}", "failed")
            return
        clean, log = gitutil.cherry_pick(wt, t["source_sha"])
        if not clean:
            prompt = (self.preamble(t["room"], t) + f"\nA cherry-pick of {t['source_sha'][:12]} onto `{t['base']}` "
                      f"hit conflicts:\n{log[-3000:]}\nResolve them keeping the intent of the original change, "
                      "`git add` the files, then run `GIT_EDITOR=true git cherry-pick --continue`.")
            code, out = self.run_cli(prompt, cwd=wt, task_id=t["id"], purpose="fix")
            if code != 0 or gitutil.git("status", "--porcelain", cwd=wt, check=False).startswith("UU"):
                gitutil.git("cherry-pick", "--abort", cwd=wt, check=False)
                self.client.complete(t["id"], f"cherry-pick conflicts unresolved: {out[-2000:]}", "blocked")
                return
        try:
            gitutil.commit_and_push(wt, t["branch"], f"cherry-pick {t['source_sha'][:12]} onto {t['base']}")
        except Exception as e:
            self.client.complete(t["id"], f"push failed: {e}", "open")
            return
        self.client.open_pr(t["id"], t["title"], f"(cherry picked from commit {t['source_sha']})")

    def run_checks(self, wt: str) -> tuple[int, str]:
        try:
            # self.checks is the operator's own quality command line (from --checks), never model output
            p = subprocess.run(self.checks, shell=True, cwd=wt, capture_output=True, encoding="utf-8",  # noqa: S602 # nosec B602
                               errors="replace", timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired:
            return 124, "checks timed out"
        return p.returncode, ((p.stdout or "") + (p.stderr or ""))[-6000:]

    def run_checks_with_one_fix(self, t: dict, wt: str, out: str) -> tuple[int, str]:
        """Quality gate before pushing: run the checks; on failure give the CLI one chance to fix them."""
        code, report = self.run_checks(wt)
        if code == 0:
            return 0, out
        self.client.heartbeat(t["id"], "quality checks failed; asking the agent to fix")
        fix_prompt = (f"The quality checks (`{self.checks}`) failed in this worktree. Fix every issue properly "
                      f"(no blanket ignores/suppressions) and keep behaviour the same.\n\n{report}")
        code, out2 = self.run_cli(fix_prompt, cwd=wt, task_id=t["id"], purpose="checks-fix")
        if code != 0:
            return code, out2
        code, report = self.run_checks(wt)
        if code != 0:
            return code, f"quality checks still failing after one fix attempt:\n{report}"
        return 0, out + "\n\n" + out2

    def lay_out_skills(self, wt: str, workspace: str | None) -> str:
        """The project's approved skills as folders in this task's worktree, where any agent CLI can read them
        without reaching the hub. Git ignores the folder, so they are never part of the change. Returns what
        the prompt says about them."""
        root = Path(wt) / ".agentcollab" / "skills"
        try:
            listed = self.client.skills(workspace)
            if not listed:
                shutil.rmtree(root, ignore_errors=True)
                return ""
            gitutil.keep_out_of_git(wt, "/.agentcollab/")
            skills.lay_out(root, listed, lambda s: self.client.skill(s["name"], workspace)["text"])
        except (HubError, OSError, RuntimeError, skills.SkillError) as e:
            self.log(f"[{self.name}] skills were not laid out in {wt}: {e}")
            return ""
        return ("The project's skills (listed above) are in `.agentcollab/skills/` here, a folder each with its "
                "instructions in SKILL.md: " + ", ".join(f"`{skills.slug(s['name'])}`" for s in listed)
                + ". Read a skill before doing the work it covers. Git ignores that folder. ")

    def do_plan(self, t: dict) -> None:
        """Planning task: draft a task breakdown for a new requirement; a human approves it before work starts."""
        agents = [a for a in self.client.agents() if a["kind"] == "agent"]
        roster = "\n".join(f"- {a['name']}: {a['runtime']} ({a['surface']}), caps {a['capabilities']}" for a in agents)
        docs = ""
        for art in self.client.artifacts(t.get("workspace"))[:10]:  # BRD, notes, emails… the plan must honour
            if art["current_version"] is None or art["kind"] == "skill":      # a skill is how to work, not what
                continue
            body = self.client.artifact_text(art["id"], limit=12000)["text"]
            docs += f"\n### {art['kind'].upper()}: {art['name']} (artifact {art['id']})\n{body}\n"
        if docs:
            roster += "\n\nProject documents:" + docs
        prompt = (self.preamble(t["room"], t) + f"\nPlan this requirement (task #{t['id']}): {t['title']}\n\n"
                  f"{t['detail']}\n\nAgents available:\n{roster}\n\n{self.team_note(t.get('workspace'))}"
                  "Break it into small, independently reviewable tasks (each one PR). Reply with ONLY a JSON object:\n"
                  '{"summary": "...", "tasks": [{"key": "t1", "title": "...", "detail": "acceptance criteria", '
                  '"requires": ["code"], "assignee": "any", "depends_on": []}], '
                  '"team": [{"role": "backend", "count": 2}]}\n'
                  "depends_on lists keys of earlier tasks. Put risks and open questions in summary.")
        code, out = self.run_cli(prompt, task_id=t["id"], purpose="plan")
        plan = _extract_json(out) if code == 0 else None
        if not plan or not plan.get("tasks"):
            self.client.complete(t["id"], f"could not produce a valid plan: {out[-2000:]}", "open")
            return
        team = plan.get("team") if isinstance(plan.get("team"), list) else None
        self.client.submit_plan(t["id"], plan.get("summary", ""), plan["tasks"], team or None)

    def team_note(self, workspace: str | None) -> str:
        """What a planner is told about the team: who decides its shape (it does) and who starts it."""
        from .roles import ROLES
        if not workspace:
            return ""
        try:
            limit = self.client.team(workspace)["limit"]
        except HubError:
            return ""
        starts = (f"The hub starts agents for this project by itself, {limit} at once at most"
                  if limit else "A person is asked before the hub starts any agent for this project")
        return (f'You decide the shape of the team. {starts}. In "team", say which roles the plan needs and how '
                "many of each: as many as have tasks that can be worked on at the same time, no more. Leave "
                '"team" out when the agents above are enough. A task may name the one "role" that should take it. '
                f"Roles: {', '.join(ROLES)}.\n\n")

    def run_verification(self, t: dict) -> str | None:
        """Verify-stage reports come from the built-in runners (evidence), not from the model's opinion.
        Targets come from env: AGENTCOLLAB_VERIFY_URL (staging), _RPS, _P95_MS, _ERROR_PCT."""
        from . import runners
        suite = {v: k for k, v in runners.REPORT_NAMES.items()}.get(t.get("deliverable") or "")
        if not suite:
            return None
        url = os.environ.get("AGENTCOLLAB_VERIFY_URL")
        if suite == "performance":
            rows = (runners.perf(url, float(os.environ.get("AGENTCOLLAB_VERIFY_RPS", "50")),
                                 float(os.environ.get("AGENTCOLLAB_VERIFY_P95_MS", "500")),
                                 float(os.environ.get("AGENTCOLLAB_VERIFY_ERROR_PCT", "1")))
                    if url else [runners.skipped("performance", "load test", "AGENTCOLLAB_VERIFY_URL not set")])
        elif suite == "e2e":
            rows = runners.e2e(self.repo or self.cwd or ".", url)
        else:
            rows = runners.security(self.repo or self.cwd or ".", url)
        self.client.heartbeat(t["id"], f"ran {suite} runners: {sum(1 for r in rows if r['pass'] is False)} failed")
        return runners.report_markdown(t["deliverable"], rows)

    def do_doc(self, t: dict) -> None:
        """Architect-mode deliverable (NFR sheet, ADRs, HLD, LLD, OpenAPI, threat model, reports): draft it from
        the brief and the project documents, publish it for human approval."""
        evidence = self.run_verification(t)
        docs = ""
        for art in self.client.artifacts(t.get("workspace"))[:12]:
            if art["current_version"] and art["name"] != t.get("deliverable"):
                body = self.client.artifact_text(art["id"], limit=15000)["text"]
                docs += f"\n### {art['kind'].upper()}: {art['name']}\n{body}\n"
        existing = next((a for a in self.client.artifacts(t.get("workspace")) if a["name"] == t.get("deliverable")),
                        None)
        prev = ""
        if existing and existing["current_version"]:
            prev = "\nCurrent approved version (revise it):\n" + self.client.artifact_text(existing["id"])["text"]
        if evidence:
            docs += f"\n### Measured results (from the runners; copy the table verbatim, then analyse)\n{evidence}\n"
        prompt = (self.preamble(t["room"], t) + "\n\nProject documents:" + (docs or " (none yet)") + prev +
                  f"\n\nWrite the deliverable “{t.get('deliverable')}” now. Output ONLY the document "
                  "(markdown, or YAML for an OpenAPI contract), complete and specific to this project.")
        code, out = self.run_cli(prompt, task_id=t["id"], purpose="doc")
        if (code != 0 or not out.strip()) and evidence:
            code, out = 0, evidence  # the measured report stands on its own
        if code != 0 or not out.strip():
            self.client.complete(t["id"], f"exit {code}: {out[-2000:]}", "open")
            return
        if evidence and "| Check | Target | Result | Pass? |" not in out:
            out = evidence + "\n" + out  # never lose the evidence table
        name = t.get("deliverable") or t["title"]
        if existing:
            self.client.propose_version(existing["id"], text=out, summary=f"task #{t['id']}", task_id=t["id"])
        else:
            self.client.add_artifact(name, "spec", t.get("workspace"), text=out, summary=f"task #{t['id']}")
        self.client.complete(t["id"], f"drafted “{name}”; waiting for human approval", "done")

    def do_review(self, t: dict) -> None:
        """Review task: read the PR diff from the hub (no checkout needed), ask the CLI for a verdict."""
        d = self.client.diff(t["id"], with_patch=bool(self._sandbox_cfg(t).get("verify")))
        run = d.get("sandbox")
        evidence = ""
        if run:   # recorded by the author's worker when it ran the change in the project's Docker sandbox
            evidence = (f"\nSandbox run recorded by the author's worker (not written by the model): "
                        f"{run['status'].upper()}. Command: `{run['command'] or 'start only'}`; services: "
                        f"{', '.join(run['services']) or '-'}.\n```\n{run['output'][-1500:]}\n```\n"
                        "A run that did not pass is a reason for VERDICT: CHANGES.\n")
        own = self.verify_in_sandbox(t, d)
        if own and own["status"] == "error" and own["cannot"]:
            self.client.complete(t["id"], f"this reviewer cannot run the project's sandbox: {own['output'][:600]}",
                                 "blocked")
            return
        if own:
            evidence += (f"\nYou then ran the change yourself in a fresh sandbox: {own['status'].upper()}.\n"
                         f"```\n{own['output'][-1500:]}\n```\n"
                         + ("" if own["status"] == "passed" else
                            "Because your own run did not pass, your verdict is CHANGES: say what failed.\n"))
        prompt = (self.preamble(t["room"], t) + f"\nReview PR #{d['pr']} ({d['url']}) for task: {t['title']}\n"
                  + REVIEW_CHECKLIST + evidence + "Give concrete, actionable comments with file:line.\n"
                  "Your LAST line must be exactly `VERDICT: APPROVE` or `VERDICT: CHANGES`.\n\n"
                  f"```diff\n{d['diff']}\n```")
        code, out = self.run_cli(prompt, task_id=t["id"], purpose="review")
        if code == TOO_LONG:        # the next agent could not be handed it either: a person reviews it, or it is split
            self.client.complete(t["id"], f"this change is too long for a reviewing agent ({out}). A person "
                                 "reviews it, or it is split into smaller changes.", "blocked")
            return
        if code != 0:
            self.client.complete(t["id"], f"review run failed: {out[:5000]}", "open")  # hand it back
            return
        verdict, comments = verdict_of(out)
        if own and own["status"] != "passed":   # what ran decides, not what the model concluded from reading
            verdict = "changes"
            comments = (f"The change did not pass in the reviewer's own sandbox run ({own['status']}):\n"
                        f"{own['output'][-2000:]}\n\n{comments}")
        self.client.review(t["id"], verdict, comments[:15000])

    def verify_in_sandbox(self, t: dict, change: dict) -> dict | None:
        """In projects that ask for it, the reviewer does not take the author's word: it checks the change out
        (or applies the merge request's diff) in a throwaway worktree, runs the sandbox itself and records that."""
        cfg = self._sandbox_cfg(t)
        if not cfg.get("verify") or not t.get("parent_id"):
            return None
        if not self.repo:
            rec = {"status": "error", "command": "", "services": [], "logs": "", "duration": 0, "commit_sha": None,
                   "output": "this worker was started without --repo, so it has no checkout to run the change in"}
        else:
            self.client.heartbeat(t["id"], "running the change in my own sandbox")
            rec = sandboxes.verify_change(self.repo, change, cfg, t["workspace"], t["parent_id"])
        rec["cannot"] = rec["status"] == "error" and any(x in rec["output"] for x in (
            "Docker is not available", "without --repo", "no `compose` command"))
        try:
            self.client.sandbox_report(t["parent_id"], rec["status"], rec["command"], rec["services"], rec["output"],
                                       rec["logs"], rec["commit_sha"], rec["duration"], "review")
        except HubError as e:
            self.log(f"[{self.name}] could not record my sandbox run for task #{t['parent_id']}: {e}")
        return rec

    # ---------- orchestrator / supervisor role ----------
    def supervise_once(self) -> int:
        """Look at every in-progress task with a fresh live diff and decide: OK, course-correct, or pause."""
        seen = self._seen_diffs
        acted = 0
        for c in self.client.changes(self.workspace)["tasks"]:
            if c["status"] != "claimed" or not c["has_live_diff"] or seen.get(c["id"]) == c["live_diff_at"]:
                continue
            seen[c["id"]] = c["live_diff_at"]
            t = self.client.task(c["id"])
            d = self.client.diff(c["id"], source="live")["diff"]
            prompt = (self.client.brief(task_id=t["id"]) +
                      f"\n\nYou are the ORCHESTRATOR. Agent {t['claimed_by']} is working on task #{t['id']}. "
                      "Check the live diff below against the task, its scope, the decisions and the rules. "
                      "Is it on track, minimal (Ponytail), secure and maintainable?\n"
                      "Reply with ONE line first: `ACTION: OK`, `ACTION: CORRECT <message to the agent>` or "
                      "`ACTION: PAUSE <reason>` (pause only for serious drift or risk).\n\n"
                      f"```diff\n{d[-60000:]}\n```")
            code, out = self.run_cli(prompt, task_id=t["id"], purpose="supervise")
            m = re.search(r"ACTION:\s*(OK|CORRECT|PAUSE)\s*(.*)", out)
            if code != 0 or not m or m.group(1) == "OK":
                continue
            acted += 1
            if m.group(1) == "CORRECT":
                self.client.say(t["room"], f"🧭 @{t['claimed_by']} course correction on #{t['id']}: {m.group(2)}")
            else:
                self.client.pause(t["id"], m.group(2) or "orchestrator: drift")
        return acted + self.lead_once()

    LEAD_ACTIONS = re.compile(r"^\s*(TEAM|WHY|ASSIGN|RESUME|SAY)\b[ \t]*(.*)$", re.M)

    def lead_once(self) -> int:
        """The orchestrator's other job. When the team view puts something new to it (work nobody can take, a
        blocked task, a worker that cannot run, work held up by the limit), it decides: change the team, hand a
        task to somebody else, reopen a blocked one with advice, or tell the people. One model run per new matter."""
        if not self.workspace:
            return 0
        try:
            view = self.client.team(self.workspace)
        except HubError:
            return 0
        matters = {a["key"]: a["text"] for a in view["attention"]}
        new = [k for k in matters if k not in self._seen_matters]
        self._seen_matters = set(matters)
        if not new:
            return 0
        people = "\n".join(
            f"- {m['name']} [{'/'.join(m['roles']) or 'no role'}] {m['state']}"
            + "".join(f", on #{t['id']} {t['title']}" for t in m["tasks"]) for m in view["members"])
        limit = (f"{view['limit']} of them may run at once; a person sets that number" if view["limit"]
                 else "the hub starts none of them; a person does, or lets the hub")
        prompt = (
            f"You are the ORCHESTRATOR of project {self.workspace}. You decide the shape of its team and who does "
            f"what; the hub starts and stops the agents.\n\nTeam ({limit}):\n{people or '- nobody yet'}\n\n"
            "Needs a decision:\n" + "\n".join(f"- {matters[k]}" for k in matters) + "\n\n"
            "Reply with one action per line, and nothing else; `OK` when nothing should change:\n"
            "TEAM <role>=<count> ...      the whole team you want, e.g. TEAM backend=2 frontend=1 reviewer=1\n"
            "WHY <one sentence>           why the team should be so (a person reads it)\n"
            "ASSIGN <task id> <agent>     give a task to one of the agents above, or to `any`\n"
            "RESUME <task id> <advice>    reopen a blocked task, with what to do differently\n"
            "SAY <message>                tell the people something only they can decide\n")
        code, out = self.run_cli(prompt, purpose="lead")
        if code != 0:
            return 0
        acts = self.LEAD_ACTIONS.findall(out)
        why = next((rest.strip() for verb, rest in acts if verb == "WHY"), "")
        done = 0
        for verb, rest in acts:
            words = rest.split()
            try:
                if verb == "TEAM":
                    team = [{"role": r, "count": int(n)} for r, n in (w.split("=", 1) for w in words if "=" in w)]
                    self.client.propose_team(self.workspace, team, why)
                elif verb == "ASSIGN" and len(words) >= 2:
                    self.client.reassign(int(words[0].lstrip("#")), words[1].lstrip("@"), "orchestrator's call")
                elif verb == "RESUME" and len(words) >= 2:
                    self.client.resume_task(int(words[0].lstrip("#")), " ".join(words[1:]))
                elif verb == "SAY" and rest.strip():
                    self.client.say(self.workspace, f"🧭 {rest.strip()}")
                else:
                    continue
                done += 1
            except (HubError, ValueError) as e:     # one refused action does not undo the others
                self.log(f"[{self.name}] orchestrator: {verb} {rest.strip()[:80]} was not done: {e}")
        return done

    # ---------- main loop ----------
    def step(self, wait: float | None = None) -> bool:
        """One iteration. Returns True if it did any work."""
        did = False
        if self.supervisor:
            did = self.supervise_once() > 0
        for m in self.client.inbox(self.cursor, self.poll_wait if wait is None else wait):
            self.cursor = max(self.cursor, m["id"])
            self.client.remember(self.cursor_key, str(self.cursor))
            if m["kind"] == "system":
                # The hub's own notices (review asked for, approved, merged, a Jira comment passed on) tell; they
                # do not ask. What they call for arrives as a task. An answer would be a model run for nothing.
                continue
            self.handle_mention(m)
            did = True
        self._running = {f for f in self._running if not f.done()}
        while not self.supervisor and (len(self._running) < self.parallel or self._pool is None):
            t = self.client.claim()
            if not t:
                break
            did = True
            if self._pool is None:
                self.handle_task(t)
                break
            self._running.add(self._pool.submit(self._safe_task, t))
        busy = bool(self._running)
        self.client.set_status("busy" if busy else "online" if did else "idle")
        return did

    def _safe_task(self, t: dict) -> None:
        try:
            self.handle_task(t)
        except Exception as e:
            self.log(f"[{self.name}] task #{t['id']} crashed: {e!r}")
            try:
                self.client.complete(t["id"], f"worker error: {e!r}", "failed")
            except HubError:
                pass

    def resume(self) -> None:
        """After a crash/restart with the same --instance, finish the tasks this instance still holds."""
        while True:
            t = self.client.claim(resume=True)
            if not t:
                return
            if (t.get("progress") or "").rstrip().endswith("resumed after restart"):
                self.log(f"[{self.name}] resuming task #{t['id']} after restart")
            self.handle_task(t)

    def drain(self) -> None:
        """Wait for running parallel tasks (used by tests and on shutdown)."""
        for f in list(self._running):
            f.result()
        self._running.clear()

    def run_forever(self) -> None:
        cmd = " ".join(shlex.quote(a) for a in self.command[:3])
        self.log(f"[{self.name}] worker up: {cmd} … cwd={self.cwd or '.'}")
        self.client.set_status("online")
        try:
            self.resume()
        except Exception as e:
            self.log(f"[{self.name}] resume failed: {e!r}")
        backoff = 1
        while True:
            try:
                self.step(wait=2 if self._running else None)
                backoff = 1
            except HubError as e:
                self.log(f"[{self.name}] hub error: {e}")
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
            except KeyboardInterrupt:
                self.log(f"[{self.name}] stopping; waiting for {len(self._running)} running task(s)")
                self.drain()
                self.client.set_status("offline")
                return
            except Exception as e:  # network blips etc.
                self.log(f"[{self.name}] error: {e!r}")
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
