"""Coding rules injected into every agent prompt. Default: Ponytail (github.com/DietrichGebert/ponytail, MIT),
which makes agents write less code and spend fewer tokens while keeping validation, security and tests.

The official rules file (AGENTS.md) is fetched from GitHub and cached; if offline, a short summary is used.
Override with AGENTCOLLAB_RULES=none|ponytail or AGENTCOLLAB_RULES_FILE=/path/to/rules.md.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import httpx

PONYTAIL_URL = "https://raw.githubusercontent.com/DietrichGebert/ponytail/main/AGENTS.md"
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "agentcollab" / "ponytail-AGENTS.md"
CACHE_TTL = 86400

# Used only when the official file can't be fetched. Paraphrase of Ponytail's approach, not its text.
PONYTAIL_FALLBACK = """Ponytail rules (offline summary; full rules: github.com/DietrichGebert/ponytail):
- Before writing code, climb the ladder and stop at the first rung that works: reuse existing code in the repo,
  then the standard library or an existing dependency, then the smallest new code that does the job.
- Don't add abstractions, layers, config or dependencies the task doesn't need. Delete before you add.
- Never cut trust-boundary validation, data-loss handling, security or accessibility.
- Logic with branches, loops, parsing, money or security gets one small focused test.
- Keep replies short; end with what you skipped or didn't check, and any risks.
"""

INSTALL = {
    "claude-code": ["/plugin marketplace add DietrichGebert/ponytail", "/plugin install ponytail@ponytail"],
    "codex": ["codex plugin marketplace add DietrichGebert/ponytail", "codex plugin add ponytail@ponytail",
              "then open /hooks in Codex, trust its two lifecycle hooks, and start a new thread"],
    "other": ["copy AGENTS.md from github.com/DietrichGebert/ponytail into the project, or install "
              "skills/ponytail/SKILL.md as a skill (see its INSTALL.md)"],
}


def _fetch_ponytail(transport: httpx.BaseTransport | None = None) -> tuple[str, str]:
    try:
        if CACHE.exists() and time.time() - CACHE.stat().st_mtime < CACHE_TTL:
            return CACHE.read_text(encoding="utf-8"), "cache"
    except OSError:
        pass
    try:
        with httpx.Client(timeout=10, transport=transport, follow_redirects=True) as c:
            r = c.get(PONYTAIL_URL)
            r.raise_for_status()
        text = r.text.strip()
        if text:
            try:
                CACHE.parent.mkdir(parents=True, exist_ok=True)
                CACHE.write_text(text, encoding="utf-8")
            except OSError:
                pass
            return text, "github"
    except httpx.HTTPError:
        pass
    try:
        if CACHE.exists():  # stale cache beats the fallback
            return CACHE.read_text(encoding="utf-8"), "stale-cache"
    except OSError:
        pass
    return PONYTAIL_FALLBACK, "fallback"


def get_rules(name: str | None = None, transport: httpx.BaseTransport | None = None) -> dict:
    """{'name', 'text', 'source'} for the rules every agent should follow."""
    path = os.environ.get("AGENTCOLLAB_RULES_FILE")
    if path:
        return {"name": "custom", "text": Path(path).read_text(encoding="utf-8"), "source": path}
    name = (name or os.environ.get("AGENTCOLLAB_RULES", "ponytail")).lower()
    if name in ("none", "off", ""):
        return {"name": "none", "text": "", "source": "disabled"}
    text, source = _fetch_ponytail(transport)
    return {"name": "ponytail", "text": text, "source": source}
