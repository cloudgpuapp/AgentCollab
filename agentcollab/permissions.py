"""Permission requests: an agent asks before a tool call it may not make on its own (a shell command, an edit
outside its mode); a person allows or denies it, once or from now on.

What is here is the judgement that has to be the same everywhere: the one line a person reads, and how far
"always" reaches. An allow reaches a command that is the pattern or continues it, never one that chains
another command behind it; a deny reaches every part of a chained command."""

from __future__ import annotations

import json
import re
import shlex

DECISIONS = ("allow_once", "allow_always", "deny_once", "deny_always")
SAID = {"allow_once": "allowed once", "allow_always": "allowed from now on", "deny_once": "denied",
        "deny_always": "denied from now on"}
CHAINS = re.compile(r"&&|\|\||[;|`\n<>]|\$\(")       # where one shell command hands over to another
PARTS = re.compile(r"&&|\|\||[;|\n]")
NAMED = ("file_path", "path", "notebook_path", "url", "pattern", "query")


def command_of(data: dict) -> str:
    """The shell command in a tool's input, if that is what the tool runs."""
    command = data.get("command")
    if isinstance(command, list):
        command = shlex.join(str(x) for x in command)
    return command.strip() if isinstance(command, str) else ""


def summary(tool: str, data: dict) -> str:
    """One line for a person: the tool, and the command or the file it is about."""
    about = command_of(data) or next((str(data[k]) for k in NAMED if data.get(k)), "")
    return f"{tool}: {about[:300]}" if about else tool


def detail(data: dict, limit: int = 4000) -> str:
    """The tool's input for a person to read: long values cut, the whole kept short."""
    short = {k: (v[:1500] + f"… ({len(v)} characters)" if isinstance(v, str) and len(v) > 1500 else v)
             for k, v in data.items()}
    text = json.dumps(short, indent=1, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "\n…"


def scope(data: dict) -> str:
    """How far "always" reaches for this request. A command: its program and subcommand ("git push"). A command
    that chains others, or cannot be read: only itself. Any other tool: every use of that tool ("")."""
    command = command_of(data)
    if not command or CHAINS.search(command):
        return command
    try:
        words = shlex.split(command)
    except ValueError:
        return command
    head = words[:1]
    if len(words) > 1 and re.fullmatch(r"[A-Za-z][\w:.\-]*", words[1]):
        head.append(words[1])
    return " ".join(head) or command


def allows(pattern: str, command: str) -> bool:
    if not pattern or command == pattern:
        return True
    return not CHAINS.search(command) and command.startswith(pattern + " ")


def denies(pattern: str, command: str) -> bool:
    if not pattern or command == pattern:
        return True
    return any(p == pattern or p.startswith(pattern + " ") for p in (x.strip() for x in PARTS.split(command)))
