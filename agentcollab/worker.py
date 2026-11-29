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
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import gitutil
from .sdk import Client, HubError

PRESETS: dict[str, list[str]] = {
    "claude": ["claude", "-p", "{prompt}", "--output-format", "json"],  # JSON = exact token usage + cost
    "qwen": ["qwen", "-p", "{prompt}"],
    "codex": ["codex", "exec", "{prompt}"],
    "gemini": ["gemini", "-p", "{prompt}"],
    "opencode": ["opencode", "run", "{prompt}"],
    "echo": [sys.executable, "-c", "import sys; print('echo: ' + sys.argv[1][-200:])", "{prompt}"],  # for testing
}

CURSOR_KEY = "worker.inbox_cursor"
LOG = logging.getLogger(__name__)

# SonarQube-style maintainability and security rules given to coding agents and reviewers.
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
    p.write_text(json.dumps(cfg, indent=2))
    os.chmod(p, 0o600)
    return str(p)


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
    repo: str | None = None          # main clone of the project; tasks get their own worktree next to it
    workspace: str | None = None     # project scope; auto-detected from repo/cwd git remote
    parallel: int = 1                # task slots: N tasks at once, each in its own worktree
    checks: str | None = None        # shell command run in the worktree before pushing (lint, tests, security)
    supervisor: bool = False         # orchestrator role: watch other agents' live diffs, correct or pause
    adapter: object | None = None    # e.g. adapters.ClaudeReasoning for agents that aren't `cli <prompt>`
    heartbeat_every: float = 60
    name: str = ""
    log: callable = print

    def __post_init__(self) -> None:
        self._seen_diffs: dict[int, float] = {}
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
        if self.mcp:
            path = mcp_config_path(self.client.url, self.client.token, self.name)
            if self.command and Path(self.command[0]).name == "claude":
                self.command = self.command + ["--mcp-config", path]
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
                purpose: str = "work") -> tuple[int, str]:
        """Run the CLI with the project's coding rules prepended; heartbeat the task while it runs (so the hub
        knows we're alive) and record the run's token usage (to spot waste)."""
        if self.rules:
            prompt = f"{self.rules}\n\n---\n\n{prompt}"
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
        try:
            if self.adapter is not None:
                code, raw, usage = self.adapter.run(prompt, cwd or self.cwd, self._env(), self.timeout,
                                                    run_id=f"ac-t{task_id}-{int(time.time())}" if task_id else "")
            else:
                code, raw = self._run_cli(prompt, cwd)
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

    def _env(self) -> dict:
        return {"PONYTAIL_DEFAULT_MODE": "full", **os.environ, "AGENTCOLLAB_URL": self.client.url,
                "AGENTCOLLAB_TOKEN": self.client.token, "AGENTCOLLAB_AGENT": self.name}

    def _run_cli(self, prompt: str, cwd: str | None = None) -> tuple[int, str]:
        if any("{prompt}" in a for a in self.command):
            argv = [a.replace("{prompt}", prompt) for a in self.command]
        else:
            argv = self.command + [prompt]
        env = self._env()
        try:
            # argv is the operator-configured agent CLI; the prompt is one argument (no shell)
            p = subprocess.run(argv, cwd=cwd or self.cwd, env=env, capture_output=True, text=True,  # noqa: S603 # nosec B603
                               timeout=self.timeout, check=False)
        except FileNotFoundError:
            return 127, f"command not found: {argv[0]}"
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
                 "request_approval, ...)." if self.mcp else "")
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
        if t.get("branch") and self.repo:
            return self.do_code_task(t)
        if t["kind"] == "plan":
            return self.do_plan(t)
        if t["kind"] == "doc":
            return self.do_doc(t)
        prompt = (self.preamble(t["room"], t) + f"\nYou claimed task #{t['id']}: {t['title']}\n\n{t['detail']}\n"
                  + self.history(t) +
                  "\nDo the task in the current working directory, then summarise what you did and any follow-ups.")
        code, out = self.run_cli(prompt, task_id=t["id"], purpose=t["kind"])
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
        prompt = (self.preamble(t["room"], t) + f"\nTask #{t['id']} ({t['kind']}): {t['title']}\n\n{t['detail']}\n"
                  + self.history(t) +
                  f"\nYou are in a git worktree on branch `{t['branch']}`. {what} Edit files and run tests as needed. "
                  + QUALITY_RULES +
                  "\nDo not push or open PRs yourself; the worker commits and pushes. End with a short summary.")
        code, out = self.run_cli(prompt, cwd=wt, task_id=t["id"], purpose=t["kind"])
        if code == 0 and self.checks:
            code, out = self.run_checks_with_one_fix(t, wt, out)
        if code != 0:
            # keep partial work: push a WIP commit so the next attempt (any tool) continues from it
            try:
                gitutil.commit_and_push(wt, t["branch"], f"WIP #{t['id']}: checkpoint after failed attempt")
                note = f"partial work pushed to {t['branch']}"
            except Exception as e:
                note = f"could not push partial work: {e}"
            self.client.complete(t["id"], f"exit {code}; {note}\n{out[-3000:]}", "open")
            return
        try:
            pushed = gitutil.commit_and_push(wt, t["branch"], f"{t['title']} (AgentCollab #{t['id']})")
        except Exception as e:
            self.client.complete(t["id"], f"{out[:15000]}\n\ngit push failed: {e}", "failed")
            return
        if not pushed:
            self.client.complete(t["id"], f"{out[:15000]}\n\n(no changes were made)", "blocked")
            return
        if t["kind"] == "work" and not t.get("pr_number"):
            self.client.open_pr(t["id"], t["title"], out[:8000])
        else:
            self.client.complete(t["id"], out[:20000], "done")

    def run_checks(self, wt: str) -> tuple[int, str]:
        try:
            # self.checks is the operator's own quality command line (from --checks), never model output
            p = subprocess.run(self.checks, shell=True, cwd=wt, capture_output=True, text=True,  # noqa: S602 # nosec B602
                               timeout=self.timeout, check=False)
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

    def do_plan(self, t: dict) -> None:
        """Planning task: draft a task breakdown for a new requirement; a human approves it before work starts."""
        agents = [a for a in self.client.agents() if a["kind"] == "agent"]
        roster = "\n".join(f"- {a['name']}: {a['runtime']} ({a['surface']}), caps {a['capabilities']}" for a in agents)
        docs = ""
        for art in self.client.artifacts(t.get("workspace"))[:10]:  # BRD, notes, emails… the plan must honour
            if art["current_version"] is None:
                continue
            body = self.client.artifact_text(art["id"], limit=12000)["text"]
            docs += f"\n### {art['kind'].upper()}: {art['name']} (artifact {art['id']})\n{body}\n"
        if docs:
            roster += "\n\nProject documents:" + docs
        prompt = (self.preamble(t["room"], t) + f"\nPlan this requirement (task #{t['id']}): {t['title']}\n\n"
                  f"{t['detail']}\n\nAgents available:\n{roster}\n\n"
                  "Break it into small, independently reviewable tasks (each one PR). Reply with ONLY a JSON object:\n"
                  '{"summary": "...", "tasks": [{"key": "t1", "title": "...", "detail": "acceptance criteria", '
                  '"requires": ["code"], "assignee": "any", "depends_on": []}]}\n'
                  "depends_on lists keys of earlier tasks. Put risks and open questions in summary.")
        code, out = self.run_cli(prompt, task_id=t["id"], purpose="plan")
        plan = _extract_json(out) if code == 0 else None
        if not plan or not plan.get("tasks"):
            self.client.complete(t["id"], f"could not produce a valid plan: {out[-2000:]}", "open")
            return
        self.client.submit_plan(t["id"], plan.get("summary", ""), plan["tasks"])

    def do_doc(self, t: dict) -> None:
        """Architect-mode deliverable (NFR sheet, ADRs, HLD, LLD, OpenAPI, threat model, reports): draft it from
        the brief and the project documents, publish it for human approval."""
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
        prompt = (self.preamble(t["room"], t) + "\n\nProject documents:" + (docs or " (none yet)") + prev +
                  f"\n\nWrite the deliverable “{t.get('deliverable')}” now. Output ONLY the document "
                  "(markdown, or YAML for an OpenAPI contract), complete and specific to this project.")
        code, out = self.run_cli(prompt, task_id=t["id"], purpose="doc")
        if code != 0 or not out.strip():
            self.client.complete(t["id"], f"exit {code}: {out[-2000:]}", "open")
            return
        name = t.get("deliverable") or t["title"]
        if existing:
            self.client.propose_version(existing["id"], text=out, summary=f"task #{t['id']}", task_id=t["id"])
        else:
            self.client.add_artifact(name, "spec", t.get("workspace"), text=out, summary=f"task #{t['id']}")
        self.client.complete(t["id"], f"drafted “{name}”; waiting for human approval", "done")

    def do_review(self, t: dict) -> None:
        """Review task: read the PR diff from the hub (no checkout needed), ask the CLI for a verdict."""
        d = self.client.diff(t["id"])
        prompt = (self.preamble(t["room"], t) + f"\nReview PR #{d['pr']} ({d['url']}) for task: {t['title']}\n"
                  + REVIEW_CHECKLIST + "Give concrete, actionable comments with file:line.\n"
                  "Your LAST line must be exactly `VERDICT: APPROVE` or `VERDICT: CHANGES`.\n\n"
                  f"```diff\n{d['diff']}\n```")
        code, out = self.run_cli(prompt, task_id=t["id"], purpose="review")
        if code != 0:
            self.client.complete(t["id"], f"review run failed: {out[:5000]}", "open")  # hand it back
            return
        verdict = "approve" if re.search(r"VERDICT:\s*APPROVE", out, re.I) else "changes"
        comments = re.sub(r"\n?VERDICT:.*$", "", out, flags=re.I | re.S).strip()
        self.client.review(t["id"], verdict, comments[:15000])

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
        return acted

    # ---------- main loop ----------
    def step(self, wait: float | None = None) -> bool:
        """One iteration. Returns True if it did any work."""
        did = False
        if self.supervisor:
            did = self.supervise_once() > 0
        for m in self.client.inbox(self.cursor, self.poll_wait if wait is None else wait):
            self.cursor = max(self.cursor, m["id"])
            self.client.remember(self.cursor_key, str(self.cursor))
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
