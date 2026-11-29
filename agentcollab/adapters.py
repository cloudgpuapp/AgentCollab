"""Adapters for coding agents that need more than `cli <prompt>`.

ClaudeReasoning (github.com/mahi80/claudeReasoning): self-hosted harness on open models (vLLM/Runpod). Runs
`harness/code_cli.py` headless per task: workspace = the task's worktree, verdict from its exit code
(0 accepted, 1 rejected, 2 stopped, 3 failed), exact tokens from its trace, AgentCollab tools via its MCP bridge.
"""

from __future__ import annotations

import json
import os
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path

# AgentCollab tools the self-hosted agent may call through claudeReasoning's MCP bridge (explicit allowlist).
CR_TOOLS = ["get_brief", "checkpoint", "send_message", "check_inbox", "read_messages", "list_artifacts",
            "read_artifact", "analyze_artifact", "lock_resource", "unlock_resource", "list_locks", "view_changes"]
CR_STATUS = {0: "accepted", 1: "rejected", 2: "stopped", 3: "failed", 130: "interrupted"}


class ClaudeReasoning:
    name = "claudereasoning"

    def __init__(self, home: str | None = None, config: str | None = None, effort: str = "high",
                 python: str | None = None, mcp: bool = True):
        self.home = Path(home or os.environ.get("CLAUDE_REASONING_HOME", "")).expanduser()
        self.config = config or os.environ.get("AGENT_DELIVERY_CONFIG", "")
        self.effort = effort
        self.python = python or os.environ.get("CLAUDE_REASONING_PYTHON", sys.executable)
        self.mcp = mcp
        if not (self.home / "harness" / "code_cli.py").exists():
            raise ValueError("set CLAUDE_REASONING_HOME to your claudeReasoning checkout")
        if not self.config:
            raise ValueError("set AGENT_DELIVERY_CONFIG (claudeReasoning's operator-owned checks config)")

    def _mcp_config(self, tmp: Path) -> str:
        cfg = {"servers": {"agentcollab": {"command": sys.executable, "args": ["-m", "agentcollab.mcp_server"],
                                           "env": ["AGENTCOLLAB_URL", "AGENTCOLLAB_TOKEN"], "tools": CR_TOOLS}}}
        p = tmp / "mcp.json"
        p.write_text(json.dumps(cfg), encoding="utf-8")
        return str(p)

    def run(self, prompt: str, cwd: str | None, env: dict, timeout: float,
            run_id: str = "") -> tuple[int, str, dict]:
        """Returns (exit code, text for the hub, usage). Results and traces live outside the workspace."""
        with tempfile.TemporaryDirectory(prefix="ac-cr-") as d:
            tmp = Path(d)
            result, trace = tmp / "result.json", tmp / "trace.jsonl"
            argv = [self.python, str(self.home / "harness" / "code_cli.py"), "--config", self.config,
                    "--effort", self.effort, "--result", str(result)]
            if run_id:
                argv += ["--run-id", run_id]
            argv.append(prompt)
            run_env = {**env, "AGENT_WORKSPACE": cwd or os.getcwd(), "AGENT_TRACE": str(trace),
                       "AGENT_CHECKPOINTS": str(self.home / "checkpoints")}
            if self.mcp:
                run_env["AGENT_MCP_CONFIG"] = self._mcp_config(tmp)
            try:
                # argv is fixed by this adapter; the prompt is one argument; stdin is not a terminal, so the
                # harness denies any tool approval it would ask for (AgentCollab handles human approvals)
                p = subprocess.run(argv, cwd=str(self.home), env=run_env, capture_output=True,  # noqa: S603 # nosec B603
                                   encoding="utf-8", errors="replace", timeout=timeout, check=False,
                                   stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                return 124, f"claudeReasoning timed out after {timeout:.0f}s", self._usage(trace)
            except OSError as e:   # the interpreter or the harness is not there, or cannot be started
                return 126, f"claudeReasoning could not be started: {e.strerror or e}", self._usage(trace)
            text = self._text(result, p)
            return p.returncode, text, self._usage(trace)

    @staticmethod
    def _text(result: Path, p: subprocess.CompletedProcess) -> str:
        status = CR_STATUS.get(p.returncode, f"exit {p.returncode}")
        if result.exists():
            r = json.loads(result.read_text(encoding="utf-8"))
            checks = "\n".join(f"- {c['name']}: exit={c['exit']} ({c['seconds']}s)" for c in r.get("checks", []))
            head = f"claudeReasoning {r.get('status', status).upper()} (run {r.get('run')}, effort {r.get('effort')})"
            parts = [head, r.get("answer", "")]
            if checks:
                parts.append("Checks:\n" + checks)
            if r.get("review"):
                parts.append("Independent review:\n" + r["review"][:4000])
            return "\n\n".join(x for x in parts if x)
        return f"claudeReasoning {status.upper()}\n{(p.stdout or '')[-6000:]}\n{(p.stderr or '')[-3000:]}".strip()

    @staticmethod
    def _usage(trace: Path) -> dict:
        tin = tout = 0
        if trace.exists():
            for line in trace.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("event") == "model":
                    tin += int(ev.get("prompt_tokens") or 0)
                    tout += int(ev.get("output_tokens") or 0)
        return {"tokens_in": tin, "tokens_out": tout, "estimated": tin == 0 and tout == 0}
