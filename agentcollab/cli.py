"""AgentCollab command line: hub, agents, workers, architect mode and the terminal cockpit."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import socket
import sys
import time
from pathlib import Path

from . import __version__
from .sdk import Client, HubError


def _client(args) -> Client:
    return Client(args.url, args.token)


def cmd_serve(args) -> None:
    import uvicorn

    from .hub import create_app

    try:
        app = create_app(args.db, args.admin_token, args.human)
    except RuntimeError as e:  # database unreachable, wrong encoding, PostgreSQL driver not installed
        sys.exit(f"error: {e}")
    # behind Caddy/nginx: trust X-Forwarded-* only from the proxy (default: localhost)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", proxy_headers=True,
                forwarded_allow_ips=os.environ.get("AGENTCOLLAB_TRUSTED_PROXIES", "127.0.0.1"))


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
        "claude-reasoning": "Your self-hosted claudeReasoning harness (open models on vLLM/Runpod):\n"
                            "  export CLAUDE_REASONING_HOME=~/code/claudeReasoning\n"
                            "  export AGENT_DELIVERY_CONFIG=/etc/agent/checks.json\n"
                            "  export LLM_BASE_URL=… LLM_MODEL=…   # your running model pod\n"
                            f"  AGENTCOLLAB_URL={url} AGENTCOLLAB_TOKEN={token} agentcollab worker --preset "
                            "claudereasoning --repo .\nIt gets AgentCollab tools through its own MCP bridge "
                            "(AGENT_MCP_CONFIG, written per run). For its chat UI, point AGENT_MCP_CONFIG at:\n"
                            + json.dumps({"servers": {"agentcollab": {
                                          "command": py, "args": ["-m", "agentcollab.mcp_server"],
                                          "env": ["AGENTCOLLAB_URL", "AGENTCOLLAB_TOKEN"],
                                          "tools": ["get_brief", "check_inbox", "send_message", "start_task",
                                                    "complete_task", "read_artifact", "checkpoint"]}}}, indent=2),
        "chatgpt-desktop": "ChatGPT only connects to remote (HTTPS) MCP servers, which this version doesn't serve. "
                           "Use the Codex app/CLI as the OpenAI agent; ChatGPT can still follow along in the web UI.",
    }
    return guides.get(runtime, f"Any MCP client:\n{js}")


def cmd_register(args) -> None:
    c = _client(args)
    res = c.register(args.name, args.runtime, args.cap or [], args.kind, args.workspace or [], args.role or [])
    token = res["token"]
    print(f"Registered {args.name!r}. Token (keep it secret):\n  {token}\n")
    print(f"Terminal:\n  export AGENTCOLLAB_URL={c.url}\n  export AGENTCOLLAB_TOKEN={token}\n")
    print(connect_instructions(args.runtime, c.url, token))


def cmd_mcp(_args) -> None:
    from .mcp_server import main as mcp_main

    mcp_main()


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

    adapter = None
    if args.preset == "claudereasoning":
        from .adapters import ClaudeReasoning
        try:
            adapter = ClaudeReasoning(args.cr_home, args.cr_config, args.cr_effort)
        except ValueError as e:
            sys.exit(f"claudereasoning: {e}")
        command = ["claudereasoning"]
    elif args.acp:
        from .acp import Acp
        adapter, command = Acp(shlex.split(args.acp), mcp=args.mcp), ["acp"]
    elif args.cmd:
        command = shlex.split(args.cmd)
    elif args.preset:
        command = list(PRESETS[args.preset])
    else:
        sys.exit("give --preset, --acp or --cmd")
    if args.extra:
        command += shlex.split(args.extra)
    how = args.preset or ("acp" if args.acp else "cmd")
    instance = args.instance or f"{socket.gethostname()}:{args.command}:{how}:" \
        f"{hashlib.sha256(os.path.abspath(args.repo or args.cwd or '.').encode()).hexdigest()[:8]}"
    client = Client(args.url, args.token, client=f"{args.command}:{how}",
                    cwd=args.repo or args.cwd, instance=instance)
    w = Worker(
        client=client, command=command, rooms=args.room or [], cwd=args.cwd or args.repo, timeout=args.timeout,
        require_approval=args.require_approval, max_agent_hops=args.max_hops, mcp=args.mcp,
        ask_permission=args.ask_permission,
        repo=args.repo, workspace=args.workspace, parallel=args.parallel, checks=args.checks,
        supervisor=args.command == "orchestrate", adapter=adapter, poll_wait=args.poll,
    )
    if args.once:
        w.step(wait=0)
    else:
        w.run_forever()


def cmd_pilot(args) -> None:
    from .pilot import Pilot

    sys.exit(Pilot(args).run())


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
    print(f"plan task #{t['id']} created; a planner drafts it, then you approve it: in the UI under Needs you, "
          "or `agentcollab approvals`")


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


def cmd_ponytail(_args) -> None:
    from .rules import INSTALL, get_rules
    r = get_rules("ponytail")
    print(f"Ponytail rules are on by default for every agent prompt (source: {r['source']}).")
    print("Also install the plugin in interactive tools for /ponytail-review, /ponytail-audit and the token band:")
    for tool, steps in INSTALL.items():
        print(f"  {tool}:")
        for st in steps:
            print(f"    {st}")


def cmd_verify(args) -> None:
    """Run the built-in load / e2e / security runners and publish the reports."""
    from . import runners
    suites = args.suite or ["performance", "e2e", "security"]
    results: dict[str, list] = {}
    if "performance" in suites:
        if not args.url:
            results["performance"] = [runners.skipped("performance", "load test", "give --url (staging)")]
        else:
            results["performance"] = runners.perf(args.url, args.rps, args.p95, args.errors, args.users,
                                                  args.seconds, args.path)
    if "e2e" in suites:
        results["e2e"] = runners.e2e(args.repo, args.url)
    if "security" in suites:
        results["security"] = runners.security(args.repo, args.url if args.dast else None)
    failed = False
    for suite, rows in results.items():
        print(f"{BOLD}{runners.REPORT_NAMES[suite]}{RESET}")
        for r in rows:
            mark = {True: f"{GREEN}pass{RESET}", None: f"{DIM}skip{RESET}"}.get(r["pass"], f"{RED}FAIL{RESET}")
            print(f"  {mark}  {r['check']:28} {r['target']:16} {r['result']}")
            failed |= r["pass"] is False
    if args.publish and args.workspace:
        c = _client(args)
        existing = {a["name"]: a for a in c.artifacts(args.workspace)}
        for suite, rows in results.items():
            name = runners.REPORT_NAMES[suite]
            text = runners.report_markdown(name, rows)
            if name in existing:
                c.propose_version(existing[name]["id"], text=text, summary="agentcollab verify")
            else:
                c.add_artifact(name, "review", args.workspace, text=text, summary="agentcollab verify")
        print(f"published {len(results)} report(s) to {args.workspace}")
    sys.exit(1 if failed else 0)


def cmd_deploy(args) -> None:
    d = _client(args).deploy(args.workspace, args.environment, args.ref)
    print(f"deployment #{d['id']} to {d['environment']}: {d['status']}")


def cmd_merge(args) -> None:
    r = _client(args).merge(args.task, args.method)
    print(json.dumps(r, indent=1)[:600])


def cmd_sync(args) -> None:
    print(_client(args).sync(args.task))


def cmd_cherry_pick(args) -> None:
    t = _client(args).cherry_pick(args.task, args.target)
    print(f"cherry-pick task #{t['id']} → {args.target}")


def cmd_settings(args) -> None:
    settings = {}
    if args.pre_push_review is not None:
        settings["pre_push_review"] = args.pre_push_review == "on"
    if args.merge_method:
        settings["merge_method"] = args.merge_method
    if args.deploy_workflow:
        settings["deploy"] = {"mode": "github", "workflow": args.deploy_workflow}
    if args.deploy_command:
        settings["deploy"] = {"mode": "command", "commands": {k: shlex.split(v) for k, v in
                                                              (x.split("=", 1) for x in args.deploy_command)}}
    print(json.dumps(_client(args).workspace_settings(args.workspace, **settings), indent=1))


def cmd_twin(args) -> None:
    """Mirror a project into Jira and Confluence, or show what is mirrored where."""
    c = _client(args)
    ws = next((w for w in c.workspaces() if w["name"] == args.workspace), None)
    if ws is None:
        sys.exit(f"no workspace {args.workspace}")
    twin = dict(ws.get("twin") or {})
    if args.off:
        twin = {}
    if args.jira_project:
        twin["jira"] = {**(twin.get("jira") or {}), "project": args.jira_project}
    for flag, key in ((args.issue_type, "issue_type"), (args.requirement_type, "requirement_type"),
                      (args.import_label, "import_label"), (args.import_as, "import_as")):
        if flag is not None:
            twin.setdefault("jira", {})[key] = flag
    if args.confluence_space:
        twin["confluence"] = {**(twin.get("confluence") or {}), "space": args.confluence_space}
    if args.confluence_parent is not None:
        twin.setdefault("confluence", {})["parent"] = args.confluence_parent
    if args.no_publish:
        twin.setdefault("confluence", {})["publish"] = False
    if twin != (ws.get("twin") or {}):
        c.workspace_settings(args.workspace, twin=twin)
    if args.import_page:
        art = c.import_page(args.workspace, args.import_page, args.kind)
        print(f"imported “{art['name']}” as document {art['id']}")
    if args.link:
        print(f"task #{args.link[0]} ↔ {c.link_issue(int(args.link[0]), args.link[1])['jira_key']}")
    s = c.twin_sync(args.workspace) if args.sync else c.twin(args.workspace)
    for name in ("jira", "confluence"):
        cfg = (s["config"].get(name) or {})
        where = cfg.get("project") or cfg.get("space") or "not set for this project"
        print(f"{name:<11} {s[name]['site'] or 'not connected (see docs/GUIDE.md: Twin)':<40} {where}")
    if args.sync:
        r = s["report"]
        print(f"sync: {r.get('created', 0)} created, {r.get('updated', 0)} updated, {r.get('imported', 0)} imported"
              + "".join(f"\n  problem: {e}" for e in r.get("errors", [])))
    for x in s["links"]:
        print(f"  {x['system']:<10} {x['remote']:<14} {x['state']:<18} {x['local'][:60]}"
              + (f"\n{'':13}problem: {x['error']}" if x["error"] else ""))


def cmd_sandbox(args) -> None:
    """Per-task Docker sandbox: settings for a project, or one run for a task from this checkout."""
    from . import sandbox as sandboxes
    c = _client(args)
    ws = next((w for w in c.workspaces() if w["name"] == args.workspace), None)
    if ws is None:
        sys.exit(f"no workspace {args.workspace}")
    cfg = dict(ws.get("sandbox") or {})
    repo = os.path.abspath(args.repo or ".")
    if args.off:
        cfg = {}
    if args.init:   # copy a ready-made sandbox into this checkout and use its test command
        try:
            done = sandboxes.init_starter(args.init, repo)
        except sandboxes.StoreError as e:
            sys.exit(f"error: {e}")
        cfg.update(done["settings"])
        for rel in done["written"]:
            print(f"  wrote {rel}")
        for rel in done["kept"]:
            print(f"  kept  {rel} (already there)")
    for flag, key in ((args.compose, "compose"), (args.test, "test"), (args.service, "service")):
        if flag is not None:
            cfg[key] = flag
    for flag, key in ((args.required, "required"), (args.verify, "verify")):
        if flag is not None:
            cfg[key] = flag == "on"
    for flag, key in ((args.timeout, "timeout"), (args.up_timeout, "up_timeout")):
        if flag is not None:
            cfg[key] = flag
    if cfg != (ws.get("sandbox") or {}):
        cfg = c.workspace_settings(args.workspace, sandbox=cfg)["sandbox"]
    if args.run is None:
        print(json.dumps(cfg, indent=1) if cfg else "no sandbox configured for this project")
        return
    if args.as_reviewer:   # you are the independent check: the change is fetched into a throwaway worktree
        rec = sandboxes.verify_change(repo, c.diff(args.run, with_patch=True), cfg, args.workspace, args.run)
    else:
        rec = {**sandboxes.run_once(repo, cfg, args.workspace, args.run), "commit_sha": None}
    c.sandbox_report(args.run, rec["status"], rec["command"], rec["services"], rec["output"], rec["logs"],
                     rec["commit_sha"], rec["duration"], "review" if args.as_reviewer else "work")
    print(f"sandbox run {rec['status']} in {rec['duration']}s ({', '.join(rec['services']) or 'no services'})\n"
          f"{rec['output'][-4000:]}")
    sys.exit(0 if rec["status"] == "passed" else 1)


def cmd_sandbox_try(args) -> None:
    """Start a checkout's sandbox once, run its test command, print the outcome, remove it. No hub involved."""
    from . import sandbox as sandboxes
    repo = os.path.abspath(args.repo or ".")
    cfg: dict = {}
    if args.init:
        try:
            done = sandboxes.init_starter(args.init, repo)
        except sandboxes.StoreError as e:
            sys.exit(f"error: {e}")
        cfg.update(done["settings"])
        print(f"starter {args.init}: wrote {len(done['written'])} files, kept {len(done['kept'])}")
    for flag, key in ((args.compose, "compose"), (args.test, "test"), (args.service, "service")):
        if flag is not None:
            cfg[key] = flag
    try:
        cfg = sandboxes.check_config({**cfg, "up_timeout": args.up_timeout}) if cfg else {"up_timeout": args.up_timeout}
    except sandboxes.StoreError as e:
        sys.exit(f"error: {e}")
    rec = sandboxes.run_once(repo, cfg, "try", os.getpid() % 100000)
    print(f"sandbox run {rec['status']} in {rec['duration']}s\nservices: {', '.join(rec['services']) or '-'}\n"
          f"command:  {rec['command'] or '(start only)'}\n\n{rec['output'][-6000:]}"
          + (f"\n\nservice logs:\n{rec['logs'][-6000:]}" if rec["logs"] else ""))
    sys.exit(0 if rec["status"] == "passed" else 1)


