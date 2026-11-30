"""Orchestrator policy engine: deterministic guardrails the hub applies to every agent's changes, so sub-agents
can't drift out of scope, leak secrets, touch protected files or burn unlimited tokens."""

from __future__ import annotations

import fnmatch
import re

DEFAULT_POLICY: dict = {
    "max_diff_lines": 800,            # changed lines per task/PR; split bigger work
    "max_files": 30,
    "protected_paths": [".github/workflows/*", ".env*", "*.pem", "*.key", "*id_rsa*", "**/secrets/**",
                        "infra/prod/**"],
    "dependency_files": ["requirements*.txt", "pyproject.toml", "package.json", "package-lock.json",
                         "poetry.lock", "go.mod", "Cargo.toml", "pom.xml", "build.gradle*"],
    # What an agent CLI takes from the repository and acts on without asking: hooks, MCP servers, permissions
    # and standing instructions. An agent that changes these changes what the next agent does.
    # `.agents/` is where skill installers (skills.sh) put a project's skills, and several CLIs read it.
    "agent_config": [".claude/*", "*/.claude/*", ".codex/*", "*/.codex/*", ".gemini/*", "*/.gemini/*",
                     ".qwen/*", "*/.qwen/*", ".cursor/*", "*/.cursor/*", ".agents/*", "*/.agents/*",
                     ".qoder/*", "*/.qoder/*", ".opencode/*", "*/.opencode/*", "opencode.json", "opencode.jsonc",
                     ".github/copilot-instructions.md", ".github/instructions/*", "skills-lock.json",
                     ".mcp.json", ".cursorrules", "CLAUDE.md", "AGENTS.md", "GEMINI.md", "QWEN.md"],
    "max_tokens_per_task": 400_000,   # all runs of a task, incl. retries and fixes
    "enforce_task_paths": True,       # when a task lists paths, changes elsewhere are drift
    "max_sandbox_failures": 3,        # sandbox runs in a row that may fail before the task is paused (0 = never)
}

SECRET_PATTERNS = [
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS access key"),
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"), "private key"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"), "GitHub token"),
    (re.compile(r"xox[abpr]-[A-Za-z0-9-]{10,}"), "Slack token"),
    (re.compile(r"sk-[A-Za-z0-9_-]{32,}"), "API secret key"),
    (re.compile(r"AccountKey=[A-Za-z0-9+/=]{40,}"), "Azure storage key"),
    (re.compile(r"""(?i)(password|passwd|secret|api_?key|token)\s*[:=]\s*['"][^'"\s]{8,}['"]"""),
     "hardcoded credential"),
]


# A licence is accepted by a person. An agent that writes the acceptance into the repository has done it for them.
# Matches the setting being made (a YAML or env line, `-e`, an inline mapping), not text that only mentions it.
LICENCE_ACCEPTED = re.compile(
    r"""(?i)(?:^\s*(?:-\s*)?(?:export\s+|ENV\s+|ARG\s+)?["']?|(?:-e|--env)[\s=]+["']?|[\[{,]\s*["']?)"""
    r"""ACCEPT_EULA["']?\s*[:=]\s*["']?(?:y|yes|true|1)\b""")


def merged_policy(overrides: dict | None) -> dict:
    p = dict(DEFAULT_POLICY)
    p.update({k: v for k, v in (overrides or {}).items() if k in DEFAULT_POLICY})
    return p


def _match(path: str, patterns: list[str]) -> bool:
    """Does the path, or its file name, fit one of the patterns? Letter case does not count: macOS and Windows
    open `claude.md` when a program asks for `CLAUDE.md`, and the hub answers the same on every system."""
    path = path.lower()
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(path, pat.lower()) or fnmatch.fnmatchcase(name, pat.lower()) for pat in patterns)


def parse_diff(diff: str) -> dict:
    """Files touched and added lines per file from a unified diff."""
    files: dict[str, dict] = {}
    cur = None
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            line = line.rstrip("\r")      # a diff pasted with CRLF line ends still names its files
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            cur = m.group(2) if m else line[11:]
            files[cur] = {"added": [], "changed": 0}
        elif cur and line.startswith("+") and not line.startswith("+++"):
            files[cur]["added"].append(line[1:])
            files[cur]["changed"] += 1
        elif cur and line.startswith("-") and not line.startswith("---"):
            files[cur]["changed"] += 1
    return files


def check_diff(diff: str, policy: dict, task_paths: list[str] | None = None) -> list[dict]:
    """Violations in a diff. severity 'block' stops the agent (human must decide); 'warn' asks it to correct."""
    out: list[dict] = []
    files = parse_diff(diff or "")
    total = sum(f["changed"] for f in files.values())
    if total > policy["max_diff_lines"]:
        out.append({"rule": "diff_too_large", "severity": "warn",
                    "detail": f"{total} changed lines > {policy['max_diff_lines']}: split the task"})
    if len(files) > policy["max_files"]:
        out.append({"rule": "too_many_files", "severity": "warn",
                    "detail": f"{len(files)} files > {policy['max_files']}"})
    for path, f in files.items():
        if _match(path, policy["protected_paths"]):
            out.append({"rule": "protected_path", "severity": "block", "detail": f"{path} is protected"})
        if _match(path, policy["agent_config"]):
            out.append({"rule": "agent_config", "severity": "block",
                        "detail": f"{path} configures or instructs agent CLIs (hooks, MCP servers, permissions, "
                                  "standing instructions): a change to it is a person's decision"})
        if _match(path, policy["dependency_files"]):
            out.append({"rule": "dependency_change", "severity": "warn",
                        "detail": f"{path} changed: new dependencies need a reason (Ponytail: reuse first)"})
        if task_paths and policy["enforce_task_paths"] and not _match(path, task_paths):
            out.append({"rule": "out_of_scope", "severity": "warn",
                        "detail": f"{path} is outside this task's paths {task_paths}"})
        for line in f["added"]:
            for rx, what in SECRET_PATTERNS:
                if rx.search(line):
                    out.append({"rule": "secret", "severity": "block", "detail": f"possible {what} in {path}"})
                    break
        if any(LICENCE_ACCEPTED.search(line) for line in f["added"]):
            out.append({"rule": "licence_accepted", "severity": "block",
                        "detail": f"{path} accepts a licence (ACCEPT_EULA): that is a person's decision. Leave it "
                                  "to the environment the sandbox is started from"})
    return out
