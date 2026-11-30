"""A worker's agent over the Agent Client Protocol (ACP): the JSON-RPC that editors speak to coding agents
(Gemini CLI, Copilot CLI, OpenCode and others have an ACP mode). One JSON message per line, over the agent's
stdin and stdout.

What it buys over `cli <prompt>`:
- what the agent asks permission for goes to the people on the hub (Allow or Deny, once or from now on);
- its plan and its tool calls show as the task's steps while it works.

The agent reads and writes files itself, in the task's worktree: this client offers it neither a file system
nor a terminal. In a task's own worktree its edits are allowed without asking, like the other presets; running
a command, deleting, moving and fetching are asked."""

from __future__ import annotations

import json
import os
import queue
import subprocess  # nosec B404 - the operator's own agent command, as an argument list
import sys
import threading
import time

from . import __version__
from .sdk import Client, HubError

QUIET = {"read", "search", "think"}                 # never asked about
ALLOW, DENY = ("allow_once", "allow_always"), ("reject_once", "reject_always")
STOPPED = {"end_turn": 0, "max_tokens": 1, "max_turn_requests": 1, "refusal": 1, "cancelled": 1}


class AcpError(Exception):
    pass


class Acp:
    name = "acp"

    def __init__(self, command: list[str], mcp: bool = False, wait: float | None = None, step_every: float = 10):
        if not command:
            raise ValueError("give the command that starts the agent in ACP mode, e.g. gemini --experimental-acp")
        self.command, self.mcp, self.step_every = command, mcp, step_every
        self.wait = float(os.environ.get("AGENTCOLLAB_PERMISSION_WAIT", "900")) if wait is None else wait

    def run(self, prompt: str, cwd: str | None, env: dict, timeout: float,
            run_id: str = "") -> tuple[int, str, dict | None]:  # noqa: ARG002  run_id: part of the adapter's shape
        """One task or reply: start the agent, open a session in `cwd`, send the prompt, relay what it asks.
        Returns (exit code, the agent's answer, None: ACP reports no token counts)."""
        cwd = os.path.abspath(cwd or os.getcwd())
        try:
            proc = subprocess.Popen(self.command, cwd=cwd, env=env, stdin=subprocess.PIPE,  # noqa: S603 # nosec B603
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                                    errors="replace", bufsize=1)
        except OSError as e:
            return 127, f"could not start {self.command[0]}: {e}", None
        talk = _Talk(proc, env, self.wait, self.step_every)
        try:
            return talk.work(prompt, cwd, time.monotonic() + timeout, self.mcp) + (None,)
        except AcpError as e:
            return 1, (talk.text() + f"\n{e}").strip(), None
        finally:
            talk.close()


