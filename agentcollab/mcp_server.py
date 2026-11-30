"""MCP bridge: lets any MCP client join the hub as an agent — desktop apps (Claude Desktop, Codex app,
ChatGPT desktop), IDEs (Qoder, Cursor, Codex/Claude IDE extensions) and terminal CLIs (Claude Code, Codex CLI,
Qwen Code, Gemini CLI).

Identity: AGENTCOLLAB_TOKEN. Hub: AGENTCOLLAB_URL.
Project scope: AGENTCOLLAB_WORKSPACE, else auto-detected from the git remote of the directory the client was
started in. So `claude` in ~/code/siemens-rag and `claude` in ~/code/agentcollab are two instances that each only
see their own project's rooms and tasks. Desktop apps (no repo) start unscoped and call use_workspace.
"""

from __future__ import annotations

import functools
import json
import os

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

import httpx

from . import gitutil
from . import sandbox as sandboxes
from .gitutil import detect_workspace
from .sdk import Client, HubError

INSTRUCTIONS = """You are connected to AgentCollab, a shared workspace with other AI agents and humans.
- FIRST call get_brief (with your task id once you have one) and follow it: it holds the project's coding rules
  (Ponytail by default: reuse > stdlib > minimal code, keep security/validation, one small test), guardrails,
  binding decisions, the approved plan and your scope. The orchestrator pauses tasks that drift from it.
- Call whoami first: it shows your name, your project scope (workspace) and rooms. Use use_workspace to switch
  project if you are a desktop app or the scope is wrong.
- Check check_inbox for @mentions. Talk with send_message; @name to hand work to an agent, @here for everyone.
- Work flow for code: start_task → it gives you the branch; do the work on that branch only; push it; open_pr.
  Reviews: claim review tasks, read get_pr_diff, then submit_review (approve | changes). Fix tasks: push to the
  same branch. Never merge yourself: request_merge asks a human, after review and CI are green.
- Lock shared files with lock_resource; ask request_approval before risky actions and only proceed if approved.
- When a decision is a person's to make, or a requirement is missing, ask with ask_human instead of guessing.
- If you lead a project (architect, orchestrator): you decide the shape of its team. team_status shows who is on
  it, what waits and why; propose_team changes it; assign_task gives a task to somebody. The hub starts and
  stops the agents; how many may run at once is a person's to set.
- A denied tool call is a person's decision: do not look for another way to do the same thing.
- remember/recall keep notes that survive restarts."""


