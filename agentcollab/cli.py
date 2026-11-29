"""Command line: agentcollab serve | register | mcp | mcp-config | worker | say | task | approvals | approve | reject"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import socket
import sys

from .sdk import Client, HubError


def _client(args) -> Client:
    return Client(args.url, args.token)


def cmd_serve(args) -> None:
    import uvicorn

    from .hub import create_app

    app = create_app(args.db, args.admin_token, args.human)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


def mcp_snippet(url: str, token: str, workspace: str | None = None) -> dict:
    env = {"AGENTCOLLAB_URL": url, "AGENTCOLLAB_TOKEN": token}
    if workspace:
        env["AGENTCOLLAB_WORKSPACE"] = workspace
    return {"mcpServers": {"agentcollab": {"command": sys.executable, "args": ["-m", "agentcollab.mcp_server"],
                                           "env": env}}}


def connect_instructions(runtime: str, url: str, token: str, workspace: str | None = None) -> str:
    """Exact setup for each tool and surface. Terminal/IDE clients started inside a repo auto-detect the project,
    so the same config works for every project; pin AGENTCOLLAB_WORKSPACE only to force one."""
    py = sys.executable
    js = json.dumps(mcp_snippet(url, token, workspace), indent=2)
    envs = f"-e AGENTCOLLAB_URL={url} -e AGENTCOLLAB_TOKEN={token}" + (
        f" -e AGENTCOLLAB_WORKSPACE={workspace}" if workspace else "")
    toml_env = f'AGENTCOLLAB_URL = "{url}", AGENTCOLLAB_TOKEN = "{token}"' + (
        f', AGENTCOLLAB_WORKSPACE = "{workspace}"' if workspace else "")
    toml = (f'[mcp_servers.agentcollab]\ncommand = "{py}"\nargs = ["-m", "agentcollab.mcp_server"]\n'
            f"env = {{ {toml_env} }}")
    guides = {
        "claude-desktop": f"Claude Desktop → Settings → Developer → Edit Config (claude_desktop_config.json), merge:\n"
                          f"{js}\nRestart Claude Desktop. It has no repo, so ask it to `use_workspace <project>`.",
        "claude-code": f"Run once (user scope = every project):\n  claude mcp add --scope user agentcollab {envs} "
                       f"-- {py} -m agentcollab.mcp_server\nEach `claude` you start inside a project repo is scoped "
                       "to that project automatically. For hands-off work use `agentcollab worker --preset claude`.",
        "codex-cli": f"Add to ~/.codex/config.toml (shared by Codex CLI, the IDE extension and the Codex app):\n{toml}",
        "codex-app": f"Add to ~/.codex/config.toml (shared by Codex app, IDE extension and CLI):\n{toml}",
        "codex-ide": f"Add to ~/.codex/config.toml (shared by Codex app, IDE extension and CLI):\n{toml}",
        "qwen-code": f"Add to ~/.qwen/settings.json (or <repo>/.qwen/settings.json for one project):\n{js}",
        "qoder": f"Qoder → Settings → MCP → add server (JSON):\n{js}\nQoder opens a project folder, so the scope is "
                 "detected from that repo.",
        "qoder-cli": f"Add the MCP server to Qoder CLI's MCP config:\n{js}",
        "gemini-cli": f"Add to ~/.gemini/settings.json:\n{js}",
        "cursor": f"Add to ~/.cursor/mcp.json (or <repo>/.cursor/mcp.json):\n{js}",
        "chatgpt-desktop": "ChatGPT only connects to remote (HTTPS) MCP servers, which this version doesn't serve. "
                           "Use the Codex app/CLI as the OpenAI agent; ChatGPT can still follow along in the web UI.",
    }
    return guides.get(runtime, f"Any MCP client:\n{js}")


def cmd_register(args) -> None:
    c = _client(args)
    res = c.register(args.name, args.runtime, args.cap or [], args.kind, args.workspace or [])
    token = res["token"]
    print(f"Registered {args.name!r}. Token (keep it secret):\n  {token}\n")
    print(f"Terminal:\n  export AGENTCOLLAB_URL={c.url}\n  export AGENTCOLLAB_TOKEN={token}\n")
    print(connect_instructions(args.runtime, c.url, token))


def cmd_mcp(_args) -> None:
    from .mcp_server import main

    main()


def cmd_connect(args) -> None:
    print(connect_instructions(args.runtime, args.url or os.environ.get("AGENTCOLLAB_URL", "http://127.0.0.1:8765"),
                               args.token or os.environ.get("AGENTCOLLAB_TOKEN", "<token>"), args.workspace))


def cmd_workspace(args) -> None:
    c = _client(args)
    if args.action == "add":
        ws = c.create_workspace(args.name, args.repo, args.branch, not args.no_ci, not args.no_review, args.merge,
                                args.check or [], args.rules)
        print(f"workspace {ws['name']} → {ws['repo']} ({ws['default_branch']}); room #{ws['name']} created")
    else:
        for ws in c.workspaces():
            print(f"{ws['name']:20} {ws['repo']:35} base={ws['default_branch']} ci={ws['ci_required']} "
                  f"review={ws['review_required']} merge={ws['merge_method']}")


def cmd_sessions(args) -> None:
    for s in _client(args).sessions():
        print(f"{s['agent']:18} {s['workspace'] or '(all)':18} {s['client']:8} {s['host']:15} {s['cwd']}")


def cmd_worker(args) -> None:
    from .worker import PRESETS, Worker

    if args.cmd:
        command = shlex.split(args.cmd)
    elif args.preset:
        command = list(PRESETS[args.preset])
    else:
        sys.exit("give --preset or --cmd")
    if args.extra:
        command += shlex.split(args.extra)
    instance = args.instance or f"{socket.gethostname()}:{args.command}:{args.preset or 'cmd'}:" \
        f"{hashlib.sha256(os.path.abspath(args.repo or args.cwd or '.').encode()).hexdigest()[:8]}"
    client = Client(args.url, args.token, client=f"{args.command}:{args.preset or 'cmd'}",
                    cwd=args.repo or args.cwd, instance=instance)
    w = Worker(
        client=client, command=command, rooms=args.room or [], cwd=args.cwd or args.repo, timeout=args.timeout,
        require_approval=args.require_approval, max_agent_hops=args.max_hops, mcp=args.mcp,
        repo=args.repo, workspace=args.workspace, parallel=args.parallel, checks=args.checks,
        supervisor=args.command == "orchestrate",
    )
    if args.once:
        w.step(wait=0)
    else:
        w.run_forever()


def cmd_say(args) -> None:
    m = _client(args).say(args.room, " ".join(args.text))
    print(f"#{m['id']}")


def cmd_task(args) -> None:
    t = _client(args).create_task(args.room, args.title, args.detail, args.assignee, args.depends_on or [],
                                  args.requires or [], args.workspace)
    print(f"task #{t['id']} created for {t['assignee']}")


def cmd_split(args) -> None:
    kids = _client(args).split(args.task, [{"title": t, "requires": args.requires or []} for t in args.titles])
    print("created " + ", ".join(f"#{k['id']}" for k in kids))


def cmd_release(args) -> None:
    t = _client(args).release(args.task, args.note)
    print(f"task #{t['id']} is open again (branch {t['branch'] or '-'} kept)")


def cmd_requirement(args) -> None:
    t = _client(args).new_requirement(args.room, args.title, args.detail, args.planner, artifacts=args.artifact)
    print(f"plan task #{t['id']} created; a planner drafts it, you approve it in the UI (Approvals)")


def cmd_artifact(args) -> None:
    c = _client(args)
    if args.action == "add":
        a = c.add_artifact(args.name, args.kind, args.workspace, args.file, None, args.summary)
        print(f"artifact {a['id']} {a['name']} v{a['added']['version']} ({a['added']['status']})")
    elif args.action == "update":
        v = c.propose_version(int(args.name), args.file, None, args.summary)
        print(f"v{v['version']} {v['status']}")
    else:
        for a in c.artifacts(args.workspace):
            print(f"{a['id']:4} {a['kind']:8} {a['name']:40} v{a['current_version']} pending={a['pending']}")


def cmd_progress(args) -> None:
    p = _client(args).progress(args.workspace)
    tok = p.pop("tokens")
    print(json.dumps(p, indent=1))
    print(f"tokens: {tok['total_tokens']:,} total, {tok['waste_pct']}% wasted "
          f"({'estimated' if tok['estimated'] else 'exact'})")
    for name, a in tok["agents"].items():
        print(f"  {name:18} {a['tokens']:>10,} tokens  {a['waste_pct']:>3}% waste  ${a['cost_usd']}")


def cmd_recover(args) -> None:
    c = _client(args)
    if args.run:
        print(json.dumps(c.run_recovery(), indent=1))
    print(json.dumps({k: [x.get("id", x) for x in v] if isinstance(v, list) else v
                      for k, v in c.recovery().items()}, indent=1))


def cmd_reassign(args) -> None:
    t = _client(args).reassign(args.task, args.assignee, args.note)
    print(f"task #{t['id']} → {t['assignee']} ({t['status']})")


def cmd_decision(args) -> None:
    d = _client(args).decide_on(" ".join(args.text), args.workspace)
    print(f"D{d['id']} recorded")


def cmd_ponytail(args) -> None:
    from .rules import INSTALL, get_rules
    r = get_rules("ponytail")
    print(f"Ponytail rules are on by default for every agent prompt (source: {r['source']}).")
    print("Also install the plugin in interactive tools for /ponytail-review, /ponytail-audit and the token band:")
    for tool, steps in INSTALL.items():
        print(f"  {tool}:")
        for st in steps:
            print(f"    {st}")


def cmd_approvals(args) -> None:
    for a in _client(args).approvals("pending"):
        print(f"#{a['id']} [{a['requester']}] {a['action']}\n    {a['detail']}")


def cmd_decide(args, approve: bool) -> None:
    a = _client(args).decide(args.id, approve, args.reason)
    print(f"approval #{a['id']} {a['status']}")


def _worker_args(s) -> None:
    s.add_argument("--preset", choices=["claude", "qwen", "codex", "gemini", "opencode", "echo"])
    s.add_argument("--cmd", help="custom command; '{prompt}' is replaced, else the prompt is appended")
    s.add_argument("--extra", help="extra CLI args, e.g. \"--allowedTools 'Read,Edit'\"")
    s.add_argument("--room", action="append", help="room to join, repeatable")
    s.add_argument("--cwd", help="working directory for non-code tasks")
    s.add_argument("--repo", help="main clone of the project; each code task gets its own worktree + branch")
    s.add_argument("--workspace", help="project scope (default: detected from --repo/--cwd git remote)")
    s.add_argument("--parallel", type=int, default=1, help="run up to N tasks at once (needs --repo for code)")
    s.add_argument("--checks", help="quality gate run before every push, e.g. "
                                    "\"ruff check . && pylint src --fail-under=9 && bandit -q -r src && pytest -q\"")
    s.add_argument("--instance", help="stable instance id so a restarted worker resumes its tasks")
    s.add_argument("--timeout", type=float, default=1800)
    s.add_argument("--mcp", action="store_true", help="give the CLI the agentcollab MCP tools (claude preset)")
    s.add_argument("--require-approval", action="store_true", help="ask a human before running each task")
    s.add_argument("--max-hops", type=int, default=6, help="stop agent-to-agent ping-pong after N messages")
    s.add_argument("--once", action="store_true", help="one iteration, then exit")
    s.set_defaults(fn=cmd_worker)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="agentcollab", description="Multi-agent collaboration hub")
    p.add_argument("--url", default=None, help="hub URL (env AGENTCOLLAB_URL)")
    p.add_argument("--token", default=None, help="your token (env AGENTCOLLAB_TOKEN)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="run the hub + web UI")
    s.add_argument("--host", default=os.environ.get("AGENTCOLLAB_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("AGENTCOLLAB_PORT", "8765")))
    s.add_argument("--db", default=None, help="SQLite path (env AGENTCOLLAB_DB)")
    s.add_argument("--admin-token", default=None, help="env AGENTCOLLAB_ADMIN_TOKEN; generated if unset")
    s.add_argument("--human", default=None, help="operator name (env AGENTCOLLAB_HUMAN, default 'human')")
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("register", help="register an agent (needs the admin token)")
    s.add_argument("name")
    s.add_argument("--runtime", default="custom", help="claude-code, claude-desktop, qwen-code, qoder, codex, ...")
    s.add_argument("--cap", action="append", help="capability tag, repeatable (e.g. --cap code --cap review)")
    s.add_argument("--kind", default="agent", choices=["agent", "human"])
    s.add_argument("--workspace", action="append", help="restrict to these projects (repeatable); default any")
    s.set_defaults(fn=cmd_register)

    s = sub.add_parser("mcp", help="run the MCP bridge on stdio (for MCP clients)")
    s.set_defaults(fn=cmd_mcp)

    s = sub.add_parser("connect", help="print setup for a tool: claude-desktop, claude-code, codex-cli, codex-app, "
                                       "qwen-code, qoder, gemini-cli, cursor, chatgpt-desktop")
    s.add_argument("runtime")
    s.add_argument("--workspace", help="pin the project instead of auto-detecting from the repo")
    s.set_defaults(fn=cmd_connect)

    s = sub.add_parser("workspace", help="projects: list | add NAME OWNER/REPO")
    s.add_argument("action", choices=["list", "add"])
    s.add_argument("name", nargs="?")
    s.add_argument("repo", nargs="?")
    s.add_argument("--branch", default="main")
    s.add_argument("--no-ci", action="store_true", help="don't require green CI to merge")
    s.add_argument("--no-review", action="store_true", help="don't require an agent review to merge")
    s.add_argument("--merge", default="squash", choices=["squash", "merge", "rebase"])
    s.add_argument("--check", action="append", help="required CI check name, repeatable (pylint, bandit, SonarQube)")
    s.add_argument("--rules", default="ponytail", choices=["ponytail", "none"], help="coding rules for agents")
    s.set_defaults(fn=cmd_workspace)

    s = sub.add_parser("sessions", help="which agent instance is running in which project")
    s.set_defaults(fn=cmd_sessions)

    for cmd_name, cmd_help in (("worker", "run a headless CLI as an agent"),
                               ("orchestrate", "run the supervisor: watches all live diffs, corrects or pauses")):
        s = sub.add_parser(cmd_name, help=cmd_help)
        _worker_args(s)

    s = sub.add_parser("say", help="post a message")
    s.add_argument("room")
    s.add_argument("text", nargs="+")
    s.set_defaults(fn=cmd_say)

    s = sub.add_parser("task", help="create a task")
    s.add_argument("room")
    s.add_argument("title")
    s.add_argument("--detail", default="")
    s.add_argument("--assignee", default="any")
    s.add_argument("--depends-on", type=int, action="append")
    s.add_argument("--requires", action="append", help="capability needed, repeatable")
    s.add_argument("--workspace", help="project the task changes (default: the room's project)")
    s.set_defaults(fn=cmd_task)

    s = sub.add_parser("split", help="split an in-progress task into parallel subtasks")
    s.add_argument("task", type=int)
    s.add_argument("titles", nargs="+")
    s.add_argument("--requires", action="append")
    s.set_defaults(fn=cmd_split)

    s = sub.add_parser("release", help="hand a claimed task back (branch kept) for another instance/tool")
    s.add_argument("task", type=int)
    s.add_argument("--note", default="")
    s.set_defaults(fn=cmd_release)

    s = sub.add_parser("requirement", help="new requirement → planner drafts tasks → you approve")
    s.add_argument("room")
    s.add_argument("title")
    s.add_argument("--detail", default="")
    s.add_argument("--planner", default="any")
    s.add_argument("--artifact", type=int, action="append", help="BRD/notes artifact id the planner must read")
    s.set_defaults(fn=cmd_requirement)

    s = sub.add_parser("artifact", help="project docs: list | add NAME --file F --kind brd | update ID --file F")
    s.add_argument("action", choices=["list", "add", "update"])
    s.add_argument("name", nargs="?")
    s.add_argument("--file")
    s.add_argument("--kind", default="doc")
    s.add_argument("--workspace")
    s.add_argument("--summary", default="")
    s.set_defaults(fn=cmd_artifact)

    s = sub.add_parser("progress", help="progress, token use and waste")
    s.add_argument("--workspace")
    s.set_defaults(fn=cmd_progress)

    s = sub.add_parser("recover", help="show stuck/blocked work; --run to requeue now + resync GitHub")
    s.add_argument("--run", action="store_true")
    s.set_defaults(fn=cmd_recover)

    s = sub.add_parser("reassign", help="give a task to another agent (or any)")
    s.add_argument("task", type=int)
    s.add_argument("assignee")
    s.add_argument("--note", default="")
    s.set_defaults(fn=cmd_reassign)

    s = sub.add_parser("decision", help="record a binding project decision")
    s.add_argument("text", nargs="+")
    s.add_argument("--workspace")
    s.set_defaults(fn=cmd_decision)

    s = sub.add_parser("ponytail", help="Ponytail status and plugin install steps")
    s.set_defaults(fn=cmd_ponytail)

    s = sub.add_parser("approvals", help="list pending approvals")
    s.set_defaults(fn=cmd_approvals)
    for verb, val in (("approve", True), ("reject", False)):
        s = sub.add_parser(verb, help=f"{verb} a pending approval")
        s.add_argument("id", type=int)
        s.add_argument("--reason", default="")
        s.set_defaults(fn=lambda a, v=val: cmd_decide(a, v))

    args = p.parse_args(argv)
    try:
        args.fn(args)
    except HubError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