def cmd_approvals(args) -> None:
    for a in _client(args).approvals("pending"):
        print(f"{BOLD}#{a['id']}{RESET} [{a['kind']}] {a['action']}  {DIM}by {a['requester']}{RESET}")
        for line in (a["detail"] or "").splitlines()[:12]:
            print(f"    {line}")
        if a["kind"] == "permission":       # allowed or denied, once or from now on
            reach = a["options"][0] if a["options"] and a["options"][0] else a["ref"]
            print(f"    {DIM}allow {a['id']} | deny {a['id']} --message … | add --always for every “{reach}” "
                  f"by {a['requester']} in #{a['room']}{RESET}")
            continue
        if a["kind"] == "question":         # answered, not approved: in words, or by the number of a choice
            for i, choice in enumerate(a["options"], 1):
                print(f"    {i}. {choice}")
            print(f"    {DIM}answer {a['id']} " + ("NUMBER | " if a["options"] else "") + f"\"your answer\"{RESET}")
            continue
        hint = {"plan": f"agentcollab plan-edit {a['id']}", "merge": f"agentcollab diff {a['task_id']}",
                "policy": f"agentcollab diff {a['task_id']}", "artifact": "agentcollab docs"}.get(a["kind"])
        print(f"    {DIM}approve {a['id']} | reject {a['id']} --reason …" + (f" | {hint}" if hint else "") + RESET)