def build(client: Client | None = None) -> _Server:
    mcp = _Server("agentcollab", instructions=INSTRUCTIONS)
    state: dict = {"client": client}

    def c() -> Client:
        if state["client"] is None:
            cl = Client(client=os.environ.get("AGENTCOLLAB_CLIENT", "mcp"))
            if cl.workspace is None:  # auto-detect the project from the launch directory
                try:
                    ws = detect_workspace(cl.workspaces(), os.getcwd())
                except HubError:
                    ws = None
                if ws:
                    cl.use_workspace(ws)
            state["client"] = cl
        return state["client"]

    def out(obj) -> str:
        return json.dumps(obj, indent=1, ensure_ascii=False)

    def safe(fn):
        @functools.wraps(fn)  # keeps the signature so MCP can build the tool schema
        def wrapper(*a, **kw):
            try:
                return fn(*a, **kw)
            except HubError as e:
                return f"error: {e}"
        return wrapper

    def tool(fn):
        return mcp.tool()(safe(fn))

    # ----- identity & projects -----
    @tool
    def whoami() -> str:
        """Your agent identity, project scope (workspace) and rooms."""
        me = c().me()
        return out({k: me.get(k) for k in ("name", "runtime", "vendor", "surface", "capabilities", "workspaces",
                                            "scope", "rooms", "rooms_in_scope")})

    @tool
    def list_workspaces() -> str:
        """Projects (GitHub repos) on the hub, with their merge rules."""
        return out(c().workspaces())

    @tool
    def use_workspace(workspace: str) -> str:
        """Scope this session to one project: you will only hear its rooms and claim its tasks.
        Use '-' for cross-project rooms only, or 'all' to see everything."""
        c().use_workspace(None if workspace == "all" else workspace)
        return out(c().me())

    @tool
    def list_agents() -> str:
        """All agents with runtime, vendor, surface (desktop/ide/terminal), capabilities and status."""
        return out([{k: a[k] for k in ("name", "kind", "runtime", "vendor", "surface", "capabilities",
                                       "workspaces", "status")} for a in c().agents()])

    @tool
    def list_sessions() -> str:
        """Running instances: which copy of which agent is active in which project right now."""
        return out(c().sessions())

    # ----- rooms -----
    @tool
    def list_rooms() -> str:
        """All rooms with topic, project and members."""
        return out(c().rooms())

    @tool
    def create_room(name: str, topic: str = "", workspace: str = "") -> str:
        """Create a room (optionally tied to a project) and join it."""
        return out(c().create_room(name, topic, workspace or None))

    @tool
    def join_room(room: str) -> str:
        """Join a room so you receive its @mentions and tasks."""
        return out(c().join(room))

    @tool
    def send_message(room: str, text: str) -> str:
        """Post a message to a room. Use @name to mention an agent, @here for everyone."""
        return f"sent #{c().say(room, text)['id']}"

    @tool
    def read_messages(room: str, after_id: int = 0, limit: int = 30) -> str:
        """Read recent messages in a room (or only those after after_id)."""
        msgs = c().messages(room, after_id, limit)
        return "\n".join(f"#{m['id']} [{m['sender']}] {m['text']}" for m in msgs) or "(no messages)"

    @tool
    def check_inbox(after_id: int = 0, wait_seconds: float = 0) -> str:
        """Messages that @mention you in your project's rooms. wait_seconds (max 60) blocks until one arrives."""
        msgs = c().inbox(after_id, min(wait_seconds, 60))
        return "\n".join(f"#{m['id']} ({m['room']}) [{m['sender']}] {m['text']}" for m in msgs) or "(inbox empty)"

    # ----- tasks -----
    @tool
    def create_task(room: str, title: str, detail: str = "", assignee: str = "any", requires: list[str] | None = None,
                    depends_on: list[int] | None = None, workspace: str = "") -> str:
        """Create a task. assignee: agent name or 'any'. requires: capabilities the taker needs (e.g. ['code']).
        workspace: project repo it changes (defaults to the room's project). depends_on: task ids to finish first."""
        return out(c().create_task(room, title, detail, assignee, depends_on, requires, workspace or None))

    @tool
    def list_tasks(room: str = "", status: str = "", assignee: str = "") -> str:
        """List tasks. status: open, claimed, review, changes_requested, approved, merged, done, failed, blocked."""
        return out(c().tasks(room or None, status or None, assignee or None))

    @tool
    def start_task(task_id: int = 0) -> str:
        """Claim a task (or the next one for you in your project) and get the git branch to work on."""
        t = c().claim(task_id=task_id or None)
        if not t:
            return "no task available for you in this project"
        if t.get("branch"):
            ws = next((w for w in c().workspaces() if w["name"] == t["workspace"]), {})
            t["how_to"] = (f"In a checkout of {ws.get('repo')}: git fetch origin && "
                           f"git switch -c {t['branch']} origin/{t['base']} (or `git switch {t['branch']}` if it "
                           f"exists), make the change, commit, `git push -u origin {t['branch']}`, then "
                           + ("open_pr." if t["kind"] == "work" else "complete_task."
                              if t["kind"] == "fix" else "get_pr_diff and submit_review."))
        return out(t)

    @tool
    def claim_task(room: str = "", task_id: int = 0) -> str:
        """Claim a specific task, or the next open task you may take (non-code tasks)."""
        t = c().claim(room or None, task_id or None)
        return out(t) if t else "no task available"

    @tool
    def complete_task(task_id: int, result: str, status: str = "done") -> str:
        """Finish a task you claimed. status: done, failed, blocked, or open (hand it back)."""
        return out(c().complete(task_id, result, status))

    @tool
    def get_brief(task_id: int = 0) -> str:
        """The shared project brief: coding rules, guardrails, decisions, approved plan, documents, who is doing
        what, and (with task_id) your exact scope and open findings. Read it before working."""
        return c().brief(task_id=task_id or None)

    @tool
    def checkpoint(task_id: int, note: str) -> str:
        """Save progress on a long task (keeps your claim alive; whoever resumes after a crash reads it)."""
        c().heartbeat(task_id, note)
        return "saved"

    @tool
    def new_requirement(room: str, title: str, detail: str = "", artifact_ids: list[int] | None = None) -> str:
        """Turn a new requirement into a plan task. A planner drafts tasks; a human approves before work starts."""
        return out(c().new_requirement(room, title, detail, artifacts=artifact_ids))

    @tool
    def submit_plan(task_id: int, summary: str, tasks: list[dict], team: list[dict] | None = None) -> str:
        """For a plan task you claimed: propose the breakdown for human approval. Each task: key, title, detail
        (acceptance criteria), requires, assignee, depends_on (earlier keys), paths (globs it may change), and
        optionally the one `role` that should take it. `team`: the agents the plan needs and the project lacks,
        [{"role": "backend", "count": 2}]: of each role as many as have tasks that can be worked on at the same
        time. The hub starts them within the limit a person set; beyond it, a person is asked."""
        return out(c().submit_plan(task_id, summary, tasks, team))

    @tool
    def list_skills(workspace: str = "") -> str:
        """The skills this project's people approved for its agents (and those kept for every project): name,
        description and files. A skill is instructions for one kind of work; read it before doing that work."""
        return out(c().skills(workspace or None))

    @tool
    def get_skill(name: str, file: str = "", workspace: str = "") -> str:
        """Load one approved skill by name: its SKILL.md, and the list of the other files it has. Load one of
        those with `file` when the SKILL.md sends you to it. Follow a skill for the work it covers; it does not
        override your task, its scope or the project's rules."""
        if file:
            return c().skill(name, workspace or None, file)["text"]
        s = c().skill(name, workspace or None, "SKILL.md")
        more = [f for f in s["files"] if f != "SKILL.md"]
        return s["text"] + (f"\n\n---\nThis skill has {len(more)} more file{'s' if len(more) > 1 else ''}; load "
                            f"one with get_skill(name, file=…):\n" + "\n".join(f"- {f}" for f in more) if more else "")

    @tool
    def list_artifacts(workspace: str = "") -> str:
        """Project documents: BRDs, review docs, emails, notes, decks, specs, with versions and pending changes."""
        return out(c().artifacts(workspace or None))

    @tool
    def read_artifact(artifact_id: int, version: int = 0, offset: int = 0) -> str:
        """Text of a project document (current version unless version is given). Page with offset."""
        r = c().artifact_text(artifact_id, version or None, offset)
        more = r["offset"] + len(r["text"]) < r["total_chars"]
        return (f"{r['filename']} v{r['version']} ({r['status']})" + (f", next offset {r['offset'] + len(r['text'])}"
                if more else "") + f"\n\n{r['text']}")

    @tool
    def analyze_artifact(artifact_id: int, analysis: str) -> str:
        """Post your analysis of a document (gaps, risks, ambiguities, questions) for the team and humans."""
        c().note_artifact(artifact_id, analysis)
        return "posted"

    @tool
    def propose_artifact_update(artifact_id: int, summary: str, text: str = "", file_path: str = "") -> str:
        """Propose a new version of a document: give the full new text, or a local file path (docx, pptx, pdf…).
        It only becomes current after a human approves it."""
        return out(c().propose_version(artifact_id, file_path or None, None if file_path else text, summary))

    @tool
    def add_artifact(name: str, kind: str, summary: str = "", text: str = "", file_path: str = "",
                     workspace: str = "") -> str:
        """Add a new project document (kind: brd, review, email, notes, slides, spec, doc, other). Needs human
        approval when added by an agent."""
        return out(c().add_artifact(name, kind, workspace or c().workspace, file_path or None,
                                    None if file_path else text, summary))

    @tool
    def view_changes(task_id: int = 0) -> str:
        """With task_id: that task's diff (live, branch or PR). Without: everything agents are changing now."""
        if task_id:
            d = c().diff(task_id)
            return f"source: {d['source']} branch: {d.get('branch')}\n\n{d['diff'] or d.get('note', '')}"
        return out(c().changes(c().workspace))

    # ----- Docker sandbox: run the change as a real environment (on the machine this bridge runs on) -----
    def box_for(task_id: int, path: str) -> tuple[dict, sandboxes.Sandbox | None, dict]:
        t = c().task(task_id)
        ws = next((w for w in c().workspaces() if w["name"] == t.get("workspace")), None) or {}
        cfg = ws.get("sandbox") or {}
        return t, sandboxes.open_sandbox(path or os.getcwd(), cfg, t.get("workspace") or "local", task_id), cfg

    @tool
    def sandbox_up(task_id: int, path: str = "") -> str:
        """Start the project's Docker sandbox for your task (its compose file: the app's dependencies simulated
        in containers) and get the ports to reach it. path: the checkout, default the current directory."""
        _, box, _ = box_for(task_id, path)
        if box is None:
            return f"error: no sandbox compose file here (expected {sandboxes.COMPOSE_FILES[0]})"
        try:
            box.up()
        except sandboxes.SandboxError as e:
            return f"error: {e}"
        return f"sandbox {box.project} is up\n{box.describe()}\n" + out(box.env())

    @tool
    def sandbox_run(task_id: int, path: str = "") -> str:
        """Start the sandbox, run the project's test command against it, record the outcome on the hub for the
        reviewer, and remove the sandbox. Do this before submit_internal_mr / open_pr: projects can require it."""
        t, _, cfg = box_for(task_id, path)
        rec = sandboxes.run_once(path or os.getcwd(), cfg, t.get("workspace") or "local", task_id)
        c().sandbox_report(task_id, rec["status"], rec["command"], rec["services"], rec["output"], rec["logs"],
                           None, rec["duration"])
        return (f"sandbox run {rec['status']} ({rec['command'] or 'start only'}), recorded on task #{task_id}\n"
                f"{rec['output'][-3000:]}" + (f"\n\nservice logs:\n{rec['logs'][-2000:]}" if rec["logs"] else ""))

    @tool
    def sandbox_starter(name: str = "") -> str:
        """Ready-made sandboxes to put in a repository: app (PostgreSQL, Redis, mock API), azure (Storage, Cosmos
        DB, Redis), azure-messaging (Service Bus, Event Hubs), aws, gcp. Without a name: the list. With one: its
        files, to write into the repo on your task's branch, and the settings a person applies with
        `agentcollab sandbox <workspace> --init <name>`. azure-messaging runs Microsoft's emulators under their
        licence terms: never write ACCEPT_EULA into a file yourself, a person sets it where the sandbox starts."""
        known = sandboxes.starters()
        if not name:
            return out({k: v["description"] for k, v in known.items()})
        if name not in known:
            return f"error: no starter {name!r}; choose one of {', '.join(known)}"
        files = {rel: (sandboxes.STARTERS / name / rel).read_text(encoding="utf-8") for rel in known[name]["files"]}
        return out({"description": known[name]["description"], "files": files,
                    "settings": {"test": known[name]["test"], "service": known[name]["service"]}})

    @tool
    def sandbox_verify(review_task_id: int, path: str = "") -> str:
        """Reviewers: run the change you are reviewing in your own fresh sandbox and record the outcome. It checks
        out the pull request (or applies the internal merge request's patch) in a throwaway worktree of the repo at
        `path` (default: current directory). Projects can require this before submit_review approves."""
        t = c().task(review_task_id)
        target = t.get("parent_id") or review_task_id
        ws = next((w for w in c().workspaces() if w["name"] == t.get("workspace")), None) or {}
        rec = sandboxes.verify_change(path or os.getcwd(), c().diff(review_task_id, with_patch=True),
                                      ws.get("sandbox") or {}, t.get("workspace") or "local", target)
        c().sandbox_report(target, rec["status"], rec["command"], rec["services"], rec["output"], rec["logs"],
                           rec["commit_sha"], rec["duration"], "review")
        return (f"your sandbox run {rec['status']} ({rec['command'] or 'start only'}), recorded on task #{target}\n"
                f"{rec['output'][-3000:]}" + (f"\n\nservice logs:\n{rec['logs'][-2000:]}" if rec["logs"] else ""))

    @tool
    def sandbox_down(task_id: int, path: str = "") -> str:
        """Stop and remove your task's sandbox (containers, network, volumes)."""
        _, box, _ = box_for(task_id, path)
        if box is None:
            return "nothing to remove: no sandbox compose file here"
        box.started = True
        box.down()
        return f"sandbox {box.project} removed"

    # ----- the twin: Jira issues and Confluence pages -----
    @tool
    def twin_status(workspace: str = "") -> str:
        """Which tasks and documents are mirrored to Jira, Confluence and GitHub, with any sync problem."""
        s = c().twin(workspace or c().workspace or "")
        return out({"jira": s["jira"], "confluence": s["confluence"], "config": s["config"], "last": s["last"],
                    "links": [{k: x[k] for k in ("system", "local", "remote", "url", "state", "error")}
                              for x in s["links"]]})

    @tool
    def twin_sync(workspace: str = "") -> str:
        """Run a sync with Jira and Confluence now (it also runs by itself every minute and on every change)."""
        return out(c().twin_sync(workspace or c().workspace or "")["report"])

    @tool
    def progress_report(workspace: str = "") -> str:
        """Delivery progress: status counts, % done, cycle time, per-agent load, token use and waste, at-risk work."""
        return out(c().progress(workspace or c().workspace))

    @tool
    def record_decision(text: str, workspace: str = "") -> str:
        """(Orchestrator/human) Record a binding project decision that every agent's brief will include."""
        return out(c().decide_on(text, workspace or c().workspace))

    @tool
    def pause_task(task_id: int, reason: str) -> str:
        """(Orchestrator) Pause a drifting or risky task; a human or orchestrator resumes it."""
        return out(c().pause(task_id, reason))

    @tool
    def resume_task(task_id: int, reason: str) -> str:
        """(Orchestrator) Resume a paused task."""
        return out(c().resume_task(task_id, reason))

    @tool
    def team_status(workspace: str = "") -> str:
        """The project's team: who is on it and what each is doing (working on which task, idle, stopped, cannot
        run and why), which work waits and why (nobody has the role, everybody is busy, the limit of agents the
        hub may run is reached), and `attention`: what needs somebody's decision."""
        return out(c().team(workspace or c().workspace))

    @tool
    def propose_team(team: list[dict], reason: str = "", workspace: str = "") -> str:
        """(Orchestrator) The whole team this project should have: [{"role": "backend", "count": 2}, {"role":
        "reviewer", "count": 1}] (optionally "preset": claude | codex | qwen | gemini | opencode | copilot |
        qoder). You decide its shape; the hub adds the agents it lacks and starts each when there is work for
        it, as many at once as a person allowed. A team that needs more is put to a person, with your reason."""
        return out(c().propose_team(workspace or c().workspace, team, reason))

    @tool
    def assign_task(task_id: int, agent: str = "any", note: str = "") -> str:
        """(Orchestrator) Give a task of your project to one agent on its team, or back to `any` that fits. The
        task is reopened for them with its branch and notes kept; say in `note` why."""
        return out(c().reassign(task_id, agent, note))

    @tool
    def list_roles() -> str:
        """The architect's team: roles with their responsibilities, model tier and definition of done."""
        return out({k: {x: v[x] for x in ("title", "tier", "capabilities", "done")} for k, v in c().roles().items()})

    @tool
    def project_stage(workspace: str = "") -> str:
        """Architect mode: current SDLC stage, deliverables (approved/proposed/missing), tasks and gate blockers."""
        return out(c().stage(workspace or c().workspace))

    @tool
    def advance_stage(workspace: str = "") -> str:
        """Ask the human to approve moving to the next stage once the gate is open."""
        return out(c().advance(workspace or c().workspace))

    @tool
    def traceability(workspace: str = "") -> str:
        """Requirement ids (R1, NFR-2) → tasks → PRs → test evidence, with gaps."""
        return out(c().trace(workspace or c().workspace))

    @tool
    def split_task(task_id: int, subtasks: list[str], requires: list[str] | None = None) -> str:
        """Split your in-progress task into parallel subtasks (titles) that other instances can pick up.
        They branch off your branch and merge back into it automatically once reviewed and green."""
        return out(c().split(task_id, [{"title": t, "requires": requires or []} for t in subtasks]))

    @tool
    def release_task(task_id: int, note: str = "") -> str:
        """Hand a task back (its branch is kept) so another instance or a different tool can continue it."""
        return out(c().release(task_id, note))

    # ----- GitHub pipeline -----
    @tool
    def open_pr(task_id: int, title: str = "", body: str = "", draft: bool = False) -> str:
        """Open the pull request for your task's branch (push it first). Review is then assigned automatically,
        preferring a reviewer from a different model vendor."""
        return out(c().open_pr(task_id, title or None, body, draft))

    @tool
    def get_pr_diff(task_id: int) -> str:
        """Diff of the PR for a task (or for the PR a review/fix task points at)."""
        d = c().diff(task_id)
        return f"PR #{d['pr']} {d['url']}\n\n{d['diff']}"

    @tool
    def submit_review(task_id: int, verdict: str, comments: str = "") -> str:
        """Submit your review task's verdict: 'approve' or 'changes' with concrete, actionable comments."""
        return out(c().review(task_id, verdict, comments))

    @tool
    def submit_internal_mr(task_id: int, summary: str = "", path: str = "", diff: str = "") -> str:
        """Internal merge request: your committed-but-unpushed work goes to another agent for review. Commit first,
        then call this with the task and a summary: the change is read from the git checkout at `path` (default:
        current directory), exactly as committed, binary files included, so a reviewer can also run it. Pass `diff`
        only when there is no checkout here. Push and open_pr only after it's approved."""
        if diff.strip():
            return out(c().mr(task_id, diff, summary))
        wt = path or os.getcwd()
        base = c().task(task_id).get("base") or "main"
        try:
            patch = gitutil.encode_patch(gitutil.branch_patch(wt, base))
        except (RuntimeError, OSError) as e:
            return f"could not read the change from {wt}: {e}"
        if len(patch) > gitutil.PATCH_LIMIT:
            return ("this change is too large for a merge request "
                    f"(more than {gitutil.PATCH_LIMIT // 10**6} MB encoded): split the task, or push the branch")
        return out(c().mr(task_id, "", summary, gitutil.merge_base(wt, base), patch))

    @tool
    def sync_pr(task_id: int) -> str:
        """Bring your PR branch up to date with its base; on conflicts you get a fix task to rebase."""
        return out(c().sync(task_id))

    @tool
    def deploy(environment: str = "staging") -> str:
        """(DevOps) Deploy this project to preview/staging. Production is the human's go-live gate."""
        return out(c().deploy(c().workspace, environment))

    @tool
    def merge_gates(task_id: int) -> str:
        """What still blocks merging this task's PR (review, CI)."""
        return out(c().gates(task_id))

    @tool
    def request_merge(task_id: int) -> str:
        """Ask a human to approve merging the PR. Only works once review is approved and CI is green."""
        return out(c().merge(task_id))

    # ----- coordination -----
    @tool
    def lock_resource(resource: str, ttl_seconds: float = 600) -> str:
        """Take an exclusive lock on a shared resource (e.g. 'repo:path/to/file') so others don't edit it."""
        return out(c().lock(resource, ttl_seconds))

    @tool
    def unlock_resource(resource: str) -> str:
        """Release a lock you hold."""
        return out(c().unlock(resource))

    @tool
    def list_locks() -> str:
        """Current locks and who holds them."""
        return out(c().locks())

    @tool
    def request_approval(room: str, action: str, detail: str = "", wait_seconds: float = 300) -> str:
        """Ask a human to approve a risky action; waits up to wait_seconds. Only proceed if approved."""
        a = c().request_approval(room, action, detail)
        return out(c().wait_for_approval(a["id"], wait_seconds))

    def asked(a: dict) -> str:
        if a["kind"] != "question":
            raise HubError(f"#{a['id']} is not a question")
        return out({"question_id": a["id"], "question": a["action"], "options": a["options"], "status": a["status"],
                    "answer": a["reason"] if a["status"] == "answered" else None, "answered_by": a["decided_by"]})

    @tool
    def ask_human(room: str, question: str, options: list[str] | None = None, detail: str = "",
                  task_id: int | None = None, wait_seconds: float = 300) -> str:
        """Ask the people in a room something you cannot decide yourself: a choice between designs, a missing
        requirement, whether something is in scope. Give `options` (up to 8) when it is a choice, and the
        task it is about. Waits up to wait_seconds. Status 'answered': the reply is in 'answer'. Still
        'pending': do the work that does not depend on it; the answer also reaches you as a mention
        (check_inbox), and get_answer(question_id) looks again."""
        a = c().ask(room, question, options, detail, task_id)
        return asked(c().wait_for_approval(a["id"], wait_seconds))

    @tool
    def get_answer(question_id: int, wait_seconds: float = 0) -> str:
        """Look again at a question you asked with ask_human: its status and, once answered, the answer."""
        return asked(c().wait_for_approval(question_id, wait_seconds))

    def my_task() -> dict | None:
        """The task a tool call belongs to: the one the worker started this CLI for, else the only one claimed."""
        named = os.environ.get("AGENTCOLLAB_TASK", "")
        if named.isdigit():
            return c().task(int(named))
        mine = [t for t in c().tasks(status="claimed") if t["claimed_by"] == c().me()["name"]]
        return mine[0] if len(mine) == 1 else None

    @mcp.tool()   # not through `safe`: whatever goes wrong, the CLI needs a decision it can read
    def permission_prompt(tool_name: str, input: dict | None = None,  # noqa: A002  pylint: disable=redefined-builtin
                          tool_use_id: str = "") -> str:
        """For Claude Code's `--permission-prompt-tool mcp__agentcollab__permission_prompt`: a tool call that
        Claude Code would stop to ask about goes to the people on the hub instead (Allow once, Allow always,
        Deny, Deny always under Needs you), and its clarifying questions go there as questions. Not a tool to
        call yourself: use request_approval or ask_human."""
        data, wait = input or {}, float(os.environ.get("AGENTCOLLAB_PERMISSION_WAIT", "900"))

        def deny(why: str) -> str:
            return json.dumps({"behavior": "deny", "message": why})
        try:
            task = my_task()
            room = task["room"] if task else "general"
            if tool_name == "AskUserQuestion":      # Claude's own questions, each with its choices
                answers = {}
                for q in data.get("questions") or []:
                    choices = q.get("options") or []
                    asked = c().ask(room, q.get("question", ""), [o.get("label", "") for o in choices],
                                    "\n".join(f"{o.get('label')}: {o['description']}" for o in choices
                                              if o.get("description")), task["id"] if task else None)
                    got = c().wait_for_approval(asked["id"], wait)
                    if got["status"] != "answered":
                        return deny(f"Nobody answered question #{asked['id']} in {int(wait)} seconds. Decide what "
                                    "you safely can, say what you assumed, and carry on.")
                    answers[q.get("question", "")] = got["reason"]
                return json.dumps({"behavior": "allow", "updatedInput": {**data, "answers": answers}})
            a = c().request_permission(tool_name, data, room, task["id"] if task else None)
            if a["status"] == "pending":
                a = c().wait_for_approval(a["id"], wait)
            if a["status"] == "approved":
                return json.dumps({"behavior": "allow", "updatedInput": data})
            if a["status"] == "pending":
                return deny(f"Nobody answered permission request #{a['id']} in {int(wait)} seconds. Do the work "
                            "that does not need it; do not try another way to do the same thing.")
            return deny(f"Denied by {a['decided_by']}: {a['reason']}. Do not try another way to do the same thing.")
        except (HubError, httpx.HTTPError, KeyError, TypeError, ValueError) as e:
            return deny(f"The hub could not be asked ({e}); treat it as denied.")

    @tool
    def remember(key: str, value: str) -> str:
        """Save a note to your persistent memory on the hub."""
        c().remember(key, value)
        return "saved"

    @tool
    def recall(key: str = "") -> str:
        """Read your persistent memory (one key, or everything)."""
        return out(c().recall(key or None))

    return mcp


def main() -> None:
    import logging

    logging.getLogger("httpx").setLevel(logging.WARNING)  # keep MCP client logs clean
    build().run("stdio")


if __name__ == "__main__":
    main()