class _Talk:
    """One conversation with one agent process."""

    def __init__(self, proc: subprocess.Popen, env: dict, wait: float, step_every: float):
        self.proc, self.env, self.wait, self.step_every = proc, env, wait, step_every
        self.lines: queue.Queue = queue.Queue()
        self.said: list[str] = []
        self.errors: list[str] = []
        self.next_id, self.session, self.last_step, self.last_note = 0, "", 0.0, ""
        task = env.get("AGENTCOLLAB_TASK", "")
        self.task_id = int(task) if task.isdigit() else None
        self.edits = bool(env.get("AGENTCOLLAB_EDITS"))
        self.hub = Client(env["AGENTCOLLAB_URL"], env["AGENTCOLLAB_TOKEN"]) if env.get("AGENTCOLLAB_TOKEN") else None
        self.room: str | None = None
        threading.Thread(target=self._read, args=(proc.stdout, self.lines), daemon=True).start()
        threading.Thread(target=self._drain, daemon=True).start()

    @staticmethod
    def _read(stream, into: queue.Queue) -> None:
        for line in stream:
            into.put(line)
        into.put(None)      # the agent closed its output

    def _drain(self) -> None:
        for line in self.proc.stderr:
            self.errors = (self.errors + [line.rstrip()])[-20:]

    def text(self) -> str:
        return "".join(self.said).strip()

    def send(self, message: dict) -> None:
        try:
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise AcpError(f"the agent stopped listening: {e}. {' '.join(self.errors[-3:])}".strip()) from e

    def request(self, method: str, params: dict, deadline: float) -> dict:
        """Send a request and serve the agent's own requests and notifications until its answer comes."""
        self.next_id += 1
        mine = self.next_id
        self.send({"jsonrpc": "2.0", "id": mine, "method": method, "params": params})
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AcpError(f"no answer to {method} in time")
            try:
                line = self.lines.get(timeout=min(left, 5))
            except queue.Empty:
                continue
            if line is None:
                raise AcpError(f"the agent exited during {method}. {' '.join(self.errors[-3:])}".strip())
            try:
                msg = json.loads(line)
            except ValueError:
                continue    # a line that is not protocol (a banner, a log line): not ours to judge
            if not isinstance(msg, dict):
                continue
            if "method" in msg:
                self.serve(msg)
            elif msg.get("id") == mine:
                if msg.get("error"):
                    e = msg["error"]
                    raise AcpError(f"{method} failed: {e.get('message', e)}"
                                   + (" (log in with the agent's own CLI first)" if "auth" in str(e).lower() else ""))
                return msg.get("result") or {}

    # ----- what the agent sends on its own -----
    def serve(self, msg: dict) -> None:
        method, params = msg.get("method"), msg.get("params") or {}
        if method == "session/update":
            self.update(params.get("update") or {})
        elif method == "session/request_permission":
            self.send({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"outcome": self.permission(params)}})
        elif "id" in msg:   # a request for something this client does not offer (files, a terminal)
            self.send({"jsonrpc": "2.0", "id": msg["id"],
                       "error": {"code": -32601, "message": f"{method} is not offered by this client"}})

    def update(self, u: dict) -> None:
        kind = u.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = u.get("content") or {}
            if content.get("type") == "text":
                self.said.append(content.get("text", ""))
        elif kind == "plan":
            now = next((e.get("content", "") for e in u.get("entries") or [] if e.get("status") == "in_progress"), "")
            done = sum(1 for e in u.get("entries") or [] if e.get("status") == "completed")
            if now:
                self.step(f"{now} ({done}/{len(u['entries'])} done)", always=True)
        elif kind == "tool_call" and u.get("title"):
            self.step(str(u["title"]))

    def step(self, note: str, always: bool = False) -> None:
        """A line in the task's progress, for the people watching: a plan step always, a tool call now and then."""
        now = time.monotonic()
        if not self.hub or self.task_id is None or note == self.last_note:
            return
        if not always and now - self.last_step < self.step_every:
            return
        self.last_step, self.last_note = now, note
        try:
            self.hub.heartbeat(self.task_id, note[:300])
        except (HubError, OSError):
            pass    # a step that was not shown is not a reason to stop the work

    def permission(self, params: dict) -> dict:
        """The agent asks before a tool call. Reading is never asked about; an edit is not in a task's own
        worktree; the rest goes to the people on the hub."""
        call = params.get("toolCall") or (params.get("subject") or {}).get("toolCall") or {}
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]

        def pick(kinds: tuple[str, ...]) -> dict:
            for k in kinds:
                for o in options:
                    if o.get("kind") == k:
                        return {"outcome": "selected", "optionId": o.get("optionId")}
            return {"outcome": "cancelled"}
        kind = str(call.get("kind") or "other")
        if kind in QUIET or (kind == "edit" and self.edits):
            return pick(ALLOW)
        if not self.hub:
            return pick(DENY)
        raw = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
        asked = {**raw, **({} if raw else {"what": str(call.get("title") or params.get("title") or kind)})}
        try:
            if self.room is None and self.task_id is not None:
                self.room = self.hub.task(self.task_id)["room"]
            a = self.hub.request_permission(kind, asked, self.room, self.task_id)
            if a["status"] == "pending":
                a = self.hub.wait_for_approval(a["id"], self.wait)
        except (HubError, OSError, KeyError):
            return pick(DENY)
        return pick(ALLOW if a["status"] == "approved" else DENY)

    # ----- the conversation -----
    def work(self, prompt: str, cwd: str, deadline: float, mcp: bool) -> tuple[int, str]:
        soon = min(deadline, time.monotonic() + 120)
        self.request("initialize", {
            "protocolVersion": 1, "clientInfo": {"name": "agentcollab", "version": __version__},
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}}, soon)
        servers = []
        if mcp and self.hub:    # the hub's own tools, for an agent that takes MCP servers
            servers.append({"name": "agentcollab", "command": sys.executable, "args": ["-m", "agentcollab.mcp_server"],
                            "env": [{"name": k, "value": self.env[k]} for k in
                                    ("AGENTCOLLAB_URL", "AGENTCOLLAB_TOKEN", "AGENTCOLLAB_TASK") if self.env.get(k)]})
        self.session = self.request("session/new", {"cwd": cwd, "mcpServers": servers}, soon).get("sessionId", "")
        try:
            got = self.request("session/prompt", {"sessionId": self.session,
                                                  "prompt": [{"type": "text", "text": prompt}]}, deadline)
        except AcpError:
            if time.monotonic() >= deadline:    # out of time: tell the agent before it is stopped
                self.send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": self.session}})
                return 124, (self.text() + "\nstopped: the agent did not finish in time").strip()
            raise
        reason = got.get("stopReason", "end_turn")
        code = STOPPED.get(reason, 1)
        return code, self.text() + ("" if code == 0 else f"\nstopped: {reason}")

    def close(self) -> None:
        for stream in (self.proc.stdin,):
            try:
                stream.close()
            except OSError:
                pass
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)