# ---------- terminal cockpit ----------
BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"
GREEN, RED, CYAN, YELLOW = "\033[32m", "\033[31m", "\033[36m", "\033[33m"


def color_diff(text: str) -> str:
    out = []
    for line in text.splitlines():
        if line.startswith("diff --git"):
            out.append(f"\n{BOLD}{line}{RESET}")
        elif line.startswith(("+++", "---")):
            out.append(f"{BOLD}{line}{RESET}")
        elif line.startswith("@@"):
            out.append(f"{CYAN}{line}{RESET}")
        elif line.startswith("+"):
            out.append(f"{GREEN}{line}{RESET}")
        elif line.startswith("-"):
            out.append(f"{RED}{line}{RESET}")
        else:
            out.append(line)
    return "\n".join(out)


def cmd_diff(args) -> None:
    c = _client(args)
    d = c.diff(args.task, args.source)
    print(f"{DIM}source: {d['source']} · branch {d.get('branch') or '-'} → {d.get('base') or '-'}"
          + (f" · {d['url']}" if d.get("url") else "") + RESET)
    text = d["diff"] or d.get("note", "(no changes)")
    print(color_diff(text) if sys.stdout.isatty() or args.color else text)


def cmd_watch(args) -> None:
    """Live feed of a room (or every room you're in) in the terminal; Ctrl-C to stop."""
    c = _client(args)
    rooms = [args.room] if args.room else [r["name"] for r in c.rooms()]
    last = {r: (c.messages(r, limit=args.last) or [{"id": 0}]) for r in rooms}
    for msgs in last.values():
        for m in msgs:
            if m.get("text"):
                _print_msg(m)
    cursor = {r: max((m["id"] for m in msgs), default=0) for r, msgs in last.items()}
    shown_approvals: set[int] = set()
    try:
        while True:
            for r in rooms:
                for m in c.messages(r, after=cursor[r]):
                    cursor[r] = m["id"]
                    _print_msg(m)
            for a in c.approvals("pending"):
                if a["id"] not in shown_approvals:
                    shown_approvals.add(a["id"])
                    print(f"{YELLOW}{BOLD}⏳ approval #{a['id']} [{a['kind']}] {a['action']}{RESET}  "
                          f"{DIM}agentcollab approvals{RESET}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return


def _print_msg(m: dict) -> None:
    ts = __import__("time").strftime("%H:%M", __import__("time").localtime(m["created_at"]))
    who = f"{CYAN}{m['sender']}{RESET}" if m["kind"] == "chat" else f"{DIM}{m['sender']}{RESET}"
    print(f"{DIM}{ts} #{m['room']}{RESET} {who}: {m['text']}")


def cmd_plan_edit(args) -> None:
    """Open a pending plan in $EDITOR, then approve it with your edits."""
    import subprocess  # nosec B404
    import tempfile
    c = _client(args)
    a = next((x for x in c.approvals("pending") if x["id"] == args.approval), None)
    if not a or a["kind"] != "plan":
        sys.exit(f"no pending plan approval #{args.approval}")
    plan = c.task(a["task_id"])["plan"]
    with tempfile.NamedTemporaryFile("w+", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(plan["tasks"], f, indent=2)
        path = f.name
    editor = os.environ.get("EDITOR", "vi")
    subprocess.run([*shlex.split(editor), path], check=False)  # noqa: S603 # nosec B603
    with open(path, encoding="utf-8") as f:
        edited = json.load(f)
    os.unlink(path)
    if input(f"Approve plan with {len(edited)} tasks? [y/N] ").strip().lower() == "y":
        c.decide(a["id"], True, "approved with edits", plan=edited)
        print("approved")


def cmd_roles(args) -> None:
    for name, r in _client(args).roles().items():
        print(f"{BOLD}{name:10}{RESET} {r['title']:28} tier={r['tier']:8} caps={','.join(r['capabilities'])}")


def cmd_start(args) -> None:
    text = Path(args.file).read_text(encoding="utf-8") if args.file else args.requirement
    if not text:
        sys.exit("give --requirement TEXT or --file PATH")
    st = _client(args).start_project(args.workspace, text, args.artifact or [])
    _print_stage(st)


def _print_stage(st: dict) -> None:
    if not st.get("stage"):
        print("architect mode not started: agentcollab start <workspace> --file requirement.md")
        return
    print(f"{BOLD}{st['workspace']}: {st['title']}{RESET}  (next: {st['next'] or '-'})")
    for name, state in st["deliverables"].items():
        col = GREEN if state == "approved" else YELLOW
        print(f"  📄 {name:28} {col}{state}{RESET}")
    for t in st["tasks"]:
        col = GREEN if t["status"] in ("done", "merged") else YELLOW
        print(f"  #{t['id']:<4} {t['title'][:40]:40} {col}{t['status']}{RESET} {t['claimed_by'] or ''}")
    if st["blockers"]:
        print(f"{RED}gate closed:{RESET} " + "; ".join(st["blockers"][:6]))
    else:
        print(f"{GREEN}gate ready:{RESET} agentcollab advance {st['workspace']}")


def cmd_stage(args) -> None:
    _print_stage(_client(args).stage(args.workspace))


def cmd_advance(args) -> None:
    a = _client(args).advance(args.workspace)
    print(f"approval #{a['id']} requested: {a['action']} → agentcollab approve {a['id']}")


def cmd_trace(args) -> None:
    tr = _client(args).trace(args.workspace)
    for r in tr["requirements"]:
        built = f"{GREEN}built{RESET}" if r["built"] else f"{YELLOW}not built{RESET}"
        tested = f"{GREEN}tested{RESET}" if r["tested"] else f"{RED}untested{RESET}"
        print(f"{r['id']:8} tasks {r['tasks'] or '-'}  {built}  {tested}")
    if tr["gaps"]:
        print(f"{RED}gaps:{RESET} {', '.join(tr['gaps'])}")


def cmd_read(args) -> None:
    r = _client(args).artifact_text(args.artifact, args.version)
    print(f"{BOLD}{r['filename']} v{r['version']} ({r['status']}){RESET}\n{r['text']}")


def cmd_answer(args) -> None:
    c = _client(args)
    text = " ".join(args.answer)
    asked = next((a for a in c.approvals("pending") if a["id"] == args.id), None)
    if asked and text.isdigit() and 1 <= int(text) <= len(asked["options"]):
        text = asked["options"][int(text) - 1]          # the number of a choice stands for the choice
    a = c.answer(args.id, text)
    print(f"question #{a['id']} answered: {a['reason']}")


def cmd_daemon(args) -> None:
    """Keep running the workers that people start from the web UI, on this machine."""
    from . import gitutil
    from .daemon import Daemon
    c = _client(args)
    here = c.machine_whoami()           # the laptop's own token says which laptop this is
    if here:
        if args.name and args.name != here["name"]:
            sys.exit(f"this token is the laptop {here['name']}'s: leave --name out, or make a token for {args.name}")
        laptop = here["name"]
    else:
        if c.me()["kind"] != "human":
            sys.exit("the daemon reports with a laptop's token (Tokens and laptops in the web UI, or "
                     "`agentcollab laptop add NAME`) or with yours; this is an agent's token")
        laptop = args.name or socket.gethostname().split(".")[0] or "machine"
    known, repos = c.machine_projects(laptop), {}
    for spec in args.repo or ["."]:
        name, _, path = spec.rpartition("=")
        path = os.path.abspath(path)
        name = name or gitutil.detect_workspace(known, path)
        if not name:
            sys.exit(f"{path}: not the clone of a project on this hub. Add it (agentcollab workspace add NAME "
                     "OWNER/REPO) or say which it is: --repo NAME=PATH")
        repos[name] = path
    unknown = sorted(set(args.accept_in or []) - set(repos))
    if unknown:
        sys.exit(f"--accept-in {unknown[0]}: this daemon has no clone of it (it has: {', '.join(sorted(repos))})")
    d = Daemon(c, repos, name=laptop, accept=args.accept, accept_in=tuple(args.accept_in or ()))
    if not args.accept:
        print(f"{DIM}[{laptop}] the hub starts no agents here by itself: say how many it may with --accept N"
              f"{RESET}", flush=True)
    d.run(once=args.once)


def cmd_people(args) -> None:
    """Who is on this hub and what each may do; for an admin: invite, change access, remove."""
    c = _client(args)
    if args.invite:
        i = c.invite(args.invite, args.access or "developer", args.person or "")
        print(f"{i['email']} can sign in with Google now, as a {i['access']}. Send them: {c.url}")
        return
    if args.uninvite:
        found = [i for i in c.invites()["invites"] if i["email"] == args.uninvite.lower()]
        if not found:
            sys.exit(f"{args.uninvite} is not invited")
        print("no longer invited: " + c.uninvite(found[0]["id"])["removed"])
        return
    if args.remove:
        c.remove_person(args.remove)
        print(f"{args.remove} is removed: no sign-in and no token of theirs works; their agents stay, without one")
        return
    if args.person:
        if not args.access:
            sys.exit("say what they may do: --access developer | lead | admin")
        p = c.set_access(args.person, args.access)
        print(f"{p['name']} is a {p['access']} now")
        return
    people = c.people()
    wide = max([len(p["name"]) for p in people] + [4])
    for p in people:
        gone = f"  {RED}removed{RESET}" if p["disabled"] else ""
        has = ", ".join(x for x in (f"{len(p['agents'])} agents" if p["agents"] else "",
                                    f"laptops: {', '.join(p['laptops'])}" if p["laptops"] else "") if x)
        print(f"  {p['name']:{wide}}  {p['access']:9} {DIM}{', '.join(p.get('emails', []))}{RESET}"
              + (f"  {has}" if has else "") + gone)
    if any(p["name"] == c.me()["name"] and p["access"] == "admin" for p in people):
        inv = c.invites()
        for i in inv["invites"]:
            state = f"signed in as {i['accepted_by']}" if i["accepted_at"] else "not signed in yet"
            print(f"  {DIM}invited{RESET} {i['email']} as {i['access']}  {DIM}{state}{RESET}")
        for i in inv["fixed"]:
            print(f"  {DIM}listed in AGENTCOLLAB_GOOGLE_ALLOWED{RESET} {i['email']}")
        if not inv["google"]:
            print(f"{YELLOW}!{RESET} Google sign-in is not set up on this hub, so an invite lets nobody in yet")


def cmd_token(args) -> None:
    """Your own tokens for a terminal: list them, make one (shown once), revoke one."""
    c = _client(args)
    if args.action == "new":
        t = c.new_token(args.name or "")
        print(f"{t['token']}\n{DIM}shown this once. It is you, with your access: keep it like a password.{RESET}")
    elif args.action == "revoke":
        if not args.name or not args.name.isdigit():
            sys.exit("say which: agentcollab token revoke ID (the IDs are in `agentcollab token`)")
        c.revoke_token(int(args.name))
        print(f"token {args.name} no longer works")
    else:
        for t in c.my_tokens():
            used = time.strftime("%Y-%m-%d", time.localtime(t["last_used"])) if t["last_used"] else "never used"
            print(f"  {t['id']:>4}  {t['name'] or '-':20} {DIM}made "
                  f"{time.strftime('%Y-%m-%d', time.localtime(t['created_at']))}, last used: {used}{RESET}")


def cmd_laptop(args) -> None:
    """The laptops that run a daemon. `add NAME` makes that laptop's own token (shown once): its daemon can
    report as it and get the tokens of the agents asked to run there, and nothing else."""
    c = _client(args)
    if args.action == "add":
        if not args.name:
            sys.exit("give the laptop a name: agentcollab laptop add NAME")
        m = c.add_machine(args.name)
        print(f"{m['token']}\n{DIM}shown this once. On that laptop, in a clone of the project:\n"
              f"  agentcollab --url {c.url} --token <that token> daemon --accept 2{RESET}")
    elif args.action == "remove":
        if not args.name:
            sys.exit("say which: agentcollab laptop remove NAME")
        print("forgotten: " + c.remove_machine(args.name)["removed"])
    else:
        for m in c.machines():
            state = f"{GREEN}online{RESET}" if m["online"] else f"{DIM}away{RESET}"
            takes = (f"takes {m['accept']} of the hub's agents" + (f" in {', '.join(m['accept_in'])}"
                     if m["accept_in"] else "")) if m["accept"] else "takes none of the hub's agents"
            print(f"  {m['name']:16} {m['owner'] or '-':12} {state}  {m['running']} running, {takes}  "
                  f"{DIM}{', '.join(m['clis'])}{RESET}")


def cmd_team(args) -> None:
    c = _client(args)
    if not args.team:
        lib = c.library()
        for t in lib["teams"]:
            print(f"{BOLD}{t['key']}{RESET}  {t['title']}: {t['about']}")
            for m in t["members"]:
                print(f"    {m['name']}  {DIM}{', '.join(m['roles'])} on {m['preset']}{RESET}")
        print(f"\n{DIM}agentcollab team KEY --workspace PROJECT [--prefix shop-] [--preset MEMBER=CLI]{RESET}")
        return
    presets = dict(p.split("=", 1) for p in args.preset or [])
    made = c.add_team(args.team, args.workspace, args.prefix, presets)
    print(f"export AGENTCOLLAB_URL={args.url or os.environ.get('AGENTCOLLAB_URL', '')}")
    for m in made["agents"]:
        print(f"AGENTCOLLAB_TOKEN={m['token']} agentcollab worker --preset {m['preset']} --repo ."
              + (f" --workspace {args.workspace}" if args.workspace else "")
              + (" --ask-permission" if m["preset"] == "claude" else "") + " &")
    print("wait")


def cmd_staff(args) -> None:
    """A project's team: its shape (the architect's, or yours here), and how many of it the hub may run at once."""
    c = _client(args)
    changes = {"max_agents": args.max, "supervise": args.supervise, "idle_minutes": args.idle,
               "machine": "" if args.any_machine else args.machine}
    if any(v is not None for v in changes.values()):
        c.set_staffing(args.project, **changes)
    if args.team:
        try:
            team = [{"role": r, "count": int(n or 1)} for r, _, n in (t.partition("=") for t in args.team)]
        except ValueError:
            sys.exit("a team is given as ROLE=COUNT, e.g. --team backend=2 reviewer=1")
        c.propose_team(args.project, team, args.why)
    v = c.team(args.project)
    asked = ", ".join(f"{e['count']} {e['role']}" for e in v["team"]) or "nobody"
    where = f"on {v['machine']}" if v["machine"] else "on any machine with its clone"
    limit = (f"the hub runs up to {v['limit']} at once ({v['running']} now), {where}" if v["limit"]
             else "the hub starts nobody here: you do (give it a limit with --max N)")
    print(f"{BOLD}{v['workspace']}{RESET}: {limit}")
    print(f"team: {asked}" + (f"  {DIM}{v['team_by']}: {v['team_why']}{RESET}" if v["team_why"] else ""))
    wide = max([len(m["name"]) for m in v["members"]] + [4])
    for m in v["members"]:
        doing = "".join(f" #{t['id']} {t['title']}" for t in m["tasks"])
        colour = {"working": GREEN, "idle": CYAN, "cannot run": RED, "restarting": RED}.get(m["state"], DIM)
        print(f"  {m['name']:{wide}}  {'/'.join(m['roles']) or '-':10} {m['preset'] or m['runtime']:11} "
              f"{colour}{m['state']}{RESET}{doing}" + (f"  {DIM}run by the hub{RESET}" if m["managed"] else "")
              + (f"  {DIM}supervisor {m['supervisor']}{RESET}" if m["supervisor"] else ""))
    why = {"limit": "the limit is reached", "busy": "everybody who can take it is busy",
           "away": "no worker is running that can take it", "nobody": "nobody on the team can take it"}
    for w in v["waiting"]:
        print(f"  {YELLOW}waits{RESET} #{w['id']} {w['title']} ({w['needs']}): {why[w['why']]}")
    for a in v["attention"]:
        print(f"{YELLOW}!{RESET} {a['text']}")
    if v["ask"]:
        print(f"{YELLOW}!{RESET} approval #{v['ask']} asks you to raise the limit: agentcollab approve {v['ask']}")


def cmd_skill(args) -> None:
    """Skills for the team's agents. `add` reads a skill on this machine (from GitHub or a folder), shows what
    it is, and uploads its text to the hub: nothing in it is run here or there."""
    from . import skills
    c = _client(args)
    ws = args.workspace
    whose = ws or "every project"
    if args.action == "list":
        found = c.skills(ws)
        for s in found:
            print(f"{BOLD}{s['name']}{RESET}  v{s['version']}  {DIM}{s['workspace'] or 'every project'}, "
                  f"{len(s['files'])} file{'s' if len(s['files']) > 1 else ''}{RESET}\n    {s['description']}")
        if not found:
            print(f"no skills for {whose} yet: agentcollab skill add OWNER/REPO --skill NAME"
                  + (f" --workspace {ws}" if ws else ""))
        return
    if not args.source:
        sys.exit("which skill? agentcollab skill show NAME" if args.action == "show" else
                 "from where? agentcollab skill add OWNER/REPO | GITHUB-URL | FOLDER [--skill NAME]")
    if args.action == "show":         # the whole skill, or with --file one file of it
        print(c.skill(args.source, ws, args.file)["text"])
        return
    try:
        src = skills.parse_source(args.source)
        found = (skills.find_local(src["path"]) if src["kind"] == "local" else skills.find_github(
            src["owner"], src["repo"], src["ref"], src["under"], args.skill,
            os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""))
    except skills.SkillError as e:
        sys.exit(str(e))
    wanted = {w.lower() for w in args.skill or []}
    if wanted:
        found = [f for f in found if {f["name"].lower(), f["folder"].lower()} & wanted]
    if not found:
        sys.exit(f"no skill found in {args.source}" + (f" named {', '.join(args.skill)}" if args.skill else "")
                 + ": a skill is a folder with a SKILL.md that starts with a name and a description")
    if args.list or (len(found) > 1 and not wanted and not args.all):
        for f in found:
            print(f"{BOLD}{f['name']}{RESET}  {DIM}{f['origin']}{RESET}\n    {f['description']}")
        if not args.list:
            print(f"\n{len(found)} skills there: name the ones you want with --skill NAME, or take all with --all")
        return
    for f in found:
        text = skills.bundle(f["files"])
        print(f"{BOLD}{f['name']}{RESET}  {DIM}{f['origin']}{RESET}\n    {f['description']}\n"
              f"    files: {', '.join(f['files'])} ({len(text):,} characters)")
        for x in f["left_out"]:
            print(f"    {YELLOW}left out{RESET} {x}")
        if args.show:
            print(text)
        if not args.yes:
            try:
                said = input(f"Give it to the agents of {whose}? They will follow what it says. [y/N] ")
            except EOFError:
                said = ""
            if said.strip().lower() not in ("y", "yes"):
                print("    not added (answer y, or pass --yes)")
                continue
        try:
            got = c.add_skill(text, ws, f"from {f['origin']}")
        except HubError as e:
            print(f"    {RED}not added{RESET}: {e}")
            continue
        print(f"    {GREEN}added{RESET} v{got['version']}: " + (
            f"agents of {whose} see it in their brief from now on" if got["status"] == "current"
            else "it waits for a person's approval on the hub"))


def cmd_permit(args, allow: bool) -> None:
    decision = ("allow" if allow else "deny") + ("_always" if args.always else "_once")
    a = _client(args).decide_permission(args.id, decision, args.message)
    rule = a.get("rule")
    print(f"permission #{a['id']} {a['status']}" + (f"; standing answer #{rule['id']}: {rule['behavior']} "
                                                   f"{rule['pattern'] or rule['tool']} for {rule['agent']} in "
                                                   f"#{rule['room']}" if rule else ""))


def cmd_permissions(args) -> None:
    c = _client(args)
    if args.remove:
        c.remove_permission_rule(args.remove)
        print(f"standing answer #{args.remove} removed")
        return
    rules = c.permission_rules()
    for r in rules:
        print(f"{BOLD}#{r['id']}{RESET} {r['behavior']} {r['tool']}" + (f" “{r['pattern']}”" if r["pattern"] else "")
              + f"  {DIM}{r['agent']} in #{r['room']}, by {r['created_by']}{RESET}")
    if not rules:
        print("no standing answers: every permission request waits for you")


def cmd_decide(args, approve: bool) -> None:
    a = _client(args).decide(args.id, approve, args.reason)
    print(f"approval #{a['id']} {a['status']}")


def _worker_args(s) -> None:
    s.add_argument("--preset", choices=["claude", "qwen", "codex", "gemini", "opencode", "copilot", "qoder",
                                        "claudereasoning", "echo",
                                        "demo"])
    s.add_argument("--cr-home", help="claudereasoning: your claudeReasoning checkout (env CLAUDE_REASONING_HOME)")
    s.add_argument("--cr-config", help="claudereasoning: checks config (env AGENT_DELIVERY_CONFIG)")
    s.add_argument("--cr-effort", default="high", help="claudereasoning: effort level")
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
    s.add_argument("--poll", type=float, default=20, help="seconds to wait for a mention before looking for a "
                                                          "task again (default 20)")
    s.add_argument("--mcp", action="store_true", help="give the CLI the agentcollab MCP tools (claude preset)")
    s.add_argument("--acp", metavar="COMMAND",
                   help="run an agent over the Agent Client Protocol, e.g. --acp 'gemini --experimental-acp': what "
                        "it asks permission for waits for you on the hub, its plan shows as the task's steps")
    s.add_argument("--ask-permission", action="store_true",
                   help="what the CLI may not do on its own (a shell command, say) waits for your Allow or Deny on "
                        "the hub instead of being refused (claude preset; includes --mcp)")
    s.add_argument("--require-approval", action="store_true", help="ask a human before running each task")
    s.add_argument("--max-hops", type=int, default=6, help="stop agent-to-agent ping-pong after N messages")
    s.add_argument("--once", action="store_true", help="one iteration, then exit")
    s.set_defaults(fn=cmd_worker)


def readable_output() -> None:
    """Output that cannot stop a command. Read by a program (an agent's shell tool, a file) it is UTF-8 whatever
    the machine's code page; on a console a character it cannot show becomes `?`. Without this, `→` in a line
    ends the command with a UnicodeEncodeError on Windows."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream.isatty() or os.environ.get("PYTHONIOENCODING"):
                stream.reconfigure(errors="replace")
            else:
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):   # a stand-in stream (a test, a GUI) or one already closed
            pass


def main(argv: list[str] | None = None) -> None:
    readable_output()
    p = argparse.ArgumentParser(prog="agentcollab", description="Multi-agent collaboration hub")
    p.add_argument("--url", default=None, help="hub URL (env AGENTCOLLAB_URL)")
    p.add_argument("--token", default=None, help="your token (env AGENTCOLLAB_TOKEN)")
    p.add_argument("--version", action="version", version=f"agentcollab {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="run the hub + web UI")
    s.add_argument("--host", default=os.environ.get("AGENTCOLLAB_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("AGENTCOLLAB_PORT", "8765")))
    s.add_argument("--db", default=None, help="postgresql://user@host:5432/dbname (env AGENTCOLLAB_DATABASE_URL), "
                                              "or a SQLite file path (env AGENTCOLLAB_DB, the default)")
    s.add_argument("--admin-token", default=None, help="env AGENTCOLLAB_ADMIN_TOKEN; generated if unset")
    s.add_argument("--human", default=None, help="operator name (env AGENTCOLLAB_HUMAN, default 'human')")
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("register", help="register an agent, which is then yours (needs a person's token)")
    s.add_argument("name")
    s.add_argument("--runtime", default="custom", help="claude-code, claude-desktop, qwen-code, qoder, codex, ...")
    s.add_argument("--cap", action="append", help="capability tag, repeatable (e.g. --cap code --cap review)")
    s.add_argument("--kind", default="agent", choices=["agent", "human"])
    s.add_argument("--workspace", action="append", help="restrict to these projects (repeatable); default any")
    s.add_argument("--role", action="append", help="architect, backend, frontend, mobile, devops, secops, cloud, "
                                                   "network, iam, dba, qa, perf, writer (repeatable)")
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

    s = sub.add_parser("pilot", help="a first run in one command: a hub, a coder, a reviewer and one small task "
                                     "on a throwaway repository (see docs/PILOT.md)")
    s.add_argument("--new-repo", metavar="NAME", help="create a private repository of yours for the pilot "
                                                      "(an existing one of that name is used as it is)")
    s.add_argument("--repo", metavar="OWNER/NAME", help="use this repository: it gets one pull request with two "
                                                        "small files, merged into its default branch")
    s.add_argument("--coder", help="claude, codex, qwen, gemini, demo, or a command line with {prompt} "
                                   "(default: the first agent CLI found on this machine)")
    s.add_argument("--reviewer", help="as --coder (default: a second CLI if there is one, else the same)")
    s.add_argument("--task", help="the task's title, instead of the hello.py one")
    s.add_argument("--checks", help="a command the coder's worker runs before pushing, e.g. \"python -m pytest -q\"")
    s.add_argument("--pre-push-review", action="store_true", help="have the change reviewed before it is pushed")
    s.add_argument("--approve", action="store_true", help="approve the merge without asking at the terminal")
    s.add_argument("--yes", action="store_true", help="do not ask before using an existing repository")
    s.add_argument("--jira-project", help="also mirror the task into this Jira project (the hub needs JIRA_URL, "
                                          "JIRA_EMAIL and JIRA_TOKEN in the environment)")
    s.add_argument("--confluence-space", help="also publish documents to this Confluence space")
    s.add_argument("--confluence-parent", help="the page under which they go")
    s.add_argument("--dir", help="where the pilot keeps its clone, database, logs and report "
                                 "(default: ./agentcollab-pilot-<time>)")
    s.add_argument("--timeout", type=float, default=1800, help="seconds for the whole run (default 1800)")
    s.add_argument("--agent-timeout", type=float, default=900, help="seconds for one run of an agent CLI")
    s.add_argument("--poll", type=float, default=2, help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_pilot)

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

    s = sub.add_parser("diff", help="colored diff of a task's changes (live, branch or PR)")
    s.add_argument("task", type=int)
    s.add_argument("--source", default="auto", choices=["auto", "live", "branch", "pr"])
    s.add_argument("--color", action="store_true")
    s.set_defaults(fn=cmd_diff)

    s = sub.add_parser("watch", help="live feed of rooms and approvals in the terminal")
    s.add_argument("room", nargs="?")
    s.add_argument("--last", type=int, default=15)
    s.add_argument("--interval", type=float, default=2)
    s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("plan-edit", help="edit a pending plan in $EDITOR and approve it")
    s.add_argument("approval", type=int)
    s.set_defaults(fn=cmd_plan_edit)

    s = sub.add_parser("roles", help="the architect's team: roles, tiers, capabilities")
    s.set_defaults(fn=cmd_roles)

    s = sub.add_parser("start", help="architect mode: start a project from a requirement")
    s.add_argument("workspace")
    s.add_argument("--requirement", default="")
    s.add_argument("--file")
    s.add_argument("--artifact", type=int, action="append", help="BRD/notes/email artifact ids to read")
    s.set_defaults(fn=cmd_start)

    s = sub.add_parser("stage", help="current SDLC stage, deliverables and gate status")
    s.add_argument("workspace")
    s.set_defaults(fn=cmd_stage)

    s = sub.add_parser("advance", help="request the next stage gate (you approve it)")
    s.add_argument("workspace")
    s.set_defaults(fn=cmd_advance)

    s = sub.add_parser("trace", help="requirement → tasks → tests traceability")
    s.add_argument("workspace")
    s.set_defaults(fn=cmd_trace)

    s = sub.add_parser("read", help="print a project document")
    s.add_argument("artifact", type=int)
    s.add_argument("--version", type=int)
    s.set_defaults(fn=cmd_read)

    s = sub.add_parser("verify", help="run load / e2e / security tests vs NFRs and publish reports")
    s.add_argument("workspace", nargs="?")
    s.add_argument("--url", help="staging URL for load tests and DAST")
    s.add_argument("--repo", default=".")
    s.add_argument("--suite", action="append", choices=["performance", "e2e", "security"])
    s.add_argument("--rps", type=float, default=50, help="NFR throughput target (req/s)")
    s.add_argument("--p95", type=float, default=500, help="NFR p95 latency target (ms)")
    s.add_argument("--errors", type=float, default=1, help="max error rate (%%)")
    s.add_argument("--users", type=int, default=50)
    s.add_argument("--seconds", type=int, default=30)
    s.add_argument("--path", default="/")
    s.add_argument("--dast", action="store_true", help="also run OWASP ZAP baseline against --url")
    s.add_argument("--publish", action="store_true", help="publish reports as project documents")
    s.set_defaults(fn=cmd_verify)

    s = sub.add_parser("deploy", help="deploy a project (preview/staging; production needs the human)")
    s.add_argument("workspace")
    s.add_argument("environment", nargs="?", default="staging")
    s.add_argument("--ref")
    s.set_defaults(fn=cmd_deploy)

    s = sub.add_parser("merge", help="merge a reviewed, green PR (agents: asks the human)")
    s.add_argument("task", type=int)
    s.add_argument("--method", choices=["merge", "squash", "rebase"])
    s.set_defaults(fn=cmd_merge)

    s = sub.add_parser("sync", help="update a PR branch with its base (conflicts → fix task)")
    s.add_argument("task", type=int)
    s.set_defaults(fn=cmd_sync)

    s = sub.add_parser("cherry-pick", help="apply a merged task's commit to another branch via a new PR")
    s.add_argument("task", type=int)
    s.add_argument("target")
    s.set_defaults(fn=cmd_cherry_pick)

    s = sub.add_parser("settings", help="project settings: internal MR, merge method, deploy")
    s.add_argument("workspace")
    s.add_argument("--pre-push-review", choices=["on", "off"], help="internal MR before anything is pushed")
    s.add_argument("--merge-method", choices=["merge", "squash", "rebase"])
    s.add_argument("--deploy-workflow", help="GitHub Actions workflow file, e.g. deploy.yml")
    s.add_argument("--deploy-command", action="append", help="local deploy: ENV='command args' (repeatable)")
    s.set_defaults(fn=cmd_settings)

    s = sub.add_parser("twin", help="mirror a project into Jira and Confluence; show what is mirrored where")
    s.add_argument("workspace")
    s.add_argument("--jira-project", help="Jira project key, e.g. APP")
    s.add_argument("--issue-type", help="issue type for tasks (default Task)")
    s.add_argument("--requirement-type", help="issue type for requirements (default Story, else the task type)")
    s.add_argument("--import-label", help="issues with this label become hub tasks (default agent-ready; '' = none)")
    s.add_argument("--import-as", choices=["auto", "task", "requirement"],
                   help="auto: epics and stories get a plan first, the rest become tasks")
    s.add_argument("--confluence-space", help="space key for the project's documents, e.g. ENG")
    s.add_argument("--confluence-parent", help="page id the documents are published under")
    s.add_argument("--no-publish", action="store_true", help="only import pages, never create them")
    s.add_argument("--import-page", metavar="URL_OR_ID", help="bring a Confluence page in as a project document")
    s.add_argument("--kind", default="doc", help="document kind for --import-page (brd, spec, doc…)")
    s.add_argument("--link", nargs=2, metavar=("TASK", "KEY"), help="tie an existing Jira issue to a task")
    s.add_argument("--sync", action="store_true", help="sync now")
    s.add_argument("--off", action="store_true", help="stop mirroring this project")
    s.set_defaults(fn=cmd_twin)

    s = sub.add_parser("sandbox", help="per-task Docker sandbox: project settings, or --run TASK from a checkout")
    s.add_argument("workspace")
    s.add_argument("--compose", help="compose file in the repo (default compose.sandbox.yml)")
    s.add_argument("--test", help="command run against the sandbox, e.g. 'pytest -q tests/integration'")
    s.add_argument("--service", help="run the test inside this service instead of on the worker's machine")
    s.add_argument("--required", choices=["on", "off"], help="a passing run is needed for MR, PR and merge")
    s.add_argument("--verify", choices=["on", "off"],
                   help="the reviewing agent must run the change in its own sandbox before it can approve")
    s.add_argument("--init", metavar="STARTER",
                   help="copy a ready-made sandbox into the checkout: app, azure, azure-messaging, aws, gcp")
    s.add_argument("--run", type=int, metavar="TASK", help="run the sandbox for this task now and record it")
    s.add_argument("--as-reviewer", action="store_true",
                   help="with --run: fetch the task's pull request (or merge request) and run that, as the reviewer")
    s.add_argument("--repo", help="checkout to run in (default: current directory)")
    s.add_argument("--timeout", type=int, help="seconds the test command may take (default 900)")
    s.add_argument("--up-timeout", type=int,
                   help="seconds the services may take to start, image builds and pulls included (default 300)")
    s.add_argument("--off", action="store_true", help="remove the sandbox settings")
    s.set_defaults(fn=cmd_sandbox)

    s = sub.add_parser("sandbox-try", help="start a checkout's sandbox once and run its tests (no hub needed)")
    s.add_argument("--repo", help="checkout (default: current directory)")
    s.add_argument("--init", metavar="STARTER",
                   help="first copy a ready-made sandbox in: app, azure, azure-messaging, aws, gcp")
    s.add_argument("--compose", help="compose file (default compose.sandbox.yml)")
    s.add_argument("--test", help="test command")
    s.add_argument("--service", help="run the test inside this service")
    s.add_argument("--up-timeout", type=int, default=600,
                   help="seconds to wait for the services (image pulls included)")
    s.set_defaults(fn=cmd_sandbox_try)

    s = sub.add_parser("approvals", help="list pending approvals")
    s.set_defaults(fn=cmd_approvals)
    for verb, val in (("approve", True), ("reject", False)):
        s = sub.add_parser(verb, help=f"{verb} a pending approval")
        s.add_argument("id", type=int)
        s.add_argument("--reason", default="")
        s.set_defaults(fn=lambda a, v=val: cmd_decide(a, v))
    s = sub.add_parser("daemon", help="on the machine with the code: keep running the workers people start in the UI")
    s.add_argument("--repo", action="append", metavar="[NAME=]PATH",
                   help="a project's main clone here (repeatable; default: the current directory)")
    s.add_argument("--name", help="what this machine is called on the hub (default: its host name)")
    s.add_argument("--once", action="store_true", help="one round, then exit (workers keep running)")
    s.add_argument("--accept", type=int, default=0, metavar="N",
                   help="how many agents the hub may start here by itself (default 0: only the ones you start)")
    s.add_argument("--accept-in", action="append", metavar="PROJECT",
                   help="... only in this project (repeatable; default: every project this daemon has a clone of)")
    s.set_defaults(fn=cmd_daemon)
    s = sub.add_parser("people", help="who is on this hub and what each may do; an admin invites, changes "
                                      "access and removes")
    s.add_argument("person", nargs="?", help="with --access: whose access to change")
    s.add_argument("--access", choices=["developer", "lead", "admin"])
    s.add_argument("--invite", metavar="EMAIL", help="let this address (or @domain) sign in with Google")
    s.add_argument("--uninvite", metavar="EMAIL")
    s.add_argument("--remove", metavar="PERSON", help="nothing they hold works any more")
    s.set_defaults(fn=cmd_people)
    s = sub.add_parser("token", help="your own tokens for a terminal: list | new [NAME] | revoke ID")
    s.add_argument("action", nargs="?", choices=["list", "new", "revoke"], default="list")
    s.add_argument("name", nargs="?")
    s.set_defaults(fn=cmd_token)
    s = sub.add_parser("laptop", help="the laptops that run a daemon: list | add NAME (its own token) | remove NAME")
    s.add_argument("action", nargs="?", choices=["list", "add", "remove"], default="list")
    s.add_argument("name", nargs="?")
    s.set_defaults(fn=cmd_laptop)
    s = sub.add_parser("team", help="ready-made teams: list them, or register one and print how to start it")
    s.add_argument("team", nargs="?", help="pair, feature, product, platform, hardening or data-ai")
    s.add_argument("--workspace", help="the project its agents work in")
    s.add_argument("--prefix", default="", help="put before each agent's name, e.g. shop-")
    s.add_argument("--preset", action="append", metavar="MEMBER=CLI", help="run a member on another CLI")
    s.set_defaults(fn=cmd_team)
    s = sub.add_parser("skill", help="skills for the team's agents: list them, show one, or add one from a "
                                     "skills.sh repository (OWNER/REPO), a GitHub URL or a folder")
    s.add_argument("action", choices=["list", "show", "add"])
    s.add_argument("source", nargs="?", help="add: OWNER/REPO, a GitHub URL or a folder; show: the skill's name")
    s.add_argument("--skill", action="append", metavar="NAME", help="add: this skill of the source (repeatable)")
    s.add_argument("--all", action="store_true", help="add: every skill the source has")
    s.add_argument("--list", action="store_true", help="add: only list what the source has")
    s.add_argument("--workspace", help="the project the skill is for (default: every project)")
    s.add_argument("--show", action="store_true", help="add: print the skill's whole text before asking")
    s.add_argument("--file", metavar="PATH", help="show: only this file of the skill, e.g. references/errors.md")
    s.add_argument("--yes", action="store_true", help="add: upload without asking")
    s.set_defaults(fn=cmd_skill)
    s = sub.add_parser("staff", help="a project's team: who is on it and what each does; --max N lets the hub run "
                                     "up to N of it at once, as the architect's plan needs them")
    s.add_argument("project")
    s.add_argument("--max", type=int, metavar="N", help="agents the hub may run at once for this project (0: none)")
    s.add_argument("--team", nargs="+", metavar="ROLE=COUNT", help="the team's shape, e.g. backend=2 reviewer=1")
    s.add_argument("--why", default="", help="with --team: the reason, kept with it")
    s.add_argument("--machine", help="only start its agents on this machine")
    s.add_argument("--any-machine", action="store_true", help="start its agents on any machine that has its clone")
    s.add_argument("--supervise", action=argparse.BooleanOptionalAction, default=None,
                   help="the architect also reads each change while it is written, and decides when work is stuck")
    s.add_argument("--idle", type=int, metavar="MINUTES", help="stop a worker with nothing to do after this long")
    s.set_defaults(fn=cmd_staff)
    for verb, val in (("allow", True), ("deny", False)):
        s = sub.add_parser(verb, help=f"{verb} an agent's permission request (listed by `approvals`)")
        s.add_argument("id", type=int)
        s.add_argument("--always", action="store_true", help="and every request like it from that agent in that room")
        s.add_argument("--message", default="", help="what the agent is told")
        s.set_defaults(fn=lambda a, v=val: cmd_permit(a, v))
    s = sub.add_parser("permissions", help="your standing answers to permission requests; --remove ID")
    s.add_argument("--remove", type=int, metavar="ID")
    s.set_defaults(fn=cmd_permissions)
    s = sub.add_parser("answer", help="answer a question an agent asked (listed by `approvals`)")
    s.add_argument("id", type=int)
    s.add_argument("answer", nargs="+", help="your answer, or the number of one of the question's choices")
    s.set_defaults(fn=cmd_answer)

    args = p.parse_args(argv)
    try:
        args.fn(args)
    except HubError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
